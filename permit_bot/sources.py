"""Pluggable registry of city permit data sources.

Adding a city = add one Source(...) entry with a normalizer that maps the
city's raw JSON record into a Permit. Every source below was verified with
live API calls on 2026-12-07 (field names checked against /api/views/<id>.json).

Rules honored:
* NYC (w9ak-ipjd): the server-side filter uses ONLY the indexed filing_date.
  initial_cost is a *text* column, so the >= $100k test is done locally.
* Chicago (ydr8-5enu): reported_cost (number) and issue_date server-side.
* Any source whose cost column is text (NYC, Los Angeles, Boston) is filtered
  locally; numeric cost columns are filtered server-side to keep pages small.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Callable

from .http_client import FetchError, get_json
from .models import Permit

log = logging.getLogger(__name__)

JUNK_VALUES = {"", "N/A", "NA", "NONE", "NOT APPLICABLE", "UNKNOWN", "NULL", "-", ".", "TBD", "0"}


# ----------------------------------------------------------------- helpers
def clean(value: Any) -> str:
    if value is None:
        return ""
    text = re.sub(r"\s+", " ", str(value)).strip()
    return "" if text.upper() in JUNK_VALUES else text


def name_or_none(value: Any) -> str:
    """A contact/owner name, ignoring placeholders such as 'N/A' or 'PR'."""
    text = clean(value)
    return text if len(text) > 2 else ""


def parse_money(value: Any) -> float | None:
    if value is None:
        return None
    text = str(value).replace("$", "").replace(",", "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def ymd(value: Any) -> str | None:
    text = clean(value)
    return text[:10] if len(text) >= 10 else None


def join_address(*parts: str) -> str | None:
    street = " ".join(p for p in (clean(x) for x in parts) if p)
    return street or None


def safe_link(row: dict[str, Any]) -> str | None:
    link = row.get("link")
    url = link.get("url") if isinstance(link, dict) else None
    return url if isinstance(url, str) and url.startswith("https://") else None


def yes(value: Any) -> bool:
    return clean(value).upper() in {"YES", "Y", "TRUE"}


# --------------------------------------------------------------- normalizers
def normalize_nyc(row: dict[str, Any]) -> Permit | None:
    number = clean(row.get("job_filing_number"))
    if not number:
        return None
    street = join_address(row.get("house_no"), row.get("street_name"))
    address = None
    if street:
        tail = ", ".join(p for p in [clean(row.get("borough")), ("NY " + clean(row.get("postcode"))).strip()] if p)
        address = f"{street}, {tail}" if tail else street  # NOTE: 'postcode' is the site ZIP; 'zip' is the applicant's
    contacts = []
    owner = name_or_none(row.get("owner_s_business_name"))
    if owner:
        contacts.append(f"{owner} (Owner)")
    applicant = name_or_none(row.get("applicant_business_name"))
    if not applicant:
        applicant = " ".join(p for p in [clean(row.get("applicant_first_name")), clean(row.get("applicant_last_name"))] if p)
    if applicant:
        title = clean(row.get("applicant_professional_title"))
        contacts.append(f"{applicant} (Applicant{', ' + title if title else ''})")
    flags = set()
    if yes(row.get("mechanical_systems_work_type_")) or yes(row.get("boiler_equipment_work_type_")):
        flags.add("hvac")
    if yes(row.get("sign")):
        flags.add("signage")
    if yes(row.get("solar_work_type_")):
        flags.update({"electrical", "roofing"})
    if yes(row.get("green_roof_work_type_")):
        flags.add("roofing")
    job_type = clean(row.get("job_type"))
    if "new building" in job_type.lower():
        flags.add("new_building")
    if "alteration co" in job_type.lower() or "alt-co" in job_type.lower():
        flags.add("fitout")
    building_type = clean(row.get("building_type"))
    if building_type.lower() == "1 family":
        flags.add("single_family")
    units = clean(row.get("proposed_dwelling_units")) or clean(row.get("existing_dwelling_units"))
    return Permit(
        source="nyc", city="New York City", permit_number=number, address=address,
        valuation=parse_money(row.get("initial_cost")),
        contact="; ".join(contacts) or None,
        event_date=ymd(row.get("filing_date")), date_kind="Filed",
        description=clean(row.get("job_description")), work_type=job_type,
        use=f"Building type: {building_type}" if building_type else "",
        dwelling_units=units, link=None, flags=flags, raw=row,
    )



# Chicago labels many interior jobs "PERMIT - NEW CONSTRUCTION" (for example a
# bank-branch build-out). Only treat the record as a new building when the work
# description actually describes one. Same patterns as the live sample builder.
REAL_NEW_CONSTRUCTION_RE = re.compile(
    r"\b(erect|new construction|new building|new \d+[- ]?story|"
    r"new (one|two|three|four|five|six)[- ]story|"
    r"proposed new|ground[- ]up|new \d+[- ]?sf|new [\d,]+ ?sf|"
    r"new .{0,25}(hospital|building|warehouse|facility))\b",
    re.I,
)


def is_real_new_construction(description: str) -> bool:
    """True when the work description itself says this is a new building."""
    return bool(REAL_NEW_CONSTRUCTION_RE.search(description or ""))


CHICAGO_CONTACT_PRIORITY = ("GENERAL CONTRACTOR", "OWNER", "CONTRACTOR", "ARCHITECT")
TRADE_CONTRACTOR_WORDS = {
    "hvac": ("VENTILATION", "REFRIGERATION", "HVAC", "HEATING", "MECHANICAL"),
    "electrical": ("ELECTRIC",),
    "signage": ("SIGN",),
    "roofing": ("ROOF",),
}


def trade_of_contractor(role: str) -> str | None:
    role = role.upper()
    for trade, words in TRADE_CONTRACTOR_WORDS.items():
        if any(w in role for w in words):
            return trade
    return None


def normalize_chicago(row: dict[str, Any]) -> Permit | None:
    number = clean(row.get("permit_")) or clean(row.get("id"))
    if not number:
        return None
    street = join_address(row.get("street_number"), row.get("street_direction"), row.get("street_name"))
    contacts: list[tuple[int, int, str, str]] = []
    for i in range(1, 16):
        name = name_or_none(row.get(f"contact_{i}_name"))
        if not name:
            continue
        ctype = clean(row.get(f"contact_{i}_type")).upper()
        rank = next((n for n, key in enumerate(CHICAGO_CONTACT_PRIORITY) if key in ctype), len(CHICAGO_CONTACT_PRIORITY))
        label = ctype.split("-")[-1].strip().title() if ctype else "Contact"
        contacts.append((rank, i, name, label))
    contacts.sort()
    chosen, seen = [], set()
    for _, _, name, label in contacts:
        if name.upper() in seen:
            continue
        seen.add(name.upper())
        chosen.append(f"{name} ({label})")
        if len(chosen) == 2:
            break
    trade_contacts: dict[str, str] = {}
    for i in range(1, 16):
        ctype = clean(row.get(f"contact_{i}_type")).upper()
        name = name_or_none(row.get(f"contact_{i}_name"))
        trade = trade_of_contractor(ctype) if ctype.startswith("CONTRACTOR") else None
        if trade and name:
            trade_contacts.setdefault(trade, name)
    permit_type = clean(row.get("permit_type"))
    description = clean(row.get("work_description"))
    flags = set()
    if "NEW CONSTRUCTION" in permit_type.upper() and is_real_new_construction(description):
        flags.add("new_building")
    if "SIGNS" in permit_type.upper():
        flags.add("signage")
    if "ELECTRIC" in permit_type.upper():
        flags.add("electrical")
    chicago_work = clean(row.get("work_type")).upper()
    if chicago_work == "REROOFING":
        flags.add("roofing")
    if "SOLAR" in chicago_work:
        flags.add("solar")
    return Permit(
        source="chicago", city="Chicago", permit_number=number,
        address=f"{street}, Chicago, IL" if street else None,
        valuation=parse_money(row.get("reported_cost")),
        contact="; ".join(chosen) or None,
        event_date=ymd(row.get("issue_date")), date_kind="Issued",
        description=description,
        work_type=" / ".join(p for p in [permit_type.replace("PERMIT - ", "").replace("PERMIT – ", ""), clean(row.get("work_type"))] if p),
        use="", dwelling_units="", link=None, trade_contacts=trade_contacts, flags=flags, raw=row,
    )


def normalize_seattle(row: dict[str, Any]) -> Permit | None:
    number = clean(row.get("permitnum"))
    if not number:
        return None
    street = clean(row.get("originaladdress1"))
    zipcode = clean(row.get("originalzip"))
    permit_class = clean(row.get("permitclass"))
    type_mapped = clean(row.get("permittypemapped"))
    flags = set()
    if permit_class.lower().startswith("single family"):
        flags.add("single_family")
    if type_mapped.lower() == "roof":
        flags.add("roofing")
    if clean(row.get("permittypedesc")).lower() == "new":
        flags.add("new_building")
    link = safe_link(row)
    contractor = name_or_none(row.get("contractorcompanyname"))
    return Permit(
        source="seattle", city="Seattle", permit_number=number,
        address=f"{street}, Seattle, WA {zipcode}".strip() if street else None,
        valuation=parse_money(row.get("estprojectcost")),
        contact=f"{contractor} (Contractor)" if contractor else None,
        event_date=ymd(row.get("issueddate")), date_kind="Issued",
        description=clean(row.get("description")),
        work_type=" / ".join(p for p in [type_mapped, clean(row.get("permittypedesc"))] if p),
        use=f"Class: {permit_class}" if permit_class else "",
        dwelling_units=clean(row.get("housingunits")), link=link, flags=flags, raw=row,
    )


def normalize_los_angeles(row: dict[str, Any]) -> Permit | None:
    number = clean(row.get("permit_nbr"))
    if not number:
        return None
    street = clean(row.get("primary_address"))
    use = clean(row.get("use_desc"))
    permit_type = clean(row.get("permit_type"))
    sub_type = clean(row.get("permit_sub_type"))
    flags = set()
    if "single family" in use.lower() or "accessory dwelling" in use.lower() or sub_type.lower() == "1 or 2 family dwelling":
        flags.add("single_family")
    if permit_type.lower() == "bldg-new":
        flags.add("new_building")
    for word, flag in (("hvac", "hvac"), ("electrical", "electrical"), ("sign", "signage")):
        if word in permit_type.lower():
            flags.add(flag)
    if yes(row.get("solar")):
        flags.add("electrical")
    return Permit(
        source="los_angeles", city="Los Angeles", permit_number=number,
        address=f"{street}, Los Angeles, CA {clean(row.get('zip_code'))}".strip() if street else None,
        valuation=parse_money(row.get("valuation")),
        contact=None,  # this dataset publishes no contractor/owner contact fields
        event_date=ymd(row.get("issue_date")), date_kind="Issued",
        description=clean(row.get("work_desc")),
        work_type=" / ".join(p for p in [permit_type, sub_type] if p),
        use=f"Use: {use}" if use else "",
        dwelling_units=clean(row.get("du_changed")), link=None, flags=flags, raw=row,
    )


def normalize_austin(row: dict[str, Any]) -> Permit | None:
    number = clean(row.get("permit_number"))
    if not number:
        return None
    street = clean(row.get("original_address1")) or clean(row.get("permit_location"))
    permit_class = clean(row.get("permit_class"))
    flags = set()
    if clean(row.get("permit_class_mapped")).lower() == "residential" and re.match(r"R-\s*10[12]\b", permit_class):
        flags.add("single_family")  # R-101 single-family house / R-102 secondary unit
    if (parse_money(row.get("mechanical_valuation")) or 0) > 0 or clean(row.get("permittype")) == "MP":
        flags.add("hvac")
    if (parse_money(row.get("electrical_valuation")) or 0) > 0 or clean(row.get("permittype")) == "EP":
        flags.add("electrical")
    if clean(row.get("work_class")).lower() == "new":
        flags.add("new_building")
    company = name_or_none(row.get("contractor_company_name")) or name_or_none(row.get("applicant_org"))
    trade = clean(row.get("contractor_trade"))
    phone = clean(row.get("contractor_phone"))
    contact = None
    if company:
        contact = f"{company} ({trade or 'Contractor'})" + (f", {phone}" if phone else "")
    link = safe_link(row)
    austin_trade = trade_of_contractor(trade) if trade else None
    return Permit(
        trade_contacts={austin_trade: company} if austin_trade and company else {},
        source="austin", city="Austin", permit_number=number,
        address=f"{street}, Austin, TX {clean(row.get('original_zip'))}".strip() if street else None,
        valuation=parse_money(row.get("total_job_valuation")),
        contact=contact,
        event_date=ymd(row.get("issue_date")), date_kind="Issued",
        description=clean(row.get("description")),
        work_type=" / ".join(p for p in [clean(row.get("permit_type_desc")), clean(row.get("work_class"))] if p),
        use=f"Class: {permit_class}" if permit_class else "",
        dwelling_units=clean(row.get("housing_units")), link=link, flags=flags, raw=row,
    )


def normalize_boston(row: dict[str, Any]) -> Permit | None:
    number = clean(row.get("permitnumber"))
    if not number:
        return None
    street = clean(row.get("address"))
    occupancy = clean(row.get("occupancytype"))
    flags = set()
    if re.fullmatch(r"1-\dFAM", occupancy.upper()):
        flags.add("single_family")  # Boston's 1-2, 1-3, 1-4 and 1-7 family codes: small residential, not commercial
    worktype = clean(row.get("worktype"))
    if worktype.upper() in {"ERECT", "NEWCON"}:
        flags.add("new_building")
    if "SIGN" in worktype.upper():
        flags.add("signage")
    if worktype.upper() == "ROOF":
        flags.add("roofing")
    if worktype.upper() == "SOL":
        flags.add("solar")
    if worktype.upper() in {"INTREN", "INTEXT"}:
        flags.add("fitout")
    desc = " - ".join(p for p in [clean(row.get("description")), clean(row.get("comments"))] if p)
    applicant = name_or_none(row.get("applicant"))
    return Permit(
        source="boston", city="Boston", permit_number=number,
        address=f"{street}, {clean(row.get('city')) or 'Boston'}, MA {clean(row.get('zip'))}".strip() if street else None,
        valuation=parse_money(row.get("declared_valuation")),
        contact=f"{applicant} (Applicant)" if applicant else None,
        event_date=ymd(row.get("issued_date")), date_kind="Issued",
        description=desc, work_type=clean(row.get("permittypedescr")),
        use=f"Occupancy: {occupancy}" if occupancy else "",
        dwelling_units="", link=None, flags=flags, raw=row,
    )


# ------------------------------------------------------------------ registry
@dataclass(frozen=True)
class Source:
    key: str
    label: str
    kind: str                     # "socrata" or "ckan_sql"
    url: str                      # resource endpoint (or CKAN base)
    dataset_id: str
    date_field: str
    cost_field: str
    cost_is_numeric: bool         # numeric -> filter server-side; text -> locally
    normalizer: Callable[[dict[str, Any]], Permit | None]
    portal_url: str
    notes: str = ""
    page_size: int = 1000


SOURCES: dict[str, Source] = {
    s.key: s
    for s in [
        Source("nyc", "New York City", "socrata", "https://data.cityofnewyork.us/resource/w9ak-ipjd.json",
               "w9ak-ipjd", "filing_date", "initial_cost", False, normalize_nyc,
               "https://data.cityofnewyork.us/d/w9ak-ipjd",
               "DOB NOW: Build - Job Application Filings. Date = filing date."),
        Source("chicago", "Chicago", "socrata", "https://data.cityofchicago.org/resource/ydr8-5enu.json",
               "ydr8-5enu", "issue_date", "reported_cost", True, normalize_chicago,
               "https://data.cityofchicago.org/d/ydr8-5enu", "Building Permits. Date = issue date."),
        Source("los_angeles", "Los Angeles", "socrata", "https://data.lacity.org/resource/pi9x-tg5x.json",
               "pi9x-tg5x", "issue_date", "valuation", False, normalize_los_angeles,
               "https://data.lacity.org/d/pi9x-tg5x",
               "LADBS Building Permits Issued 2020-Present. Updated about weekly; no contact fields."),
        Source("seattle", "Seattle", "socrata", "https://data.seattle.gov/resource/76t5-zqzr.json",
               "76t5-zqzr", "issueddate", "estprojectcost", True, normalize_seattle,
               "https://data.seattle.gov/d/76t5-zqzr", "SDCI Building Permits. Date = issued date."),
        Source("austin", "Austin", "socrata", "https://data.austintexas.gov/resource/3syk-w9eu.json",
               "3syk-w9eu", "issue_date", "total_job_valuation", True, normalize_austin,
               "https://data.austintexas.gov/d/3syk-w9eu", "Issued Construction Permits. Has contractor phone."),
        Source("boston", "Boston", "ckan_sql", "https://data.boston.gov/api/3/action/datastore_search_sql",
               "6ddcd912-32a0-43df-9908-63574f8c7e77", "issued_date", "declared_valuation", False, normalize_boston,
               "https://data.boston.gov/dataset/approved-building-permits",
               "Approved Building Permits (CKAN, not Socrata). Valuation is text like '$45,219.30'."),
    ]
}

CITY_ALIASES = {
    "nyc": "nyc", "new york": "nyc", "new york city": "nyc", "ny": "nyc", "manhattan": "nyc",
    "chicago": "chicago", "chi": "chicago",
    "la": "los_angeles", "los angeles": "los_angeles", "los_angeles": "los_angeles",
    "seattle": "seattle", "austin": "austin", "boston": "boston",
}


def resolve_city(value: str) -> str | None:
    key = re.sub(r"[^a-z_ ]", "", (value or "").strip().lower())
    return CITY_ALIASES.get(key) or (key if key in SOURCES else None)


# ------------------------------------------------------------------- fetching
def _cutoff(since: date) -> str:
    return since.strftime("%Y-%m-%dT00:00:00")


def fetch_raw(source: Source, since: date, min_valuation: int, *, settings: Any, session: Any = None,
              sleep: Callable[[float], None] | None = None) -> list[dict[str, Any]]:
    """Return raw records filed/issued on or after `since`. Raises FetchError."""
    headers = {"Accept": "application/json", "User-Agent": settings.user_agent}
    kwargs: dict[str, Any] = dict(headers=headers, timeout=settings.http_timeout, attempts=settings.http_attempts,
                                  backoff=settings.http_backoff, session=session)
    if sleep is not None:
        kwargs["sleep"] = sleep
    rows: list[dict[str, Any]] = []
    offset = 0
    while True:
        if source.kind == "socrata":
            if settings.socrata_app_token:
                headers["X-App-Token"] = settings.socrata_app_token
            where = f"{source.date_field} >= '{_cutoff(since)}'"
            if source.cost_is_numeric:
                where += f" AND {source.cost_field} >= {int(min_valuation)}"
            params = {"$where": where, "$order": ":id", "$limit": source.page_size, "$offset": offset}
            page = get_json(source.url, params, **kwargs)
            if not isinstance(page, list):
                raise FetchError(f"{source.key}: unexpected response shape")
        elif source.kind == "ckan_sql":
            sql = (f'SELECT * FROM "{source.dataset_id}" WHERE {source.date_field} >= \'{since.isoformat()}\' '
                   f"ORDER BY _id LIMIT {source.page_size} OFFSET {offset}")
            data = get_json(source.url, {"sql": sql}, **kwargs)
            if not isinstance(data, dict) or not data.get("success"):
                raise FetchError(f"{source.key}: CKAN query failed")
            page = data["result"]["records"]
        else:  # pragma: no cover
            raise FetchError(f"unknown source kind {source.kind}")
        rows.extend(page)
        offset += len(page)
        if len(page) < source.page_size or len(rows) >= settings.max_rows_per_source:
            break
    return rows


def normalize_and_filter(source: Source, rows: list[dict[str, Any]], min_valuation: int) -> list[Permit]:
    """Normalize, then keep only records whose verified valuation >= min (done locally for every source)."""
    out: dict[str, Permit] = {}
    for row in rows:
        try:
            permit = source.normalizer(row)
        except Exception as exc:  # one malformed record must not sink the city
            log.warning("%s: skipped malformed record (%s)", source.key, exc)
            continue
        if permit is None or permit.valuation is None or permit.valuation < min_valuation:
            continue
        out[permit.key] = permit  # dedupe within the batch
    return list(out.values())


def fetch_permits(source: Source, *, lookback_days: int, min_valuation: int, settings: Any, session: Any = None,
                  today: date | None = None, sleep: Callable[[float], None] | None = None) -> tuple[list[Permit], int]:
    since = (today or date.today()) - timedelta(days=lookback_days)
    rows = fetch_raw(source, since, min_valuation, settings=settings, session=session, sleep=sleep)
    return normalize_and_filter(source, rows, min_valuation), len(rows)
