"""Command line: python -m permit_bot <command> ...   (run with --help for details)"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import db
from .config import load_settings
from .dispatch import valid_slack_webhook
from .sources import SOURCES, resolve_city
from .trades import TRADES, resolve_trade


def _cities(value: str) -> str:
    keys = []
    for c in value.split(","):
        key = resolve_city(c)
        if not key:
            raise SystemExit(f"Unknown city '{c}'. Available: {', '.join(SOURCES)}")
        keys.append(key)
    return ",".join(dict.fromkeys(keys))


def _trades(value: str) -> str:
    keys = []
    for t in value.split(","):
        key = resolve_trade(t)
        if not key:
            raise SystemExit(f"Unknown trade '{t}'. Available: {', '.join(TRADES)}")
        keys.append(key)
    return ",".join(dict.fromkeys(keys))


def cmd_run(args, settings) -> int:
    from .pipeline import run
    mode = "mock" if args.mock else ("dry-run" if args.dry_run else "live")
    db_path = Path(args.db) if args.db else (Path("state/mock.db") if mode == "mock" else settings.db_path)
    conn = db.connect(db_path)
    try:
        summary = run(conn, settings, mode=mode, scheduled=args.scheduled, force=args.force,
                      only_cities=_cities(args.cities).split(",") if args.cities else None,
                      outbox=Path(args.outbox) if args.outbox else None)
    finally:
        conn.close()
    if summary.get("skipped"):
        return 0
    print("\nRun summary:", json.dumps({k: summary[k] for k in ("mode", "ok", "sources", "errors")}, indent=2))
    # Exit 1 only when every feed failed or a delivery failed, so GitHub emails Rob; a single city outage is a warning.
    delivery_failed = any("error" in c for c in summary["clients"].values())
    return 1 if summary.get("all_sources_failed") or delivery_failed else 0


def cmd_clients(args, settings) -> int:
    conn = db.connect(args.db or settings.db_path)
    if args.action == "list":
        rows = db.list_clients(conn)
        if not rows:
            print("No clients yet.")
        for r in rows:
            dest = r["email"] if r["channel"] == "email" else "slack webhook"
            print(f"#{r['id']:<3} {r['status']:<7} {r['name'] or '':<28} cities={r['cities']:<16} trades={r['trades']:<24} "
                  f"min=${r['min_valuation']:,} via {r['channel']} ({dest}){'  NOTE: ' + r['notes'] if r['notes'] else ''}")
        return 0
    if args.action == "add":
        if args.channel == "slack" and not valid_slack_webhook(args.slack_webhook):
            raise SystemExit("--slack-webhook must start with https://hooks.slack.com/")
        if args.channel == "email" and not args.email:
            raise SystemExit("--email is required for email delivery")
        cid = db.add_client(conn, name=args.name, email=args.email, cities=_cities(args.cities),
                            trades=_trades(args.trades), min_valuation=args.min_valuation, channel=args.channel,
                            slack_webhook_url=args.slack_webhook, status="active")
        print(f"Added client #{cid}")
        return 0
    if not db.get_client(conn, args.id):
        raise SystemExit(f"No client #{args.id}")
    if args.action in ("pause", "activate"):
        db.update_client(conn, args.id, status="paused" if args.action == "pause" else "active", notes=None)
        print(f"Client #{args.id} is now {'paused' if args.action == 'pause' else 'active'}")
    elif args.action == "update":
        fields = {}
        if args.cities:
            fields["cities"] = _cities(args.cities)
        if args.trades:
            fields["trades"] = _trades(args.trades)
        if args.min_valuation is not None:
            fields["min_valuation"] = args.min_valuation
        if args.email:
            fields["email"] = args.email
        if args.channel:
            fields["channel"] = args.channel
        if args.slack_webhook:
            if not valid_slack_webhook(args.slack_webhook):
                raise SystemExit("--slack-webhook must start with https://hooks.slack.com/")
            fields["slack_webhook_url"] = args.slack_webhook
        fields["notes"] = None
        db.update_client(conn, args.id, **fields)
        print(f"Updated client #{args.id}: {', '.join(fields)}")
    return 0


def cmd_stripe_sync(args, settings) -> int:
    from .stripe_billing import pull_events
    if not settings.stripe_secret_key:
        raise SystemExit("STRIPE_SECRET_KEY is not set")
    conn = db.connect(args.db or settings.db_path)
    for line in pull_events(conn, settings.stripe_secret_key, default_min=settings.default_min_valuation):
        print(line)
    return 0


def cmd_sources(args, settings) -> int:
    from .sources import fetch_raw
    from datetime import date
    for s in SOURCES.values():
        line = f"{s.key:<12} {s.label:<15} {s.kind:<8} {s.dataset_id:<38} date={s.date_field:<12} cost={s.cost_field}"
        if args.check:
            try:
                rows = fetch_raw(s, date.today() - timedelta(days=3), 100_000, settings=settings)
                line += f"  -> OK ({len(rows)} records in last 3 days)"
            except Exception as exc:
                line += f"  -> FAILED: {str(exc)[:120]}"
        print(line)
    return 0


def cmd_report(args, settings) -> int:
    conn = db.connect(args.db or settings.db_path)
    since = (datetime.now(timezone.utc) - timedelta(days=args.days)).isoformat()
    active = len(db.list_clients(conn, "active"))
    weekly_revenue = active * settings.price_per_client_month * 12 / 52
    llm = conn.execute("SELECT COALESCE(SUM(est_cost_usd),0) FROM llm_usage WHERE at >= ?", (since,)).fetchone()[0]
    fixed = settings.fixed_costs_month * 12 / 52
    net = weekly_revenue - llm - fixed
    runs = list(conn.execute("SELECT ok, summary_json FROM runs WHERE started_at >= ? AND mode = 'live'", (since,)))
    errors = []
    for r in runs:
        errors += json.loads(r["summary_json"] or "{}").get("errors", [])
    target = 100.0
    need = max(0, -(-int((target + llm + fixed) * 52 / 12 / settings.price_per_client_month * 100) // 100) - active)
    print(f"1. Active subscribers: {active}")
    print(f"2. Weekly net profit: ${net:,.2f} vs $100.00 target ({'ON TARGET' if net >= target else f'need ~{need} more client(s)'}) "
          "- revenue is estimated from active subs x price; check Stripe for actuals (Stripe fees ~3% not included)")
    print(f"3. Costs this week: LLM ${llm:,.4f} + hosting ${fixed:,.2f}")
    print(f"4. Pipeline: {len(runs)} live runs, {len(errors)} error(s)" + (f" - latest: {errors[-1]}" if errors else ""))
    print("5. Highest-leverage action: " + ("fix the pipeline errors above first" if errors else
          ("close more clients from the outreach list" if net < target else "ask happy clients for referrals")))
    return 0


def cmd_sample(args, settings) -> int:
    from .sample import build_sample
    report = build_sample(settings, _cities(args.cities).split(","), _trades(args.trade), Path(args.out),
                          hours=args.hours, from_raw=Path(args.from_raw) if args.from_raw else None)
    print(json.dumps(report, indent=2))
    return 0


def cmd_permit_report(args, settings) -> int:
    """Build one 30-day permit report from live city data (or saved raw rows). Sends nothing."""
    from .report import ReportError, build_report, write_files
    from .report_render import RenderOptions
    rows = fetched = None
    if args.from_raw:
        saved = json.loads(Path(args.from_raw).read_text())
        rows, fetched = saved["all_records_returned"], datetime.fromisoformat(saved["fetched_at"])
    try:
        rep = build_report(settings, args.city, args.trade, days=args.days, min_valuation=args.min_valuation,
                           rows=rows, fetched_at=fetched)
    except ReportError as exc:
        raise SystemExit(f"Report error: {exc}")
    opts = RenderOptions(business_name=settings.business_name, business_address=settings.business_address,
                         max_items=args.max_items)
    files = write_files(rep, args.out, opts, rows=rep.rows)  # raw city records saved beside the report for re-checking
    print(json.dumps({"files": {k: str(v) for k, v in files.items()}, "matched": len(rep.items),
                      "funnel": rep.funnel, "data_through": str(rep.data_through)}, indent=2))
    return 0


def cmd_report_deliver(args, settings) -> int:
    """Email the one-time report to buyers of the report payment link. --dry-run sends and records nothing."""
    import os
    from .report_delivery import run
    sessions = json.loads(Path(args.session_json).read_text()) if args.session_json else None
    if isinstance(sessions, dict):
        sessions = sessions.get("data", [])
    summary = run(settings, payment_link_id=args.payment_link_id or os.getenv("REPORT_PAYMENT_LINK_ID", ""),
                  state_path=Path(args.state), dry_run=args.dry_run, lookback_days=args.lookback_days, sessions=sessions)
    print(json.dumps(summary, indent=2))
    return 1 if summary["problems"] else 0


def cmd_pest(args, settings) -> int:
    from . import pest_fulfil
    conn = db.connect(args.db or settings.db_path)
    try:
        if args.action == "build":
            weekly = True if args.weekly else (False if args.no_weekly else None)
            summary = pest_fulfil.build(conn, weekly=weekly, outdir=Path(args.outbox))
            print(json.dumps(summary, indent=2))
            return 1 if summary["errors"] else 0
        if args.action in ("run", "send"):
            # run = build digests for active pest subscribers, then email them (no review hold; paid deliverable).
            # --dry-run works on a throw-away copy of the database and sends nothing.
            import sqlite3, tempfile
            from datetime import datetime, timezone
            weekly = True if args.weekly else (False if args.no_weekly else None)
            work = conn
            if args.dry_run:
                tmp = Path(tempfile.mkdtemp()) / "pest_dry.db"
                work = db.connect(str(tmp))
                conn.backup(work)
                work.row_factory = sqlite3.Row
            if args.action == "send":
                summary = {"send": pest_fulfil.send_pending(work, settings) if not args.dry_run else
                           {"would_send": [r["id"] for r in pest_fulfil.list_outbox(work, "draft")]}, "errors": []}
                summary["errors"] = summary["send"].get("errors", [])
            else:
                summary = pest_fulfil.run_all(work, settings, weekly=weekly, send_emails=not args.dry_run,
                                              outdir=Path(args.outbox) if args.dry_run else None)
                if args.dry_run and summary.get("build"):
                    summary["dry_run_would_send"] = [d["outbox_id"] for d in summary["build"]["drafts"]]
            if args.dry_run:
                print("[pest] DRY RUN: nothing was sent and nothing was saved")
            print(json.dumps(summary, indent=2, default=str))
            return 1 if summary["errors"] else 0
        if args.action == "outbox":
            rows = pest_fulfil.list_outbox(conn, None if args.all else "draft")
            if not rows:
                print("No drafts.")
            for r in rows:
                print(f"#{r['id']:<3} {r['status']:<9} {r['kind']:<6} sub={r['subscriber_id']} to={r['to_email']} | {r['subject']}"
                      + (f" | {r['note']}" if r["note"] else ""))
            return 0
        if args.action == "cancel":
            if args.outbox_id is None:
                raise SystemExit("--id is required")
            n = conn.execute("UPDATE pest_outbox SET status='cancelled' WHERE id = ? AND status IN ('draft','approved')",
                             (args.outbox_id,)).rowcount
            conn.commit()
            print(f"Draft #{args.outbox_id} cancelled" if n else f"No draft/approved outbox item #{args.outbox_id}")
            return 0
        if args.action == "subscribers":
            rows = list(conn.execute("SELECT * FROM pest_subscribers ORDER BY id"))
            if not rows:
                print("No pest subscribers yet.")
            for r in rows:
                print(f"#{r['id']:<3} {r['status']:<7} {r['city'] or '?':<8} {r['email'] or ''} subscribed {r['subscribed_at']} "
                      f"first digest {'built' if r['first_digest_at'] else 'NOT built'}" + (f"  NOTE: {r['notes']}" if r["notes"] else ""))
            return 0
    finally:
        conn.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(prog="permit_bot", description="Commercial permit alert digests")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", help="SQLite file (default: PERMIT_DB_PATH or state/seen_permits.db)")
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", parents=[common], help="fetch, analyze and deliver digests")
    r.add_argument("--dry-run", action="store_true", help="use live data but PRINT digests instead of sending")
    r.add_argument("--mock", action="store_true", help="offline test with fake records (uses state/mock.db)")
    r.add_argument("--scheduled", action="store_true", help="apply the weekday 7 AM New York guard")
    r.add_argument("--force", action="store_true", help="ignore the schedule guard")
    r.add_argument("--cities", help="limit to these cities, e.g. nyc,chicago")
    r.add_argument("--outbox", help="also save each digest as .md/.html in this folder")
    r.set_defaults(func=cmd_run)

    c = sub.add_parser("clients", parents=[common], help="manage clients")
    c.add_argument("action", choices=["list", "add", "pause", "activate", "update"])
    c.add_argument("--id", type=int)
    c.add_argument("--name")
    c.add_argument("--email")
    c.add_argument("--cities")
    c.add_argument("--trades")
    c.add_argument("--min-valuation", type=int, default=None)
    c.add_argument("--channel", choices=["email", "slack"])
    c.add_argument("--slack-webhook")
    c.set_defaults(func=cmd_clients)

    s = sub.add_parser("stripe-sync", parents=[common], help="pull recent Stripe events and update clients")
    s.set_defaults(func=cmd_stripe_sync)
    so = sub.add_parser("sources", parents=[common], help="list data sources (--check does a live test call)")
    so.add_argument("--check", action="store_true")
    so.set_defaults(func=cmd_sources)
    rep = sub.add_parser("report", parents=[common], help="weekly CEO report (5 lines)")
    rep.add_argument("--days", type=int, default=7)
    rep.set_defaults(func=cmd_report)
    sm = sub.add_parser("sample", parents=[common], help="build a real sample digest from live data (nothing stored or sent)")
    sm.add_argument("--cities", default="nyc,chicago")
    sm.add_argument("--trade", default="hvac")
    sm.add_argument("--hours", type=int, default=48)
    sm.add_argument("--out", default="samples")
    sm.add_argument("--from-raw", help="re-render from raw_<city>.json files saved by an earlier sample run (offline)")
    sm.set_defaults(func=cmd_sample)

    pr = sub.add_parser("permit-report", parents=[common],
                        help="one-time report: last N days of real commercial permits for one city + trade (sends nothing)")
    pr.add_argument("--city", required=True, help="chicago or boston")
    pr.add_argument("--trade", required=True, help="hvac, electrical, fitout, roofing or signage")
    pr.add_argument("--days", type=int, default=30)
    pr.add_argument("--min-valuation", type=int, default=None, help="default: the trade's digest floor")
    pr.add_argument("--out", default="reports")
    pr.add_argument("--max-items", type=int, default=10, help="permits listed in the email body (CSV always has all)")
    pr.add_argument("--from-raw", help="rebuild offline from a raw_*.json saved by an earlier run")
    pr.set_defaults(func=cmd_permit_report)

    rd = sub.add_parser("report-deliver", parents=[common],
                        help="email the one-time permit report to people who paid for it (use --dry-run first)")
    rd.add_argument("--payment-link-id", help="plink_... id of the report payment link (or env REPORT_PAYMENT_LINK_ID)")
    rd.add_argument("--dry-run", action="store_true", help="show what would be sent; send and record nothing")
    rd.add_argument("--state", default="state/report_deliveries.json")
    rd.add_argument("--lookback-days", type=int, default=30)
    rd.add_argument("--session-json", help="test only: read Checkout Session objects from this JSON file instead of Stripe")
    rd.set_defaults(func=cmd_report_deliver)
    pe = sub.add_parser("pest", parents=[common], help="WPAI Pest Leads: 'run' builds and emails the paid digests; also build/send/outbox/subscribers/cancel")
    pe.add_argument("action", choices=["run", "send", "build", "outbox", "subscribers", "cancel"])
    pe.add_argument("--id", type=int, dest="outbox_id", help="cancel: outbox draft id")
    pe.add_argument("--weekly", action="store_true", help="also build weekly digests (default: only on Mondays)")
    pe.add_argument("--no-weekly", action="store_true", help="never build weekly digests in this run")
    pe.add_argument("--outbox", default="../pest/outbox", help="folder for draft .md/.html/.csv files")
    pe.add_argument("--dry-run", action="store_true", help="run/send: work on a copy of the database and send nothing")
    pe.add_argument("--all", action="store_true", help="outbox: show all statuses, not only drafts")
    pe.set_defaults(func=cmd_pest)

    args = p.parse_args(argv)
    if args.cmd == "clients":
        if args.action == "add":
            args.min_valuation = 100_000 if args.min_valuation is None else args.min_valuation
            args.channel = args.channel or "email"
            if not args.cities or not args.trades:
                raise SystemExit("clients add needs --cities and --trades")
        elif args.action != "list" and args.id is None:
            raise SystemExit("--id is required")
    return args.func(args, load_settings())


if __name__ == "__main__":
    sys.exit(main())
