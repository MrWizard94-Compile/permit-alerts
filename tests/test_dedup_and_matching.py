from permit_bot import db
from permit_bot.pipeline import mock_fetcher, run
from permit_bot.sources import SOURCES, normalize_and_filter
from permit_bot.mock_data import MOCK_ROWS
from conftest import Recorder

QUIET = dict(out=lambda s: None)


def test_seen_permits_are_not_reanalyzed(conn):
    permits = normalize_and_filter(SOURCES["nyc"], MOCK_ROWS["nyc"], 100_000)
    assert len(db.unseen(conn, permits)) == 3
    for p in permits:
        db.save_analyzed(conn, p, qualifies=True, scope="s", fit={}, analyzed_by="rules")
    assert db.unseen(conn, permits) == []


def test_second_run_sends_nothing_new(conn, settings):
    settings.send_empty_digest = False
    db.add_client(conn, name="A", email="a@example.com", cities="nyc", trades="hvac", channel="email")
    post = Recorder()
    first = run(conn, settings, mode="live", fetcher=mock_fetcher(), post=post, **QUIET)
    assert first["clients"]["1"]["shown"] == 2 and len(post.calls) == 1
    second = run(conn, settings, mode="live", fetcher=mock_fetcher(), post=post, **QUIET)
    assert second["clients"]["1"]["shown"] == 0 and len(post.calls) == 1  # no duplicate email


def test_failed_delivery_is_retried_next_run(conn, settings):
    db.add_client(conn, name="A", email="a@example.com", cities="nyc", trades="hvac", channel="email")
    bad = Recorder(status=500)
    s1 = run(conn, settings, mode="live", fetcher=mock_fetcher(), post=bad, **QUIET)
    assert s1["clients"]["1"]["sent"] is False and "error" in s1["clients"]["1"]
    good = Recorder()
    s2 = run(conn, settings, mode="live", fetcher=mock_fetcher(), post=good, **QUIET)
    assert s2["clients"]["1"]["shown"] == 2 and s2["clients"]["1"]["sent"] is True


def test_dry_run_records_no_deliveries(conn, settings):
    db.add_client(conn, name="A", email="a@example.com", cities="nyc", trades="hvac", channel="email")
    post = Recorder()
    run(conn, settings, mode="dry-run", fetcher=mock_fetcher(), post=post, **QUIET)
    assert post.calls == [] and db.delivered_keys(conn, 1) == set()
    live = run(conn, settings, mode="live", fetcher=mock_fetcher(), post=post, **QUIET)
    assert live["clients"]["1"]["shown"] == 2  # dry run did not "use up" the leads


def test_client_matching_by_city_trade_and_min(conn, settings):
    settings.send_empty_digest = False
    db.add_client(conn, name="NYC signage", email="s@example.com", cities="nyc", trades="signage", channel="email")
    db.add_client(conn, name="NYC HVAC big", email="h@example.com", cities="nyc", trades="hvac",
                  min_valuation=300_000, channel="email")
    db.add_client(conn, name="Chicago roofing", email="r@example.com", cities="chicago", trades="roofing", channel="email")
    db.add_client(conn, name="Paused", email="p@example.com", cities="nyc", trades="hvac", channel="email", status="paused")
    post = Recorder()
    s = run(conn, settings, mode="live", fetcher=mock_fetcher(), post=post, **QUIET)
    assert s["clients"]["1"]["shown"] == 1      # only the restaurant with a storefront sign
    assert s["clients"]["2"]["shown"] == 1      # $425k job only; $185k is under the client's $300k minimum
    assert s["clients"]["3"]["shown"] == 2      # rooftop RTUs (new building) + re-roof
    assert "4" not in s["clients"]              # paused clients get nothing
    texts = {c["json"]["to"][0]: c["json"]["text"] for c in post.calls}
    assert "MOCK-B01984509-I1" in texts["s@example.com"] and "MOCK-M01984211-I1" not in texts["s@example.com"]
    assert "MOCK-Q00000001-I1" not in "".join(texts.values())   # single-family never sent


def test_slack_client_gets_slack_message(conn, settings):
    db.add_client(conn, name="Slacker", email=None, cities="chicago", trades="hvac", channel="slack",
                  slack_webhook_url="https://hooks.slack.com/services/T000/B000/XXXX")
    post = Recorder()
    s = run(conn, settings, mode="live", fetcher=mock_fetcher(), post=post, **QUIET)
    assert s["clients"]["1"]["sent"] is True
    assert post.calls[0]["url"].startswith("https://hooks.slack.com/")
    assert "MOCK-100000001" in post.calls[0]["json"]["text"]
