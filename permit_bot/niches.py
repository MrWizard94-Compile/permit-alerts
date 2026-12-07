"""High-precision rules for the niche feeds: solar, roofing and signage.

These three trades are sold as their own feeds, so a loose keyword hit is not
enough ("rooftop units" is HVAC work, "retail" alone is not a sign job). Each
rule below fires only on wording that actually describes that trade's work,
on a structured city field, or (roofing/signage) on a real new commercial
building. Every reason quotes words from the record or names the city field,
so nothing is invented.

Measured on 30 days of live Chicago and Boston data (Nov 7 - Dec 6, 2026);
see docs/NICHES.md for the counts and the false positives that shaped these rules.
"""

from __future__ import annotations

import re

from .models import Permit

NICHES = ("solar", "roofing", "signage")

# Default valuation floor per niche when a subscriber does not set one.
# Roof and sign jobs are smaller than full building jobs, so these feeds start lower (see docs/NICHES.md).
NICHE_DEFAULT_MIN = {"solar": 100_000, "roofing": 50_000, "signage": 25_000}

_NEG = re.compile(r"\b(no|not|without|excluding|except|under separate)\b[^.;]{0,30}$", re.I)


def _hits(rx: re.Pattern[str], text: str, limit: int = 3) -> list[str]:
    out: list[str] = []
    for m in rx.finditer(text):
        if _NEG.search(text[max(0, m.start() - 40):m.start()]):
            continue
        word = re.sub(r"\s+", " ", m.group(0).strip().lower())
        if word not in out:
            out.append(word)
        if len(out) >= limit:
            break
    return out


# A "new construction" permit that is only a slice of the job, or not a building at all.
NOT_A_BUILDING_RE = re.compile(
    r"\b((?:piles?|caissons?|foundations?|underground|excavation|shoring|superstructure|site work|mep)\b[^.;]{0,25}\bonly|"
    r"only\b[^.;]{0,15}\b(?:piles?|caissons?|foundations?|excavation|shoring)|parking lot|surface lot|fence|park\b|"
    r"landscap\w*|guardhouse|guard house|kiosk|canopy only)", re.I)
FINISHED_RE = re.compile(r"certificate of occupancy", re.I)


def _real_building(text: str) -> bool:
    return not NOT_A_BUILDING_RE.search(text)


def _quote(words: list[str]) -> str:
    return ", ".join(f'"{w}"' for w in words)


# ------------------------------------------------------------------ solar
SOLAR_RE = re.compile(
    r"\b(solar(?!\s+(?:shades?|screens?|films?|tint))|photovoltaic|pv (?:system|systems|modules?|arrays?|panels?|equipment)|"
    r"\d+(?:\.\d+)?\s?kw ?dc|net energy metering)\b", re.I)


SMALL_SOLAR_RE = re.compile(r"small-scale solar", re.I)
SOLAR_COMMERCIAL_RE = re.compile(r"\b(commercial|retail|office|warehouse|self[- ]storage|storage facility|school|church|hospital|industrial|"
                                 r"bank|hotel|occupancy group|group [abefms]-?\d?)\b", re.I)


def solar_fit(p: Permit, text: str) -> str | None:
    # Chicago's express "Small-Scale Solar PV" program is for house-sized systems; skip it unless the text says commercial.
    if SMALL_SOLAR_RE.search(p.work_type or "") and not SOLAR_COMMERCIAL_RE.search(p.description or ""):
        return None
    words = _hits(SOLAR_RE, text)
    if words:
        return f"Scope mentions {_quote(words)}: a solar PV job."
    if "solar" in p.flags:
        return "The city record files this as a solar PV permit."
    return None


# ---------------------------------------------------------------- roofing
ROOF_WORK_RE = re.compile(
    r"\b(re-?roof(?:ing)?|roof (?:replacement|recover|re-?cover|repairs?|covering|membrane|system|assembly|"
    r"framing|joists|structure|insulation|drains?)|replace(?:ment of)? (?:the |existing |all )?roof(?:s|ing)?|"
    r"new roof(?:s|ing)?(?!\s+(?:deck|top|terrace))|tear[- ]off|roofing|tpo|epdm|built[- ]up roof|modified bitumen|"
    r"green roof|roof membrane|(?:rubber|pvc|slate|shingle|flat) roof)\b", re.I)
# "Roofing" used as a business name or licence label, not as the work itself.
ROOF_FALSE_RE = re.compile(r"\broofing (?:company|contractor'?s?) (?:office|shop|warehouse|yard)\b", re.I)


def roofing_fit(p: Permit, text: str) -> str | None:
    clean = ROOF_FALSE_RE.sub(" ", text)
    words = [w for w in _hits(ROOF_WORK_RE, clean) if w != "roofing" or "license" not in clean]
    if not words and re.search(r"\broofing\b", clean) and "license" in clean:
        words = ["roofing"]  # Chicago reroof permits name the IL roofing licence; the work is still roofing
    if "roofing" in p.flags:
        said = f"; scope mentions {_quote(words)}" if words else ""
        return (f"Re-roof permit{said}. A roofer is usually already hired, so treat it as market intel: "
                "who is re-roofing which buildings, and an owner worth knowing.")
    if words:
        return f"Scope mentions {_quote(words)}: roof work inside a larger job, so the roofing sub may still be open."
    if "new_building" in p.flags and _real_building(clean):
        return "New construction: a new building needs a full roof system, and the roofing sub may still be open."
    return None


# ---------------------------------------------------------------- signage
SIGN_RE = re.compile(
    r"\b(signs?|signage|channel letters?|awnings?|marquee|pylon|monument sign|blade sign|billboard|"
    r"illuminated wall sign)\b", re.I)
# Signs that are safety hardware or plain wiring, not a sign-shop job.
SIGN_FALSE_RE = re.compile(r"\b(exit|egress|emergency|fire|safety|traffic|stop|street|parking|wayfinding exit)\s+signs?\b", re.I)
# A business is moving in or opening: it will need exterior signs.
TENANT_OPENING_RE = re.compile(
    r"\b(tenant (?:fit[- ]?out|fixt?out|build[- ]?out|improvements?|renovation|space)|(?:fit[- ]?out|build[- ]?out|buildout) (?:for|of)|"
    r"change of (?:use|occupancy)|change occupancy|white[- ]?box|storefronts?|new tenant|"
    r"(?:for|into|to) (?:a |an )?new (?:restaurant|store|retail|bank|cafe|coffee|bakery|clinic|medical|dental|showroom|"
    r"branch|location|dispensary|gym|fitness|salon|pharmacy|grocery|supermarket|candy|food|bar|shop)\w*|"
    r"new (?:restaurant|store|retail|bank|cafe|bakery|clinic|showroom|dispensary|gym|salon|pharmacy|grocery|supermarket)\w*)\b",
    re.I)
# Businesses that face the street and buy exterior signs (offices on high floors do not).
STOREFRONT_USE_RE = re.compile(
    r"\b(retail|restaurant|store|stores|cafe|coffee|bakery|bank|shop|salon|clinic|medical|dental|dentist|gym|fitness|"
    r"bar|showroom|pharmacy|grocery|supermarket|dispensary|food service|takeout|take-out|day ?care|dealership|"
    r"first[- ]floor|1st floor|ground[- ]floor|ground[- ]level|storefronts?|commercial space|commercial tenant)\b", re.I)
UPPER_FLOOR_RE = re.compile(r"\b(?:[3-9]|[1-9]\d)(?:st|nd|rd|th) floors?\b|\bfloors? \d+\s*(?:-|to|through|thru)\s*\d+|"
                            r"\blevels? (?:[3-9]|[1-9]\d)\b", re.I)
GROUND_RE = re.compile(r"\b(first[- ]floor|1st floor|ground[- ](?:floor|level)|storefronts?|single level|1-story)\b", re.I)
# Pure equipment swaps say nothing about a new tenant (Chicago express MEP permits, Boston trade permits).
EQUIPMENT_ONLY_TYPES = re.compile(r"(express permit program / (mechanical|electrical|plumbing|reroofing|masonry|"
                                  r"small-scale solar|elevator|communication)|^(electrical|plumbing|gas|fire|"
                                  r"electrical (low voltage|fire alarms|temporary service))( permit)?$|elevator)", re.I)


def signage_fit(p: Permit, text: str) -> str | None:
    clean = SIGN_FALSE_RE.sub(" ", text)
    signs = _hits(SIGN_RE, clean)
    if "signage" in p.flags:
        said = f"; scope mentions {_quote(signs)}" if signs else ""
        return (f"Sign permit{said}. A sign company is usually already hired, so treat it as market intel: "
                "which brands are re-signing, and who is installing.")
    if signs:
        return f"Scope mentions {_quote(signs)}: sign work is part of this job or will be filed separately."
    if EQUIPMENT_ONLY_TYPES.search(p.work_type or ""):
        return None
    uses = _hits(STOREFRONT_USE_RE, text, limit=2)
    if not uses or (UPPER_FLOOR_RE.search(text) and not GROUND_RE.search(text)):
        return None
    opening = _hits(TENANT_OPENING_RE, text, limit=1)
    if opening:
        return (f"Scope mentions {_quote(opening + [u for u in uses if u not in opening][:1])}: "
                "a business moving into street-facing space usually needs new exterior signs.")
    if "new_building" in p.flags and _real_building(text):
        return f"New construction with {_quote(uses)} space: new storefronts need exterior signs."
    return None


RULES = {"solar": solar_fit, "roofing": roofing_fit, "signage": signage_fit}


def niche_fit(p: Permit) -> dict[str, str]:
    """{niche: reason} for each niche feed this permit belongs in."""
    text = " ".join([p.description or "", p.work_type or "", p.use or ""])
    if FINISHED_RE.search(p.work_type or ""):
        return {}  # a certificate of occupancy means the work is already done: not a lead
    out: dict[str, str] = {}
    for key, rule in RULES.items():
        reason = rule(p, text)
        if reason:
            out[key] = reason
    return out
