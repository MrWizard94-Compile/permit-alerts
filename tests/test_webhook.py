import json
import time

import pytest

from permit_bot import db
from permit_bot.stripe_billing import (SignatureError, apply_event, client_fields_from_session, pull_events,
                                       sign_payload, verify_signature)
from webhook.app import create_app
from conftest import FakeResponse

SECRET = "whsec_test_secret"


def checkout_event(event_id="evt_1", sub="sub_1", cus="cus_1", custom=None, metadata=None):
    return {"id": event_id, "type": "checkout.session.completed", "created": int(time.time()),
            "data": {"object": {
                "id": "cs_1", "object": "checkout.session", "mode": "subscription", "payment_status": "paid",
                "customer": cus, "subscription": sub,
                "customer_details": {"email": "owner@acmehvac.example", "name": "Acme HVAC"},
                "metadata": metadata or {},
                "custom_fields": custom if custom is not None else [
                    {"key": "city", "type": "dropdown", "dropdown": {"value": "nyc"}},
                    {"key": "trade", "type": "dropdown", "dropdown": {"value": "hvac"}},
                    {"key": "slackwebhook", "type": "text", "text": {"value": None}},
                ]}}}


def deleted_event(event_id="evt_2", sub="sub_1", cus="cus_1"):
    return {"id": event_id, "type": "customer.subscription.deleted", "created": int(time.time()),
            "data": {"object": {"id": sub, "object": "subscription", "customer": cus, "status": "canceled"}}}


@pytest.fixture
def client(tmp_path):
    app = create_app(db_path=str(tmp_path / "wh.db"), webhook_secret=SECRET)
    app.config["TESTING"] = True
    return app.test_client(), tmp_path / "wh.db"


def post_event(test_client, event, secret=SECRET, ts=None):
    body = json.dumps(event).encode()
    return test_client.post("/stripe/webhook", data=body, headers={"Stripe-Signature": sign_payload(body, secret, ts),
                                                                   "Content-Type": "application/json"})


def test_signature_verification():
    body = b'{"id":"evt"}'
    verify_signature(body, sign_payload(body, SECRET), SECRET)
    with pytest.raises(SignatureError):
        verify_signature(body, sign_payload(body, "whsec_wrong"), SECRET)
    with pytest.raises(SignatureError):
        verify_signature(body + b" ", sign_payload(body, SECRET), SECRET)          # tampered body
    with pytest.raises(SignatureError):
        verify_signature(body, sign_payload(body, SECRET, int(time.time()) - 3600), SECRET)  # replay
    with pytest.raises(SignatureError):
        verify_signature(body, None, SECRET)


def test_checkout_creates_active_client_and_cancel_pauses(client):
    tc, path = client
    r = post_event(tc, checkout_event())
    assert r.status_code == 200 and "created client 1 (active)" in r.get_json()["action"]
    conn = db.connect(path)
    c = db.get_client(conn, 1)
    assert (c["email"], c["cities"], c["trades"], c["channel"], c["status"]) == (
        "owner@acmehvac.example", "nyc", "hvac", "email", "active")
    assert c["stripe_subscription_id"] == "sub_1" and c["min_valuation"] == 100000
    r = post_event(tc, deleted_event())
    assert r.status_code == 200 and "paused client 1" in r.get_json()["action"]
    assert db.get_client(conn, 1)["status"] == "paused"


def test_bad_signature_rejected_and_nothing_written(client):
    tc, path = client
    r = post_event(tc, checkout_event(), secret="whsec_attacker")
    assert r.status_code == 400
    assert db.list_clients(db.connect(path)) == []


def test_duplicate_event_is_idempotent(client):
    tc, path = client
    post_event(tc, checkout_event())
    r = post_event(tc, checkout_event())
    assert "duplicate" in r.get_json()["action"]
    assert len(db.list_clients(db.connect(path))) == 1


def test_unhandled_event_type_ignored(client):
    tc, _ = client
    r = post_event(tc, {"id": "evt_x", "type": "invoice.paid", "data": {"object": {}}})
    assert r.status_code == 200 and "ignored" in r.get_json()["action"]


def test_metadata_and_slack_channel(conn):
    ev = checkout_event(custom=[], metadata={"city": "Chicago", "trades": "electrical,signage", "min_valuation": "250000",
                                             "slack_webhook_url": "https://hooks.slack.com/services/T/B/X"})
    assert "created" in apply_event(conn, ev)
    c = db.get_client(conn, 1)
    assert (c["cities"], c["trades"], c["min_valuation"], c["channel"]) == ("chicago", "electrical,signage", 250000, "slack")


def test_bad_setup_is_paused_and_flagged_not_dropped(conn):
    ev = checkout_event(custom=[{"key": "city", "type": "dropdown", "dropdown": {"value": "Atlantis"}}])
    apply_event(conn, ev)
    c = db.get_client(conn, 1)
    assert c["status"] == "paused" and c["notes"].startswith("NEEDS SETUP") and "Atlantis" in c["notes"]


def test_invalid_slack_url_falls_back_to_email():
    f = client_fields_from_session(checkout_event(custom=[
        {"key": "city", "type": "dropdown", "dropdown": {"value": "nyc"}},
        {"key": "trade", "type": "dropdown", "dropdown": {"value": "roofing"}},
        {"key": "slackwebhook", "type": "text", "text": {"value": "https://evil.example/hook"}}])["data"]["object"])
    assert f["channel"] == "email" and f["slack_webhook_url"] is None


def test_pull_mode_replays_events_oldest_first(conn):
    events = [deleted_event(), checkout_event()]
    events[0]["created"], events[1]["created"] = 200, 100   # API returns newest first
    calls = []

    def fake_get(url, params=None, headers=None, timeout=None):
        calls.append(params)
        return FakeResponse(200, {"data": events, "has_more": False})

    actions = pull_events(conn, "sk_test", get=fake_get)
    assert "created client 1" in actions[0] and "paused client 1" in actions[1]
    assert db.get_client(conn, 1)["status"] == "paused"
    assert ("types[]", "checkout.session.completed") in calls[0]
    assert pull_events(conn, "sk_test", get=fake_get)[0].endswith("duplicate: already processed")
