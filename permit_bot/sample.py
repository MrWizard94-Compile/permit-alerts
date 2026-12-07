"""Build a REAL sample digest from live API data (no database writes, nothing sent).

Saves, per city: the raw API records used (for checking), plus Markdown and
HTML digests for a sample contractor.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from . import analyst
from .render import Digest, DigestItem, to_html, to_markdown
from .schedule import ny_now
from .sources import SOURCES, fetch_raw, normalize_and_filter
from .trades import TRADES


def build_sample(settings: Any, cities: list[str], trade: str, out_dir: Path, *, hours: int = 48,
                 search_days: int = 14, min_valuation: int = 100_000, session: Any = None,
                 from_raw: Path | None = None) -> dict[str, Any]:
    """from_raw: re-render from previously saved raw_<city>.json files (no network), using their fetch time."""
    out_dir.mkdir(parents=True, exist_ok=True)
    run_now = ny_now()
    report: dict[str, Any] = {"generated_at": run_now.isoformat(), "trade": trade, "cities": {}}
    days = max(1, hours // 24)
    all_items: list[tuple[str, list[DigestItem], dict[str, Any]]] = []
    for key in cities:
        src = SOURCES[key]
        info: dict[str, Any] = {"dataset": src.dataset_id, "endpoint": src.url, "date_field": src.date_field}
        now = run_now
        try:
            if from_raw:
                saved = json.loads((from_raw / f"raw_{key}.json").read_text())
                rows = saved["all_records_returned"]
                now = datetime.fromisoformat(saved["fetched_at"])
            else:
                rows = fetch_raw(src, now.date() - timedelta(days=search_days), min_valuation, settings=settings,
                                 session=session)
        except Exception as exc:
            info["error"] = str(exc)[:300]
            report["cities"][key] = info
            continue
        today = now.date()
        permits = normalize_and_filter(src, rows, min_valuation)
        dates = sorted({p.event_date for p in permits if p.event_date})
        if not dates:
            info["error"] = f"no records >= ${min_valuation:,} in the last {search_days} days"
            report["cities"][key] = info
            continue
        latest = date.fromisoformat(dates[-1])
        window_start = latest - timedelta(days=days - 1)
        # Feeds publish a calendar date (no time), so "48 hours" = the 2 most recent calendar days.
        lagging = (today - latest).days > 1
        window = [p for p in permits if p.event_date and window_start.isoformat() <= p.event_date <= latest.isoformat()]
        analyses, stats = analyst.analyze(window, settings)
        qualified = [p for p in window if analyses[p.key].qualifies]
        relevant = [p for p in qualified if trade in analyses[p.key].fit]
        relevant.sort(key=lambda p: p.valuation or 0, reverse=True)
        items = [DigestItem(p, analyses[p.key].scope, analyses[p.key].fit) for p in relevant]
        info.update({
            "fetched_at": now.isoformat(),
            "raw_records_returned": len(rows),
            "records_over_min_in_search": len(permits),
            "window": f"{window_start.isoformat()} to {latest.isoformat()} ({src.date_field})",
            "window_kind": (f"no records dated after {latest:%a %b %-d} yet (weekend and/or feed lag), so this is "
                            "the most recent 2 days that have data") if lagging else "last 48 hours",
            "window_dates": (f"{window_start:%b %-d}-{latest:%-d}, {latest:%Y}" if window_start.month == latest.month
                             else f"{window_start:%b %-d}-{latest:%b %-d}, {latest:%Y}"),
            "in_window_over_min": len(window),
            "dropped_single_family": len(window) - len(qualified),
            "relevant_to_trade": len(relevant),
            "analyzer": stats["llm"] or "rules (no LLM API key available)",
        })
        raw_path = out_dir / f"raw_{key}.json"
        raw_path.write_text(json.dumps({"source": src.url, "dataset": src.dataset_id, "fetched_at": now.isoformat(),
                                        "query_note": f"{src.date_field} >= {(today - timedelta(days=search_days)).isoformat()}"
                                                      + ("" if not src.cost_is_numeric else f" AND {src.cost_field} >= {min_valuation}"),
                                        "records_in_window": [p.raw for p in window],
                                        "all_records_returned": rows}, indent=2, default=str))
        info["raw_file"] = raw_path.name
        report["cities"][key] = info
        info["_now"] = now
        all_items.append((key, items, info))

    for key, items, info in all_items:
        now = info.pop("_now")
        verb = "filed" if SOURCES[key].date_field == "filing_date" else "issued"
        lead = (f"The last 48 hours had no new records, so these are the 2 most recent days in the feed"
                if "most recent" in info["window_kind"] else "Last 48 hours")
        note = (f"SAMPLE from live {SOURCES[key].label} open data: permits {verb} {info['window_dates']}. {lead}. "
                f"Pulled {now:%b %-d, %Y %-I:%M %p} ET. Scope/fit notes by {info['analyzer']}.")
        d = Digest(client_name=f"Sample {TRADES[trade].label} contractor ({SOURCES[key].label})", cities=[key],
                   trades=[trade], min_valuation=min_valuation, date_label=now.strftime("%a %b %-d, %Y"), items=items,
                   ai_assisted=info["analyzer"].startswith(("gemini", "openai", "anthropic")),
                   footer_business=settings.business_name, footer_address=settings.business_address,
                   manage_url=settings.manage_url, note=note)
        stem = f"sample_digest_{key}_{trade}"
        (out_dir / f"{stem}.md").write_text(to_markdown(d))
        (out_dir / f"{stem}.html").write_text(to_html(d))
        info["digest_files"] = [f"{stem}.md", f"{stem}.html"]
    report_path = out_dir / "sample_report.json"
    if report_path.exists():  # merge with earlier runs (e.g. a city retried later)
        previous = json.loads(report_path.read_text())
        merged = previous.get("cities", {})
        merged.update({k: v for k, v in report["cities"].items() if "error" not in v or k not in merged})
        report["cities"] = merged
    report_path.write_text(json.dumps(report, indent=2))
    return report
