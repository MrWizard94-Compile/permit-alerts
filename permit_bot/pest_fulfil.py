"""WPAI Pest Leads ($99/month) fulfilment: subscribers, digests, and a draft outbox.

Flow (paid deliverable: sent automatically, no review hold):
  1. Stripe billing sync sees checkout.session.completed from the pest payment link
     (metadata app=pest-alerts) and calls on_checkout -> row in pest_subscribers.
  2. `python -m permit_bot pest build` builds a digest for every active pest subscriber:
       * first digest  : due within 1 business day of subscribing; covers the last FIRST_LOOKBACK_DAYS (7) days
                         (Boston posts inspections late, so Boston's 7 days end at its newest record)
       * weekly digest : on Mondays (New York date), for records not already given to that subscriber
     Each digest is written to pest_outbox with status 'draft' (plus .md/.html/.csv files in an outbox folder).
  3. `pest run` then sends every queued digest through the same email provider and from-address as the permit
     digests (dispatch.send_email, CSV attached) and marks it 'sent' only after the provider accepts it. A failed
     send stays queued and is retried on the next run (Resend Idempotency-Key = outbox id prevents a double send).
     With no pest subscribers the whole step does nothing.
Every line of a digest is copied from the city's inspection record. Nothing is invented.
"""
from __future__ import annotations

import csv
import datetime as dt
import html
import io
import json
import re
import time
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

import requests

from . import db

ET = ZoneInfo("America/New_York")
FIRST_LOOKBACK_DAYS = 7
# Boston's open-data feed trails the inspections by about a week, so "the last 7 days" is counted back from its
# newest record; Chicago's is counted back from today.
FIRST_ANCHOR = {"chicago": "today", "boston": "latest_record"}
FIRST_FETCH_DAYS = {"chicago": FIRST_LOOKBACK_DAYS, "boston": FIRST_LOOKBACK_DAYS + 21}
WEEKLY_LOOKBACK_DAYS = {"chicago": 10, "boston": 21}   # Boston posts inspections several days late
MAX_ITEMS = 60

CHI_URL = "https://data.cityofchicago.org/resource/4ijn-s7e5.json"
BOS_URL = "https://data.boston.gov/api/3/action/datastore_search_sql"
BOS_RES = "4582bec6-2b4f-4f9e-bc55-cbaa73117f4c"
CHI_SOURCE = "https://data.cityofchicago.org/d/4ijn-s7e5"
BOS_SOURCE = "https://data.boston.gov/dataset/food-establishment-inspections"
UA = {"User-Agent": "WPAI-Pest-Leads/1.0", "Accept": "application/json"}
PCO = re.compile(r"exterminat|services the site", re.I)

FOOTER = ('WPAI Pest Leads (part of WPAI Permit Alerts), 22 Maple Drive, Painted Post, NY 14870. '
          'Reply "unsubscribe" and we will cancel and remove you.')
AI_LINE = ("The list below is copied from public city health-inspection records. This email was prepared with "
           "AI assistance; the inspection facts are never AI-written.")


# ------------------------------------------------------------------ Stripe hooks
def _custom_fields(session: dict[str, Any]) -> dict[str, str]:
    out = {}
    for f in session.get("custom_fields") or []:
        ftype = f.get("type")
        value = (f.get(ftype) or {}).get("value") if ftype else None
        if value not in (None, ""):
            out[str(f.get("key", "")).lower()] = str(value)
    return out


def on_checkout(conn, session: dict[str, Any], event_created: int | None = None) -> str:
    if session.get("mode") not in (None, "subscription"):
        return "pest: ignored, not a subscription checkout"
    if session.get("payment_status") not in (None, "paid", "no_payment_required"):
        return f"pest: ignored, payment_status={session.get('payment_status')}"
    custom = _custom_fields(session)
    meta = {str(k).lower(): str(v) for k, v in (session.get("metadata") or {}).items()}
    city = (meta.get("city") or custom.get("city") or "").strip().lower()
    details = session.get("customer_details") or {}
    email = details.get("email") or session.get("customer_email")
    notes = []
    if city not in ("chicago", "boston"):
        notes.append(f"NEEDS SETUP: city '{city}' is not chicago/boston")
    if not email:
        notes.append("NEEDS SETUP: no email on checkout")
    sub_id = session.get("subscription")
    at = (dt.datetime.fromtimestamp(event_created, dt.timezone.utc) if event_created
          else dt.datetime.now(dt.timezone.utc)).replace(microsecond=0).isoformat()
    existing = conn.execute("SELECT id FROM pest_subscribers WHERE stripe_subscription_id = ?", (sub_id,)).fetchone() \
        if sub_id else None
    status = "paused" if notes else "active"
    if existing:
        conn.execute("UPDATE pest_subscribers SET status=?, city=?, notes=?, updated_at=? WHERE id=?",
                     (status, city or None, "; ".join(notes) or None, db.now_iso(), existing["id"]))
        conn.commit()
        return f"pest: updated subscriber {existing['id']} ({status})"
    cur = conn.execute(
        """INSERT INTO pest_subscribers (name, email, city, service_area, status, stripe_customer_id,
               stripe_subscription_id, checkout_session_id, subscribed_at, notes, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (details.get("name") or email or "New pest subscriber", email, city or None, custom.get("servicearea"),
         status, session.get("customer"), sub_id, session.get("id"), at, "; ".join(notes) or None, db.now_iso()))
    conn.commit()
    return f"pest: created subscriber {cur.lastrowid} ({status}, {city or 'no city'})"


def on_subscription_event(conn, etype: str, sub: dict[str, Any]) -> str | None:
    """Returns an action string if this subscription belongs to a pest subscriber, else None."""
    sid = sub.get("id")
    row = conn.execute("SELECT id, status FROM pest_subscribers WHERE stripe_subscription_id = ?", (sid,)).fetchone() \
        if sid else None
    if not row:
        return None
    ended = {"canceled", "unpaid", "incomplete_expired", "paused"}
    if etype == "customer.subscription.deleted" or sub.get("status") in ended:
        conn.execute("UPDATE pest_subscribers SET status='paused', notes=?, updated_at=? WHERE id=?",
                     (f"BILLING: subscription {sub.get('status') or 'deleted'}", db.now_iso(), row["id"]))
        conn.commit()
        return f"pest: paused subscriber {row['id']}"
    if sub.get("status") in {"active", "trialing", "past_due"} and row["status"] == "paused":
        conn.execute("UPDATE pest_subscribers SET status='active', notes=NULL, updated_at=? WHERE id=?",
                     (db.now_iso(), row["id"]))
        conn.commit()
        return f"pest: reactivated subscriber {row['id']}"
    return f"pest: subscriber {row['id']} unchanged"


# ------------------------------------------------------------------ business days (New York)
def add_business_days(start: dt.datetime, n: int) -> dt.datetime:
    d = start
    while n > 0:
        d += dt.timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
    return d


def first_digest_due(subscribed_at: str) -> dt.datetime:
    t = dt.datetime.fromisoformat(subscribed_at)
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    return add_business_days(t.astimezone(ET), 1)


# ------------------------------------------------------------------ city data
def _get(url: str, params: dict[str, Any], get: Callable[..., Any]) -> Any:
    last = None
    for i in range(5):
        try:
            r = get(url, params=params, headers=UA, timeout=60)
            if getattr(r, "status_code", 500) == 200:
                return r.json()
            last = RuntimeError(f"HTTP {r.status_code}")
        except requests.RequestException as e:
            last = e
        time.sleep(3 * (i + 1))
    raise RuntimeError(f"{url}: {last}")


def _clean(t: str | None, n: int = 2000) -> str:  # whitespace only; the inspector's text is not shortened in practice
    t = re.sub(r"\s+", " ", t or "").strip()
    return t if len(t) <= n else t[:n].rsplit(" ", 1)[0] + " ..."


def fetch_records(city: str, since: dt.date, *, get: Callable[..., Any] = requests.get) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if city == "chicago":
        w = f"inspection_date >= '{since.isoformat()}T00:00:00' AND violations like '%38. INSECTS%'"
        for x in _get(CHI_URL, {"$where": w, "$limit": 5000, "$order": "inspection_date DESC"}, get):
            items = [s for s in (x.get("violations") or "").split(" | ") if s.startswith("38.")]
            if not items:
                continue
            rid = x.get("inspection_id") or x.get("license_") or ""
            out.append({
                "city": "Chicago", "business": x.get("dba_name") or "", "facility_type": x.get("facility_type") or "",
                "address": (x.get("address") or "").strip(), "zip": x.get("zip") or "",
                "inspection_date": (x.get("inspection_date") or "")[:10], "inspection_type": x.get("inspection_type") or "",
                "result": x.get("results") or "",
                "license_inspection": "yes" if (x.get("inspection_type") or "").startswith("License") else "",
                "pest_note": _clean(items[0].split(" - Comments: ", 1)[-1]),
                "record_key": f"chicago:{rid}:{(x.get('inspection_date') or '')[:10]}", "source": CHI_SOURCE})
    elif city == "boston":
        q = (f'SELECT "businessname","licenseno","descript","result","violdttm","comments","address","city","zip" '
             f'FROM "{BOS_RES}" WHERE "violdesc" LIKE \'Controlling Pests%\' AND "violdttm" >= \'{since.isoformat()}\' '
             f'ORDER BY "violdttm" DESC LIMIT 5000')
        for x in _get(BOS_URL, {"sql": q}, get)["result"]["records"]:
            out.append({
                "city": "Boston", "business": x.get("businessname") or "", "facility_type": x.get("descript") or "",
                "address": re.sub(r"\s+", " ", x.get("address") or "").strip(), "zip": x.get("zip") or "",
                "inspection_date": (x.get("violdttm") or "")[:10], "inspection_type": "", "result": x.get("result") or "",
                "license_inspection": "", "pest_note": _clean(x.get("comments")),
                "record_key": f"boston:{x.get('licenseno')}:{(x.get('violdttm') or '')[:10]}", "source": BOS_SOURCE})
    seen, uniq = set(), []
    for r in out:
        if r["record_key"] in seen or PCO.search(r["pest_note"]):
            continue
        seen.add(r["record_key"])
        uniq.append(r)
    # license inspections (new businesses) and non-restaurants first, then newest
    uniq.sort(key=lambda r: r["inspection_date"], reverse=True)
    uniq.sort(key=lambda r: (0 if r["license_inspection"] else 1,
                             0 if not re.search(r"restaurant|eating", r["facility_type"], re.I) else 1))
    return uniq


# ------------------------------------------------------------------ rendering
CSV_COLS = ["business", "facility_type", "address", "zip", "inspection_date", "inspection_type", "result",
            "license_inspection", "pest_note", "source"]


def render(sub: dict[str, Any], rows: list[dict[str, Any]], kind: str, today: dt.date,
           footer: str | None = None) -> tuple[str, str, str, str]:
    FOOTER_ = footer or FOOTER
    city = (sub.get("city") or "").title()
    n = len(rows)
    label = "your first list" if kind == "first" else "this week's list"
    subject = f"{n} {city} food business{'es' if n != 1 else ''} cited for pests: {label}"
    intro = (f"Hi {(sub.get('name') or 'there').split()[0] if sub.get('name') else 'there'},\n\n"
             f"Here is {label} of {city} food businesses with a pest citation in their city health-inspection record. "
             "New businesses (license inspections) and non-restaurant sites are listed first.")
    lines = []
    for r in rows:
        tag = " LICENSE INSPECTION" if r["license_inspection"] else ""
        when = ", ".join(x for x in [r["inspection_date"], r["inspection_type"], f"result: {r['result']}"] if x)
        lines.append(f"- {r['business']}, {r['address']} {r['zip']} ({r['facility_type']}). {when}.{tag}\n"
                     f"  Inspector note: \"{r['pest_note']}\"")
    body = "\n".join(lines) if lines else "(No new pest citations in the city records for this period.)"
    text = (f"{intro}\n\n{body}\n\nThe full list is attached as a spreadsheet (CSV).\n\n{AI_LINE}\n\n"
            f"Rob Bulkley\nWPAI Pest Leads\n\n---\n{FOOTER_}")
    items = "".join(
        f"<li><b>{html.escape(r['business'])}</b>, {html.escape(r['address'])} {html.escape(r['zip'])} "
        f"({html.escape(r['facility_type'])}). {html.escape(r['inspection_date'])}"
        f"{', ' + html.escape(r['inspection_type']) if r['inspection_type'] else ''}, result: {html.escape(r['result'])}."
        f"{' <i>LICENSE INSPECTION</i>' if r['license_inspection'] else ''}<br>Inspector note: "
        f"&quot;{html.escape(r['pest_note'])}&quot;</li>" for r in rows)
    html_body = (f"<p>{html.escape(intro).replace(chr(10), '<br>')}</p><ul>{items}</ul>"
                 f"<p>{html.escape(AI_LINE)}</p><p>Rob Bulkley<br>WPAI Pest Leads</p><hr><p><small>{html.escape(FOOTER_).replace(chr(10), '<br>')}"
                 "</small></p>")
    buf = io.StringIO()
    w = csv.DictWriter(buf, CSV_COLS, extrasaction="ignore", lineterminator="\n")
    w.writeheader()
    w.writerows(rows)
    return subject, text, html_body, buf.getvalue()


# ------------------------------------------------------------------ build
def build(conn, *, now: dt.datetime | None = None, weekly: bool | None = None, force_first: bool = False,
          outdir: Path | None = None, footer: str | None = None, fetch: Callable[..., list[dict[str, Any]]] | None = None,
          out: Callable[[str], None] = print) -> dict[str, Any]:
    """Queue draft digests. weekly=None means 'weekly if today (New York) is Monday'."""
    fetch = fetch or fetch_records
    local = (now or dt.datetime.now(dt.timezone.utc)).astimezone(ET)
    today = local.date()
    do_weekly = (today.weekday() == 0) if weekly is None else weekly
    summary: dict[str, Any] = {"date": today.isoformat(), "weekly_run": do_weekly, "drafts": [], "skipped": [], "errors": []}
    # A cancelled draft was never sent: forget its records so they can go in the next draft.
    for ob in conn.execute("SELECT id, subscriber_id, created_at, kind FROM pest_outbox WHERE status = 'cancelled'").fetchall():
        conn.execute("DELETE FROM pest_deliveries WHERE subscriber_id = ? AND queued_at = ?",
                     (ob["subscriber_id"], ob["created_at"]))
        if ob["kind"] == "first" and not conn.execute(
                "SELECT 1 FROM pest_outbox WHERE subscriber_id = ? AND kind = 'first' AND status != 'cancelled'",
                (ob["subscriber_id"],)).fetchone():
            conn.execute("UPDATE pest_subscribers SET first_digest_at = NULL WHERE id = ?", (ob["subscriber_id"],))
    conn.commit()
    subs = [dict(r) for r in conn.execute("SELECT * FROM pest_subscribers WHERE status = 'active' ORDER BY id")]
    cache: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for s in subs:
        sid = s["id"]
        if not s.get("email") or s.get("city") not in ("chicago", "boston"):
            summary["skipped"].append(f"subscriber {sid}: needs setup ({s.get('notes') or 'no email/city'})")
            continue
        if conn.execute("SELECT 1 FROM pest_outbox WHERE subscriber_id = ? AND status IN ('draft','approved')",
                        (sid,)).fetchone():
            summary["skipped"].append(f"subscriber {sid}: an earlier draft is still waiting for review")
            continue
        last = conn.execute("SELECT created_at FROM pest_outbox WHERE subscriber_id = ? AND status != 'cancelled' "
                            "ORDER BY id DESC LIMIT 1", (sid,)).fetchone()
        if last and dt.datetime.fromisoformat(last["created_at"]).astimezone(ET).date() == today:
            summary["skipped"].append(f"subscriber {sid}: already got a digest today")
            continue
        if not s.get("first_digest_at"):
            kind = "first"
            days = FIRST_FETCH_DAYS[s["city"]]
        elif do_weekly:
            kind = "weekly"
            days = WEEKLY_LOOKBACK_DAYS[s["city"]]
        else:
            summary["skipped"].append(f"subscriber {sid}: first digest done; weekly goes out Mondays")
            continue
        try:
            key = (s["city"], days)
            if key not in cache:
                cache[key] = fetch(s["city"], today - dt.timedelta(days=days))
            pool = cache[key]
            if kind == "first":
                if FIRST_ANCHOR[s["city"]] == "latest_record" and pool:
                    end = dt.date.fromisoformat(max(r["inspection_date"] for r in pool))
                else:
                    end = today
                cutoff = (end - dt.timedelta(days=FIRST_LOOKBACK_DAYS)).isoformat()
                pool = [r for r in pool if r["inspection_date"] >= cutoff]
            done = {r[0] for r in conn.execute("SELECT record_key FROM pest_deliveries WHERE subscriber_id = ?", (sid,))}
            rows = [r for r in pool if r["record_key"] not in done][:MAX_ITEMS]
        except Exception as e:
            summary["errors"].append(f"subscriber {sid}: city data unavailable ({str(e)[:150]})")
            continue
        if not rows and kind == "weekly":
            summary["skipped"].append(f"subscriber {sid}: no new records this week; no draft")
            continue
        subject, text, html_body, csv_text = render(s, rows, kind, today, footer)
        due = first_digest_due(s["subscribed_at"]) if kind == "first" else None
        note = f"first digest due by {due.strftime('%a %b %-d, %-I:%M %p')} ET" if due else None
        stamp = db.now_iso()
        cur = conn.execute(
            """INSERT INTO pest_outbox (subscriber_id, kind, to_email, subject, body_text, body_html, csv_text, status,
                   created_at, note) VALUES (?,?,?,?,?,?,?,'draft',?,?)""",
            (sid, kind, s["email"], subject, text, html_body, csv_text, stamp, note))
        conn.executemany("INSERT OR IGNORE INTO pest_deliveries (subscriber_id, record_key, queued_at) VALUES (?,?,?)",
                         [(sid, r["record_key"], stamp) for r in rows])
        if kind == "first":
            conn.execute("UPDATE pest_subscribers SET first_digest_at = ?, updated_at = ? WHERE id = ?",
                         (db.now_iso(), db.now_iso(), sid))
        conn.commit()
        oid = cur.lastrowid
        if outdir:
            outdir.mkdir(parents=True, exist_ok=True)
            stem = outdir / f"pest_outbox_{oid}_{s['city']}_{kind}"
            stem.with_suffix(".md").write_text(f"To: {s['email']}\nSubject: {subject}\n\n{text}\n")
            stem.with_suffix(".html").write_text(html_body)
            stem.with_suffix(".csv").write_text(csv_text)
        summary["drafts"].append({"outbox_id": oid, "subscriber": sid, "kind": kind, "rows": len(rows), "note": note})
        out(f"[pest] draft #{oid} for subscriber {sid} ({kind}, {len(rows)} rows)" + (f"; {note}" if note else ""))
    return summary


def list_outbox(conn, status: str | None = "draft") -> list[dict[str, Any]]:
    q = "SELECT id, subscriber_id, kind, to_email, subject, status, created_at, note FROM pest_outbox"
    args: tuple = ()
    if status:
        q += " WHERE status = ?"
        args = (status,)
    return [dict(r) for r in conn.execute(q + " ORDER BY id", args)]


# ------------------------------------------------------------------ automatic delivery
def footer_for(settings: Any) -> str:
    """Same business name, postal address and manage/cancel link the permit digests use (from the existing secrets)."""
    parts = [f"{settings.business_name} - WPAI Pest Leads, {settings.business_address}."]
    if getattr(settings, "manage_url", ""):
        parts.append(f"Manage or cancel your subscription: {settings.manage_url}")
    parts.append('You can also reply "unsubscribe" and we will cancel and remove you.')
    return "\n".join(parts)


def send_pending(conn, settings: Any, *, send: Callable[..., None] | None = None,
                 out: Callable[[str], None] = print) -> dict[str, Any]:
    """Send every queued digest ('draft' or 'approved') with the permit digests' provider and from-address."""
    from . import dispatch
    send = send or dispatch.send_email
    summary: dict[str, Any] = {"sent": [], "errors": [], "cancelled": []}
    for ob in conn.execute("SELECT * FROM pest_outbox WHERE status IN ('draft','approved') ORDER BY id").fetchall():
        sub = conn.execute("SELECT status FROM pest_subscribers WHERE id = ?", (ob["subscriber_id"],)).fetchone()
        if not sub or sub["status"] != "active":
            # Cancelled/paused after the digest was built: do not email them. build() frees the records.
            conn.execute("UPDATE pest_outbox SET status='cancelled', note=? WHERE id=?",
                         ("subscriber no longer active; not sent", ob["id"]))
            conn.commit()
            summary["cancelled"].append(ob["id"])
            continue
        attachments = [(f"pest-citations-{ob['kind']}-{(ob['created_at'] or '')[:10]}.csv",
                        (ob["csv_text"] or "").encode("utf-8"), "text/csv")] if ob["csv_text"] else None
        try:
            send(settings, ob["to_email"], ob["subject"], ob["body_text"], ob["body_html"],
                 attachments=attachments, idempotency_key=f"pest-outbox-{ob['id']}")
        except Exception as exc:  # stays queued; retried on the next run
            msg = str(exc)[:200]
            conn.execute("UPDATE pest_outbox SET note=? WHERE id=?", (f"send failed, will retry: {msg}", ob["id"]))
            conn.commit()
            summary["errors"].append(f"outbox {ob['id']}: {msg}")
            out(f"[pest] SEND FAILED for outbox #{ob['id']} (will retry next run): {msg}")
            continue
        conn.execute("UPDATE pest_outbox SET status='sent', sent_at=?, note=NULL WHERE id=?", (db.now_iso(), ob["id"]))
        conn.commit()
        summary["sent"].append(ob["id"])
        out(f"[pest] sent outbox #{ob['id']} ({ob['kind']}) to subscriber {ob['subscriber_id']}")
    return summary


def run_all(conn, settings: Any, *, now: dt.datetime | None = None, weekly: bool | None = None,
            fetch: Callable[..., list[dict[str, Any]]] | None = None, send: Callable[..., None] | None = None,
            send_emails: bool = True, outdir: Path | None = None, out: Callable[[str], None] = print) -> dict[str, Any]:
    """Build then send. With no active pest subscribers and nothing queued this makes no network call and sends nothing."""
    fetch = fetch or fetch_records
    has_work = conn.execute("SELECT 1 FROM pest_subscribers WHERE status='active' UNION ALL "
                            "SELECT 1 FROM pest_outbox WHERE status IN ('draft','approved') LIMIT 1").fetchone()
    if not has_work:
        out("[pest] no active pest subscribers and nothing queued: nothing to do")
        return {"build": None, "send": None, "errors": []}
    built = build(conn, now=now, weekly=weekly, outdir=outdir, fetch=fetch, footer=footer_for(settings), out=out)
    sent = send_pending(conn, settings, send=send, out=out) if send_emails else {"sent": [], "errors": [], "cancelled": []}
    return {"build": built, "send": sent, "errors": built["errors"] + sent["errors"]}
