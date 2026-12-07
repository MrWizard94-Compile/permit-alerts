"""Deliver the one-time permit report to people who paid for it.

Flow (run by .github/workflows/report-delivery.yml, hourly, only when switched on):
  1. List Stripe Checkout Sessions created by ONE payment link (REPORT_PAYMENT_LINK_ID).
  2. Keep sessions that are complete AND paid, in one-time `payment` mode.
  3. Read the custom dropdowns "city" and "trade" and the buyer's email from the session.
  4. Build the report from live city data (permit_bot.report) and email it with Resend:
     the plain-English summary in the body, the full CSV attached.
  5. Record the session id in a small state file so nothing is ever sent twice.

Safety:
  * --dry-run prints what would be sent (email masked) and sends/records nothing.
  * The state file is written right after each successful send; the Resend call also carries
    an Idempotency-Key (report-<session id>), so even a lost state file cannot double-send within 24 h.
  * A session that cannot be fulfilled (unknown city/trade, no email) is reported and NOT emailed;
    the command exits 1 so GitHub emails the owner. Nothing is guessed.
  * Uses only a READ-only Stripe key. Never logs the key or full email addresses.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable

import requests

from . import dispatch
from .report import Report, ReportError, build_report, resolve_choice, to_csv
from .report_render import DIGEST_LINK_DEFAULT, RenderOptions, subject, to_html, to_text
from .sources import SOURCES
from .stripe_billing import _custom_fields

log = logging.getLogger(__name__)

STRIPE_SESSIONS = "https://api.stripe.com/v1/checkout/sessions"


@dataclass
class Order:
    session_id: str
    email: str | None
    name: str | None
    city: str | None = None
    trade: str | None = None
    created: int = 0
    problems: list[str] = field(default_factory=list)


def mask_email(email: str | None) -> str:
    if not email or "@" not in email:
        return "(no email)"
    local, _, domain = email.partition("@")
    return f"{local[:1]}***@{domain}"


# --------------------------------------------------------------------- Stripe
def list_sessions(secret_key: str, payment_link_id: str, *, created_after: int | None = None,
                  get: Callable[..., Any] = requests.get, max_pages: int = 20) -> list[dict[str, Any]]:
    """All Checkout Sessions created by this payment link (newest first). Needs only Checkout Sessions: Read."""
    out: list[dict[str, Any]] = []
    params: dict[str, Any] = {"payment_link": payment_link_id, "limit": 100}
    if created_after:
        params["created[gte]"] = created_after
    for _ in range(max_pages):
        resp = get(STRIPE_SESSIONS, params=params, auth=(secret_key, ""), timeout=30)
        if getattr(resp, "status_code", 500) != 200:
            msg = ""
            try:
                msg = resp.json().get("error", {}).get("message", "")[:150]
            except Exception:
                pass
            raise RuntimeError(f"Stripe returned HTTP {resp.status_code} listing Checkout Sessions. {msg}")
        page = resp.json()
        out.extend(page.get("data", []))
        if not page.get("has_more") or not page.get("data"):
            break
        params["starting_after"] = page["data"][-1]["id"]
    return out


def parse_order(session: dict[str, Any], payment_link_id: str | None = None) -> Order | None:
    """An Order for a paid one-time session, or None when the session is not a paid one-time purchase to fulfil."""
    if session.get("object", "checkout.session") != "checkout.session":
        return None
    if payment_link_id and "payment_link" in session and session["payment_link"] != payment_link_id:
        return None   # a session from another payment link (e.g. the $79 digest) is never fulfilled here
    if session.get("mode") != "payment" or session.get("status") != "complete" or session.get("payment_status") != "paid":
        return None
    details = session.get("customer_details") or {}
    fields = _custom_fields(session)
    o = Order(session_id=session["id"], email=details.get("email") or session.get("customer_email"),
              name=details.get("name"), created=int(session.get("created") or 0))
    raw_city, raw_trade = fields.get("city"), fields.get("trade")
    if not o.email:
        o.problems.append("no buyer email on the session")
    if not raw_city or not raw_trade:
        o.problems.append("city or trade custom field is missing")
    else:
        try:
            o.city, o.trade = resolve_choice(raw_city, raw_trade)
        except ReportError as exc:
            o.problems.append(str(exc))
    return o


# ---------------------------------------------------------------------- state
def load_state(path: Path) -> dict[str, Any]:
    if path.exists():
        data = json.loads(path.read_text())
        data.setdefault("delivered", {})
        return data
    return {"delivered": {}}


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True))
    tmp.replace(path)


# ------------------------------------------------------------------- delivery
def order_options(settings: Any, report: Report) -> RenderOptions:
    n = len(report.items)
    intro = (f"Thanks for your order. Here is your {report.city_label} {report.trade_label} permit report for "
             f"{report.start:%b} {report.start.day} to {report.end:%b} {report.end.day}, {report.end.year}. "
             + (f"The CSV attached has all {n} permits." if n else "No permits matched, so the attached CSV has only its header row."))
    return RenderOptions(business_name=settings.business_name, business_address=settings.business_address,
                         digest_link=os.getenv("DIGEST_PAYMENT_LINK", DIGEST_LINK_DEFAULT), intro=intro)


def deliver_orders(settings: Any, orders: list[Order], state: dict[str, Any], *, dry_run: bool,
                   state_path: Path | None = None, build: Callable[..., Report] = build_report,
                   send: Callable[..., None] = dispatch.send_email, now: Callable[[], datetime] | None = None) -> dict[str, Any]:
    """Fulfil each order not already in state. Returns a summary dict; never raises for one bad order."""
    summary: dict[str, Any] = {"dry_run": dry_run, "delivered": [], "would_deliver": [], "skipped_already_delivered": [],
                               "problems": [], "thin_reports": []}
    cache: dict[tuple[str, str], Report] = {}
    stamp = (now or (lambda: datetime.now(timezone.utc)))
    for o in sorted(orders, key=lambda x: x.created):
        if o.session_id in state["delivered"]:
            summary["skipped_already_delivered"].append(o.session_id)
            continue
        if o.problems:
            summary["problems"].append({"session": o.session_id, "buyer": mask_email(o.email), "problems": o.problems})
            continue
        try:
            key = (o.city, o.trade)
            if key not in cache:
                cache[key] = build(settings, o.city, o.trade)
            rep = cache[key]
            opts = order_options(settings, rep)
            csv_bytes = to_csv(rep).encode("utf-8-sig")
            line = {"session": o.session_id, "buyer": mask_email(o.email), "city": o.city, "trade": o.trade,
                    "permits": len(rep.items), "subject": subject(rep), "attachment": f"{rep.stem}.csv ({len(csv_bytes)} bytes)"}
            if len(rep.items) < 10:
                summary["thin_reports"].append(o.session_id)
            if dry_run:
                summary["would_deliver"].append(line)
                continue
            send(settings, o.email, subject(rep), to_text(rep, opts), to_html(rep, opts),
                 attachments=[(f"{rep.stem}.csv", csv_bytes, "text/csv")],
                 idempotency_key=f"report-{o.session_id}", unsubscribe=False)
        except Exception as exc:  # one failed order must not block the others; it is retried next run
            msg = str(exc).replace(getattr(settings, "resend_api_key", "") or "\0", "***")[:200]
            summary["problems"].append({"session": o.session_id, "buyer": mask_email(o.email), "problems": [f"delivery failed: {msg}"]})
            continue
        state["delivered"][o.session_id] = {"at": stamp().isoformat(), "city": o.city, "trade": o.trade,
                                            "permits": len(rep.items), "window_end": rep.end.isoformat()}
        if state_path:
            save_state(state_path, state)   # record immediately: a later crash must not forget this send
        summary["delivered"].append(line)
    return summary


def run(settings: Any, *, payment_link_id: str, state_path: Path, dry_run: bool, lookback_days: int = 30,
        sessions: list[dict[str, Any]] | None = None, get: Callable[..., Any] = requests.get,
        build: Callable[..., Report] = build_report, send: Callable[..., None] = dispatch.send_email) -> dict[str, Any]:
    """sessions: pass already-fetched session objects (tests / --session-json) instead of calling Stripe."""
    if not payment_link_id:
        raise SystemExit("Set REPORT_PAYMENT_LINK_ID (or --payment-link-id) to the plink_... id of the report's payment link")
    if sessions is None:
        if not settings.stripe_secret_key:
            raise SystemExit("STRIPE_SECRET_KEY is not set")
        since = int(time.time()) - lookback_days * 86400
        sessions = list_sessions(settings.stripe_secret_key, payment_link_id, created_after=since, get=get)
    parsed = [parse_order(s, payment_link_id) for s in sessions]
    orders = [o for o in parsed if o]
    state = load_state(state_path)
    summary = deliver_orders(settings, orders, state, dry_run=dry_run, state_path=None if dry_run else state_path,
                             build=build, send=send)
    summary["sessions_seen"] = len(sessions)
    summary["paid_one_time_orders"] = len(orders)
    summary["ignored_not_paid_one_time"] = len(sessions) - len(orders)
    return summary
