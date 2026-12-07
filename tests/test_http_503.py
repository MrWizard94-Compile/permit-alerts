from datetime import date

import pytest
import requests

from permit_bot.http_client import FetchError, get_json
from permit_bot.pipeline import run
from permit_bot.sources import SOURCES, fetch_permits
from permit_bot import db
from conftest import FakeResponse, FakeSession

MAINT = FakeResponse(503, text='{"message":"Service unavailable","errorCode":"service-unavailable"}')


def test_retries_503_then_succeeds():
    session = FakeSession(MAINT, MAINT, FakeResponse(200, [{"a": 1}]))
    sleeps = []
    assert get_json("https://x", attempts=4, backoff=1, session=session, sleep=sleeps.append) == [{"a": 1}]
    assert len(session.calls) == 3
    assert sleeps == [1, 2]  # exponential backoff


def test_gives_up_with_fetch_error_not_crash():
    session = FakeSession(MAINT)
    with pytest.raises(FetchError, match="503"):
        get_json("https://x", attempts=3, backoff=0, session=session, sleep=lambda s: None)
    assert len(session.calls) == 3


def test_timeout_is_retried():
    session = FakeSession(requests.exceptions.ReadTimeout("slow"), FakeResponse(200, []))
    assert get_json("https://x", attempts=2, backoff=0, session=session, sleep=lambda s: None) == []


def test_400_is_not_retried():
    session = FakeSession(FakeResponse(400, text="bad column"))
    with pytest.raises(FetchError, match="400"):
        get_json("https://x", attempts=4, backoff=0, session=session, sleep=lambda s: None)
    assert len(session.calls) == 1


def test_retry_after_header_respected():
    session = FakeSession(FakeResponse(429, headers={"Retry-After": "7"}), FakeResponse(200, []))
    sleeps = []
    get_json("https://x", attempts=2, backoff=1, session=session, sleep=sleeps.append)
    assert sleeps == [7.0]


def test_nyc_query_filters_server_side_only_on_filing_date(settings):
    session = FakeSession(FakeResponse(200, []))
    fetch_permits(SOURCES["nyc"], lookback_days=2, min_valuation=100_000, settings=settings, session=session,
                  today=date(2026, 12, 7))
    params = session.calls[0]["params"]
    assert params["$where"] == "filing_date >= '2026-12-05T00:00:00'"
    assert "initial_cost" not in params["$where"]
    assert session.calls[0]["headers"]["User-Agent"].startswith("WPAI-PermitAlerts")


def test_chicago_query_uses_reported_cost_and_issue_date(settings):
    session = FakeSession(FakeResponse(200, []))
    fetch_permits(SOURCES["chicago"], lookback_days=1, min_valuation=100_000, settings=settings, session=session,
                  today=date(2026, 12, 7))
    assert session.calls[0]["params"]["$where"] == "issue_date >= '2026-12-06T00:00:00' AND reported_cost >= 100000"


def test_pagination_reads_all_pages(settings):
    src = SOURCES["chicago"]
    page = [{"permit_": f"P{i}", "reported_cost": "200000", "issue_date": "2026-12-06T00:00:00"} for i in range(src.page_size)]
    session = FakeSession(FakeResponse(200, page), FakeResponse(200, [{"permit_": "last", "reported_cost": "300000"}]))
    permits, raw = fetch_permits(src, lookback_days=1, min_valuation=100_000, settings=settings, session=session,
                                 today=date(2026, 12, 7))
    assert raw == src.page_size + 1 and len(permits) == src.page_size + 1
    assert session.calls[1]["params"]["$offset"] == src.page_size


def test_one_city_down_does_not_kill_run(conn, settings):
    from permit_bot.pipeline import mock_fetcher
    good = mock_fetcher()

    def fetcher(source, lookback, minv):
        if source.key == "nyc":
            raise FetchError("HTTP 503: Service unavailable")
        return good(source, lookback, minv)

    db.add_client(conn, name="Chi HVAC", email="a@example.com", cities="chicago", trades="hvac", channel="email")
    db.add_client(conn, name="NYC HVAC", email="b@example.com", cities="nyc", trades="hvac", channel="email")
    from conftest import Recorder
    post = Recorder()
    summary = run(conn, settings, mode="live", fetcher=fetcher, post=post, out=lambda s: None)
    assert summary["sources"]["nyc"]["ok"] is False
    assert summary["sources"]["chicago"]["ok"] is True
    assert summary["clients"]["1"]["sent"] is True and summary["clients"]["1"]["shown"] == 1
    # NYC client still gets a (empty) digest that explains the outage
    nyc_mail = [c for c in post.calls if c["json"]["to"] == ["b@example.com"]][0]
    assert "feed was unavailable" in nyc_mail["json"]["text"]
