"""P1-06: report stage timings (Turnaround Times, Service Level) count Monday to Friday only."""
import inspect
import re
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from src.app.routers import reports
from src.app.service.business_days import (
    business_days_between,
    business_days_between_count_partial_day_as_full,
    business_seconds_between,
)

CHI = ZoneInfo("America/Chicago")
# December 2026: Fri 4, Sat 5, Sun 6, Mon 7, ... Fri 11, Sat 12, Sun 13, Mon 14.


def chi(d, h=0, m=0):
    return datetime(2026, 12, d, h, m, tzinfo=CHI)


@pytest.mark.parametrize("start,end,expected", [
    (chi(7, 9), chi(7, 17), 0),            # same day
    (chi(7, 9), chi(8, 9), 1),             # Mon -> Tue
    (chi(4, 17), chi(7, 9), 1),            # Fri -> Mon: the weekend isn't counted
    (chi(4, 9), chi(6, 9), 0),             # Fri -> Sun
    (chi(5, 9), chi(7, 9), 1),             # Sat -> Mon
    (chi(5, 9), chi(6, 20), 0),            # inside one weekend
    (chi(4), chi(11), 5),                  # Fri -> next Fri: one full week
    (chi(4), chi(14), 6),                  # Fri -> Mon a week later: across two weekends
    (chi(1), chi(31), 22),                 # Tue 1 -> Thu 31 Dec 2026
    (chi(8), chi(7), 0),                   # end before start
])
def test_business_days_between_leaves_out_weekends(start, end, expected):
    assert business_days_between(start, end) == expected


def test_business_days_between_matches_a_day_by_day_count_over_a_long_span():
    start = date(2026, 1, 1)
    for span in range(0, 400, 7):
        end = date.fromordinal(start.toordinal() + span + 3)
        slow = sum(1 for o in range(start.toordinal() + 1, end.toordinal() + 1) if date.fromordinal(o).weekday() < 5)
        assert business_days_between(start, end) == slow


def test_missing_dates_stay_missing():
    assert business_days_between(None, chi(7)) is None
    assert business_days_between(chi(7), None) is None
    assert business_days_between_count_partial_day_as_full(None, chi(7)) is None


def test_days_are_chicago_days_whatever_the_stored_timezone():
    # Fri 4 Dec 20:00 Chicago is Sat 02:00 UTC; Mon 7 Dec 09:00 Chicago is 15:00 UTC.
    fri_evening_utc = datetime(2026, 12, 5, 2, 0, tzinfo=timezone.utc)
    mon_morning_utc = datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc)
    assert business_days_between(fri_evening_utc, mon_morning_utc) == 1
    # Naive values are read as Chicago time, as elsewhere in the app.
    assert business_days_between(datetime(2026, 12, 4, 20), datetime(2026, 12, 7, 9)) == 1


def test_plain_dates_work_too():
    assert business_days_between(date(2026, 12, 4), date(2026, 12, 7)) == 1
    assert business_days_between(date(2026, 12, 4), chi(14, 10)) == 6


@pytest.mark.parametrize("start,end,expected", [
    (chi(4, 15), chi(7, 9), 1),            # Fri 15:00 -> Mon 09:00: 18 weekday hours
    (chi(7, 9), chi(7, 9, 5), 1),          # a few minutes on a weekday count as a day
    (chi(5, 9), chi(6, 18), 0),            # only weekend time
    (chi(7, 9), chi(9, 9), 2),             # exactly two weekdays
    (chi(7, 9), chi(9, 10), 3),            # just over two weekdays
    (chi(4, 9), chi(14, 9), 6),            # Fri -> Mon a week later: two weekends left out
    (chi(7, 9), chi(7, 8), 0),             # end before start
])
def test_partial_weekday_counts_as_a_full_day(start, end, expected):
    assert business_days_between_count_partial_day_as_full(start, end) == expected


def test_business_seconds_skip_saturday_and_sunday():
    assert business_seconds_between(chi(4, 15), chi(7, 9)) == 18 * 3600


def test_turnaround_times_counts_every_stage_in_working_days():
    source = inspect.getsource(reports.get_owner_turnaround_times_report)
    stages = ["predraft", "slabsmith", "revision", "sct", "final_prog", "cnc", "cut", "fab"]
    for stage in stages:
        assert re.search(rf"\b{stage}_days = business_days_between\(", source), stage
    assert re.search(r"\bdraft_days = business_days_between_count_partial_day_as_full\(", source)


def test_service_level_counts_cycle_and_stage_days_in_working_days():
    source = inspect.getsource(reports.get_owner_service_level_report)
    assert "cycle_day = business_days_between(template_completed_at, completion_date)" in source
    assert "days_since_template = business_days_between(template_completed_at, now_dt)" in source
    assert "days_in_stage = business_days_between(stage_anchor, now_dt)" in source
    # No calendar-day arithmetic left in the report.
    assert ".date()).days" not in source
