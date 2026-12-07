"""Delivery of the one-time report: Stripe sessions in, one email each, never twice.

Session objects below are shaped exactly like Checkout Sessions from the Stripe API (custom_fields with
key/type/dropdown.value, customer_details.email). City data is the real fixture from test_report.py;
no network and no email is ever sent.
"""

import json
import time
from datetime import date, datetime
from pathlib import Path

import pytest

from conftest import FakeResponse, Recorder
from permit_bot import dispatch
from permit_bot.report import build_report
from permit_bot.report_delivery import (list_sessions, load_state, mask_email, parse_order, run)
from permit_bot.stripe_billing import apply_event

FIX = json.loads((Path(__file__).parent / "fixtures" / "report_records.json").read_text())
LINK = "plink_report_test"


def fixture_build(settings, city, trade):
    saved = FIX[city]
    return build_report(settings, city, trade, rows=saved["rows"], today=date(2026, 12, 7),
                        fetched_at=datetime.fromisoformat(saved["fetched_at"]))


def session(sid="cs_live_a", city="boston", trade="hvac", email="buyer@acme-mech.example", **kw):
    s = {"id": sid, "object": "checkout.session", "mode": "payment", "status": "complete", "payment_status": "paid",
         "payment_link": LINK, "created": 1_796_700_000, "customer_details": {"email": email, "name": "Pat Buyer"},
         "custom_fields": [{"key": "city", "type": "dropdown", "dropdown": {"value": city}},
                           {"key": "trade", "type": "dropdown", "dropdown": {"value": trade}}]}
    s.update(kw)
    return s


class Sender:
    def __init__(self, fail_for=None):
        self.calls, self.fail_for = [], fail_for

    def __call__(self, settings, to, subject, text, html, **kw):
        if to == self.fail_for:
            raise dispatch.DeliveryError("Resend returned HTTP 500")
        self.calls.append({"to": to, "subject": subject, "text": text, "html": html, **kw})


def go(settings, tmp_path, sessions, send, dry_run=False):
    return run(settings, payment_link_id=LINK, state_path=tmp_path / "state.json", dry_run=dry_run, sessions=sessions,
               build=fixture_build, send=send)


def test_paid_one_time_order_is_parsed():
    o = parse_order(session(), LINK)
    assert (o.session_id, o.email, o.city, o.trade, o.problems) == ("cs_live_a", "buyer@acme-mech.example", "boston", "hvac", [])


@pytest.mark.parametrize("change", [
    {"mode": "subscription"},                       # the $79/month digest is never fulfilled as a report
    {"payment_status": "unpaid"}, {"status": "open"}, {"payment_link": "plink_other"},
])
def test_unpaid_or_other_sessions_are_ignored(change):
    assert parse_order(session(**change), LINK) is None


def test_bad_fields_become_problems_not_guesses():
    assert "not offered" in parse_order(session(trade="plumbing"), LINK).problems[0]
    assert "not offered" in parse_order(session(city="nyc"), LINK).problems[0]
    s = session(); s["custom_fields"] = []
    assert "missing" in parse_order(s, LINK).problems[0]
    assert "no buyer email" in parse_order(session(email=None), LINK).problems[0]


def test_dry_run_sends_and_records_nothing(settings, tmp_path):
    send = Sender()
    out = go(settings, tmp_path, [session()], send, dry_run=True)
    assert send.calls == [] and not (tmp_path / "state.json").exists()
    w = out["would_deliver"][0]
    assert w["buyer"] == "b***@acme-mech.example" and "buyer@" not in json.dumps(out)    # emails are masked in logs
    assert w["permits"] == 29 and w["attachment"].startswith("boston-hvac-2026-12-07.csv")
    assert out["delivered"] == []


def test_delivery_sends_once_with_csv_and_summary(settings, tmp_path):
    send = Sender()
    out = go(settings, tmp_path, [session()], send)
    assert len(send.calls) == 1 and out["problems"] == []
    c = send.calls[0]
    assert c["to"] == "buyer@acme-mech.example" and c["idempotency_key"] == "report-cs_live_a" and c["unsubscribe"] is False
    name, data, mime = c["attachments"][0]
    assert name == "boston-hvac-2026-12-07.csv" and mime == "text/csv" and data.startswith(b"\xef\xbb\xbfpermit_number")
    assert data.decode("utf-8-sig").count("\r\n") == 30                       # header + 29 permits
    assert "29 commercial HVAC permits" in c["text"] and "https://buy.stripe.com/28E3cwdlc4u34Hxcct6oo00" in c["text"]
    assert c["subject"].startswith("Your Boston HVAC permit report: 29 permits")
    state = load_state(tmp_path / "state.json")
    assert state["delivered"]["cs_live_a"]["permits"] == 29
    assert "buyer@" not in json.dumps(state)                                  # state holds no email addresses
    # second run: nothing is sent again
    again = go(settings, tmp_path, [session()], send)
    assert len(send.calls) == 1 and again["skipped_already_delivered"] == ["cs_live_a"]


def test_failed_send_is_retried_and_does_not_block_others(settings, tmp_path):
    send = Sender(fail_for="bad@x.example")
    out = go(settings, tmp_path, [session("cs_1", email="bad@x.example"), session("cs_2", city="chicago", trade="roofing")], send)
    assert [c["to"] for c in send.calls] == ["buyer@acme-mech.example"]
    assert out["problems"][0]["session"] == "cs_1" and "delivery failed" in out["problems"][0]["problems"][0]
    assert set(load_state(tmp_path / "state.json")["delivered"]) == {"cs_2"}   # cs_1 stays undelivered -> retried next run
    send2 = Sender()
    go(settings, tmp_path, [session("cs_1", email="bad@x.example"), session("cs_2", city="chicago", trade="roofing")], send2)
    assert [c["to"] for c in send2.calls] == ["bad@x.example"]


def test_unfulfillable_order_is_flagged_not_emailed(settings, tmp_path):
    send = Sender()
    out = go(settings, tmp_path, [session(trade="plumbing")], send)
    assert send.calls == [] and out["problems"][0]["session"] == "cs_live_a"


def test_thin_reports_are_flagged_for_the_owner(settings, tmp_path):
    out = go(settings, tmp_path, [session(city="chicago", trade="roofing")], Sender())
    assert out["thin_reports"] == []                                           # 21 permits is not thin
    send = Sender()
    thin = run(settings, payment_link_id=LINK, state_path=tmp_path / "s2.json", dry_run=True, sessions=[session()],
               build=lambda s, c, t: build_report(s, c, t, rows=[], today=date(2026, 12, 7)), send=send)
    assert thin["thin_reports"] == ["cs_live_a"] and thin["would_deliver"][0]["permits"] == 0


def test_list_sessions_paginates_and_filters_by_link():
    pages = [FakeResponse(200, {"data": [session("cs_1")], "has_more": True}), FakeResponse(200, {"data": [session("cs_2")], "has_more": False})]
    calls = []

    def get(url, params=None, auth=None, timeout=None):
        calls.append(dict(params))
        return pages.pop(0)

    got = list_sessions("rk_test", LINK, created_after=123, get=get)
    assert [s["id"] for s in got] == ["cs_1", "cs_2"]
    assert calls[0]["payment_link"] == LINK and calls[0]["created[gte]"] == 123 and calls[1]["starting_after"] == "cs_1"


def test_stripe_error_does_not_leak_the_key():
    def get(*a, **k):
        return FakeResponse(403, {"error": {"message": "Permission denied"}})
    with pytest.raises(RuntimeError) as e:
        list_sessions("rk_live_SECRET", LINK, get=get)
    assert "SECRET" not in str(e.value) and "403" in str(e.value)


def test_resend_gets_attachment_and_idempotency_key_and_no_unsubscribe(settings):
    settings.manage_url = "https://billing.example/portal"
    post = Recorder()
    dispatch.send_email(settings, "a@b.example", "s", "t", "<p>h</p>", post=post,
                        attachments=[("r.csv", b"a,b\r\n", "text/csv")], idempotency_key="report-cs_1", unsubscribe=False)
    call = post.calls[0]
    assert call["headers"]["Idempotency-Key"] == "report-cs_1"
    assert call["json"]["attachments"] == [{"filename": "r.csv", "content": "YSxiDQo="}]
    assert "List-Unsubscribe" not in call["json"]["headers"]
    post2 = Recorder()
    dispatch.send_email(settings, "a@b.example", "s", "t", "<p>h</p>", post=post2)       # digests are unchanged
    assert post2.calls[0]["json"]["headers"]["List-Unsubscribe"] and "Idempotency-Key" not in post2.calls[0]["headers"]


def test_one_time_purchase_never_creates_a_digest_subscriber(conn):
    event = {"id": "evt_report", "type": "checkout.session.completed", "created": int(time.time()),
             "data": {"object": session()}}
    assert apply_event(conn, event).startswith("ignored")
    assert conn.execute("SELECT COUNT(*) FROM clients").fetchone()[0] == 0


def test_mask_email():
    assert mask_email("Jane@Firm.com") == "J***@Firm.com" and mask_email(None) == "(no email)"
