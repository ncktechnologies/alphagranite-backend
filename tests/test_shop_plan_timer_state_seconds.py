"""R24: the shop plan timer state counts to the second.

GET /shop/plans/{plan_id}/timer used to round "now" down to the minute, so a
running timer read up to 59 seconds low after a page reload and showed the same
value for every reload inside one minute.
"""
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

from src.app.database.shop_cut_plan import ShopCutPlan
from src.app.database.shop_cut_plan_timer_session import ShopCutPlanTimerSession
from src.app.database.role import Role
from src.app.database.user import User
from src.app.database.user_role import UserRole
from src.app.database.work_station import WorkStation
from src.app.routers import shop_cut_plan
from src.app.utils.helpers import APP_TZ

OPERATOR_ID = 5
PLAN_ID = 1


@compiles(JSONB, "sqlite")
def _jsonb_as_json(_type, _compiler, **_kw):
    return "JSON"


def at(hour, minute, second=0):
    return datetime(2026, 10, 21, hour, minute, second, tzinfo=APP_TZ)


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    for model in (ShopCutPlan, ShopCutPlanTimerSession, WorkStation, User, Role, UserRole):
        model.__table__.create(engine)
    with Session(engine) as session:
        session.add(ShopCutPlan(
            id=PLAN_ID, fab_id=1, workstation_id=1, planning_section_id=7, user_id=OPERATOR_ID,
            sequence=1, estimated_hours=2.0, work_percentage=0, created_by=1,
        ))
        session.commit()
        yield session
    engine.dispose()


def add_session(db, status, *, work_seconds=0, run_start=None):
    db.add(ShopCutPlanTimerSession(
        shop_cut_plan_id=PLAN_ID, operator_id=OPERATOR_ID, status=status,
        session_start_at=datetime(2026, 10, 21, 8, 0), current_run_start_at=run_start,
        total_work_seconds=work_seconds, created_by=1, created_at=datetime(2026, 10, 21, 8, 0),
    ))
    db.commit()


async def timer_state(db, monkeypatch, now, user_id=OPERATOR_ID):
    monkeypatch.setattr(shop_cut_plan, "app_now", lambda: now)
    async_db = SimpleNamespace(execute=AsyncMock(side_effect=db.execute))
    user = SimpleNamespace(id=user_id, is_super_admin=False)
    response = await shop_cut_plan.get_shop_cut_plan_timer_state(PLAN_ID, db=async_db, current_user=user)
    return response["data"]


@pytest.mark.asyncio
async def test_running_timer_counts_seconds_not_whole_minutes(db, monkeypatch):
    # 600s banked, running since 10:00:00, read at 10:12:47 -> 600 + 767
    add_session(db, "running", work_seconds=600, run_start=datetime(2026, 10, 21, 10, 0, 0))

    data = await timer_state(db, monkeypatch, at(10, 12, 47))

    assert data["total_actual_seconds"] == 1367
    assert data["session"]["status"] == "running"
    assert data["as_of"] == at(10, 12, 47).isoformat()


@pytest.mark.asyncio
async def test_two_reads_in_the_same_minute_differ(db, monkeypatch):
    add_session(db, "running", run_start=datetime(2026, 10, 21, 10, 0, 0))

    first = await timer_state(db, monkeypatch, at(10, 12, 10))
    second = await timer_state(db, monkeypatch, at(10, 12, 50))

    assert (first["total_actual_seconds"], second["total_actual_seconds"]) == (730, 770)


@pytest.mark.asyncio
async def test_paused_timer_keeps_its_banked_seconds(db, monkeypatch):
    add_session(db, "paused", work_seconds=905)

    data = await timer_state(db, monkeypatch, at(10, 12, 47))

    assert data["total_actual_seconds"] == 905
    assert data["session"]["status"] == "paused"


@pytest.mark.asyncio
async def test_other_users_without_shop_status_access_are_refused(db, monkeypatch):
    async def no_permission(*_args, **_kwargs):
        return False

    monkeypatch.setattr(shop_cut_plan, "has_permission", no_permission)
    add_session(db, "running", run_start=datetime(2026, 10, 21, 10, 0, 0))

    with pytest.raises(HTTPException) as error:
        await timer_state(db, monkeypatch, at(10, 12, 47), user_id=99)
    assert error.value.status_code == 403


@pytest.mark.asyncio
async def test_unknown_plan_is_404(db, monkeypatch):
    monkeypatch.setattr(shop_cut_plan, "app_now", lambda: at(10, 0))
    async_db = SimpleNamespace(execute=AsyncMock(side_effect=db.execute))
    with pytest.raises(HTTPException) as error:
        await shop_cut_plan.get_shop_cut_plan_timer_state(
            999, db=async_db, current_user=SimpleNamespace(id=OPERATOR_ID, is_super_admin=False)
        )
    assert error.value.status_code == 404
