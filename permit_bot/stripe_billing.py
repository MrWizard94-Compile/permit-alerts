"""Stripe -> clients table. Shared by the webhook listener AND the daily job.

Two ways events arrive, same handler (`apply_event`):
1. PUSH: Stripe POSTs to the webhook listener (webhook/app.py). We verify the
   Stripe-Signature header (HMAC-SHA256, 5-minute tolerance) before trusting it.
2. PULL: the daily GitHub Actions job calls GET /v1/events with the secret key
   (authenticated, so no signature needed) and replays anything it has not
   processed yet. Stripe keeps events for 30 days.
Event ids are stored, so each event is applied at most once.

Checkout setup (Payment Link or Checkout Session), any of:
  * metadata: city, trades, min_valuation, channel, slack_webhook_url
  * custom fields (Stripe allows up to 3): key "city" (dropdown),
    key "trade" (dropdown), key "slackwebhook" (optional text; if filled the
    digest goes to Slack, otherwise to the checkout email).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from typing import Any, Callable

import requests

from . import db
from .dispatch import valid_slack_webhook
from .niches import NICHE_DEFAULT_MIN
from .sources import resolve_city
from .trades import resolve_trade

log = logging.getLogger(__name__)

HANDLED = ("checkout.session.completed", "customer.subscription.deleted", "customer.subscription.updated")
ACTIVE_STATUSES = {"active", "trialing", "past_due"}   # past_due: Stripe is still retrying the card
ENDED_STATUSES = {"canceled", "unpaid", "incomplete_expired", "paused"}


class SignatureError(ValueError):
    pass


def verify_signature(payload: bytes, header: str | None, secret: str, *, tolerance: int = 300,
                     now: float | None = None) -> None:
    """Raise SignatureError unless `header` is a valid Stripe signature for `payload`."""
    if not secret:
        raise SignatureError("webhook secret not configured")
    if not header:
        raise SignatureError("missing Stripe-Signature header")
    timestamp, sigs = None, []
    for part in header.split(","):
        k, _, v = part.strip().partition("=")
        if k == "t":
            timestamp = v
        elif k == "v1":
            sigs.append(v)
    if not timestamp or not sigs:
        raise SignatureError("malformed Stripe-Signature header")
    try:
        ts = int(timestamp)
    except ValueError:
        raise SignatureError("bad timestamp")
    if abs((now or time.time()) - ts) > tolerance:
        raise SignatureError("timestamp outside tolerance (possible replay)")
    expected = hmac.new(secret.encode(), f"{timestamp}.".encode() + payload, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, s) for s in sigs):
        raise SignatureError("signature mismatch")


def sign_payload(payload: bytes, secret: str, timestamp: int | None = None) -> str:
    """Build a Stripe-style signature header (used by tests and local tools)."""
    ts = int(timestamp or time.time())
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"


# ----------------------------------------------------------------- parsing
def _custom_fields(session: dict[str, Any]) -> dict[str, str]:
    out = {}
    for f in session.get("custom_fields") or []:
        key = str(f.get("key", "")).lower().replace("_", "").replace("-", "")
        ftype = f.get("type")
        value = (f.get(ftype) or {}).get("value") if ftype else None
        if value not in (None, ""):
            out[key] = str(value)
    return out


def client_fields_from_session(session: dict[str, Any], default_min: int = 100_000) -> dict[str, Any]:
    meta = {str(k).lower(): str(v) for k, v in (session.get("metadata") or {}).items()}
    custom = _custom_fields(session)
    details = session.get("customer_details") or {}
    problems = []

    raw_cities = meta.get("city") or meta.get("cities") or custom.get("city") or custom.get("cities") or ""
    cities = []
    for c in raw_cities.split(","):
        if c.strip():
            key = resolve_city(c)
            (cities.append(key) if key else problems.append(f"unknown city '{c.strip()}'"))
    raw_trades = meta.get("trades") or meta.get("trade") or custom.get("trade") or custom.get("trades") or ""
    trades = []
    for t in raw_trades.replace("+", ",").split(","):
        if t.strip():
            key = resolve_trade(t)
            (trades.append(key) if key else problems.append(f"unknown trade '{t.strip()}'"))
    # Niche feeds (roofing, signage, solar) start at their own lower floor unless the checkout sets one.
    trade_default = min([NICHE_DEFAULT_MIN.get(t, default_min) for t in trades] or [default_min])
    try:
        min_val = int(float(meta.get("min_valuation") or custom.get("minvaluation") or trade_default))
    except ValueError:
        min_val = trade_default
    slack = meta.get("slack_webhook_url") or custom.get("slackwebhook") or custom.get("slackwebhookurl") or ""
    channel = (meta.get("channel") or ("slack" if slack else "email")).lower()
    if channel == "slack" and not valid_slack_webhook(slack):
        problems.append("Slack chosen but webhook URL missing/invalid; sending by email instead")
        channel, slack = "email", ""
    if not cities:
        problems.append("no city chosen")
    if not trades:
        problems.append("no trade chosen")
    email = details.get("email") or session.get("customer_email")
    return {
        "name": details.get("name") or email or "New subscriber",
        "email": email,
        "cities": ",".join(dict.fromkeys(cities)),
        "trades": ",".join(dict.fromkeys(trades)),
        "min_valuation": max(min_val, 0),
        "channel": channel,
        "slack_webhook_url": slack or None,
        "stripe_customer_id": session.get("customer"),
        "stripe_subscription_id": session.get("subscription"),
        "problems": problems,
    }


# ------------------------------------------------------------ which product?
# Each Stripe Payment Link carries metadata set by us (Dec 9, 2026):
#   pest link  plink_1UkiymLerQPRZ0MUXUZP9NVh : app=pest-alerts
#   seat link  plink_1UkizBLerQPRZ0MUrF3yX3Xy : app=permit-alerts, plan=exclusive-seat
# Stripe copies Payment Link metadata onto the Checkout Session. The link id is a second check.
PEST_LINK_IDS = {"plink_1UkiymLerQPRZ0MUXUZP9NVh"}
SEAT_LINK_IDS = {"plink_1UkizBLerQPRZ0MUrF3yX3Xy"}


def _meta(obj: dict[str, Any]) -> dict[str, str]:
    return {str(k).lower(): str(v) for k, v in (obj.get("metadata") or {}).items()}


def product_of_session(session: dict[str, Any]) -> str:
    """'pest', 'seat' or 'permit' (the $79 Permit Alerts plans, including the one-time report)."""
    meta = _meta(session)
    link = session.get("payment_link")
    if isinstance(link, dict):
        link = link.get("id")
    if meta.get("app") == "pest-alerts" or link in PEST_LINK_IDS:
        return "pest"
    if meta.get("plan") == "exclusive-seat" or link in SEAT_LINK_IDS:
        return "seat"
    return "permit"


# ---------------------------------------------------------------- handling
def apply_event(conn, event: dict[str, Any], default_min: int = 100_000) -> str:
    """Apply one Stripe event to the clients table. Returns a short action string."""
    event_id, etype = event.get("id"), event.get("type")
    if not event_id or not etype:
        return "ignored: not an event"
    if conn.execute("SELECT 1 FROM stripe_events WHERE event_id = ?", (event_id,)).fetchone():
        return "duplicate: already processed"
    obj = (event.get("data") or {}).get("object") or {}
    action = "ignored"
    if etype == "checkout.session.completed":
        action = _on_checkout(conn, obj, default_min, event.get("created"))
    elif etype in ("customer.subscription.deleted", "customer.subscription.updated"):
        from . import pest_fulfil
        pest_action = pest_fulfil.on_subscription_event(conn, etype, obj)
        if pest_action is not None:
            action = pest_action
        elif etype == "customer.subscription.deleted":
            action = _set_status(conn, obj, "paused", "subscription canceled")
        else:
            status = obj.get("status")
            if status in ENDED_STATUSES:
                action = _set_status(conn, obj, "paused", f"subscription {status}")
            elif status in ACTIVE_STATUSES:
                action = _set_status(conn, obj, "active", None, only_if_paused_by_billing=True)
    conn.execute("INSERT OR IGNORE INTO stripe_events (event_id, type, created, action, processed_at) VALUES (?,?,?,?,?)",
                 (event_id, etype, event.get("created"), action, db.now_iso()))
    conn.commit()
    log.info("stripe %s %s -> %s", etype, event_id, action)
    return action


def _with_welcome(conn, session: dict[str, Any], action: str) -> str:
    """After a Permit Alerts checkout is recorded, send the $39 trial welcome email once (never breaks the sync)."""
    try:
        from . import welcome_email
        note = welcome_email.maybe_send_welcome(conn, session)
    except Exception as exc:  # the client record must still be saved even if the welcome step fails
        log.warning("welcome email step failed for %s: %s", session.get("id"), exc)
        note = f"welcome: error {type(exc).__name__}"
    return f"{action}; {note}" if note else action


def _on_checkout(conn, session: dict[str, Any], default_min: int, event_created: int | None = None) -> str:
    product = product_of_session(session)
    if product == "pest":
        from . import pest_fulfil
        return pest_fulfil.on_checkout(conn, session, event_created)
    if session.get("mode") not in (None, "subscription"):
        return "ignored: not a subscription checkout"
    if session.get("payment_status") not in (None, "paid", "no_payment_required"):
        return f"ignored: payment_status={session.get('payment_status')}"
    fields = client_fields_from_session(session, default_min)
    problems = fields.pop("problems")
    # A paying client with an unusable setup is paused + flagged so a human fixes it (never silently dropped).
    status = "active" if fields["cities"] and fields["trades"] else "paused"
    seat_extra = _seat_fields(conn, session, fields, problems) if product == "seat" else {"plan": "standard", "zone": None}
    if product == "seat" and seat_extra.pop("_pause", False):
        status = "paused"
    fields.update(seat_extra)
    fields["notes"] = ("NEEDS SETUP: " + "; ".join(problems)) if problems else None
    fields["status"] = status
    fields["cities"] = fields["cities"] or "unset"
    fields["trades"] = fields["trades"] or "unset"
    existing = db.find_client_by_stripe(conn, fields["stripe_subscription_id"], fields["stripe_customer_id"])
    if existing:
        db.update_client(conn, existing["id"], **fields)
        return _with_welcome(conn, session, f"updated client {existing['id']} ({status})")
    cid = db.add_client(conn, **fields)
    return _with_welcome(conn, session, f"created client {cid} ({status})")


def _seat_fields(conn, session: dict[str, Any], fields: dict[str, Any], problems: list[str]) -> dict[str, Any]:
    """Zone + exclusivity checks for an exclusive-seat checkout."""
    from .zones import ZONE_CITY, resolve_zone
    meta = _meta(session)
    custom = _custom_fields(session)
    zone = resolve_zone(meta.get("zone") or custom.get("zone"))
    out: dict[str, Any] = {"plan": "exclusive_seat", "zone": zone, "_pause": False}
    cities = [c for c in fields["cities"].split(",") if c]
    trades = [t for t in fields["trades"].split(",") if t]
    if not zone:
        problems.append("exclusive seat: no valid zone chosen")
        out["_pause"] = True
        return out
    if ZONE_CITY[zone] not in cities or len(cities) != 1:
        problems.append(f"exclusive seat: zone {zone} is not in the chosen city ({fields['cities'] or 'none'})")
        out["_pause"] = True
    if len(trades) != 1:
        problems.append("exclusive seat: pick exactly one trade")
        out["_pause"] = True
    taken = conn.execute(
        "SELECT id FROM clients WHERE plan = 'exclusive_seat' AND status = 'active' AND zone = ? AND trades = ? "
        "AND COALESCE(stripe_subscription_id, '') != COALESCE(?, '')",
        (zone, fields["trades"], fields.get("stripe_subscription_id"))).fetchone()
    if taken:
        problems.append(f"SEAT TAKEN: zone {zone} / {fields['trades']} is held by client {taken['id']}; refund this buyer in full")
        out["_pause"] = True
    return out


def _set_status(conn, sub: dict[str, Any], status: str, note: str | None, only_if_paused_by_billing: bool = False) -> str:
    client = db.find_client_by_stripe(conn, sub.get("id"), sub.get("customer"))
    if not client:
        return "no matching client"
    if only_if_paused_by_billing:
        if client["status"] == "active" or not (client["notes"] or "").startswith("BILLING:"):
            return f"client {client['id']} unchanged"
        db.update_client(conn, client["id"], status="active", notes=None)
        return f"reactivated client {client['id']}"
    db.update_client(conn, client["id"], status=status, notes=f"BILLING: {note}" if note else None)
    return f"{status} client {client['id']}"


# -------------------------------------------------------------------- pull
def pull_events(conn, api_key: str, *, get: Callable[..., Any] = requests.get, default_min: int = 100_000,
                max_pages: int = 20) -> list[str]:
    """Fetch recent Stripe events via the API and apply any not yet processed (oldest first)."""
    row = conn.execute("SELECT MAX(created) FROM stripe_events").fetchone()
    since = int(row[0]) - 60 if row and row[0] else int(time.time()) - 30 * 86400
    params: list[tuple[str, Any]] = [("limit", 100), ("created[gte]", since)] + [("types[]", t) for t in HANDLED]
    events, starting_after = [], None
    for _ in range(max_pages):
        page_params = params + ([("starting_after", starting_after)] if starting_after else [])
        resp = get("https://api.stripe.com/v1/events", params=page_params, timeout=30,
                   headers={"Authorization": f"Bearer {api_key}"})
        if getattr(resp, "status_code", 500) != 200:
            raise RuntimeError(f"Stripe events API returned HTTP {resp.status_code}")
        data = resp.json()
        events.extend(data.get("data", []))
        if not data.get("has_more") or not data.get("data"):
            break
        starting_after = data["data"][-1]["id"]
    actions = []
    try:  # retry $39 trial welcome emails that failed or could not be classified last time
        from . import welcome_email
        actions.extend(welcome_email.retry_pending(conn))
    except Exception as exc:
        log.warning("welcome email retry failed: %s", exc)
    for event in sorted(events, key=lambda e: e.get("created", 0)):
        actions.append(f"{event.get('type')} {event.get('id')}: {apply_event(conn, event, default_min)}")
    return actions


def handle_webhook(conn, payload: bytes, signature: str | None, secret: str, default_min: int = 100_000) -> str:
    verify_signature(payload, signature, secret)
    event = json.loads(payload.decode("utf-8"))
    if event.get("type") not in HANDLED:
        return f"ignored type {event.get('type')}"
    return apply_event(conn, event, default_min)
