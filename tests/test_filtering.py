from permit_bot.models import NOT_LISTED
from permit_bot.sources import SOURCES, normalize_and_filter, normalize_nyc, parse_money
from permit_bot.trades import is_single_family_only, trade_fit
from permit_bot.analyst import rules_analysis
from permit_bot.mock_data import MOCK_ROWS


def test_parse_money_handles_text_costs():
    assert parse_money("$1,234,567.50") == 1234567.5
    assert parse_money("100000") == 100000
    assert parse_money("") is None and parse_money(None) is None and parse_money("n/a") is None


def test_nyc_local_valuation_filter_and_text_cost():
    permits = normalize_and_filter(SOURCES["nyc"], MOCK_ROWS["nyc"], 100_000)
    numbers = {p.permit_number for p in permits}
    assert "MOCK-X00000002-I1" not in numbers          # $40,000 filtered out locally
    assert "MOCK-B01984509-I1" in numbers              # "$185,000" text parsed
    assert all(p.valuation >= 100_000 for p in permits)


def test_missing_cost_is_excluded_not_guessed():
    rows = [{"job_filing_number": "X1", "initial_cost": None, "filing_date": "2026-12-01T00:00:00.000"}]
    assert normalize_and_filter(SOURCES["nyc"], rows, 100_000) == []


def test_nyc_uses_site_postcode_not_applicant_zip():
    p = normalize_nyc(MOCK_ROWS["nyc"][0])
    assert p.address.endswith("NY 10118")
    assert "07030" not in p.address


def test_placeholder_contacts_are_not_listed():
    p = normalize_nyc(MOCK_ROWS["nyc"][1])   # owner "PR" placeholder, no applicant
    assert p.contact is None


def test_single_family_dropped_but_mixed_use_kept():
    nyc = {p.permit_number: p for p in normalize_and_filter(SOURCES["nyc"], MOCK_ROWS["nyc"], 100_000)}
    assert is_single_family_only(nyc["MOCK-Q00000001-I1"])
    assert not rules_analysis(nyc["MOCK-Q00000001-I1"]).qualifies
    chi = normalize_and_filter(SOURCES["chicago"], MOCK_ROWS["chicago"], 100_000)
    mixed = next(p for p in chi if p.permit_number == "MOCK-100000001")
    assert not is_single_family_only(mixed)


def test_trade_fit_quotes_record_words():
    p = normalize_nyc(MOCK_ROWS["nyc"][0])
    fit = trade_fit(p)
    assert {"hvac", "electrical", "fitout"} <= set(fit)
    assert "ductwork" in fit["hvac"]
    assert "signage" not in fit


def test_chicago_prefers_general_contractor_contact():
    chi = {p.permit_number: p for p in normalize_and_filter(SOURCES["chicago"], MOCK_ROWS["chicago"], 100_000)}
    assert chi["MOCK-100000001"].contact.startswith("MOCK BUILDERS INC (General Contractor)")


def test_every_source_normalizer_tolerates_empty_record():
    for src in SOURCES.values():
        assert src.normalizer({}) is None


def test_not_listed_constant():
    assert NOT_LISTED == "not listed"


def test_structured_duplex_flag_dropped_even_with_dwelling_units_wording():
    from permit_bot.sources import normalize_seattle
    p = normalize_seattle({"permitnum": "1-CN", "permitclass": "Single Family/Duplex", "estprojectcost": "700000",
                           "issueddate": "2026-12-03T00:00:00.000", "originaladdress1": "1 TEST ST",
                           "description": "Establish use as housing for two stacked dwelling units. Construct new two-family dwelling."})
    assert is_single_family_only(p)


def test_structured_flag_overridden_by_commercial_words():
    from permit_bot.sources import normalize_seattle
    p = normalize_seattle({"permitnum": "2-CN", "permitclass": "Single Family/Duplex", "estprojectcost": "300000",
                           "issueddate": "2026-12-03T00:00:00.000", "originaladdress1": "2 TEST ST",
                           "description": "Change of use from house to medical office with new retail frontage."})
    assert not is_single_family_only(p)


def test_negated_trade_words_do_not_count():
    from permit_bot.models import Permit
    p = Permit(source="boston", city="Boston", permit_number="SF1", address="1 A St", valuation=489000, contact=None,
               event_date="2026-12-02", date_kind="Issued", work_type="Short Form Bldg Permit",
               description="13th Floor interior office renovations. No Mechanical, plumbing or FP work.")
    assert "hvac" not in trade_fit(p) and "fitout" in trade_fit(p)
    p.description = "Modifications to the lighting, lighting controls, convenience power, mechanical power."
    assert "hvac" not in trade_fit(p) and "electrical" in trade_fit(p)
    p.description = "New rooftop units and ductwork; no structural work."
    assert "hvac" in trade_fit(p)


def test_chicago_trade_contractor_already_listed_is_flagged():
    from permit_bot.sources import normalize_chicago
    from permit_bot.render import DigestItem, fit_text
    p = normalize_chicago({"permit_": "1", "reported_cost": "600000", "street_number": "412", "street_direction": "N",
                           "street_name": "WELLS ST", "work_description": "Interior alterations, mechanical",
                           "contact_1_type": "CONTRACTOR-GENERAL CONTRACTOR", "contact_1_name": "GC INC",
                           "contact_2_type": "CONTRACTOR-VENTILATION", "contact_2_name": "VENT CO"})
    assert p.trade_contacts == {"hvac": "VENT CO"}
    assert "already lists VENT CO (HVAC)" in fit_text(DigestItem(p, "s", {"hvac": "why"}), ["hvac"])
    assert "already lists" not in fit_text(DigestItem(p, "s", {"fitout": "why"}), ["fitout"])


def test_certificate_of_occupancy_is_not_a_lead():
    """Boston certificates of occupancy are real city records already in the niche fixtures.

    The work is finished, so they must not appear in any trade digest (same rule as roofing/signage).
    A "change of occupancy" (a live job, not a COO) must still qualify.
    """
    import json
    from pathlib import Path
    from permit_bot.analyst import rules_analysis
    from permit_bot.sources import normalize_boston
    from permit_bot.trades import is_finished_work

    rows = json.loads((Path(__file__).parent / "fixtures" / "niche_records.json").read_text())["boston"]
    by_number = {r["permitnumber"]: r for r in rows}

    coo_hospital = normalize_boston(by_number["COO1846377"])  # $9.2M mixed-use, would otherwise fit HVAC/electrical/fit-out
    coo_sign = normalize_boston(by_number["COO1911270"])      # sign certificate of occupancy
    assert coo_hospital.work_type == "Certificate of Occupancy" and coo_sign.work_type == "Certificate of Occupancy"
    assert is_finished_work(coo_hospital) and is_finished_work(coo_sign)
    for p in (coo_hospital, coo_sign):
        a = rules_analysis(p)
        assert a.qualifies is False and a.fit == {}

    # Change of occupancy / tenant opening is not a certificate of occupancy (ALT1849298, bakery fit-out).
    change = normalize_boston(by_number["ALT1849298"])
    assert change.description.startswith("Change Occupancy - New Tenant Fit out for an Angelina's NY Bakery")
    assert not is_finished_work(change)
    a = rules_analysis(change)
    assert a.qualifies and "signage" in a.fit
