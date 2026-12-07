"""One-time permit report on REAL city records.

tests/fixtures/report_records.json holds unedited rows pulled from the Boston (CKAN 6ddcd912-...) and
Chicago (ydr8-5enu) APIs on Dec 7, 2026: every record behind the Boston HVAC and Chicago roofing reports
plus certificates of occupancy, sub-floor and out-of-window rows the report must drop.
"""

import csv
import io
import json
import statistics
from datetime import date, datetime
from pathlib import Path

import pytest

from conftest import Recorder
from permit_bot.report import (CSV_COLUMNS, ReportError, build_report, contact_names, floor_for, resolve_choice, to_csv,
                               write_files)
from permit_bot.report_render import RenderOptions, subject, to_html, to_markdown, to_text
from permit_bot.sources import parse_money

FIX = json.loads((Path(__file__).parent / "fixtures" / "report_records.json").read_text())
TODAY = date(2026, 12, 7)


def report(settings, city, trade, rows=None, today=TODAY, **kw):
    saved = FIX[city]
    return build_report(settings, city, trade, rows=saved["rows"] if rows is None else rows, today=today,
                        fetched_at=datetime.fromisoformat(saved["fetched_at"]), **kw)


def csv_rows(rep, **kw):
    return list(csv.DictReader(io.StringIO(to_csv(rep, **kw))))


OPTS = RenderOptions(business_name="WPAI Permit Alerts", business_address="22 Maple Drive, Painted Post, NY 14870")


def test_floors_follow_the_digest():
    assert [floor_for(t) for t in ("hvac", "electrical", "fitout", "roofing", "signage")] == [100_000] * 3 + [50_000, 25_000]


@pytest.mark.parametrize("city, trade", [("plumbing", "hvac"), ("nyc", "hvac"), ("boston", "plumbing"), ("boston", "solar"), ("", "hvac")])
def test_unsupported_choices_are_refused(city, trade):
    with pytest.raises(ReportError):
        resolve_choice(city, trade)


def test_choice_accepts_the_checkout_dropdown_values():
    assert resolve_choice("boston", "hvac") == ("boston", "hvac")
    assert resolve_choice("Chicago", "fitout") == ("chicago", "fitout")


def test_boston_hvac_counts_and_funnel(settings):
    rep = report(settings, "boston", "hvac")
    assert len(rep.items) == 29
    f = rep.funnel
    assert f["matched"] == 29
    assert f["dropped_certificates_of_occupancy"] == 3
    assert f["records_in_window_over_floor"] == (f["dropped_certificates_of_occupancy"] + f["dropped_residential_or_small"]
                                                 + f["commercial_not_this_trade"] + f["matched"])
    assert str(rep.data_through) == "2026-12-02"           # the saved rows end before today: the report says so
    assert "newest Boston permit" in to_text(rep, OPTS) and "Dec 2, 2026" in to_text(rep, OPTS)
    assert "5 days before the end of the window" in to_text(rep, OPTS)


def test_csv_facts_are_copied_from_the_city_record(settings):
    rep = report(settings, "boston", "hvac")
    raw = {r["permitnumber"]: r for r in FIX["boston"]["rows"]}
    rows = csv_rows(rep)
    assert len(rows) == 29
    for r in rows:
        src = raw[r["permit_number"]]                     # every reported permit exists in the city data
        assert float(r["valuation_usd"]) == parse_money(src["declared_valuation"])
        assert r["address"].startswith(src["address"])
        assert r["date"] == src["issued_date"][:10]
        assert r["contact"] == f"{src['applicant']} (Applicant)"
        assert float(r["valuation_usd"]) >= 100_000
        assert "2026-11-08" <= r["date"] <= "2026-12-07"
        assert "certificate of occupancy" not in r["permit_type"].lower()
    assert list(rows[0].keys()) == CSV_COLUMNS
    vals = [float(r["valuation_usd"]) for r in rows]
    assert vals == sorted(vals, reverse=True)


def test_summary_numbers_are_computed_from_the_same_records(settings):
    rep = report(settings, "boston", "hvac")
    vals = [float(r["valuation_usd"]) for r in csv_rows(rep)]
    s = rep.stats
    assert s["count"] == len(vals) == 29
    assert s["total"] == pytest.approx(sum(vals)) and s["largest"] == max(vals) and s["median"] == statistics.median(vals)
    assert sum(c for _, _, c in s["weeks"]) == 29                # every permit is in exactly one week
    text = to_text(rep, OPTS)
    assert f"${s['total']:,.0f}" in text and f"${s['median']:,.0f}" in text
    assert "29 commercial HVAC permits" in text


def test_window_is_exact(settings):
    rep = report(settings, "boston", "hvac", today=date(2026, 11, 20))
    dates = [r["date"] for r in csv_rows(rep)]
    assert dates and max(dates) <= "2026-11-20" and min(dates) >= "2026-10-22"
    assert len(dates) < 29


def test_chicago_roofing_uses_the_50k_floor(settings):
    rep = report(settings, "chicago", "roofing")
    assert rep.floor == 50_000 and len(rep.items) == 21
    assert all(float(r["valuation_usd"]) >= 50_000 for r in csv_rows(rep))
    assert all(i.permit.city == "Chicago" for i in rep.items)


def test_thin_month_says_so_and_zero_month_is_honest(settings):
    few = report(settings, "boston", "hvac", rows=FIX["boston"]["rows"][:0] + [r for r in FIX["boston"]["rows"]][:3])
    text = to_text(few, OPTS)
    if few.items:
        assert "thin period" in text and "not padding" in text.replace("nothing below is padding", "not padding")
    none = report(settings, "boston", "hvac", rows=[])
    assert len(none.items) == 0
    t = to_text(none, OPTS)
    assert "passed our filters" in t and "we will not pad the list" in t
    assert to_csv(none).strip() == ",".join(CSV_COLUMNS)           # header only, no invented rows
    assert subject(none).startswith("Your Boston HVAC permit report: 0 permits")
    assert none.data_through is None and "no dated records" in t


def test_every_report_ends_with_the_digest_offer_and_ai_disclosure(settings):
    rep = report(settings, "boston", "hvac")
    for body in (to_text(rep, OPTS), to_markdown(rep, OPTS), to_html(rep, OPTS)):
        assert "https://buy.stripe.com/28E3cwdlc4u34Hxcct6oo00" in body
        assert "$79/month" in body
        assert "WPAI uses AI to help collect, filter and summarize" in body
        assert "automated rules" in body and "copied exactly" in body
        assert "gmail" not in body.lower() and "bulkley" not in body.lower()
    assert to_text(rep, OPTS).rstrip().splitlines()[-1].startswith("WPAI Permit Alerts - 22 Maple")
    assert "Choose Boston and HVAC / Mechanical at checkout" in to_text(rep, OPTS)


def test_html_escapes_record_text(settings):
    rep = report(settings, "boston", "hvac")
    rep.items[0].permit.contact = "<script>alert(1)</script> & Co (Applicant)"
    h = to_html(rep, OPTS)
    assert "<script>alert" not in h and "&lt;script&gt;" in h


def test_csv_blocks_spreadsheet_formulas(settings):
    rep = report(settings, "boston", "hvac")
    rep.items[0].permit.contact = "=HYPERLINK(\"http://x\")"
    rep.items[1].permit.address = "-5 Main St"
    rows = csv_rows(rep)
    assert rows[0]["contact"].startswith("'=") and rows[1]["address"].startswith("'-5")


def test_ai_notes_never_change_permit_facts(settings, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    settings.llm_provider = "openai"
    reply = {"results": [{"id": "p1", "single_family_only": False, "scope": "Replaces air handlers.", "fit": {"hvac": "AHU work."}}]}
    post = Recorder(data={"choices": [{"message": {"content": json.dumps(reply)}}], "usage": {"prompt_tokens": 10, "completion_tokens": 5}})
    ai = report(settings, "boston", "hvac", post=post)
    plain_settings = settings
    plain_settings.llm_provider = "none"
    plain = report(plain_settings, "boston", "hvac")
    assert ai.ai_assisted and "an AI model" in to_text(ai, OPTS)
    assert not plain.ai_assisted
    # The model may add or remove a trade fit, but it can never change a permit fact.
    facts = lambda rep: {i.permit.permit_number: (i.permit.valuation, i.permit.address, i.permit.contact, i.permit.event_date)
                         for i in rep.items}
    a, b = facts(ai), facts(plain)
    common = set(a) & set(b)
    assert len(common) >= 28 and all(a[k] == b[k] for k in common)
    raw = {r["permitnumber"] for r in FIX["boston"]["rows"]}
    assert set(a) <= raw                                            # nothing outside the city data


def test_contact_names_strip_roles():
    assert contact_names("ACME INC (General Contractor); JANE DOE (Owner)") == ["ACME INC", "JANE DOE"]
    assert contact_names(None) == []


def test_write_files(settings, tmp_path):
    rep = report(settings, "chicago", "roofing")
    files = write_files(rep, tmp_path, OPTS, rows=rep.rows)
    assert {k: v.name for k, v in files.items()}["csv"] == "chicago-roofing-2026-12-07.csv"
    meta = json.loads(files["json"].read_text())
    assert meta["permit_numbers"] == [i.permit.permit_number for i in rep.items] and meta["floor_usd"] == 50_000
    assert files["csv"].read_bytes().startswith(b"\xef\xbb\xbf")       # opens cleanly in Excel
    assert len(json.loads(files["raw"].read_text())["all_records_returned"]) == len(FIX["chicago"]["rows"])
