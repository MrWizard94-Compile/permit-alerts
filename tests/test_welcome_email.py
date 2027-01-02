"""$39 trial welcome email: exactly one send, dates filled, no resend, $79 gets nothing. Fixture data only."""

import json
import time

import pytest

from permit_bot import db, stripe_billing, welcome_email
from permit_bot.stripe_billing import apply_event, pull_events
from conftest import FakeResponse

TRIAL = welcome_email.TRIAL_PRICE_ID
PRICE_79 = "price_1UjwpvLerQPRZ0MUjO7GLeoc"
# 2027-01-02 03:30 UTC is 2027-01-01 22:30 in New York, so the New York date is Jan 1, 2027.
TRIAL_START = 1798860600
TRIAL_END = TRIAL_START + 7 * 86400


def checkout_event(event_id="evt_trial_1", session_id="cs_test_trial_1", sub="sub_trial_1", price=TRIAL,
                   email="buyer@example.com", payment_status="no_payment_required"):
    return {"id": event_id, "type": "checkout.session.completed", "created": int(time.time()),
            "data": {"object": {
                "id": session_id, "object": "checkout.session", "mode": "subscription",
                "payment_status": payment_status, "customer": "cus_trial_1", "subscription": sub,
                "customer_details": {"email": email, "name": "Example Buyer"},
                "metadata": {},
                "custom_fields": [
                    {"key": "city", "type": "dropdown", "dropdown": {"value": "chicago"}},
                    {"key": "trade", "type": "dropdown", "dropdown": {"value": "hvac"}},
                ]}}}


class FakeStripe:
    """Read-only Stripe stand-in: subscriptions and checkout line items."""

    def __init__(self, prices_by_sub, trial=(TRIAL_START, TRIAL_END), fail=False):
        self.prices_by_sub = prices_by_sub
        self.trial = trial
        self.fail = fail
        self.calls = []

    def __call__(self, url, params=None, headers=None, timeout=None):
        self.calls.append(url)
        if self.fail:
            return FakeResponse(500, {"error": "boom"})
        if "/v1/subscriptions/" in url:
            sub = url.rsplit("/", 1)[1]
            price = self.prices_by_sub.get(sub)
            start, end = self.trial
            return FakeResponse(200, {"id": sub, "object": "subscription", "status": "trialing",
                                      "trial_start": start, "trial_end": end,
                                      "items": {"data": [{"price": {"id": price}}]}})
        if url.endswith("/line_items"):
            return FakeResponse(200, {"data": []})
        raise AssertionError(f"unexpected Stripe call {url}")


class FakeSender:
    def __init__(self, fail_times=0):
        self.calls = []
        self.fail_times = fail_times

    def __call__(self, settings, to, subject, text, html_body, **kw):
        if self.fail_times:
            self.fail_times -= 1
            raise RuntimeError("simulated Resend outage")
        self.calls.append({"to": to, "subject": subject, "text": text, "html": html_body, **kw})


@pytest.fixture
def wired(monkeypatch, settings):
    stripe = FakeStripe({"sub_trial_1": TRIAL, "sub_79": PRICE_79})
    sender = FakeSender()
    monkeypatch.setenv("STRIPE_SECRET_KEY", "rk_test_fixture")
    monkeypatch.setattr(welcome_email.requests, "get", stripe)
    monkeypatch.setattr("permit_bot.dispatch.send_email", sender)
    monkeypatch.setattr(welcome_email, "load_settings", lambda: settings, raising=False)
    return stripe, sender


def rows(conn):
    return [dict(r) for r in conn.execute("SELECT * FROM welcome_emails ORDER BY checkout_session_id")]


def test_trial_signup_sends_exactly_one_welcome_with_ny_dates(conn, wired):
    stripe, sender = wired
    action = apply_event(conn, checkout_event())
    assert "created client 1" in action and "welcome: sent" in action
    assert len(sender.calls) == 1
    call = sender.calls[0]
    assert call["to"] == "buyer@example.com"
    assert call["subject"] == "Your WPAI Permit Alerts trial terms"
    assert "started on Jan 1, 2027 and costs $0" in call["text"]
    assert "trial ends on Jan 8, 2027" in call["text"]
    assert "starting on Jan 8, 2027" in call["text"]
    assert "cancel before Jan 8, 2027" in call["text"]
    assert "Jan 8, 2027" in call["html"] and "[TRIAL_" not in call["html"]
    assert "[" not in call["text"].replace("[", "", 0) or "[TRIAL_" not in call["text"]
    assert call["idempotency_key"] == "permit39-welcome-cs_test_trial_1"
    assert rows(conn)[0]["status"] == "sent"


def test_second_run_and_replays_send_nothing(conn, wired, tmp_path):
    stripe, sender = wired
    apply_event(conn, checkout_event())
    assert len(sender.calls) == 1
    # Same event replayed (webhook retry or pull overlap).
    assert apply_event(conn, checkout_event()) == "duplicate: already processed"
    # Same session delivered again under a different event id.
    apply_event(conn, checkout_event(event_id="evt_trial_1_again"))
    # Same subscription through a second checkout session.
    apply_event(conn, checkout_event(event_id="evt_trial_2", session_id="cs_test_trial_2"))
    # Full pull sync rerun, including the pending retry step.
    def fake_get(url, params=None, headers=None, timeout=None):
        return FakeResponse(200, {"data": [checkout_event()], "has_more": False})
    pull_events(conn, "rk_test_fixture", get=fake_get)
    welcome_email.retry_pending(conn)
    assert len(sender.calls) == 1

    # State survives a restart: reopen the same database file.
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    conn.close()
    again = db.connect(path)
    apply_event(again, checkout_event(event_id="evt_trial_3"))
    welcome_email.retry_pending(again)
    assert len(sender.calls) == 1
    again.close()


def test_79_price_sends_no_welcome(conn, wired):
    stripe, sender = wired
    action = apply_event(conn, checkout_event(event_id="evt_79", session_id="cs_test_79", sub="sub_79",
                                              payment_status="paid"))
    assert "created client 1" in action and "welcome" not in action
    assert sender.calls == []
    assert rows(conn) == []


def test_missing_trial_dates_use_fallback_wording(conn, wired):
    stripe, sender = wired
    stripe.trial = (None, None)
    apply_event(conn, checkout_event())
    assert len(sender.calls) == 1
    for body in (sender.calls[0]["text"], sender.calls[0]["html"]):
        assert "started today and costs $0" in body
        assert "trial ends on 7 days after you signed up" in body
        assert "[TRIAL_" not in body


def test_failed_send_is_retried_once_then_never_again(conn, wired, monkeypatch):
    stripe, sender = wired
    sender.fail_times = 1
    action = apply_event(conn, checkout_event())
    assert "welcome: send failed" in action
    assert rows(conn)[0]["status"] == "pending"
    assert sender.calls == []
    notes = welcome_email.retry_pending(conn)
    assert any("welcome: sent" in n for n in notes)
    assert len(sender.calls) == 1
    welcome_email.retry_pending(conn)
    assert len(sender.calls) == 1


def test_price_lookup_failure_is_recorded_and_resolved_later(conn, wired):
    stripe, sender = wired
    stripe.fail = True
    action = apply_event(conn, checkout_event())
    assert "will retry" in action and sender.calls == []
    assert rows(conn)[0]["status"] == "unresolved"
    stripe.fail = False
    welcome_email.retry_pending(conn)
    assert len(sender.calls) == 1
    welcome_email.retry_pending(conn)
    assert len(sender.calls) == 1


def test_dry_run_sends_nothing_and_leaves_pending(conn, wired, monkeypatch):
    stripe, sender = wired
    monkeypatch.setenv("PERMIT39_WELCOME_DRY_RUN", "1")
    apply_event(conn, checkout_event())
    assert sender.calls == [] and rows(conn)[0]["status"] == "pending"
    monkeypatch.setenv("PERMIT39_WELCOME_DRY_RUN", "0")
    welcome_email.retry_pending(conn)
    assert len(sender.calls) == 1


def test_render_never_leaves_placeholder():
    text, html_body = welcome_email.render(TRIAL_START, TRIAL_END)
    assert "[TRIAL_START_DATE]" not in text + html_body
    with pytest.raises(welcome_email.WelcomeError):
        welcome_email.TEXT_TEMPLATE  # sanity
        original = welcome_email.TEXT_TEMPLATE
        try:
            welcome_email.TEXT_TEMPLATE = original + " [SOMETHING_ELSE]"
            welcome_email.render(TRIAL_START, TRIAL_END)
        finally:
            welcome_email.TEXT_TEMPLATE = original


def test_no_stripe_key_keeps_existing_behaviour(conn, monkeypatch):
    sender = FakeSender()
    monkeypatch.setattr("permit_bot.dispatch.send_email", sender)
    action = apply_event(conn, checkout_event())
    assert "created client 1" in action and "welcome" not in action
    assert sender.calls == []
