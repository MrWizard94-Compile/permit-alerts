"""Seat zones: which part of a city a permit is in, for "exclusive trade seat" buyers.

Zone keys are the dropdown values on the $149 exclusive-seat Stripe payment link
(chinorth, chicentralwest, chisouth, chifarsouth, boscentral, bosdorroxmat, boswestsouth).

How a permit's zone is found (no guessing: if it can't be placed, the answer is None
and the permit is only held back from standard clients, see pipeline):
  Chicago  1) the city's own "community_area" field; 2) else the permit's lat/lon
           point-in-polygon against the city's community-area boundaries.
  Boston   lat/lon point-in-polygon against the city's neighborhood boundaries (BPDA).
           The permit's "city" (neighborhood) text is only a fallback when there is no
           lat/lon, because that text disagrees with the map for some records.
Boundaries are simplified copies of the official files (about 20 m tolerance):
  Chicago  data.cityofchicago.org igwz-8jzy   Boston  data.boston.gov bpda-neighborhood-boundaries
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent / "zones"

ZONE_CITY = {
    "chinorth": "chicago", "chicentralwest": "chicago", "chisouth": "chicago", "chifarsouth": "chicago",
    "boscentral": "boston", "bosdorroxmat": "boston", "boswestsouth": "boston",
}
ZONE_LABEL = {
    "chinorth": "Chicago: North and Northwest Sides",
    "chicentralwest": "Chicago: Loop/Central and West Side",
    "chisouth": "Chicago: South and Southwest Sides",
    "chifarsouth": "Chicago: Far Southeast and Far Southwest",
    "boscentral": "Boston: Downtown, Back Bay, South End, Charlestown, South and East Boston",
    "bosdorroxmat": "Boston: Dorchester, Roxbury, Mattapan, Mission Hill",
    "boswestsouth": "Boston: Allston-Brighton, JP, Roslindale, West Roxbury, Hyde Park",
}

# Chicago community areas grouped by the city's nine "sides" (same grouping as /workspace/permit-bot/seat/zones.json).
CHI_SIDES = {
    "chinorth": {1, 2, 3, 4, 5, 6, 7, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 76, 77},
    "chicentralwest": {8, 23, 24, 25, 26, 27, 28, 29, 30, 31, 32, 33},
    "chisouth": {34, 35, 36, 37, 38, 39, 40, 41, 42, 43, 56, 57, 58, 59, 60, 61, 62, 63, 64, 65, 66, 67, 68, 69},
    "chifarsouth": {44, 45, 46, 47, 48, 49, 50, 51, 52, 53, 54, 55, 70, 71, 72, 73, 74, 75},
}
CHI_AREA_ZONE = {n: z for z, ns in CHI_SIDES.items() for n in ns}

# Boston neighborhood (BPDA boundary names, lower case) -> zone.
BOS_NEIGHBORHOOD_ZONE = {}
for _z, _names in {
    "boscentral": ["downtown", "back bay", "beacon hill", "west end", "north end", "chinatown", "leather district",
                   "bay village", "south end", "fenway", "longwood", "charlestown", "south boston",
                   "south boston waterfront", "east boston"],
    "bosdorroxmat": ["dorchester", "roxbury", "mattapan", "mission hill"],
    "boswestsouth": ["allston", "brighton", "jamaica plain", "roslindale", "west roxbury", "hyde park"],
}.items():
    for _n in _names:
        BOS_NEIGHBORHOOD_ZONE[_n] = _z

# Text values of the Boston permit "city" field that name a zone directly. "boston" is too vague.
BOS_TEXT_ZONE = {
    "downtown/financial district": "boscentral", "financial district": "boscentral", "west end": "boscentral",
    "fenway": "boscentral", "boston/fenway/kenmore/audubo": "boscentral", "south end": "boscentral",
    "theater district": "boscentral", "charlestown": "boscentral", "south boston": "boscentral",
    "south boston/": "boscentral", "east boston": "boscentral",
    "dorchester": "bosdorroxmat", "dorchester/": "bosdorroxmat", "roxbury": "bosdorroxmat", "roxbury/": "bosdorroxmat",
    "mattapan": "bosdorroxmat", "mission hill": "bosdorroxmat",
    "allston": "boswestsouth", "brighton": "boswestsouth", "jamaica plain": "boswestsouth",
    "roslindale": "boswestsouth", "west roxbury": "boswestsouth", "hyde park": "boswestsouth",
}


@lru_cache(maxsize=4)
def _boundaries(city: str) -> list[dict[str, Any]]:
    return json.loads((HERE / f"{city}_boundaries.json").read_text())


def _in_ring(x: float, y: float, ring: list) -> bool:
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def locate(city: str, lon: float, lat: float) -> Any:
    """Name/number of the boundary polygon containing the point, or None."""
    for feat in _boundaries(city):
        for poly in feat["polygons"]:
            if _in_ring(lon, lat, poly[0]) and not any(_in_ring(lon, lat, h) for h in poly[1:]):
                return feat["name"]
    return None


def _float(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and f != 0 else None


def _coords(raw: dict[str, Any], source: str) -> tuple[float, float] | None:
    if source == "chicago":
        lat, lon = _float(raw.get("latitude")), _float(raw.get("longitude"))
    else:
        lat, lon = _float(raw.get("y_latitude")), _float(raw.get("x_longitude"))
    if lat is None or lon is None:
        loc = raw.get("location")
        if isinstance(loc, dict):
            lat, lon = _float(loc.get("latitude")), _float(loc.get("longitude"))
    if lat is None or lon is None:
        return None
    return lon, lat


def zone_of_permit(permit: Any) -> str | None:
    """Zone key for a Permit, or None when the permit can't be placed (or the city has no zones)."""
    source = getattr(permit, "source", None)
    raw = getattr(permit, "raw", None) or {}
    if source == "chicago":
        try:
            area = int(str(raw.get("community_area") or "").strip())
        except ValueError:
            area = None
        if area in CHI_AREA_ZONE:
            return CHI_AREA_ZONE[area]
        c = _coords(raw, "chicago")
        if c:
            found = locate("chicago", *c)
            if found is not None:
                return CHI_AREA_ZONE.get(int(found))
        return None
    if source == "boston":
        c = _coords(raw, "boston")
        if c:
            name = locate("boston", *c)
            if name is not None:
                return BOS_NEIGHBORHOOD_ZONE.get(str(name).strip().lower())
        text = str(raw.get("city") or "").strip().lower()
        return BOS_TEXT_ZONE.get(text)
    return None


def resolve_zone(value: str | None) -> str | None:
    v = (value or "").strip().lower()
    return v if v in ZONE_CITY else None
