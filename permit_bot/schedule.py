"""7:00 AM America/New_York weekday guard (GitHub cron is UTC and can run late).

The workflow fires at 11:00 and 12:00 UTC. Exactly one of those is 7 AM in
New York (EDT in summer, EST in winter); the other is 6 AM or 8 AM. We run on
the first trigger that is at/after 7 AM local on a weekday, and skip if a
scheduled live run already finished today. Late triggers still run.
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")


def ny_now(now: datetime | None = None) -> datetime:
    return (now or datetime.now(tz=NY)).astimezone(NY)


def should_run(now: datetime, already_ran_today: bool, *, hour: int = 7) -> tuple[bool, str]:
    local = ny_now(now)
    if local.weekday() >= 5:
        return False, f"weekend in New York ({local:%a %H:%M %Z})"
    if local.hour < hour:
        return False, f"too early: {local:%H:%M %Z} is before {hour}:00 New York time"
    if already_ran_today:
        return False, f"already ran today ({local:%Y-%m-%d})"
    return True, f"OK to run ({local:%a %Y-%m-%d %H:%M %Z})"
