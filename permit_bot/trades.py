"""Deterministic (rule-based) qualification: residential screen + trade fit.

Used on its own when no LLM key is set, and as the safety net for any permit
the LLM fails to return. Every reason it writes quotes words that actually
appear in the permit record, so it cannot invent facts.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .models import Permit
from .niches import FINISHED_RE, NICHES, niche_fit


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
        Trade("solar", "Commercial Solar", "solar",
              ("solar", "photovoltaic", "pv system", "pv modules"),
              "a new building may include a rooftop solar array"),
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
    "roofing": "roofing", "roof": "roofing", "reroofing": "roofing", "commercial roofing": "roofing",
    "solar": "solar", "solar pv": "solar", "pv": "solar", "photovoltaic": "solar", "commercial solar": "solar",
    "sign": "signage", "sign shop": "signage", "commercial signage": "signage",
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

# Stricter digest screen, ported from the live sample builder. A permit is
# dropped when its text has a residential signal and no commercial signal.
# Mixed-use with explicit retail/office/restaurant (or similar) space is kept.
# "0 residential unit(s)" / "non-residential" is Chicago boilerplate, not a hit.
# Kitchen/bathroom words are a weaker signal: they do not drop a job whose
# structured occupancy, class, use, permit type, or flag already says commercial.
RESI_RE = re.compile(
    r"(townhouse|town house|town-house|townhomes?|dwelling|\bd\.?u\.?s?\b|residential|resid\b|residence|"
    r"single|two[- ]family|three[- ]family|\b[1-4][- ]family|multi[- ]?family|apartment|condo|"
    r"bedroom|\bhouse\b|\bhome\b|\bhomes\b|\badu\b|duplex|triplex|"
    r"\b(two|three|four|2|3|4)[- ]units?|\b(two|three|four|2|3|4)[- ]flat)", re.I)
SOFT_RESI_RE = re.compile(r"\b(kitchens?|bathrooms?)\b", re.I)
COMM_RE = re.compile(
    r"\b(commercial|retail|office|offices|restaurant|store|stores|warehouse|hotel|school|hospital|"
    r"industrial|tenant|clinic|medical|bank|church|gym|laboratory|data center|lab|university|college|"
    r"factory|manufactur\w*|business|cafe|bar|salon|shop|suite|cancer|mri|mixed[- ]use)\b", re.I)
ZERO_RESI_RE = re.compile(r"\b0 residential unit\(s\)|non-?residential", re.I)
R_OCC_RE = re.compile(r"\bR[- ]?[345]\b")  # IBC R-3/R-4/R-5; left case-sensitive to match the sample builder
# 2-4 "units" must mean dwellings, not RTUs / AC / condensing / rooftop equipment.
MECH_UNIT_RE = re.compile(
    r"\b(?:(?:rooftop(?:\s+packaged)?|packaged(?:\s+rooftop)?|condensing|condenser|"
    r"air[- ]handl(?:er|ing)|a/?c|ac|hvac|mechanical|furnace|boiler|"
    r"makeup[- ]air|make[- ]up[- ]air)\s+)?(?:rtus?|units?)\s+"
    r"(?:on|onto|at)\s+(?:the\s+)?(?:roof|rooftops?)\b|"
    r"\b(?:rooftop(?:\s+packaged)?|packaged(?:\s+rooftop)?|condensing|condenser|"
    r"air[- ]handl(?:er|ing)|a/?c|ac|hvac|mechanical|furnace|boiler|"
    r"makeup[- ]air|make[- ]up[- ]air)\s+(?:rtus?|units?)\b|"
    r"\b(?:roof|rooftop)\s+(?:packaged\s+)?(?:rtus?|units?)\b|"
    r"\brtus?\b",
    re.I,
)
STRUCTURED_COMMERCIAL_RE = re.compile(
    r"(?:occupancy|class|use|building type)\s*:\s*(comm|commercial|mixed)\b",
    re.I,
)


def permit_text(p: Permit) -> str:
    return " ".join([p.description, p.work_type, p.use]).lower()


def is_structured_commercial(p: Permit) -> bool:
    """True when a city occupancy, class, use, permit type, or flag already says commercial."""
    if "commercial" in p.flags:
        return True
    if STRUCTURED_COMMERCIAL_RE.search(p.use or ""):
        return True
    return bool(re.search(r"\bcommercial\b", p.work_type or "", re.I))


def looks_residential(p: Permit) -> bool:
    """True for townhouses, 2-4 unit buildings, kitchen/bath remodels, house additions, and similar, when there is no real commercial space."""
    text = " ".join([p.description, p.work_type, p.use])
    text = ZERO_RESI_RE.sub(" ", text)
    text = MECH_UNIT_RE.sub(" ", text)
    resi = bool(RESI_RE.search(text)) or bool(R_OCC_RE.search(text))
    if not resi and not is_structured_commercial(p):
        resi = bool(SOFT_RESI_RE.search(text))
    return bool(resi and not COMM_RE.search(text))



def is_finished_work(p: Permit) -> bool:
    """True when the city record is a certificate of occupancy: the work is already done, not a lead.

    Same rule the niche feeds already use (docs/NICHES.md). A "change of occupancy" is a different
    kind of permit and is not dropped.
    """
    return bool(FINISHED_RE.search(p.work_type or ""))


def is_single_family_only(p: Permit) -> bool:
    """True when the job should be dropped from a commercial contractor digest.

    Structured city flags (1-2 family, Seattle duplex class, and similar) still
    win unless the text has a commercial use. Otherwise the stricter sample-builder
    screen applies, with the original 1-2 family / ADU text screen as a backstop.
    """
    text = permit_text(p)
    if "single_family" in p.flags:  # structured city field says house/duplex
        return not COMMERCIAL_RE.search(text)
    if looks_residential(p):
        return True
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
    fit: dict[str, str] = dict(niche_fit(p))  # solar, roofing, signage: high-precision rules in niches.py
    for key, trade in TRADES.items():
        if key in NICHES:
            continue
        hits = _find(trade.keywords, text)
        if hits:
            quoted = ", ".join(f'"{h}"' for h in hits[:3])
            fit[key] = f"Scope mentions {quoted}: direct {trade.short} work."
        elif key in p.flags:
            fit[key] = f"The city record flags {trade.short} work on this job."
        elif "new_building" in p.flags:
            fit[key] = f"New construction: {trade.new_building_reason}."
    return fit


# Keep these uppercase when sentence-casing an ALL-CAPS city description.
# Wording is never changed; only capitalization is.
SCOPE_ACRONYMS = frozenset({
    "HVAC", "BBQ", "MEP", "CBC", "CBRC", "NFPA", "ADU", "RTU", "RTUS", "AHU", "AHUS",
    "VAV", "VRF", "TPO", "EPDM", "DDS", "LLC", "INC", "ADA", "IBC", "LED", "MUA",
    "MRI", "OSHA", "NEC", "IECC", "ASHRAE", "CMU", "EIFS", "PVC", "GSF", "BIDMC",
    "DFCI", "SPR", "SC", "PV", "EV", "FP", "DU", "DUS",
})
_ACRONYM_RE = re.compile(r"\b(" + "|".join(sorted(SCOPE_ACRONYMS, key=len, reverse=True)) + r")\b", re.I)
# Occupancy / construction codes and mixed letter-digit tokens (R-5, IIIA, A102, 3DU).
_CODE_RE = re.compile(
    r"\b(R[- ]?[0-9]+[A-Z]?|[IVX]{1,5}-?[A-B]|[A-Z]-?\d+[A-Z0-9]*|"
    r"\d+(?!(?:st|nd|rd|th)\b)[A-Z]{1,3})\b",
    re.I,
)


def sentence_case_scope(text: str) -> str:
    """Sentence-case ALL-CAPS text, keeping acronyms and codes uppercase."""
    lowered = text.lower()
    chars: list[str] = []
    cap_next = True
    for ch in lowered:
        if cap_next and ch.isalpha():
            chars.append(ch.upper())
            cap_next = False
        else:
            chars.append(ch)
            if ch in ".!?:":
                cap_next = True
    out = "".join(chars)
    out = _ACRONYM_RE.sub(lambda m: m.group(0).upper(), out)
    out = _CODE_RE.sub(lambda m: m.group(0).upper(), out)
    return out


def rule_scope(p: Permit, limit: int = 220) -> str:
    text = p.description or ""
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return f"{p.work_type or 'Permit'} (no description in the city record)."
    if text.isupper():
        text = sentence_case_scope(text)
    if len(text) > limit:
        text = text[: limit - 1].rsplit(" ", 1)[0] + "..."
    if p.work_type:
        parts = [sentence_case_scope(part) if part.isupper() else part for part in p.work_type.split(" / ")]
        work_type = " / ".join(parts)
    else:
        work_type = ""
    prefix = f"{work_type}: " if work_type else ""
    return prefix + text
