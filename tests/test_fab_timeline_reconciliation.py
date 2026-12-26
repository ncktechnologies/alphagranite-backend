"""M2 reconciliation: the Time in Stage figures of a FAB equal what the Turnaround Times
report gives for the same FAB, and both equal the fixture's hand-counted days."""
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.app.database import get_db
from src.app.database.fab import Fab
from src.app.middleware import jwt_auth
from src.app.routers import auth, fab_time_reports, reports
from src.app.service.fab_timeline import STAGES
from src.app.utils.helpers import to_app_tz
from tests.fab_timeline_support import (
    FIXTURE_FAB_ID,
    FIXTURE_JOB_DAYS,
    FIXTURE_SHOP_DAYS,
    FIXTURE_STAGE_DAYS,
    NOW,
    fab_row,
    hold_event,
    make_database,
)
from src.app.database.audit_trail import AuditTrail

# A second FAB that is still in the shop on NOW (Tue 1 Dec 2026): cutting finished, the
# est. completion date is still ahead.
IN_SHOP_FAB_ID = 9002


def _extra(insert):
    insert(Fab, [fab_row(
        IN_SHOP_FAB_ID, job_id=2, current_stage="shop",
        created_at=datetime(2026, 11, 16, 9),
        template_completed_date=datetime(2026, 11, 17, 9),
        predraft_completed_date=datetime(2026, 11, 18, 9),
        draft_completed_date=datetime(2026, 11, 19, 9),
        sct_completed_date=datetime(2026, 11, 20, 9),
        final_programming_completed_date=datetime(2026, 11, 23, 9),
        shop_date_schedule=datetime(2026, 11, 24),
        shop_est_completion_date=datetime(2026, 12, 4),
    )])
    insert(AuditTrail, [hold_event(IN_SHOP_FAB_ID, datetime(2026, 11, 19, 12), True)])  # never released by the toggle


@pytest_asyncio.fixture
async def client():
    engine, factory = await make_database(_extra)

    async def db_override():
        async with factory() as db:
            yield db

    admin = SimpleNamespace(id=1, is_super_admin=True, role_id=None)
    app = FastAPI()
    app.include_router(reports.router)
    app.include_router(fab_time_reports.router)
    app.dependency_overrides[get_db] = db_override
    app.dependency_overrides[jwt_auth.get_current_user] = lambda: admin
    app.dependency_overrides[auth.get_current_user] = lambda: admin
    with patch.object(fab_time_reports, "app_now", lambda: to_app_tz(NOW)):
        yield TestClient(app)
    await engine.dispose()


def _turnaround_row(client, fab_id):
    response = client.get(
        "/reports/owner/turnaround-times",
        params={"from_date": "2026-11-01", "to_date": "2026-12-31", "fab_id": fab_id},
    )
    assert response.status_code == 200
    rows = response.json()["data"]["rows"]
    assert len(rows) == 1
    return rows[0]


def _timeline(client, fab_id):
    response = client.get(f"/reports/time-in-stage/fabs/{fab_id}")
    assert response.status_code == 200
    return response.json()["data"]


def test_every_stage_turnaround_times_reports_has_the_same_days_here(client):
    turnaround = _turnaround_row(client, FIXTURE_FAB_ID)
    timeline = _timeline(client, FIXTURE_FAB_ID)
    days = {interval["stage"]: interval["working_days"] for interval in timeline["intervals"]}

    compared = {stage.key: stage.turnaround_field for stage in STAGES if stage.turnaround_field}
    assert set(compared.values()) == {
        "predraft_days", "draft_days", "slabsmith_days", "revision_days", "sct_days", "final_prog_days",
        "cnc_days", "cut_days", "fab_days",
    }
    for stage_key, turnaround_field in compared.items():
        assert days[stage_key] == turnaround[turnaround_field] == FIXTURE_STAGE_DAYS[stage_key], stage_key


def test_stage_dates_are_the_dates_turnaround_times_shows(client):
    turnaround = _turnaround_row(client, FIXTURE_FAB_ID)
    intervals = {interval["stage"]: interval for interval in _timeline(client, FIXTURE_FAB_ID)["intervals"]}

    def same_moment(ours, theirs):
        return datetime.fromisoformat(ours).replace(tzinfo=None) == datetime.fromisoformat(theirs).replace(tzinfo=None)

    for stage_key, entered_field, exited_field in [
        ("pre_draft_review", "template_date", "predraft_date"),
        ("drafting", "predraft_date", "draft_date"),
        ("sales_ct", "draft_date", "sct_date"),
        ("slab_smith", "draft_date", "slabsmith_date"),
        ("revision", "revision_start_date", "revision_date"),
        ("final_programming", "sct_date", "final_prog_date"),
        ("cnc_programming", "final_prog_date", "cnc_date"),
        ("cut", "cut_date", "cut_end_date"),
        ("fabrication", "cut_end_date", "fab_complete_date"),
    ]:
        assert same_moment(intervals[stage_key]["entered_at"], turnaround[entered_field]), stage_key
        assert same_moment(intervals[stage_key]["exited_at"], turnaround[exited_field]), stage_key


def test_job_side_plus_shop_side_equals_the_total(client):
    timeline = _timeline(client, FIXTURE_FAB_ID)
    assert timeline["job_days"] == FIXTURE_JOB_DAYS
    assert timeline["shop_days"] == FIXTURE_SHOP_DAYS
    assert timeline["total_days"] == timeline["job_days"] + timeline["shop_days"] == 17
    counted = [i for i in timeline["intervals"] if i["in_total"]]
    assert sum(i["working_days"] for i in counted) == timeline["total_days"]
    # Turnaround Times' own total adds SlabSmith and Revisions on top of SCT and leaves out
    # the days after cutting; the same stage figures explain the difference exactly.
    turnaround = _turnaround_row(client, FIXTURE_FAB_ID)
    days = FIXTURE_STAGE_DAYS
    assert turnaround["total_days"] == (
        timeline["total_days"] - days["templating"] - days["fabrication"] + days["slab_smith"] + days["revision"]
    )


def test_the_report_row_matches_the_fab_timeline(client):
    rows = client.get("/reports/time-in-stage", params={"fab_id": FIXTURE_FAB_ID}).json()["data"]["rows"]
    assert len(rows) == 1
    row, timeline = rows[0], _timeline(client, FIXTURE_FAB_ID)
    for key in ("job_days", "shop_days", "total_days", "install_days", "on_hold_days", "active_work_minutes"):
        assert row[key] == timeline[key]
    assert row["stage_days"] == FIXTURE_STAGE_DAYS
    assert (row["on_hold_days"], row["install_days"]) == (2, 3)
    # 3h templating + 5h drafting + 1h revision + 30m SlabSmith + 2h FP + 1h CNC, and 8h in the shop.
    assert (row["job_active_work_minutes"], row["shop_active_work_minutes"]) == (750, 480)


def test_hold_period_comes_back_with_the_timeline(client):
    timeline = _timeline(client, FIXTURE_FAB_ID)
    assert [(h["started_at"][:16], h["ended_at"][:16]) for h in timeline["hold_periods"]] == [
        ("2026-11-10T12:00", "2026-11-12T12:00"),
    ]
    sct = next(i for i in timeline["intervals"] if i["stage"] == "sales_ct")
    assert (sct["working_days"], sct["on_hold_days"]) == (4, 2)


def test_a_fab_still_in_the_shop_is_counted_up_to_now_not_to_its_est_date(client):
    turnaround = _turnaround_row(client, IN_SHOP_FAB_ID)
    timeline = _timeline(client, IN_SHOP_FAB_ID)
    intervals = {interval["stage"]: interval for interval in timeline["intervals"]}
    # Finished stages still agree with Turnaround Times.
    for stage_key, field in [("pre_draft_review", "predraft_days"), ("drafting", "draft_days"),
                             ("sales_ct", "sct_days"), ("final_programming", "final_prog_days")]:
        assert intervals[stage_key]["working_days"] == turnaround[field], stage_key
    # No cut plan has finished: Cut runs from the shop date (Tue 24 Nov) to now (Tue 1 Dec).
    cut = intervals["cut"]
    assert (cut["is_open"], cut["working_days"]) == (True, 5)
    assert turnaround["cut_days"] is None
    assert timeline["in_progress"] is True and timeline["open_stage"] == "cut"
    # The hold was never released through the toggle and the FAB isn't on hold now, so it isn't counted.
    assert timeline["on_hold_days"] == 0 and timeline["hold_periods"] == []
