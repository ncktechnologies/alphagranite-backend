"""Auto-populate (earliest availability) must only propose slots that Schedule Plan accepts."""
import os
from datetime import datetime

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

os.environ.setdefault("SECRET_KEY", "testsecretkey")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")

pytest.importorskip("aiosqlite")

from src.app.interface.business_schemas import EarliestAvailabilityItem, EarliestAvailabilityRequest
from src.app.routers.shop_cut_plan import _assert_no_shop_plan_conflicts, get_earliest_availability
from src.app.utils.helpers import APP_TZ

OPERATOR = 7
BUSY_WS = 18       # "Touch Up 2": operator is already on it Dec 3 3:00 PM - Dec 4 10:00 AM
REQUESTED_WS = 20  # "Touch Up 8": the workstation being scheduled
START_FROM = datetime(2026, 12, 4, 7, 0, tzinfo=APP_TZ)  # Friday


async def _session(busy_ws_attendance: bool, requested_ws_attendance: bool):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.execute(text(
            "CREATE TABLE users (id INTEGER PRIMARY KEY, first_name VARCHAR, last_name VARCHAR, username VARCHAR)"
        ))
        await conn.execute(text("CREATE TABLE planning_sections (id INTEGER PRIMARY KEY, plan_name VARCHAR)"))
        await conn.execute(text("""
            CREATE TABLE work_stations (
                id INTEGER PRIMARY KEY, name VARCHAR(255) NOT NULL, is_active BOOLEAN NOT NULL,
                attendance_required BOOLEAN NOT NULL, status_id INTEGER NOT NULL,
                planning_section_id INTEGER, operator_ids JSON, created_at DATETIME NOT NULL,
                created_by INTEGER NOT NULL, updated_at DATETIME, updated_by INTEGER
            )
        """))
        await conn.execute(text("""
            CREATE TABLE shop_cut_plans (
                id INTEGER PRIMARY KEY, fab_id INTEGER NOT NULL, workstation_id INTEGER NOT NULL,
                planning_section_id INTEGER NOT NULL, user_id INTEGER NOT NULL, sequence INTEGER NOT NULL,
                estimated_hours FLOAT NOT NULL, scheduled_start_date DATETIME, scheduled_end_date DATETIME,
                actual_start_date DATETIME, actual_end_date DATETIME, work_percentage INTEGER NOT NULL,
                notes VARCHAR, created_at DATETIME NOT NULL, created_by INTEGER NOT NULL,
                updated_at DATETIME, updated_by INTEGER
            )
        """))
        await conn.execute(text("INSERT INTO users VALUES (7, 'Alejandro', 'Juarez', 'aj')"))
        await conn.execute(text("INSERT INTO planning_sections VALUES (5, 'HANDWORK')"))
        await conn.execute(
            text("""
                INSERT INTO work_stations (id, name, is_active, attendance_required, status_id, created_at, created_by)
                VALUES (18, 'Touch Up 2', 1, :busy, 1, '2026-12-01 08:00:00', 1),
                       (20, 'Touch Up 8', 1, :requested, 1, '2026-12-01 08:00:00', 1)
            """),
            {"busy": busy_ws_attendance, "requested": requested_ws_attendance},
        )
        # 4 working hours starting 3 PM roll over to the next morning (3-4 PM, then 7-10 AM).
        await conn.execute(text("""
            INSERT INTO shop_cut_plans
                (id, fab_id, workstation_id, planning_section_id, user_id, sequence, estimated_hours,
                 scheduled_start_date, scheduled_end_date, work_percentage, created_at, created_by)
            VALUES (1, 16231, 18, 5, 7, 1, 4.0, '2026-12-03 15:00:00', '2026-12-04 10:00:00', 0,
                    '2026-12-01 08:00:00', 1)
        """))
    return AsyncSession(engine, expire_on_commit=False), engine


async def _earliest_slot(session, workstation_id=REQUESTED_WS):
    payload = EarliestAvailabilityRequest(
        requests=[EarliestAvailabilityItem(
            sequence=1, planning_section_id=5, operator_id=OPERATOR,
            workstation_id=workstation_id, estimated_hours=0.5,
        )],
        start_from=START_FROM,
    )
    response = await get_earliest_availability(payload, session, None)
    first = response["data"]["results"][0]["proposed_ranges"][0]
    return datetime.fromisoformat(first["start"]), datetime.fromisoformat(first["end"])


async def _assert_schedule_plan_accepts(session, start, end, workstation_id=REQUESTED_WS):
    await _assert_no_shop_plan_conflicts(
        session, plan_id=0, fab_id=16266, workstation_id=workstation_id, operator_id=OPERATOR,
        scheduled_start=start, estimated_hours=0.5, scheduled_end=end,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("busy_attendance, requested_attendance", [(True, False), (False, True)])
async def test_skips_operator_time_on_attendance_required_workstation(busy_attendance, requested_attendance):
    session, engine = await _session(busy_attendance, requested_attendance)
    async with session:
        start, end = await _earliest_slot(session)
        # Waits for the overnight plan to end instead of proposing 7:00 AM.
        assert start == datetime(2026, 12, 4, 10, 0, tzinfo=APP_TZ)
        await _assert_schedule_plan_accepts(session, start, end)
    await engine.dispose()


@pytest.mark.asyncio
async def test_operator_can_overlap_when_no_workstation_requires_attendance():
    session, engine = await _session(False, False)
    async with session:
        start, end = await _earliest_slot(session)
        assert start == START_FROM
        await _assert_schedule_plan_accepts(session, start, end)
    await engine.dispose()


@pytest.mark.asyncio
async def test_same_workstation_waits_for_overnight_plan_to_end():
    session, engine = await _session(False, False)
    async with session:
        start, end = await _earliest_slot(session, workstation_id=BUSY_WS)
        assert start == datetime(2026, 12, 4, 10, 0, tzinfo=APP_TZ)
        await _assert_schedule_plan_accepts(session, start, end, workstation_id=BUSY_WS)
    await engine.dispose()
