"""Welcome and renewal-terms email for the $39/month Permit Alerts plan (7-day free trial).

Sent once per signup, from stripe_billing._on_checkout (webhook listener and the
Stripe pull in GitHub Actions share that handler). The copy is Courier's template
(/workspace/sprints/permits-39/welcome_email.md), word for word; only the two
trial dates are filled in.

Exactly-once: every signup gets a row in welcome_emails (keyed by checkout session
id, also checked by subscription id) in the same SQLite state file that GitHub
Actions encrypts and pushes to the bot-state branch. A row marked 'sent' is never
sent again. Resend also gets an Idempotency-Key per session as a second guard.
"""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime
from typing import Any, Callable
from zoneinfo import ZoneInfo

import requests

from . import db
from .dispatch import DeliveryError

log = logging.getLogger(__name__)

TRIAL_PRICE_ID = "price_1UtHyqLerQPRZ0MUzLiR99s9"   # $39/month Permit Alerts, 7-day free trial
NY = ZoneInfo("America/New_York")
SUBJECT = "Your WPAI Permit Alerts trial terms"
MAX_ATTEMPTS = 48   # about two days of hourly retries, then stop and leave the row as 'failed' for a human

TEXT_TEMPLATE = """Thanks for starting your WPAI Permit Alerts trial. Please keep this email, because it has your subscription terms. Your 7-day free trial started on [TRIAL_START_DATE] and costs $0. Unless you cancel before the trial ends on [TRIAL_END_DATE], your payment method will be charged $39 per month, plus applicable sales tax, starting on [TRIAL_END_DATE]. Your subscription will then renew automatically every month until you cancel. To avoid the first charge, cancel before [TRIAL_END_DATE]. You can cancel anytime online at https://billing.stripe.com/p/login/28E3cwdlc4u34Hxcct6oo00. Cancelling stops your next renewal, and you keep access through the end of the month you already paid for. If you cancel during the free trial, you won't be charged, and access ends when the trial ends.

What comes next: your WPAI Permit Alerts email of new commercial building permits arrives every weekday by 7 AM Eastern.

Rob Bulkley
Wizard Productions AI Studio | rob@wpaistudio.net
Human-directed. AI-assisted.
22 Maple Drive, Painted Post, NY 14870
"""

HTML_TEMPLATE = """<!DOCTYPE html>
<html>
<body style="font-family: Arial, Helvetica, sans-serif; font-size: 15px; line-height: 1.5; color: #222222; max-width: 600px;">
<p>Thanks for starting your WPAI Permit Alerts trial. Please keep this email, because it has your subscription terms. Your 7-day free trial started on [TRIAL_START_DATE] and costs $0. Unless you cancel before the trial ends on [TRIAL_END_DATE], your payment method will be charged $39 per month, plus applicable sales tax, starting on [TRIAL_END_DATE]. Your subscription will then renew automatically every month until you cancel. To avoid the first charge, cancel before [TRIAL_END_DATE]. You can cancel anytime online at <a href="https://billing.stripe.com/p/login/28E3cwdlc4u34Hxcct6oo00">https://billing.stripe.com/p/login/28E3cwdlc4u34Hxcct6oo00</a>. Cancelling stops your next renewal, and you keep access through the end of the month you already paid for. If you cancel during the free trial, you won&#x27;t be charged, and access ends when the trial ends.</p>
<p>What comes next: your WPAI Permit Alerts email of new commercial building permits arrives every weekday by 7 AM Eastern.</p>
<p>Rob Bulkley<br>
Wizard Productions AI Studio | <a href="mailto:rob@wpaistudio.net">rob@wpaistudio.net</a><br>
Human-directed. AI-assisted.<br>
22 Maple Drive, Painted Post, NY 14870</p>
</body>
</html>
"""

_PLACEHOLDER = re.compile(r"\[[A-Z][A-Z0-9_]*\]")


class WelcomeError(RuntimeError):
    pass


# ------------------------------------------------------------------ rendering
def format_ny_date(ts: Any) -> str | None:
    """Unix seconds -> 'Jan 1, 2027' in America/New_York. None if missing or invalid."""
    if ts in (None, "", 0):
        return None
    try:
        dt = datetime.fromtimestamp(int(ts), NY)
    except (TypeError, ValueError, OSError, OverflowError):
        return None
    return f"{dt:%b} {dt.day}, {dt.year}"


def render(trial_start: Any, trial_end: Any) -> tuple[str, str]:
    """Fill the template. Falls back to Beacon's wording when either date is missing.
    Raises WelcomeError if any [PLACEHOLDER] would remain."""
    start, end = format_ny_date(trial_start), format_ny_date(trial_end)
    out = []
    for tpl in (TEXT_TEMPLATE, HTML_TEMPLATE):
        if start and end:
            body = tpl.replace("[TRIAL_START_DATE]", start).replace("[TRIAL_END_DATE]", end)
        else:
            body = tpl.replace("started on [TRIAL_START_DATE]", "started today")
            body = body.replace("[TRIAL_END_DATE]", "7 days after you signed up")
        left = _PLACEHOLDER.findall(body)
        if left:
            raise WelcomeError(f"unfilled placeholder(s) in welcome email: {', '.join(sorted(set(left)))}")
        out.append(body)
    return out[0], out[1]


# ------------------------------------------------------------------ Stripe lookups (read only)
def _stripe_get(path: str, api_key: str, get: Callable[..., Any], params: Any = None) -> dict[str, Any]:
    resp = get(f"https://api.stripe.com/v1/{path}", params=params, timeout=30,
               headers={"Authorization": f"Bearer {api_key}"})
    if getattr(resp, "status_code", 500) != 200:
        raise WelcomeError(f"Stripe GET {path.split('/')[0]} returned HTTP {getattr(resp, 'status_code', '?')}")
    return resp.json()


def _id(value: Any) -> str | None:
    if isinstance(value, dict):
        value = value.get("id")
    return str(value) if value else None


def session_price_ids(session: dict[str, Any], subscription: dict[str, Any] | None) -> set[str]:
    ids: set[str] = set()
    for item in ((session.get("line_items") or {}).get("data") or []):
        pid = _id(item.get("price"))
        if pid:
            ids.add(pid)
    for item in (((subscription or {}).get("items") or {}).get("data") or []):
        pid = _id(item.get("price")) or _id(item.get("plan"))
        if pid:
            ids.add(pid)
    return ids


def fetch_subscription(sub_id: str | None, api_key: str, get: Callable[..., Any]) -> dict[str, Any] | None:
    if not sub_id:
        return None
    return _stripe_get(f"subscriptions/{sub_id}", api_key, get)


def fetch_line_item_prices(session_id: str, api_key: str, get: Callable[..., Any]) -> set[str]:
    data = _stripe_get(f"checkout/sessions/{session_id}/line_items", api_key, get, params={"limit": 100})
    return {pid for pid in (_id(i.get("price")) for i in data.get("data") or []) if pid}


# ------------------------------------------------------------------ records
def _ensure_table(conn) -> None:
    conn.execute("""
    CREATE TABLE IF NOT EXISTS welcome_emails (
        checkout_session_id  TEXT PRIMARY KEY,
        subscription_id      TEXT,
        to_email             TEXT,
        trial_start          INTEGER,
        trial_end            INTEGER,
        status               TEXT NOT NULL,      -- pending | sent | failed
        attempts             INTEGER NOT NULL DEFAULT 0,
        last_error           TEXT,
        created_at           TEXT NOT NULL,
        sent_at              TEXT
    )""")


def already_sent(conn, session_id: str | None, subscription_id: str | None) -> bool:
    _ensure_table(conn)
    row = conn.execute(
        "SELECT 1 FROM welcome_emails WHERE status = 'sent' AND (checkout_session_id = ? "
        "OR (subscription_id IS NOT NULL AND subscription_id = ?))",
        (session_id or "", subscription_id)).fetchone()
    return row is not None


def _deliver(conn, row, settings, send: Callable[..., Any]) -> str:
    session_id, sub_id = row["checkout_session_id"], row["subscription_id"]
    if already_sent(conn, session_id, sub_id):
        conn.execute("UPDATE welcome_emails SET status = 'sent', last_error = 'already sent for this subscription' "
                     "WHERE checkout_session_id = ? AND status != 'sent'", (session_id,))
        conn.commit()
        return "welcome: already sent"
    if os.getenv("PERMIT39_WELCOME_DRY_RUN", "").strip().lower() in {"1", "true", "yes"}:
        return "welcome: dry run, not sent (still pending)"
    if not row["to_email"]:
        conn.execute("UPDATE welcome_emails SET status = 'failed', last_error = 'no customer email' "
                     "WHERE checkout_session_id = ?", (session_id,))
        conn.commit()
        return "welcome: FAILED, no customer email on the checkout"
    try:
        text, html_body = render(row["trial_start"], row["trial_end"])
        send(settings, row["to_email"], SUBJECT, text, html_body,
             idempotency_key=f"permit39-welcome-{session_id}", unsubscribe=False)
    except Exception as exc:   # keep the signup pending so the next hourly run retries it
        attempts = int(row["attempts"] or 0) + 1
        status = "failed" if attempts >= MAX_ATTEMPTS else "pending"
        conn.execute("UPDATE welcome_emails SET attempts = ?, status = ?, last_error = ? WHERE checkout_session_id = ?",
                     (attempts, status, f"{type(exc).__name__}: {exc}"[:300], session_id))
        conn.commit()
        log.warning("welcome email for %s not sent (attempt %d): %s", session_id, attempts, exc)
        return f"welcome: send failed (attempt {attempts}, {status}): {type(exc).__name__}"
    conn.execute("UPDATE welcome_emails SET status = 'sent', attempts = attempts + 1, sent_at = ?, last_error = NULL "
                 "WHERE checkout_session_id = ?", (db.now_iso(), session_id))
    conn.commit()
    return "welcome: sent"


def maybe_send_welcome(conn, session: dict[str, Any], *, settings=None, get: Callable[..., Any] | None = None,
                       send: Callable[..., Any] | None = None) -> str | None:
    """Called from _on_checkout. Returns a short note, or None when this is not a $39 trial signup."""
    session_id = _id(session.get("id"))
    if not session_id:
        return None
    sub_id = _id(session.get("subscription"))
    _ensure_table(conn)
    existing = conn.execute("SELECT * FROM welcome_emails WHERE checkout_session_id = ?", (session_id,)).fetchone()
    if existing is not None:
        return "welcome: already sent" if existing["status"] == "sent" else f"welcome: {existing['status']}"
    if already_sent(conn, session_id, sub_id):
        return "welcome: already sent for this subscription"

    if settings is None:
        from .config import load_settings
        settings = load_settings()
    api_key = os.getenv("STRIPE_SECRET_KEY", "").strip() or getattr(settings, "stripe_secret_key", "")
    get = get or requests.get

    subscription = None
    prices = session_price_ids(session, None)
    try:
        if sub_id and api_key:
            subscription = fetch_subscription(sub_id, api_key, get)
        prices |= session_price_ids({}, subscription)
        if TRIAL_PRICE_ID not in prices and api_key:
            prices |= fetch_line_item_prices(session_id, api_key, get)
    except Exception as exc:
        # Could not tell which plan this is. If the lookup itself failed, remember the session and retry hourly.
        log.warning("welcome: could not read prices for %s: %s", session_id, exc)
        if not api_key:
            return None
        conn.execute("INSERT OR IGNORE INTO welcome_emails (checkout_session_id, subscription_id, to_email, status, "
                     "last_error, created_at) VALUES (?,?,?,?,?,?)",
                     (session_id, sub_id, _email(session), "unresolved", f"{type(exc).__name__}: {exc}"[:300],
                      db.now_iso()))
        conn.commit()
        return "welcome: price lookup failed, will retry"
    if TRIAL_PRICE_ID not in prices:
        return None

    conn.execute("INSERT OR IGNORE INTO welcome_emails (checkout_session_id, subscription_id, to_email, trial_start, "
                 "trial_end, status, created_at) VALUES (?,?,?,?,?,?,?)",
                 (session_id, sub_id, _email(session), (subscription or {}).get("trial_start"),
                  (subscription or {}).get("trial_end"), "pending", db.now_iso()))
    conn.commit()
    if send is None:
        from .dispatch import send_email as send
    row = conn.execute("SELECT * FROM welcome_emails WHERE checkout_session_id = ?", (session_id,)).fetchone()
    return _deliver(conn, row, settings, send)


def _email(session: dict[str, Any]) -> str | None:
    return (session.get("customer_details") or {}).get("email") or session.get("customer_email")


def retry_pending(conn, *, settings=None, get: Callable[..., Any] | None = None,
                  send: Callable[..., Any] | None = None) -> list[str]:
    """Retry welcome emails that did not go out, and sessions whose plan could not be read. Runs on every sync."""
    _ensure_table(conn)
    rows = conn.execute("SELECT * FROM welcome_emails WHERE status IN ('pending', 'unresolved') "
                        "ORDER BY created_at").fetchall()
    if not rows:
        return []
    if settings is None:
        from .config import load_settings
        settings = load_settings()
    api_key = os.getenv("STRIPE_SECRET_KEY", "").strip() or getattr(settings, "stripe_secret_key", "")
    get = get or requests.get
    if send is None:
        from .dispatch import send_email as send
    notes = []
    for row in rows:
        sid = row["checkout_session_id"]
        if row["status"] == "unresolved":
            if not api_key:
                continue
            try:
                sub = fetch_subscription(row["subscription_id"], api_key, get)
                prices = session_price_ids({}, sub) | fetch_line_item_prices(sid, api_key, get)
            except Exception as exc:
                notes.append(f"{sid}: welcome: price lookup failed again ({type(exc).__name__})")
                continue
            if TRIAL_PRICE_ID not in prices:
                conn.execute("DELETE FROM welcome_emails WHERE checkout_session_id = ? AND status = 'unresolved'", (sid,))
                conn.commit()
                continue
            if already_sent(conn, sid, row["subscription_id"]):
                conn.execute("UPDATE welcome_emails SET status = 'sent', last_error = 'already sent for this subscription' "
                             "WHERE checkout_session_id = ?", (sid,))
                conn.commit()
                notes.append(f"{sid}: welcome: already sent")
                continue
            conn.execute("UPDATE welcome_emails SET status = 'pending', trial_start = ?, trial_end = ?, last_error = NULL "
                         "WHERE checkout_session_id = ?",
                         ((sub or {}).get("trial_start"), (sub or {}).get("trial_end"), sid))
            conn.commit()
            row = conn.execute("SELECT * FROM welcome_emails WHERE checkout_session_id = ?", (sid,)).fetchone()
        notes.append(f"{sid}: {_deliver(conn, row, settings, send)}")
    return notes
