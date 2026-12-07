"""One-time 30-day permit report: one city, one trade, real records only.

A buyer pays once, picks a city and a trade, and gets a CSV plus a short plain-English
summary of the last N days of commercial permits for that city and trade, at the same
valuation floor the daily digest uses (see docs/NICHES.md).

ZERO-FABRICATION DESIGN (same as the digest)
* Every permit fact (permit number, address, valuation, contact, date) is copied from the
  city record by the source normalizers and is printed straight from the Permit object.
* Every number in the summary (counts, totals, medians, weekly counts) is computed by code
  from those same records. Nothing in the summary is typed or guessed.
* Scope and fit notes come from analyst.analyze (rules, or an AI model whose text is
  checked and rejected if it contains numbers/dollar amounts that are not in the record).
* A thin month is a thin report, and the report says so. A month with no matches says that.
"""

from __future__ import annotations

import csv
import io
import re
import statistics
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from . import analyst
from .models import NOT_LISTED, Permit
from .niches import FINISHED_RE, NICHE_DEFAULT_MIN
from .schedule import ny_now
from .sources import SOURCES, fetch_raw, normalize_and_filter, resolve_city
from .trades import TRADES, resolve_trade

# What the paid report supports. Plumbing is not a supported trade in permit_bot; solar is measured
# but not sold (docs/NICHES.md), so neither is offered.
REPORT_CITIES = ("chicago", "boston")
REPORT_TRADES = ("hvac", "electrical", "fitout", "roofing", "signage")
DEFAULT_DAYS = 30
DEFAULT_FLOOR = 100_000
THIN_BELOW = 10          # fewer matches than this and the report says the month was thin
EMAIL_ITEMS = 10         # the email body lists the largest permits; the CSV has every one

CSV_COLUMNS = [
    "permit_number", "address", "valuation_usd", "contact", "date_type", "date", "city", "permit_type",
    "listed_trade_contractor", "new_building", "city_dataset", "city_record_url",
    "scope_note", "fit_note", "notes_written_by",
]


class ReportError(RuntimeError):
    pass


def floor_for(trade: str) -> int:
    """Same floor as the daily digest: $100K, roofing $50K, signage $25K (docs/NICHES.md)."""
    return NICHE_DEFAULT_MIN[trade] if trade in ("roofing", "signage") else DEFAULT_FLOOR


def resolve_choice(city: str, trade: str) -> tuple[str, str]:
    """Validate a buyer's city and trade; raises ReportError with a plain message."""
    c, t = resolve_city(city or ""), resolve_trade(trade or "")
    if c not in REPORT_CITIES:
        raise ReportError(f"city {city!r} is not offered (available: {', '.join(REPORT_CITIES)})")
    if t not in REPORT_TRADES:
        raise ReportError(f"trade {trade!r} is not offered (available: {', '.join(REPORT_TRADES)})")
    return c, t


@dataclass
class ReportItem:
    permit: Permit
    scope: str
    fit: str
    analyzed_by: str


@dataclass
class Report:
    city: str                      # source key
    trade: str
    days: int
    start: date
    end: date
    floor: int
    fetched_at: datetime
    data_through: date | None      # newest record date in the city feed (feeds lag)
    items: list[ReportItem]
    funnel: dict[str, int]
    ai_assisted: bool
    analyzer: str
    stats: dict[str, Any] = field(default_factory=dict)
    rows: list[dict[str, Any]] = field(default_factory=list, repr=False)   # raw city records used (for audit)

    @property
    def city_label(self) -> str:
        return SOURCES[self.city].label

    @property
    def trade_label(self) -> str:
        return TRADES[self.trade].label.replace("Commercial ", "")

    @property
    def stem(self) -> str:
        return f"{self.city}-{self.trade}-{self.end.isoformat()}"


# ------------------------------------------------------------------ building
def build_report(settings: Any, city: str, trade: str, *, days: int = DEFAULT_DAYS, min_valuation: int | None = None,
                 today: date | None = None, rows: list[dict[str, Any]] | None = None, fetched_at: datetime | None = None,
                 session: Any = None, post: Any = None) -> Report:
    """Fetch (or reuse `rows` saved from an earlier fetch), screen, analyze and summarize.

    Window: the `days` calendar days ending `today` (New York date). Cities publish with a lag,
    so `data_through` records how far the feed actually reached.
    """
    city, trade = resolve_choice(city, trade)
    if not 1 <= days <= 90:
        raise ReportError("days must be between 1 and 90")
    floor = min_valuation if min_valuation is not None else floor_for(trade)
    src = SOURCES[city]
    now = fetched_at or ny_now()
    end = today or now.date()
    start = end - timedelta(days=days - 1)
    if rows is None:
        rows = fetch_raw(src, start, floor, settings=settings, session=session)
    # The raw feed (Chicago: only >= floor; Boston: everything) tells us how fresh the city data is.
    all_permits = normalize_and_filter(src, rows, 0) if rows else []
    dates = sorted({p.event_date for p in all_permits if p.event_date})
    data_through = date.fromisoformat(dates[-1]) if dates else None
    over = [p for p in normalize_and_filter(src, rows, floor)
            if p.event_date and start.isoformat() <= p.event_date <= end.isoformat()]
    kwargs = {"post": post} if post is not None else {}
    analyses, astats = analyst.analyze(over, settings, **kwargs)
    # A certificate of occupancy means the work is already finished, so it is not a lead (same rule as the niche feeds).
    open_work = [p for p in over if not FINISHED_RE.search(p.work_type or "")]
    commercial = [p for p in open_work if analyses[p.key].qualifies]
    matched = [p for p in commercial if trade in analyses[p.key].fit]
    matched.sort(key=lambda p: (-(p.valuation or 0), p.permit_number))
    items = [ReportItem(p, analyses[p.key].scope, analyses[p.key].fit[trade], analyses[p.key].analyzed_by) for p in matched]
    funnel = {
        "records_in_window_over_floor": len(over),
        "dropped_certificates_of_occupancy": len(over) - len(open_work),
        "dropped_residential_or_small": len(open_work) - len(commercial),
        "commercial_not_this_trade": len(commercial) - len(matched),
        "matched": len(matched),
    }
    ai = any(i.analyzed_by != "rules" for i in items)
    rep = Report(city=city, trade=trade, days=days, start=start, end=end, floor=floor, fetched_at=now,
                 data_through=data_through, items=items, funnel=funnel, ai_assisted=ai,
                 analyzer=astats.get("llm") or "rules")
    rep.rows = rows
    rep.stats = summarize(rep)
    return rep


# ------------------------------------------------------------------- summary
_ROLE_RE = re.compile(r"\s*\([^)]*\)\s*$")


def contact_names(contact: str | None) -> list[str]:
    """Names in a contact string like 'ACME INC (General Contractor); JANE DOE (Owner)' (roles removed)."""
    if not contact:
        return []
    out = []
    for part in contact.split(";"):
        name = _ROLE_RE.sub("", part).strip()
        if name:
            out.append(name)
    return out


def summarize(rep: Report) -> dict[str, Any]:
    """Every figure the summary prints, computed from the matched records only."""
    vals = [i.permit.valuation for i in rep.items if i.permit.valuation is not None]
    n = len(rep.items)
    s: dict[str, Any] = {"count": n}
    if vals:
        s.update(total=sum(vals), median=statistics.median(vals), largest=max(vals), smallest=min(vals))
    # permits per calendar week (Monday start), clipped to the window and to the days the city feed actually covers
    last = min(rep.end, rep.data_through) if rep.data_through else rep.end
    weeks: dict[date, int] = {}
    d = rep.start - timedelta(days=rep.start.weekday())
    while d <= last:
        weeks[d] = 0
        d += timedelta(days=7)
    for i in rep.items:
        ed = date.fromisoformat(i.permit.event_date)
        weeks[ed - timedelta(days=ed.weekday())] = weeks.get(ed - timedelta(days=ed.weekday()), 0) + 1
    buckets = [[max(w, rep.start), min(w + timedelta(days=6), last), c] for w, c in sorted(weeks.items())]
    if len(buckets) > 1 and (buckets[0][1] - buckets[0][0]).days <= 1:   # a 1-2 day stub (often a weekend) joins the next week
        buckets[1] = [buckets[0][0], buckets[1][1], buckets[0][2] + buckets[1][2]]
        buckets.pop(0)
    s["weeks"] = [(a.isoformat(), b.isoformat(), c) for a, b, c in buckets]
    names: dict[str, int] = {}
    for i in rep.items:
        for nm in dict.fromkeys(contact_names(i.permit.contact)):
            names[nm] = names.get(nm, 0) + 1
    s["repeat_contacts"] = sorted(((nm, c) for nm, c in names.items() if c >= 2), key=lambda x: (-x[1], x[0]))[:5]
    types: dict[str, int] = {}
    for i in rep.items:
        t = i.permit.work_type or NOT_LISTED
        types[t] = types.get(t, 0) + 1
    s["types"] = sorted(types.items(), key=lambda x: (-x[1], x[0]))[:4]
    s["new_buildings"] = sum(1 for i in rep.items if "new_building" in i.permit.flags)
    s["trade_contractor_listed"] = sum(1 for i in rep.items if rep.trade in i.permit.trade_contacts)
    s["no_contact"] = sum(1 for i in rep.items if not i.permit.contact)
    s["thin"] = n < THIN_BELOW
    return s


# ----------------------------------------------------------------------- CSV
_FORMULA_START = re.compile(r"^[=+\-@\t\r]")


def _cell(value: Any) -> str:
    """Text for a CSV cell. A leading = + - @ would run as a spreadsheet formula, so those get a leading apostrophe."""
    text = "" if value is None else str(value)
    if text and _FORMULA_START.match(text):
        return "'" + text
    return text


def to_csv(rep: Report, *, max_rows: int | None = None) -> str:
    buf = io.StringIO(newline="")
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(CSV_COLUMNS)
    src = SOURCES[rep.city]
    for i in (rep.items[:max_rows] if max_rows else rep.items):
        p = i.permit
        w.writerow([
            _cell(p.permit_number), _cell(p.address or NOT_LISTED),
            "" if p.valuation is None else f"{p.valuation:.2f}", _cell(p.contact or NOT_LISTED),
            p.date_kind, p.event_date or "", p.city, _cell(p.work_type),
            _cell(p.trade_contacts.get(rep.trade, "")), "yes" if "new_building" in p.flags else "no",
            f"{src.label} {src.dataset_id}", p.link or src.portal_url,
            _cell(i.scope), _cell(i.fit), i.analyzed_by,
        ])
    return buf.getvalue()


# --------------------------------------------------------------------- files
def metadata(rep: Report, rows_returned: int | None = None) -> dict[str, Any]:
    src = SOURCES[rep.city]
    return {
        "city": rep.city, "trade": rep.trade, "days": rep.days, "window": f"{rep.start} to {rep.end}",
        "floor_usd": rep.floor, "fetched_at": rep.fetched_at.isoformat(),
        "data_through": rep.data_through.isoformat() if rep.data_through else None,
        "dataset": src.dataset_id, "endpoint": src.url, "raw_rows_returned": rows_returned,
        "funnel": rep.funnel, "analyzer": rep.analyzer, "ai_assisted": rep.ai_assisted,
        "stats": rep.stats, "permit_numbers": [i.permit.permit_number for i in rep.items],
    }


def write_files(rep: Report, out_dir: Any, options: Any, *, csv_rows: int | None = None, name: str | None = None,
                rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Write <stem>.csv/.md/.html/.txt/.json (and raw_<stem>.json if rows given). Returns {kind: Path}."""
    import json
    from pathlib import Path
    from . import report_render as rr
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    stem = name or rep.stem
    files = {
        "csv": out / f"{stem}.csv", "md": out / f"{stem}.md", "html": out / f"{stem}.html",
        "txt": out / f"{stem}.txt", "json": out / f"{stem}.json",
    }
    files["csv"].write_text(to_csv(rep, max_rows=csv_rows), encoding="utf-8-sig", newline="")
    files["md"].write_text(rr.to_markdown(rep, options), encoding="utf-8")
    files["html"].write_text(rr.to_html(rep, options), encoding="utf-8")
    files["txt"].write_text(rr.to_text(rep, options), encoding="utf-8")
    files["json"].write_text(json.dumps(metadata(rep, len(rows) if rows is not None else None), indent=2, default=str))
    if rows is not None:
        files["raw"] = out / f"raw_{stem}.json"
        files["raw"].write_text(json.dumps({"source": SOURCES[rep.city].url, "dataset": SOURCES[rep.city].dataset_id,
                                            "fetched_at": rep.fetched_at.isoformat(), "all_records_returned": rows},
                                           indent=1, default=str))
    return files
