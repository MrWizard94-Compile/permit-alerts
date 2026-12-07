"""Quality screens against real Chicago and Boston records from the live sample snapshot.

Fixtures are copied from samples/work_live raw API files. No permit facts are invented.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from permit_bot.analyst import rules_analysis
from permit_bot.sources import is_real_new_construction, normalize_boston, normalize_chicago
from permit_bot.trades import is_single_family_only, rule_scope, trade_fit

FIXTURES = json.loads((Path(__file__).parent / "fixtures" / "live_quality_records.json").read_text())


def chicago(number: str):
    return normalize_chicago(FIXTURES["chicago"][number])


def boston(number: str):
    return normalize_boston(FIXTURES["boston"][number])


def live(number: str):
    if number in FIXTURES["boston"]:
        return boston(number)
    return chicago(number)


# ---------------------------------------------------------------------------
# 1) Chicago "PERMIT - NEW CONSTRUCTION" is classified from the description
# ---------------------------------------------------------------------------
def test_chicago_bank_branch_is_not_labeled_new_building():
    p = chicago("101081616")
    assert "NEW CONSTRUCTION" in p.work_type.upper()
    assert "bank branch" in p.description.lower()
    assert "interior alteration" in p.description.lower()
    assert "new_building" not in p.flags
    assert not is_real_new_construction(p.description)
    fit = trade_fit(p)
    assert "fitout" in fit and not fit["fitout"].startswith("New construction:")
    assert "hvac" not in fit and "electrical" not in fit
    assert rules_analysis(p).qualifies  # commercial bank branch is kept


def test_chicago_new_construction_type_without_real_new_words_is_not_flagged():
    for number in ("101083963", "101089503", "101087071"):
        p = chicago(number)
        assert "NEW CONSTRUCTION" in p.work_type.upper()
        assert "new_building" not in p.flags, number
        assert not is_real_new_construction(p.description), number


def test_chicago_description_that_actually_says_new_building_is_flagged():
    erect = chicago("101077733")
    assert "ERECT" in erect.description.upper()
    assert "new_building" in erect.flags
    written = chicago("101086748")
    assert "NEW CONSTRUCTION" in written.description.upper()
    assert "new_building" in written.flags


def test_mixed_use_five_story_matches_electrical_by_keywords_not_inference():
    p = chicago("101083963")
    assert "new_building" not in p.flags
    fit = trade_fit(p)
    assert "electrical" in fit and not fit["electrical"].startswith("New construction:")
    assert "electrical" in fit["electrical"].lower()
    assert "hvac" not in fit
    assert "fitout" not in fit
    assert not is_single_family_only(p)  # ground-floor retail keeps this mixed-use job


# ---------------------------------------------------------------------------
# 2) Stricter residential screen
# ---------------------------------------------------------------------------
def test_townhouses_and_small_residential_buildings_are_dropped():
    dropped = {
        "ERT1330379": "townhouse",          # Boston: 7 townhouse units
        "ERT1864208": "3 family",           # Boston: new 3-family dwelling
        "101089480": "three-unit",          # Chicago: 3-story three-unit apartment
        "101077733": "3 du",                # Chicago: new 3-unit, occupancy R-5
        "101086748": "dwelling-unit",       # Chicago: 3 dwelling-unit residential
        "101090718": "residence",           # Chicago: 2-unit residence
        "B200516780": "residential unit",   # Chicago: 1 residential unit remodel
        "101084336": "occupancy is r5",     # Chicago: house addition / porch, R-5
    }
    for number, hint in dropped.items():
        p = live(number)
        assert hint in (p.description + " " + p.use).lower(), (number, p.description[:120])
        assert is_single_family_only(p), number
        assert not rules_analysis(p).qualifies, number


def test_kitchen_and_bath_remodels_are_dropped():
    for number in ("SF1920187", "SF1923058", "SF1923143"):
        p = boston(number)
        text = p.description.lower()
        assert "kitchen" in text or "bathroom" in text or "bath" in text
        assert is_single_family_only(p), number
        assert not rules_analysis(p).qualifies, number


def test_commercial_and_mixed_use_with_real_commercial_space_are_kept():
    kept = {
        "101090535": "restaurant",   # Chicago: restaurant to food pantry; "kitchen" present
        "101090330": "retail",       # Chicago: first-floor retail suite
        "101087498": "bbq restaurant",
        "101083963": "retail",       # Chicago: 16 dwelling units + ground-floor retail
        "ERT1875998": "hospital",    # Boston: new cancer hospital (occupancy Mixed)
        "SF1920798": "mri",          # Boston: MRI replacement + HVAC
        "E1920886": "tenant",        # Boston: tenant fit-out
        "ALT1900891": "emergency",   # Boston: emergency department gut reno
    }
    for number, hint in kept.items():
        p = live(number)
        assert hint in p.description.lower(), (number, p.description[:120])
        assert not is_single_family_only(p), number
        assert rules_analysis(p).qualifies, number


def test_structured_commercial_kitchen_or_bath_alone_is_not_dropped():
    # City occupancy is Comm; kitchen/bathroom words alone must not drop the lead.
    kitchens = boston("PL1922151")
    assert kitchens.use.lower().startswith("occupancy: comm")
    assert "kitchen" in kitchens.description.lower()
    assert not is_single_family_only(kitchens)
    assert rules_analysis(kitchens).qualifies
    assert "fitout" in trade_fit(kitchens)

    baths = boston("SF1921942")
    assert baths.use.lower().startswith("occupancy: comm")
    assert "bathroom" in baths.description.lower()
    assert not is_single_family_only(baths)
    assert rules_analysis(baths).qualifies
    assert "fitout" in trade_fit(baths)


def test_rooftop_hvac_units_are_not_treated_as_residential():
    # "TWO UNITS ON ROOFTOP" / "ROOFTOP PACKAGED UNIT" are mechanical units, not dwellings.
    p = chicago("B200521483")
    assert "two units on rooftop" in p.description.lower()
    assert "rooftop packaged unit" in p.description.lower()
    assert "0 residential unit(s)" in p.description.lower()
    assert not is_single_family_only(p)
    assert rules_analysis(p).qualifies
    assert "hvac" in trade_fit(p)


# ---------------------------------------------------------------------------
# 3) Readable rule-based scope (sentence case, acronyms kept)
# ---------------------------------------------------------------------------
def test_rule_scope_sentence_cases_all_caps_and_keeps_acronyms():
    p = chicago("101087498")
    assert p.description.isupper()
    scope = rule_scope(p)
    assert "HVAC" in scope and "BBQ" in scope
    assert "hvac" not in scope and "bbq" not in scope
    assert "4th floor" in scope and "4TH" not in scope
    # Wording is unchanged; only capitalization differs from the raw description.
    raw_words = re.findall(r"[A-Za-z0-9]+", p.description.lower())
    scope_words = re.findall(r"[A-Za-z0-9]+", scope.lower())
    for word in raw_words:
        assert word in scope_words


def test_rule_scope_does_not_rewrite_mixed_case_boston_text():
    p = boston("SF1920798")
    assert "MRI" in p.description and not p.description.isupper()
    scope = rule_scope(p)
    assert "MRI" in scope
    assert "replace MRI machine" in scope


def test_rule_scope_sentence_cases_all_caps_work_type_and_ordinals():
    p = chicago("B200516780")
    assert "EXPRESS PERMIT PROGRAM" in p.work_type
    scope = rule_scope(p)
    assert scope.startswith("Express permit program")
    assert "EXPRESS PERMIT PROGRAM" not in scope
