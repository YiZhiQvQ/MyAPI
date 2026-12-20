"""Small timezone-aware helpers (fixed UTC offset, Python 3.8 compatible).

The company operates in Asia/Shanghai (UTC+8, no DST), so a fixed offset is
both correct and dependency-free on Python 3.8.
"""

from __future__ import annotations

import time
from datetime import date, datetime, timedelta, timezone
from typing import Iterator, Tuple


def now_ts() -> int:
    return int(time.time())


def _tz(offset_hours: int) -> timezone:
    return timezone(timedelta(hours=offset_hours))


def parse_date(value: str) -> date:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    text = str(value).strip()
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        raise ValueError("日期格式应为 YYYY-MM-DD")


def format_date(value: date) -> str:
    return value.strftime("%Y-%m-%d")


def date_to_start_ts(day: date, offset_hours: int = 8) -> int:
    """Unix seconds for local 00:00:00 of `day`."""
    dt = datetime(day.year, day.month, day.day, tzinfo=timezone.utc) - timedelta(hours=offset_hours)
    return int(dt.timestamp())


def date_to_end_exclusive_ts(day: date, offset_hours: int = 8) -> int:
    return date_to_start_ts(day + timedelta(days=1), offset_hours)


def ts_to_date(ts: int, offset_hours: int = 8) -> date:
    return (datetime.fromtimestamp(int(ts), tz=timezone.utc) + timedelta(hours=offset_hours)).date()


def ts_to_local_datetime(ts: int, offset_hours: int = 8) -> datetime:
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).astimezone(_tz(offset_hours))


def local_hour(ts: int, offset_hours: int = 8) -> int:
    return ts_to_local_datetime(ts, offset_hours).hour


def local_weekday(ts: int, offset_hours: int = 8) -> int:
    """ISO weekday: Monday=1 ... Sunday=7."""
    return ts_to_local_datetime(ts, offset_hours).isoweekday()


def iter_days(start: date, end: date) -> Iterator[date]:
    day = start
    while day <= end:
        yield day
        day += timedelta(days=1)


def add_days(day: date, days: int) -> date:
    return day + timedelta(days=days)


def period_start_ts(ts: int, period: str, offset_hours: int = 8) -> int:
    """Start of the local day / ISO week / month containing ts. 0 for 'never'."""
    period = (period or "day").lower()
    if period == "never":
        return 0
    local = ts_to_local_datetime(ts, offset_hours)
    if period == "week":
        day = local.date() - timedelta(days=local.isoweekday() - 1)
        return date_to_start_ts(day, offset_hours)
    if period == "month":
        return date_to_start_ts(date(local.year, local.month, 1), offset_hours)
    return date_to_start_ts(local.date(), offset_hours)


def next_period_start_ts(ts: int, period: str, offset_hours: int = 8) -> int:
    """Start of the next local period after ts. 0 for 'never'."""
    period = (period or "day").lower()
    if period == "never":
        return 0
    local = ts_to_local_datetime(ts, offset_hours)
    if period == "week":
        day = local.date() - timedelta(days=local.isoweekday() - 1) + timedelta(days=7)
        return date_to_start_ts(day, offset_hours)
    if period == "month":
        if local.month == 12:
            day = date(local.year + 1, 1, 1)
        else:
            day = date(local.year, local.month + 1, 1)
        return date_to_start_ts(day, offset_hours)
    return date_to_start_ts(local.date() + timedelta(days=1), offset_hours)


def today_bounds(offset_hours: int = 8, now: int = 0) -> Tuple[int, int]:
    """Return [today 00:00, tomorrow 00:00) in local time."""
    ts = int(now) if now else now_ts()
    start = period_start_ts(ts, "day", offset_hours)
    return start, start + 86400


def format_local(ts: int, offset_hours: int = 8, fmt: str = "%Y-%m-%d %H:%M") -> str:
    return ts_to_local_datetime(ts, offset_hours).strftime(fmt)

