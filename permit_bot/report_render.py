"""Render a one-time permit report: Markdown, plain text and email-safe HTML.

Permit facts print straight from the Permit objects. Every number in the summary comes from
Report.stats (computed from the same records). Wording here never states a figure by itself.
"""

from __future__ import annotations

import html
from dataclasses import dataclass
from datetime import date

from .models import NOT_LISTED
from .render import fact, money
from .report import EMAIL_ITEMS, Report, THIN_BELOW
from .sources import SOURCES
from .trades import TRADES

# The names in the existing $79/month checkout's "Your trade" dropdown.
CHECKOUT_TRADE = {"hvac": "HVAC / Mechanical", "electrical": "Electrical", "roofing": "Roofing", "signage": "Signage",
                  "fitout": "Fit-out / Interiors"}
DIGEST_LINK_DEFAULT = "https://buy.stripe.com/28E3cwdlc4u34Hxcct6oo00"


@dataclass
class RenderOptions:
    business_name: str = "WPAI Permit Alerts"
    business_address: str = ""
    digest_link: str = DIGEST_LINK_DEFAULT
    intro: str = ""               # first paragraph (order thanks, or the "this is a sample" banner)
    max_items: int = EMAIL_ITEMS
    csv_line: str = "Every permit is in the attached CSV."


def _d(value: date) -> str:
    return f"{value:%b} {value.day}, {value.year}"


def _day(iso: str) -> str:
    return _d(date.fromisoformat(iso))


def _span(a: str, b: str) -> str:
    x, y = date.fromisoformat(a), date.fromisoformat(b)
    if x == y:
        return f"{x:%b} {x.day}"
    return f"{x:%b} {x.day}-{y.day}" if x.month == y.month else f"{x:%b} {x.day}-{y:%b} {y.day}"


def title(rep: Report) -> str:
    return f"{rep.city_label} {rep.trade_label} permit report: {_d(rep.start)} to {_d(rep.end)} (${rep.floor:,}+)"


def subject(rep: Report) -> str:
    n = len(rep.items)
    return (f"Your {rep.city_label} {rep.trade_label} permit report: {n} permit{'s' if n != 1 else ''}, "
            f"{rep.start:%b} {rep.start.day} to {rep.end:%b} {rep.end.day}, {rep.end.year}")


def disclosure(rep: Report) -> str:
    src = SOURCES[rep.city]
    who = "an AI model" if rep.ai_assisted else "automated rules"
    return (f"How this report was made: permit number, address, valuation, contact and date are copied exactly from the "
            f"city's public open-data record ({src.label} {src.dataset_id}). The counts, totals and weekly numbers are "
            f"calculated by our software from those same records. The scope and fit notes are written by {who} as part of "
            f"our AI-assisted service and can be imperfect. Confirm details with the city before you bid. WPAI uses AI to "
            f"help collect, filter and summarize public permit records.")


def summary_paragraphs(rep: Report) -> list[str]:
    s, f, n = rep.stats, rep.funnel, len(rep.items)
    t = TRADES[rep.trade].short
    out: list[str] = []
    if n == 0:
        out.append(f"No {rep.city_label} {t} permits at ${rep.floor:,} or more passed our filters between "
                   f"{_d(rep.start)} and {_d(rep.end)}. That does not mean nothing was built. It means no record in the "
                   f"city's open data matched, and we will not pad the list.")
    else:
        head = (f"{n} commercial {t} permit{'s' if n != 1 else ''} at ${rep.floor:,} or more "
                f"{'were' if n != 1 else 'was'} issued in {rep.city_label} between {_d(rep.start)} and {_d(rep.end)}. ")
        if n == 1:
            head += f"It declares {money(s['total'])} of work."
        else:
            head += (f"Together they declare {money(s['total'])} of work. The largest is {money(s['largest'])} and the "
                     f"typical one (the median) is {money(s['median'])}.")
            if s["largest"] > s["total"] / 2:
                head += " One permit makes up most of the total, so the median is the better guide."
        out.append(head)
    if s["thin"]:
        out.append(f"This was a thin period: fewer than {THIN_BELOW} permits matched. We would rather send a short, honest "
                   f"list than stretch it, so nothing below is padding.")
    if n:
        weeks = ", ".join(f"{_span(a, b)}: {c}" for a, b, c in s["weeks"])
        out.append(f"Permits per week: {weeks}.")
        bits = []
        if s["new_buildings"]:
            bits.append(f"{s['new_buildings']} {'are' if s['new_buildings'] != 1 else 'is'} for a new building")
        if bits:
            out.append("What the records show: " + "; ".join(bits) + ".")
        if s["repeat_contacts"]:
            names = ", ".join(f"{nm} ({c} permits)" for nm, c in s["repeat_contacts"])
            out.append(f"Names that appear on more than one permit, exactly as the city lists them: {names}.")
        if s["types"]:
            out.append("Most common permit types: " + ", ".join(f"{ty} ({c})" for ty, c in s["types"]) + ".")
    if rep.data_through is None:
        out.append(f"Data freshness: the city feed returned no dated records, so we cannot say how current it is.")
    else:
        lag = (rep.end - rep.data_through).days
        if lag >= 2:
            out.append(f"Data freshness: the newest {rep.city_label} permit in the data we pulled is dated {_d(rep.data_through)}, "
                       f"{lag} days before the end of the window. Permits issued after that date are not in this report yet.")
        else:
            out.append(f"Data freshness: the newest {rep.city_label} permit in the data we pulled is dated {_d(rep.data_through)}.")
    out.append(f"How we got here: {f['records_in_window_over_floor']} records at ${rep.floor:,} or more in the window; "
               f"{f['dropped_certificates_of_occupancy']} dropped as certificates of occupancy (the work is already finished); "
               f"{f['dropped_residential_or_small']} dropped as houses or small residential; "
               f"{f['commercial_not_this_trade']} commercial jobs that did not involve {t} work; "
               f"{f['matched']} listed.")
    return out


def how_to_read() -> str:
    return ("How to read it: a permit is issued after the owner has usually chosen a general contractor, but trade work "
            "may still be open, especially on new buildings and large renovations. Where the city record already names a "
            "contractor for your trade, treat the job as market intel (who is winning work, which owners are spending).")


def offer(rep: Report, o: RenderOptions) -> tuple[str, str]:
    """(sentence, link)"""
    return (f"Want new permits like these every weekday instead of a one-time report? The WPAI Permit Alerts digest is $79/month: new commercial "
            f"{TRADES[rep.trade].short} permits in {rep.city_label} at ${rep.floor:,}+, emailed by 7 AM Eastern, cancel "
            f"anytime. Choose {rep.city_label} and {CHECKOUT_TRADE[rep.trade]} at checkout.", o.digest_link)


def _item_lines(rep: Report, i: int, it) -> dict[str, str]:
    p = it.permit
    return {
        "head": f"{i}. Permit #{p.permit_number} | {fact(p.address)} | {money(p.valuation)} | Contact: {fact(p.contact)}",
        "scope": f"Scope: {it.scope}",
        "fit": f"Why it fits: {it.fit}"
               + (f" Heads-up: the city record already lists {p.trade_contacts[rep.trade]} as contractor."
                  if rep.trade in p.trade_contacts else ""),
        "meta": f"{p.city} - {p.date_kind} {fact(p.event_date)}" + (f" - {p.link}" if p.link else ""),
    }


def _shown(rep: Report, o: RenderOptions):
    return rep.items[: o.max_items]


def _more_line(rep: Report, o: RenderOptions) -> str:
    extra = len(rep.items) - len(_shown(rep, o))
    return f"Showing the {len(_shown(rep, o))} largest. {extra} more are in the CSV." if extra > 0 else ""


def to_markdown(rep: Report, o: RenderOptions) -> str:
    out = [f"# {title(rep)}", ""]
    if o.intro:
        out += [o.intro, ""]
    out += ["## Summary", ""]
    for para in summary_paragraphs(rep):
        out += [para, ""]
    if rep.items:
        out += [f"## The largest permits", "", o.csv_line, ""]
        for i, it in enumerate(_shown(rep, o), 1):
            L = _item_lines(rep, i, it)
            out += [f"**{L['head']}**  ", L["scope"] + "  ", L["fit"] + "  ", f"<sub>{L['meta']}</sub>", ""]
        more = _more_line(rep, o)
        if more:
            out += [more, ""]
    out += [how_to_read(), "", "---", disclosure(rep), ""]
    sentence, link = offer(rep, o)
    out += [sentence, link, "", f"{o.business_name} - {o.business_address}".strip(" -")]
    return "\n".join(out).rstrip() + "\n"


def to_text(rep: Report, o: RenderOptions) -> str:
    out = [title(rep), ""]
    if o.intro:
        out += [o.intro, ""]
    out += ["SUMMARY", ""]
    for para in summary_paragraphs(rep):
        out += [para, ""]
    if rep.items:
        out += ["THE LARGEST PERMITS", o.csv_line, ""]
        for i, it in enumerate(_shown(rep, o), 1):
            L = _item_lines(rep, i, it)
            out += [L["head"], "   " + L["scope"], "   " + L["fit"], "   (" + L["meta"] + ")", ""]
        more = _more_line(rep, o)
        if more:
            out += [more, ""]
    out += [how_to_read(), "", "--", disclosure(rep), ""]
    sentence, link = offer(rep, o)
    out += [sentence, link, "", f"{o.business_name} - {o.business_address}".strip(" -")]
    return "\n".join(out).rstrip() + "\n"


def to_html(rep: Report, o: RenderOptions) -> str:
    e = html.escape
    paras = "".join(f'<p style="font-size:14px;line-height:1.55;color:#111827;margin:0 0 10px;">{e(p)}</p>'
                    for p in summary_paragraphs(rep))
    rows = []
    for i, it in enumerate(_shown(rep, o), 1):
        p = it.permit
        L = _item_lines(rep, i, it)
        link = f' &middot; <a href="{e(p.link)}" style="color:#1a56db;">city record</a>' if p.link else ""
        rows.append(f"""
      <tr><td style="padding:14px 0;border-bottom:1px solid #e5e7eb;">
        <div style="font-size:15px;font-weight:700;color:#111827;">{i}. Permit #{e(p.permit_number)} &nbsp;<span style="color:#047857;">{e(money(p.valuation))}</span></div>
        <div style="font-size:14px;color:#374151;margin-top:2px;">{e(fact(p.address))}</div>
        <div style="font-size:13px;color:#374151;margin-top:2px;"><b>Contact:</b> {e(fact(p.contact))}</div>
        <div style="font-size:14px;color:#111827;margin-top:8px;"><b>Scope:</b> {e(it.scope)}</div>
        <div style="font-size:14px;color:#111827;margin-top:4px;"><b>Why it fits:</b> {e(L['fit'][len('Why it fits: '):])}</div>
        <div style="font-size:12px;color:#6b7280;margin-top:6px;">{e(p.city)} &middot; {e(p.date_kind)} {e(fact(p.event_date))}{link}</div>
      </td></tr>""")
    listing = ""
    if rows:
        more = _more_line(rep, o)
        listing = (f'<tr><td style="padding-top:8px;"><h2 style="font-size:16px;color:#111827;margin:14px 0 2px;">The largest permits</h2>'
                   f'<div style="font-size:13px;color:#6b7280;">{e(o.csv_line)}</div></td></tr>' + "".join(rows)
                   + (f'<tr><td style="padding:10px 0;font-size:13px;color:#374151;">{e(more)}</td></tr>' if more else ""))
    intro = (f'<p style="font-size:14px;line-height:1.55;color:#92400e;background:#fffbeb;padding:8px 10px;border-radius:6px;">{e(o.intro)}</p>'
             if o.intro else "")
    sentence, link = offer(rep, o)
    biz = e(f"{o.business_name} - {o.business_address}".strip(" -"))
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{e(title(rep))}</title></head>
<body style="margin:0;padding:0;background:#f3f4f6;font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f3f4f6;padding:20px 0;"><tr><td align="center">
    <table role="presentation" width="640" cellpadding="0" cellspacing="0" style="max-width:640px;width:100%;background:#ffffff;border-radius:10px;padding:24px;">
      <tr><td>
        <div style="font-size:12px;letter-spacing:.06em;text-transform:uppercase;color:#6b7280;">{e(o.business_name)}</div>
        <h1 style="font-size:20px;line-height:1.3;color:#111827;margin:6px 0 10px;">{e(title(rep))}</h1>
        {intro}
        <h2 style="font-size:16px;color:#111827;margin:14px 0 6px;">Summary</h2>
        {paras}
      </td></tr>
      {listing}
      <tr><td style="padding-top:14px;font-size:14px;line-height:1.55;color:#374151;">{e(how_to_read())}</td></tr>
      <tr><td style="padding-top:16px;">
        <div style="background:#fff7ed;border:1px solid #fed7aa;border-radius:8px;padding:14px 16px;font-size:14px;line-height:1.5;color:#111827;">
          {e(sentence)}<br><a href="{e(link)}" style="display:inline-block;margin-top:10px;background:#e8451c;color:#ffffff;text-decoration:none;font-weight:700;padding:10px 18px;border-radius:4px;">Get the weekday digest - $79/month</a>
        </div>
      </td></tr>
      <tr><td style="padding-top:16px;font-size:12px;line-height:1.5;color:#6b7280;">{e(disclosure(rep))}<br><br>{biz}</td></tr>
    </table>
  </td></tr></table>
</body></html>
"""
