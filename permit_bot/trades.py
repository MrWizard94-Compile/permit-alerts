"""Deterministic (rule-based) qualification: residential screen + trade fit.

Used on its own when no LLM key is set, and as the safety net for any permit
the LLM fails to return. Every reason it writes quotes words that actually
appear in the permit record, so it cannot invent facts.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .models import Permit


@dataclass(frozen=True)
class Trade:
    key: str
    label: str
    short: str
    keywords: tuple[str, ...]
    new_building_reason: str


TRADES: dict[str, Trade] = {
    t.key: t
    for t in [
        Trade("hvac", "Commercial HVAC", "HVAC",
              ("hvac", "mechanical", "ductwork", "duct work", "ducts", "rtu", "rtus", "rooftop unit", "rooftop units",
               "air handler", "air handling", "ahu", "vav", "chiller", "boiler", "cooling tower", "heat pump",
               "mini-split", "mini split", "split system", "exhaust", "ventilation", "make-up air", "makeup air",
               "kitchen hood", "hood", "furnace", "air conditioning", "air-conditioning", "refrigeration", "vrf", "hvac units"),
              "a new building needs a complete HVAC system"),
        Trade("electrical", "Commercial Electrical", "electrical",
              ("electrical", "electric", "wiring", "panel", "panels", "switchboard", "switchgear", "transformer",
               "service upgrade", "generator", "lighting", "light fixtures", "ev charging", "ev charger", "ev chargers",
               "charging station", "solar", "photovoltaic", "pv", "fire alarm", "low voltage", "conduit", "electrical room"),
              "a new building needs full electrical service, lighting and life-safety wiring"),
        Trade("signage", "Commercial Signage", "signage",
              ("sign", "signs", "signage", "awning", "awnings", "illuminated", "channel letter", "channel letters",
               "marquee", "billboard", "pylon", "storefront", "ground floor retail", "retail space", "retail"),
              "new commercial space typically needs exterior and wayfinding signage"),
        Trade("roofing", "Commercial Roofing", "roofing",
              ("roof", "roofing", "reroof", "re-roof", "membrane", "tpo", "epdm", "parapet", "coping", "gutters",
               "skylight", "skylights", "green roof", "roof deck", "rooftop"),
              "a new building needs a full roof system"),
        Trade("fitout", "Commercial Fit-Out / Interiors", "fit-out",
              ("interior", "interiors", "tenant improvement", "tenant build-out", "build-out", "buildout", "build out",
               "fit-out", "fitout", "fit out", "renovation", "renovations", "renovate", "remodel", "partitions",
               "partition", "white box", "change of use", "change of occupancy", "ceilings", "finishes",
               "office space", "restaurant", "gut rehab", "demising"),
              "a new building needs full interior build-out"),
    ]
}

TRADE_ALIASES = {
    "hvac": "hvac", "mechanical": "hvac", "heating": "hvac", "commercial hvac": "hvac",
    "electrical": "electrical", "electric": "electrical", "electrician": "electrical", "commercial electrical": "electrical",
    "signage": "signage", "sign": "signage", "signs": "signage",
    "roofing": "roofing", "roof": "roofing",
    "fitout": "fitout", "fit-out": "fitout", "fit out": "fitout", "interiors": "fitout", "interior": "fitout",
    "tenant improvement": "fitout", "ti": "fitout", "general contractor": "fitout",
}


def resolve_trade(value: str) -> str | None:
    key = (value or "").strip().lower()
    key = re.sub(r"\s*(contractor|contracting|work)s?$", "", key).strip()
    return TRADE_ALIASES.get(key) or TRADE_ALIASES.get(key.replace("/", " ").split(" ")[0])


SINGLE_FAMILY_RE = re.compile(
    r"\b(single[- ]family|one[- ]family|1[- ]family|two[- ]family|2[- ]family|duplex|sfr|sfd|"
    r"single family dwelling|detached adu|accessory dwelling unit|adu)\b", re.I)
# Words that mean "this is NOT just a house" (commercial, institutional, or larger residential).
NON_HOUSE_RE = re.compile(
    r"\b(commercial|retail|office|offices|restaurant|store|stores|mixed[- ]use|warehouse|hotel|school|hospital|"
    r"industrial|tenant|clinic|medical|bank|church|gym|laboratory|data center|multifamily|multi-family|"
    r"apartment|apartments)\b", re.I)
# Stronger list used to override a structured "single family" flag from the city record.
COMMERCIAL_RE = re.compile(
    r"\b(commercial|retail|office|offices|restaurant|store|stores|mixed[- ]use|warehouse|hotel|school|hospital|"
    r"industrial|tenant|clinic|medical|bank|church|gym|laboratory|data center)\b", re.I)


def permit_text(p: Permit) -> str:
    return " ".join([p.description, p.work_type, p.use]).lower()


def is_single_family_only(p: Permit) -> bool:
    """True for 1-2 family homes/ADUs with no sign of commercial or larger residential use."""
    text = permit_text(p)
    if "single_family" in p.flags:  # structured city field says house/duplex
        return not COMMERCIAL_RE.search(text)
    return bool(SINGLE_FAMILY_RE.search(text)) and not NON_HOUSE_RE.search(text)


NEGATION_RE = re.compile(r"\b(no|not|without|excluding|exclude|excludes|except)\b[^.;]{0,40}$")
FALSE_FRIENDS = ("mechanical power", "mechanical equipment power")


def _find(keywords: tuple[str, ...], text: str) -> list[str]:
    """Keywords present in text, ignoring negated mentions ("no mechanical work") and known false friends."""
    for phrase in FALSE_FRIENDS:
        text = text.replace(phrase, " ")
    hits = []
    for kw in keywords:
        for m in re.finditer(r"(?<![a-z0-9])" + re.escape(kw) + r"(?![a-z0-9])", text):
            if not NEGATION_RE.search(text[max(0, m.start() - 45):m.start()]):
                hits.append(kw)
                break
    return hits


def trade_fit(p: Permit) -> dict[str, str]:
    """Return {trade_key: reason} for trades this permit is relevant to."""
    text = permit_text(p)
    fit: dict[str, str] = {}
    for key, trade in TRADES.items():
        hits = _find(trade.keywords, text)
        if hits:
            quoted = ", ".join(f'"{h}"' for h in hits[:3])
            fit[key] = f"Scope mentions {quoted}: direct {trade.short} work."
        elif key in p.flags:
            fit[key] = f"The city record flags {trade.short} work on this job."
        elif "new_building" in p.flags:
            fit[key] = f"New construction: {trade.new_building_reason}."
    return fit


def rule_scope(p: Permit, limit: int = 220) -> str:
    text = p.description or ""
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return f"{p.work_type or 'Permit'} (no description in the city record)."
    if text.isupper():
        text = text.capitalize()
    if len(text) > limit:
        text = text[: limit - 1].rsplit(" ", 1)[0] + "..."
    work_type = p.work_type.capitalize() if p.work_type.isupper() else p.work_type
    prefix = f"{work_type}: " if work_type else ""
    return prefix + text
