"""Niche feeds (solar, roofing, signage) on REAL city records.

tests/fixtures/niche_records.json holds unedited rows pulled from the Chicago
(ydr8-5enu) and Boston (CKAN 6ddcd912-...) APIs on Dec 7, 2026. Each one is
either a true lead for a niche or a false positive the rules must reject.
"""

import json
from pathlib import Path

import pytest

from permit_bot.analyst import rules_analysis
from permit_bot.niches import NICHE_DEFAULT_MIN, niche_fit
from permit_bot.sources import normalize_boston, normalize_chicago
from permit_bot.stripe_billing import client_fields_from_session
from permit_bot.trades import resolve_trade, trade_fit

ROWS = json.loads((Path(__file__).parent / "fixtures" / "niche_records.json").read_text())


def permit(number: str):
    for row in ROWS["chicago"]:
        if row.get("permit_") == number:
            return normalize_chicago(row)
    for row in ROWS["boston"]:
        if row.get("permitnumber") == number:
            return normalize_boston(row)
    raise KeyError(number)


def qualifying_niches(number: str) -> set[str]:
    a = rules_analysis(permit(number))
    return {k for k in a.fit if k in {"solar", "roofing", "signage"}} if a.qualifies else set()


@pytest.mark.parametrize("number, expected", [
    # roofing: true leads
    ("B200518938", {"roofing"}),            # Chicago express re-roof, built-up roof, 20,000 sq ft
    ("101088183", {"roofing"}),             # Chicago roof framing / joist repair inside a larger job
    ("101083421", {"roofing"}),             # Chicago new 1-story carwash building
    ("SF1902181", {"roofing"}),             # Boston commercial EPDM roofing system
    # signage: true leads
    ("101088084", {"signage"}),             # Chicago sign permit, channel-letter hi-rise signage
    ("101084279", {"signage"}),             # Chicago first floor "new retail tenant space"
    ("ALT1895627", {"signage"}),            # Boston Dunkin -> McDonald's, "signage to be filed under a separate application"
    ("ALT1849298", {"signage"}),            # Boston "new tenant fit out" for a bakery
    # solar: true leads
    ("101084280", {"solar"}),              # Chicago 164 kW PV on a CPS school roof
    ("ALT1907235", {"solar"}),              # Boston commercial 350 kWDC rooftop array
    # false positives the rules must reject
    ("B200517900", set()),                  # rooftop packaged HVAC units are not roofing
    ("B200516158", set()),                  # masonry tuckpointing that mentions a parapet
    ("101087843", set()),                   # "underground MEP only" slice of a new stadium
    ("101084892", set()),                   # "new construction" of a parking lot
    ("101090983", set()),                   # office tenant build-out on the 25th floor (no storefront)
    ("101082716", set()),                   # site work for a parking lot
    ("101088798", set()),                   # IDF and UPS rooms on the 39th/40th floors
    ("ALT1903039", set()),                  # Boston "new roof deck" (carpentry, not roofing)
    ("COO1846377", set()),                  # certificate of occupancy: the work is already done
    ("COO1911270", set()),                  # sign certificate of occupancy: already done
    ("E1902446", set()),                    # "exit signs" in a garage are life-safety, not a sign job
    ("B200518530", set()),                  # Chicago small-scale (house-sized) solar program
    ("SF1919514", set()),                   # Boston 1-4 family roof: small residential, screened out
    ("ALT1810978", set()),                  # Boston solar on a 1-2 family dwelling: screened out
])
def test_niche_classification_on_real_records(number, expected):
    assert qualifying_niches(number) == expected


def test_reasons_quote_record_words_or_name_the_city_field():
    reroof = niche_fit(permit("B200518938"))["roofing"]
    assert reroof.startswith("Re-roof permit") and '"roof replacement"' in reroof
    assert "already hired" in reroof   # honest: a re-roof permit is usually an awarded job
    opening = niche_fit(permit("ALT1849298"))["signage"]
    assert '"change occupancy"' in opening and '"bakery"' in opening
    sign_permit = niche_fit(permit("101088084"))["signage"]
    assert sign_permit.startswith("Sign permit") and '"channel letter"' in sign_permit


def test_reasons_never_contain_facts_from_other_fields():
    for city, key in (("chicago", "permit_"), ("boston", "permitnumber")):
        for row in ROWS[city]:
            p = permit(row[key])
            for reason in niche_fit(p).values():
                assert p.permit_number not in reason
                assert "$" not in reason
                if p.address:
                    assert p.address not in reason


def test_structured_city_flags():
    assert "roofing" in permit("B200518938").flags      # Chicago work_type "Reroofing"
    assert "solar" in permit("ALT1907235").flags        # Boston worktype SOL
    assert "roofing" in permit("SF1902181").flags       # Boston worktype ROOF
    assert "single_family" in permit("SF1919514").flags  # Boston 1-4FAM


def test_trade_fit_uses_niche_rules_not_loose_keywords():
    fit = trade_fit(permit("B200517900"))   # "ROOFTOP PACKAGED UNIT" mentions roof but is HVAC work
    assert "hvac" in fit and "roofing" not in fit


def test_resolve_niche_trades():
    assert resolve_trade("Solar") == "solar"
    assert resolve_trade("Roofing contractor") == "roofing"
    assert resolve_trade("Sign shop") == "signage"


def test_checkout_niche_gets_niche_floor_unless_set():
    session = {"customer_details": {"email": "x@example.com"}, "custom_fields": [
        {"key": "city", "type": "dropdown", "dropdown": {"value": "boston"}},
        {"key": "trade", "type": "dropdown", "dropdown": {"value": "signage"}}]}
    assert client_fields_from_session(session)["min_valuation"] == NICHE_DEFAULT_MIN["signage"] == 25_000
    session["custom_fields"][1]["dropdown"]["value"] = "roofing"
    assert client_fields_from_session(session)["min_valuation"] == 50_000
    session["custom_fields"][1]["dropdown"]["value"] = "hvac"
    assert client_fields_from_session(session)["min_valuation"] == 100_000   # existing trades unchanged
    session["metadata"] = {"min_valuation": "150000"}
    session["custom_fields"][1]["dropdown"]["value"] = "roofing"
    assert client_fields_from_session(session)["min_valuation"] == 150_000   # explicit setting wins
