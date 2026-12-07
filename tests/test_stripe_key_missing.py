"""A live run with no Stripe key must say so clearly, still finish cleanly, and send nothing."""
from permit_bot import pipeline


def test_live_run_without_stripe_key_logs_and_sends_nothing(conn, settings):
    settings.stripe_secret_key = ""
    lines, posts = [], []
    summary = pipeline.run(conn, settings, mode="live", fetcher=lambda *a, **k: ([], 0),
                           out=lines.append, post=lambda *a, **k: posts.append(a))
    assert any("STRIPE_SECRET_KEY is not set" in line and "billing sync skipped" in line for line in lines)
    assert summary["ok"] and not summary["errors"]
    assert posts == []          # no clients, so no email or Slack calls


def test_dry_run_does_not_nag_about_stripe_key(conn, settings):
    settings.stripe_secret_key = ""
    lines = []
    pipeline.run(conn, settings, mode="dry-run", fetcher=lambda *a, **k: ([], 0), out=lines.append,
                 post=lambda *a, **k: None)
    assert not any("STRIPE_SECRET_KEY" in line for line in lines)
