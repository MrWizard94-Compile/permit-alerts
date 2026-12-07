from datetime import datetime, timezone

from permit_bot.schedule import should_run


def utc(*a):
    return datetime(*a, tzinfo=timezone.utc)


def test_winter_est_runs_on_12_utc_not_11():
    assert not should_run(utc(2026, 12, 7, 11, 0), False)[0]     # 6:00 AM EST
    assert should_run(utc(2026, 12, 7, 12, 0), False)[0]         # 7:00 AM EST


def test_summer_edt_runs_on_11_utc_and_skips_12():
    assert should_run(utc(2026, 7, 6, 11, 0), False)[0]          # 7:00 AM EDT
    assert not should_run(utc(2026, 7, 6, 12, 0), True)[0]       # 8:00 AM, already ran


def test_late_trigger_still_runs_and_weekends_skip():
    assert should_run(utc(2026, 12, 7, 12, 47), False)[0]        # GitHub cron ran 47 min late
    assert not should_run(utc(2026, 12, 5, 12, 0), False)[0]     # Saturday
