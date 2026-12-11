"""Human-like timing: randomized delays, prospect-local business hours, weekday-only sends."""
from __future__ import annotations

import random
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def lead_tz(name: str | None, default: str) -> ZoneInfo:
    for candidate in (name, default):
        if candidate:
            try:
                return ZoneInfo(candidate)
            except (ZoneInfoNotFoundError, ValueError):
                continue
    return ZoneInfo("UTC")


def _to_naive_utc(dt: datetime) -> datetime:
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def _aware_utc(naive_utc: datetime) -> datetime:
    return naive_utc.replace(tzinfo=timezone.utc)


def in_business_hours(local: datetime, hours: tuple[int, int]) -> bool:
    return local.weekday() < 5 and hours[0] <= local.hour < hours[1]


def next_window_start(local: datetime, hours: tuple[int, int]) -> datetime:
    """Earliest business-hours moment >= local."""
    if in_business_hours(local, hours):
        return local
    d = local.date()
    if local.hour >= hours[1] or local.weekday() >= 5:
        d += timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    start = datetime.combine(d, time(hours[0]), tzinfo=local.tzinfo)
    return max(start, local) if start.date() == local.date() and local.hour < hours[0] else start


def schedule_reply(now_utc: datetime, tz: ZoneInfo, delay_minutes: tuple[int, int], hours: tuple[int, int],
                   rng: random.Random | None = None) -> datetime:
    """now + random delay; if that lands outside the prospect's business hours, move to the next
    window opening + 5-45 min jitter. Returns naive UTC."""
    rng = rng or random.Random()
    target = _aware_utc(now_utc) + timedelta(minutes=rng.randint(*delay_minutes))
    local = target.astimezone(tz)
    if not in_business_hours(local, hours):
        local = next_window_start(local, hours) + timedelta(minutes=rng.randint(5, 45))
    return _to_naive_utc(local)


def schedule_on_date(d: date, tz: ZoneInfo, hours: tuple[int, int], rng: random.Random | None = None) -> datetime:
    """A random business-hours moment on date d (rolled forward past weekends). Returns naive UTC."""
    rng = rng or random.Random()
    while d.weekday() >= 5:
        d += timedelta(days=1)
    span = max(1, (hours[1] - hours[0]) * 60 - 90)
    local = datetime.combine(d, time(hours[0]), tzinfo=tz) + timedelta(minutes=30 + rng.randint(0, span))
    return _to_naive_utc(local)


def parse_date(s: str | None) -> date | None:
    if not s:
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


def add_business_days(d: date, n: int) -> date:
    while n > 0:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
    return d
