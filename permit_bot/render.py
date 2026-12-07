"""Render digests (Markdown, Slack mrkdwn, plain text, HTML email).

Line 1 (facts) is printed ONLY from the API-derived Permit fields.
Missing facts print as "not listed". Lines 2-3 come from the analyst.
"""

from __future__ import annotations

import html
from dataclasses import dataclass
from typing import Any

from .models import NOT_LISTED, Permit
from .sources import SOURCES
from .trades import TRADES


@dataclass
class DigestItem:
    permit: Permit
    scope: str
    fit: dict[str, str]


@dataclass
class Digest:
    client_name: str
    cities: list[str]
    trades: list[str]
    min_valuation: int
    date_label: str
    items: list[DigestItem]
    overflow: int = 0
    ai_assisted: bool = False
    footer_business: str = ""
    footer_address: str = ""
    manage_url: str = ""
    note: str = ""


def money(v: float | None) -> str:
    return NOT_LISTED if v is None else f"${v:,.0f}"


def fact(v: str | None) -> str:
    return v if v else NOT_LISTED


def fit_text(item: DigestItem, trades: list[str]) -> str:
    parts = []
    for t in trades:
        if t in item.fit:
            label = TRADES[t].label.replace("Commercial ", "")
            parts.append(f"{label}: {item.fit[t]}" if len(trades) > 1 else item.fit[t])
    text = " ".join(parts) or "General commercial project in your service area."
    named = [f"{item.permit.trade_contacts[t]} ({TRADES[t].short})" for t in trades if t in item.permit.trade_contacts]
    if named:  # straight from the city record: a sub for this trade is already listed
        text += f" Heads-up: the city record already lists {', '.join(named)} as contractor."
    return text


def title(d: Digest) -> str:
    cities = ", ".join(SOURCES[c].label if c in SOURCES else c for c in d.cities)
    trades = " + ".join(TRADES[t].label.replace("Commercial ", "") for t in d.trades if t in TRADES)
    return f"{cities} {trades} permit leads ({money(d.min_valuation)}+) - {d.date_label}"


def source_line(d: Digest) -> str:
    ids = ", ".join(f"{SOURCES[c].label} {SOURCES[c].dataset_id}" for c in d.cities if c in SOURCES)
    return ids


def disclosure(d: Digest) -> str:
    who = "an AI model" if d.ai_assisted else "automated rules"
    return (f"How this works: permit #, address, valuation and contact are copied exactly from the city's public "
            f"open-data record ({source_line(d)}). The scope and fit notes are written by {who} as part of our "
            f"AI-assisted service and can be imperfect - confirm details with the city before you bid.")


def summary_line(d: Digest) -> str:
    n = len(d.items)
    s = f"{n} new commercial lead{'s' if n != 1 else ''}"
    if d.overflow:
        s += f" (plus {d.overflow} smaller matches not shown)"
    return s


def to_markdown(d: Digest) -> str:
    out = [f"# {title(d)}", "", f"Prepared for **{d.client_name}** - {summary_line(d)}.", ""]
    if d.note:
        out += [f"_{d.note}_", ""]
    if not d.items:
        out += ["No new permits matched your filters today. We checked every new record from the city feed.", ""]
    for i, it in enumerate(d.items, 1):
        p = it.permit
        out.append(f"**{i}. Permit #{p.permit_number}** | {fact(p.address)} | **{money(p.valuation)}** | "
                   f"Contact: {fact(p.contact)}  ")
        out.append(f"Scope: {it.scope}  ")
        out.append(f"Why it fits: {fit_text(it, d.trades)}  ")
        meta = f"{p.city} - {p.date_kind} {fact(p.event_date)}"
        if p.link:
            meta += f" - [city record]({p.link})"
        out.append(f"<sub>{meta}</sub>")
        out.append("")
    out += ["---", disclosure(d), ""]
    if d.footer_business or d.footer_address:
        out.append(f"{d.footer_business} - {d.footer_address}".strip(" -"))
    if d.manage_url:
        out.append(f"Manage or cancel your subscription: {d.manage_url}")
    return "\n".join(out).rstrip() + "\n"


def to_text(d: Digest) -> str:
    out = [title(d), f"Prepared for {d.client_name} - {summary_line(d)}.", ""]
    if d.note:
        out += [d.note, ""]
    if not d.items:
        out += ["No new permits matched your filters today.", ""]
    for i, it in enumerate(d.items, 1):
        p = it.permit
        out.append(f"{i}. Permit #{p.permit_number} | {fact(p.address)} | {money(p.valuation)} | Contact: {fact(p.contact)}")
        out.append(f"   Scope: {it.scope}")
        out.append(f"   Why it fits: {fit_text(it, d.trades)}")
        out.append(f"   ({p.city}, {p.date_kind} {fact(p.event_date)}{', ' + p.link if p.link else ''})")
        out.append("")
    out += ["--", disclosure(d)]
    if d.footer_business or d.footer_address:
        out.append(f"{d.footer_business} - {d.footer_address}".strip(" -"))
    if d.manage_url:
        out.append(f"Manage or cancel: {d.manage_url}")
    return "\n".join(out) + "\n"


def _slack_escape(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def to_slack_chunks(d: Digest, limit: int = 3500) -> list[str]:
    head = f"*{_slack_escape(title(d))}*\n{_slack_escape(summary_line(d))}"
    blocks = [head]
    if not d.items:
        blocks.append("No new permits matched your filters today.")
    for i, it in enumerate(d.items, 1):
        p = it.permit
        link = f" <{p.link}|city record>" if p.link else ""
        blocks.append(
            f"*{i}. Permit #{_slack_escape(p.permit_number)}* | {_slack_escape(fact(p.address))} | "
            f"*{money(p.valuation)}* | Contact: {_slack_escape(fact(p.contact))}\n"
            f"Scope: {_slack_escape(it.scope)}\n"
            f"Why it fits: {_slack_escape(fit_text(it, d.trades))}\n"
            f"_{p.city} - {p.date_kind} {fact(p.event_date)}_{link}")
    tail = "_" + _slack_escape(disclosure(d)) + "_"
    if d.manage_url:
        tail += f"\nManage or cancel: {d.manage_url}"
    blocks.append(tail)
    chunks, cur = [], ""
    for b in blocks:
        if cur and len(cur) + len(b) + 2 > limit:
            chunks.append(cur)
            cur = ""
        cur = f"{cur}\n\n{b}" if cur else b
    if cur:
        chunks.append(cur)
    return chunks


def to_html(d: Digest) -> str:
    e = html.escape
    rows = []
    for i, it in enumerate(d.items, 1):
        p = it.permit
        link = f' &middot; <a href="{e(p.link)}" style="color:#1a56db;">city record</a>' if p.link else ""
        rows.append(f"""
      <tr><td style="padding:14px 0;border-bottom:1px solid #e5e7eb;">
        <div style="font-size:15px;font-weight:700;color:#111827;">{i}. Permit #{e(p.permit_number)} &nbsp;<span style="color:#047857;">{e(money(p.valuation))}</span></div>
        <div style="font-size:14px;color:#374151;margin-top:2px;">{e(fact(p.address))}</div>
        <div style="font-size:13px;color:#374151;margin-top:2px;"><b>Contact:</b> {e(fact(p.contact))}</div>
        <div style="font-size:14px;color:#111827;margin-top:8px;"><b>Scope:</b> {e(it.scope)}</div>
        <div style="font-size:14px;color:#111827;margin-top:4px;"><b>Why it fits:</b> {e(fit_text(it, d.trades))}</div>
        <div style="font-size:12px;color:#6b7280;margin-top:6px;">{e(p.city)} &middot; {e(p.date_kind)} {e(fact(p.event_date))}{link}</div>
      </td></tr>""")
    if not d.items:
        rows.append('<tr><td style="padding:14px 0;font-size:14px;color:#374151;">No new permits matched your filters today.</td></tr>')
    note = f'<p style="font-size:13px;color:#92400e;background:#fffbeb;padding:8px 10px;border-radius:6px;">{e(d.note)}</p>' if d.note else ""
    manage = f'<br><a href="{e(d.manage_url)}" style="color:#6b7280;">Manage or cancel your subscription</a>' if d.manage_url else ""
    biz = e(f"{d.footer_business} - {d.footer_address}".strip(" -"))
    return f"""<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{e(title(d))}</title></head>
<body style="margin:0;padding:0;background:#f3f4f6;font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f3f4f6;padding:20px 0;"><tr><td align="center">
    <table role="presentation" width="640" cellpadding="0" cellspacing="0" style="max-width:640px;width:100%;background:#ffffff;border-radius:10px;padding:24px;">
      <tr><td>
        <div style="font-size:12px;letter-spacing:.06em;text-transform:uppercase;color:#6b7280;">{e(d.footer_business or 'Permit Alerts')}</div>
        <h1 style="font-size:20px;line-height:1.3;color:#111827;margin:6px 0 4px;">{e(title(d))}</h1>
        <div style="font-size:14px;color:#374151;">Prepared for <b>{e(d.client_name)}</b> &middot; {e(summary_line(d))}</div>
        {note}
      </td></tr>
      {''.join(rows)}
      <tr><td style="padding-top:16px;font-size:12px;line-height:1.5;color:#6b7280;">
        {e(disclosure(d))}<br><br>{biz}{manage}
      </td></tr>
    </table>
  </td></tr></table>
</body></html>
"""
