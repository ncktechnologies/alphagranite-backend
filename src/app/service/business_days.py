"""Working-day (Monday to Friday) day counts for report stage timings (PMVP P1-06).

Reports count how long a FAB spent in a stage. Saturdays and Sundays are left out, so a
FAB that reaches a stage on Friday and leaves it on Monday has spent 1 day there, not 3.
Days are America/Chicago calendar days, matching the rest of the app.
"""
from __future__ import annotations

import math
from datetime import date, datetime, time, timedelta
from typing import Optional, Union

from src.app.utils.helpers import to_app_tz

DateLike = Union[date, datetime]
_DAY_SECONDS = 24 * 60 * 60


def _local_naive(value: DateLike) -> datetime:
    """Chicago wall-clock time without tzinfo; a plain date is read as midnight."""
    if isinstance(value, datetime):
        return to_app_tz(value).replace(tzinfo=None)
    return datetime.combine(value, time.min)


def _is_weekday(day: date) -> bool:
    return day.weekday() < 5


def business_days_between(start: Optional[DateLike], end: Optional[DateLike]) -> Optional[int]:
    """Weekdays from start's day to end's day, like a calendar day count with weekends left out.

    Counts the weekdays in (start day, end day]: the same day is 0, Monday to Tuesday is 1,
    Friday to Monday is 1, Saturday to Monday is 1, Friday to Sunday is 0. None if either is
    missing; 0 if end is before start.
    """
    if start is None or end is None:
        return None
    start_day = _local_naive(start).date()
    end_day = _local_naive(end).date()
    days = (end_day - start_day).days
    if days <= 0:
        return 0
    full_weeks, remainder = divmod(days, 7)
    # Every 7 consecutive days hold 5 weekdays; check the leftover days one by one.
    extra = sum(1 for offset in range(1, remainder + 1) if _is_weekday(start_day + timedelta(days=offset)))
    return full_weeks * 5 + extra


def business_seconds_between(start: DateLike, end: DateLike) -> float:
    """Seconds from start to end that fall on Monday to Friday (Chicago wall-clock time)."""
    start_local, end_local = _local_naive(start), _local_naive(end)
    if end_local <= start_local:
        return 0.0
    total = 0.0
    cursor = start_local
    while cursor < end_local:
        next_midnight = datetime.combine(cursor.date() + timedelta(days=1), time.min)
        segment_end = min(next_midnight, end_local)
        if _is_weekday(cursor.date()):
            total += (segment_end - cursor).total_seconds()
        cursor = segment_end
    return total


def business_days_between_count_partial_day_as_full(
    start: Optional[DateLike], end: Optional[DateLike]
) -> Optional[int]:
    """Weekday time from start to end in days, where any part of a day counts as a full day.

    Friday 15:00 to Monday 09:00 is 18 weekday hours, so 1 day. Time on Saturday and Sunday
    doesn't count, so Saturday to Sunday is 0. None if either is missing.
    """
    if start is None or end is None:
        return None
    seconds = business_seconds_between(start, end)
    if seconds <= 0:
        return 0
    return math.ceil(seconds / _DAY_SECONDS)
