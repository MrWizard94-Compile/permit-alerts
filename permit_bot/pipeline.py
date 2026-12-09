"""Scout -> Analyst -> Dispatch, for every active client, in one run.

Failure isolation: each city is fetched in its own try/except, each client is
delivered in its own try/except. One broken feed or one bad webhook never
stops the others. Deliveries are recorded only after a successful send, so a
failed client is retried next run and nobody gets the same permit twice.
"""

from __future__ import annotations

import logging
import smtplib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import requests

from . import analyst, db
from .dispatch import DeliveryError, send_email, send_slack
from .http_client import FetchError
from .models import Permit
from .render import Digest, DigestItem, to_html, to_markdown, to_slack_chunks, to_text, title
from .schedule import ny_now, should_run
from .sources import SOURCES, Source, fetch_permits, normalize_and_filter
from .stripe_billing import pull_events

log = logging.getLogger(__name__)

Fetcher = Callable[[Source, int, int], tuple[list[Permit], int]]


def split(value: str | None) -> list[str]:
    return [x.strip() for x in (value or "").split(",") if x.strip()]


def live_fetcher(settings: Any, session: Any = None) -> Fetcher:
    def _fetch(source: Source, lookback_days: int, min_valuation: int) -> tuple[list[Permit], int]:
        return fetch_permits(source, lookback_days=lookback_days, min_valuation=min_valuation,
                             settings=settings, session=session)
    return _fetch


def mock_fetcher() -> Fetcher:
    from .mock_data import MOCK_ROWS

    def _fetch(source: Source, lookback_days: int, min_valuation: int) -> tuple[list[Permit], int]:
        rows = MOCK_ROWS.get(source.key, [])
        return normalize_and_filter(source, rows, min_valuation), len(rows)
    return _fetch


def preview_clients(cities: list[str]) -> list[dict[str, Any]]:
    """Virtual clients for dry runs when no real clients exist yet (never stored)."""
    return [{"id": -(n + 1), "name": f"Preview: {SOURCES[c].label}, all trades", "email": None, "cities": c,
             "trades": "hvac,electrical,signage,roofing,fitout", "min_valuation": 100_000, "channel": "email",
             "slack_webhook_url": None, "status": "active"} for n, c in enumerate(cities)]


def apply_zone_rules(conn, client: dict[str, Any], matches: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Filter one client's matched permits by exclusive-seat zones.

    * exclusive_seat client: keep only permits whose zone == the client's zone.
    * standard client: drop a permit when, for EVERY trade the permit fits for this client,
      an active seat exists for that trade in the permit's zone. A permit that can't be placed
      in a zone is dropped only if an active seat exists for one of those trades in that city.
    """
    from .zones import ZONE_CITY, zone_of_permit
    seats = [dict(r) for r in conn.execute(
        "SELECT id, zone, trades FROM clients WHERE plan = 'exclusive_seat' AND status = 'active' AND zone IS NOT NULL")]
    plan = client.get("plan") or "standard"
    if plan == "exclusive_seat":
        zone = client.get("zone")
        if not zone:
            return []   # seat without a zone: send nothing until a human fixes it (flagged NEEDS SETUP)
        return [r for r in matches if zone_of_permit(r["permit"]) == zone]
    if not seats:
        return matches
    client_trades = set(split(client["trades"]))
    held = {(s["zone"], t) for s in seats for t in split(s["trades"])}
    held_city = {(ZONE_CITY.get(s["zone"]), t) for s in seats for t in split(s["trades"])}
    out = []
    for r in matches:
        permit = r["permit"]
        fit_trades = {t for t in client_trades if t in r["fit"]}
        zone = zone_of_permit(permit)
        if zone is None:
            if any((permit.source, t) in held_city for t in fit_trades):
                continue
        elif fit_trades and all((zone, t) in held for t in fit_trades):
            continue
        out.append(r)
    return out


def run(conn, settings: Any, *, mode: str = "live", scheduled: bool = False, force: bool = False,
        only_cities: list[str] | None = None, fetcher: Fetcher | None = None, outbox: Path | None = None,
        out: Callable[[str], None] = print, post: Callable[..., Any] = requests.post,
        smtp_factory: Callable[..., Any] = smtplib.SMTP, now: datetime | None = None) -> dict[str, Any]:
    assert mode in {"live", "dry-run", "mock"}
    local = ny_now(now)
    ny_date = local.date().isoformat()
    if scheduled and not force:
        ok, why = should_run(local, db.ran_today(conn, ny_date))
        if not ok:
            out(f"Skipping scheduled run: {why}")
            return {"skipped": why}
    run_id = db.start_run(conn, ny_date, mode, scheduled)
    summary: dict[str, Any] = {"mode": mode, "ny_date": ny_date, "sources": {}, "clients": {}, "errors": [],
                               "llm": None}

    # 1. Billing sync (live only): replay any Stripe events the webhook may have missed.
    if mode == "live" and not settings.stripe_secret_key:
        out("[stripe] STRIPE_SECRET_KEY is not set - billing sync skipped. New paying subscribers will NOT be "
            "picked up until a Stripe key is added (repo secret STRIPE_SECRET_KEY).")
    if mode == "live" and settings.stripe_secret_key:
        try:
            for line in pull_events(conn, settings.stripe_secret_key, default_min=settings.default_min_valuation):
                out(f"[stripe] {line}")
        except Exception as exc:
            summary["errors"].append(f"stripe sync: {exc}")
            out(f"[stripe] sync failed, continuing with current client list: {exc}")

    # 2. Who are we delivering to?
    clients = [dict(r) for r in db.list_clients(conn, "active")]
    if only_cities:
        clients = [c for c in clients if set(split(c["cities"])) & set(only_cities)]
    if not clients and mode != "live":
        clients = preview_clients(only_cities or ([*SOURCES] if mode == "dry-run" else ["nyc", "chicago"]))
        out(f"No active clients in the database; using {len(clients)} preview client(s) for this {mode} run.")
    for c in db.list_clients(conn):
        if c["notes"] and c["notes"].startswith("NEEDS SETUP"):
            out(f"[attention] client {c['id']} ({c['email']}): {c['notes']}")
    needed = sorted({city for c in clients for city in split(c["cities"]) if city in SOURCES})
    if only_cities:
        needed = [c for c in needed if c in only_cities] or [c for c in only_cities if c in SOURCES]
    floor = min([int(c["min_valuation"]) for c in clients] or [settings.default_min_valuation])

    # 3. Scout: fetch each city independently.
    fetch = fetcher or (mock_fetcher() if mode == "mock" else live_fetcher(settings))
    failed: set[str] = set()
    fresh: list[Permit] = []
    for key in needed:
        source = SOURCES[key]
        try:
            permits, raw_count = fetch(source, settings.lookback_days, floor)
        except (FetchError, requests.RequestException, ValueError, KeyError) as exc:
            failed.add(key)
            summary["sources"][key] = {"ok": False, "error": str(exc)[:300]}
            summary["errors"].append(f"{key}: {str(exc)[:200]}")
            out(f"[{key}] FEED UNAVAILABLE - skipped this run, will catch up next run: {str(exc)[:200]}")
            continue
        new = db.unseen(conn, permits)
        fresh.extend(new)
        summary["sources"][key] = {"ok": True, "raw_records": raw_count, "over_min": len(permits), "new": len(new)}
        out(f"[{key}] {raw_count} records in window, {len(permits)} >= ${floor:,}, {len(new)} new")

    # 4. Analyst: only unseen permits, batched.
    if fresh:
        analyses, stats = analyst.analyze(fresh, settings, usage_cb=lambda *a: db.log_llm_usage(conn, *a), post=post)
        summary["llm"] = stats
        for p in fresh:
            a = analyses[p.key]
            db.save_analyzed(conn, p, qualifies=a.qualifies, scope=a.scope, fit=a.fit, analyzed_by=a.analyzed_by)
        dropped = sum(1 for p in fresh if not analyses[p.key].qualifies)
        how = stats["llm"] or "rules (no LLM key set)"
        out(f"[analyst] {len(fresh)} new permits analyzed with {how}; {dropped} dropped as single-family residential"
            + (f"; est. LLM cost ${stats['est_cost_usd']:.4f}" if stats["llm"] else ""))

    # 5. Dispatch: per client, idempotent.
    since = (datetime.now(timezone.utc) - timedelta(hours=settings.delivery_window_hours)).replace(microsecond=0).isoformat()
    recent = db.recent_permits(conn, since)
    date_label = local.strftime("%a %b %-d, %Y")
    for c in clients:
        cid = c["id"]
        cities, trades = split(c["cities"]), split(c["trades"])
        minv = int(c["min_valuation"])
        done = db.delivered_keys(conn, cid) if cid > 0 else set()
        matches = [r for r in recent
                   if r["permit"].source in cities and r["qualifies"]
                   and (r["permit"].valuation or 0) >= minv
                   and any(t in r["fit"] for t in trades)
                   and r["permit"].key not in done]
        # Exclusive-seat rules (zones): a seat holder gets only their zone; a standard ($79) client
        # does not get permits in a zone where an active seat exists for that trade.
        before = len(matches)
        matches = apply_zone_rules(conn, c, matches)
        if len(matches) != before:
            summary.setdefault("zone_filter", {})[str(cid)] = {"removed": before - len(matches)}
        matches.sort(key=lambda r: r["permit"].valuation or 0, reverse=True)
        shown = matches[: settings.max_items_per_digest]
        down = [SOURCES[k].label for k in cities if k in failed]
        note = (f"The {', '.join(down)} city feed was unavailable this morning; anything we missed will be in "
                f"the next digest.") if down else ""
        if mode == "mock":
            note = (note + " " if note else "") + "MOCK DATA - test run, these are not real permits."
        digest = Digest(
            client_name=c["name"] or c["email"] or f"client {cid}", cities=cities, trades=trades, min_valuation=minv,
            date_label=date_label,
            items=[DigestItem(r["permit"], r["scope"], r["fit"]) for r in shown], overflow=len(matches) - len(shown),
            ai_assisted=any(r["analyzed_by"] != "rules" for r in shown), footer_business=settings.business_name,
            footer_address=settings.business_address, manage_url=settings.manage_url, note=note)
        result = {"matches": len(matches), "shown": len(shown), "channel": c["channel"], "sent": False}
        summary["clients"][str(cid)] = result
        if not shown and not settings.send_empty_digest:
            out(f"[client {cid}] no new matches; empty digests disabled")
            continue
        subject = (f"{len(shown)} new permit lead{'s' if len(shown) != 1 else ''}: {title(digest)}" if shown
                   else f"No new matching permits today: {title(digest)}")
        if outbox:
            outbox.mkdir(parents=True, exist_ok=True)
            stem = f"client_{cid}_{ny_date}".replace("-", "_")
            (outbox / f"{stem}.md").write_text(to_markdown(digest))
            (outbox / f"{stem}.html").write_text(to_html(digest))
        if mode != "live":
            dest = (c["email"] or "no email on file") if c["channel"] == "email" else "Slack webhook"
            out(f"\n===== {mode.upper()}: would send to client {cid} via {c['channel']} ({dest}) =====\n"
                f"Subject: {subject}\n\n{to_text(digest)}")
            continue
        try:
            if c["channel"] == "slack":
                send_slack(c["slack_webhook_url"], to_slack_chunks(digest), post=post)
            else:
                if not c["email"]:
                    raise DeliveryError("client has no email address")
                send_email(settings, c["email"], subject, to_text(digest), to_html(digest), post=post,
                           smtp_factory=smtp_factory)
        except Exception as exc:  # one client's failure must not block others; retried next run
            result["error"] = str(exc)[:200]
            summary["errors"].append(f"client {cid}: {str(exc)[:200]}")
            out(f"[client {cid}] DELIVERY FAILED (will retry next run): {str(exc)[:200]}")
            continue
        db.record_deliveries(conn, cid, [r["permit"].key for r in matches])
        result["sent"] = True
        out(f"[client {cid}] sent {len(shown)} leads via {c['channel']}")

    db.prune_raw(conn, (datetime.now(timezone.utc) - timedelta(days=45)).isoformat())
    ok = not summary["errors"]
    summary["ok"] = ok
    summary["all_sources_failed"] = bool(needed) and len(failed) == len(needed)
    db.finish_run(conn, run_id, ok, summary)
    return summary
