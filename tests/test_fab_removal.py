"""P1-01: delete or archive a FAB after a scope change, from any stage, with no open work left behind."""
import uuid
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import aliased

import src.app.database.model_registry  # noqa: F401
from src.app.database import get_db
from src.app.database.action_menu import ActionMenu
from src.app.database.audit_trail import AuditTrail
from src.app.database.business_job import BusinessJob
from src.app.database.fab import Fab
from src.app.database.fab_visibility import INCLUDE_REMOVED_FABS
from src.app.database.installer_job_timer_event import InstallerJobTimerEvent
from src.app.database.installer_job_timer_session import InstallerJobTimerSession
from src.app.database.operator_job_timer_event import OperatorJobTimerEvent
from src.app.database.operator_job_timer_session import OperatorJobTimerSession
from src.app.database.permission import Permission
from src.app.database.role import Role
from src.app.database.role_permission import RolePermission
from src.app.database.shop_cut_plan import ShopCutPlan
from src.app.database.shop_cut_plan_timer_event import ShopCutPlanTimerEvent
from src.app.database.shop_cut_plan_timer_session import ShopCutPlanTimerSession
from src.app.database.status import Status
from src.app.database.templater_job_timer_event import TemplaterJobTimerEvent
from src.app.database.templater_job_timer_session import TemplaterJobTimerSession
from src.app.database.user import User
from src.app.database.user_role import UserRole
from src.app.interface.generated_schemas import (
    CNCDraftingSession, CNCDraftingSessionNote, Drafting, DraftingSession, DraftingSessionNote,
    FinalProgrammingSession, FinalProgrammingSessionNote, SlabSmithSession, SlabSmithSessionNote,
)
from src.app.routers import auth as auth_router
from src.app.routers import fabs as fabs_router

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 12, 22, 10, 0, 0)
ON_HOLD, ACTIVE, DELETED, ARCHIVED = 0, 1, 3, 6

TABLES = [
    Status, User, Role, UserRole, ActionMenu, Permission, RolePermission, AuditTrail, BusinessJob, Fab, Drafting,
    DraftingSession, DraftingSessionNote, SlabSmithSession, SlabSmithSessionNote, FinalProgrammingSession,
    FinalProgrammingSessionNote, CNCDraftingSession, CNCDraftingSessionNote, OperatorJobTimerSession,
    OperatorJobTimerEvent, TemplaterJobTimerSession, TemplaterJobTimerEvent, InstallerJobTimerSession,
    InstallerJobTimerEvent, ShopCutPlan, ShopCutPlanTimerSession, ShopCutPlanTimerEvent,
]

# Users: 1 super admin, 2 has Write on FAB IDs (grants delete), 3 has Read only.
ADMIN, WRITER, READER = 1, 2, 3


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    return "JSON"


def _filled(model, row):
    """Give required columns with no default a placeholder so fixtures stay focused."""
    out = dict(row)
    for col in model.__table__.columns:
        if col.name in out or col.nullable or col.default is not None or col.server_default is not None or col.primary_key:
            continue
        impl = getattr(col.type, "impl", col.type)
        try:
            py = impl.python_type
        except NotImplementedError:
            py = str
        out[col.name] = {datetime: datetime(2026, 1, 1), int: 0, float: 0.0, bool: False, uuid.UUID: uuid.uuid4()}.get(py, "")
    return out


def _fab(fab_id, stage, status_id=ACTIVE):
    return {"id": fab_id, "job_id": 1, "fab_type": "STANDARD", "sales_person_id": 1, "stone_type_id": 1,
            "stone_color_id": 1, "stone_thickness_id": 1, "edge_id": 1, "total_sqft": 40.0, "created_by": 1,
            "current_stage": stage, "status_id": status_id}


# FAB 100 templating · 200 SCT, on hold, with a drafting session on hold · 300 Shop with running timers.
# 16132 and 16202 mirror AG's examples (SCT on hold / templating).
FABS = [_fab(100, "templating"), _fab(200, "sales_ct", ON_HOLD), _fab(300, "shop"),
        _fab(16132, "sales_ct", ON_HOLD), _fab(16202, "templating"), _fab(400, "drafting")]


@pytest_asyncio.fixture
async def sessionmaker_():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync: [m.__table__.create(sync) for m in TABLES])

        def seed(sync):
            ins = lambda m, rows: [sync.execute(m.__table__.insert(), _filled(m, r)) for r in rows]
            ins(Status, [{"id": i, "name": slug.title(), "slug": slug, "value_id": v} for i, (slug, v) in enumerate(
                [("on_hold", ON_HOLD), ("active", ACTIVE), ("deleted", DELETED), ("archived", ARCHIVED)], 1)])
            ins(User, [{"id": uid, "first_name": n, "last_name": "U", "email": f"{n}@x", "username": n, "password": "x",
                        "is_super_admin": uid == ADMIN} for uid, n in [(ADMIN, "admin"), (WRITER, "writer"), (READER, "reader")]])
            ins(Role, [{"id": 1, "name": "Production Coordinator"}, {"id": 2, "name": "CAD"}])
            ins(UserRole, [{"id": 1, "user_id": WRITER, "role_id": 1}, {"id": 2, "user_id": READER, "role_id": 2}])
            ins(ActionMenu, [{"id": 1, "name": "FAB IDs", "code": "fab"}])
            ins(Permission, [{"id": 1, "name": "fab-write", "can_create": True, "can_read": True},
                             {"id": 2, "name": "fab-read", "can_read": True}])
            ins(RolePermission, [{"id": 1, "role_id": 1, "permission_id": 1, "action_menu_id": 1},
                                 {"id": 2, "role_id": 2, "permission_id": 2, "action_menu_id": 1}])
            ins(BusinessJob, [{"id": 1, "name": "Scope Change Job", "job_number": "21076", "account_id": 1,
                               "status_id": ACTIVE, "created_by": 1}])
            ins(Fab, FABS)
            ins(Drafting, [{"id": 1, "fab_id": 400, "drafter_id": 1, "status_id": 1, "is_completed": False}])
            started = NOW - timedelta(hours=2)
            ins(DraftingSession, [
                {"id": 1, "fab_id": 200, "drafter_id": 1, "status": "on_hold", "session_start_time": started},
                {"id": 2, "fab_id": 400, "drafter_id": 1, "status": "paused", "session_start_time": started,
                 "current_pause_start_time": NOW - timedelta(minutes=30)},
            ])
            ins(SlabSmithSession, [{"id": 1, "fab_id": 400, "user_id": 1, "status": "active", "session_start_time": started}])
            ins(FinalProgrammingSession, [{"id": 1, "fab_id": 400, "user_id": 1, "status": "active", "session_start_time": started}])
            ins(CNCDraftingSession, [{"id": 1, "fab_id": 400, "drafter_id": 1, "status": "drafting", "session_start_time": started}])
            # Shop FAB 300: an operator timer running for 1h, a templater timer paused 15 min, an installer timer
            # already stopped (must be left alone), and a shop plan scheduled with its own running timer.
            ins(OperatorJobTimerSession, [{"id": 1, "job_id": 1, "fab_id": 300, "operator_id": 1, "status": "running",
                                           "session_start_at": started, "current_run_start_at": NOW - timedelta(hours=1),
                                           "total_work_seconds": 600, "created_by": 1}])
            ins(TemplaterJobTimerSession, [{"id": 1, "job_id": 1, "fab_id": 100, "templater_id": 1, "status": "paused",
                                            "session_start_at": started, "current_pause_start_at": NOW - timedelta(minutes=15),
                                            "created_by": 1}])
            ins(InstallerJobTimerSession, [{"id": 1, "job_id": 1, "fab_id": 300, "installer_id": 1, "status": "stopped",
                                            "session_start_at": started, "stopped_at": NOW - timedelta(hours=1),
                                            "total_work_seconds": 1800, "created_by": 1}])
            ins(ShopCutPlan, [
                {"id": 1, "fab_id": 300, "workstation_id": 1, "planning_section_id": 1, "user_id": 1, "estimated_hours": 2,
                 "scheduled_start_date": NOW, "scheduled_end_date": NOW + timedelta(hours=2), "work_percentage": 40, "created_by": 1},
                {"id": 2, "fab_id": 300, "workstation_id": 1, "planning_section_id": 1, "user_id": 1, "estimated_hours": 1,
                 "scheduled_start_date": NOW - timedelta(days=1), "work_percentage": 100, "created_by": 1},
            ])
            ins(ShopCutPlanTimerSession, [{"id": 1, "shop_cut_plan_id": 1, "operator_id": 1, "status": "running",
                                           "session_start_at": started, "current_run_start_at": NOW - timedelta(minutes=20),
                                           "created_by": 1}])

        await conn.run_sync(seed)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest_asyncio.fixture
async def api(sessionmaker_):
    app = FastAPI()
    app.include_router(fabs_router.router)
    state = {"user_id": ADMIN}

    async def override_db():
        async with sessionmaker_() as session:
            yield session

    async def override_user():
        async with sessionmaker_() as session:
            return await session.get(User, state["user_id"])

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[auth_router.get_current_user] = override_user

    def as_user(user_id):
        state["user_id"] = user_id

    with patch("src.app.service.fab_removal.app_now", return_value=NOW):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            client.as_user = as_user
            yield client


def _wall(value):
    """Timestamps come back tz-aware (America/Chicago); compare wall-clock time."""
    return value.replace(tzinfo=None) if value is not None else None


async def _fab_status(sessionmaker_, fab_id):
    async with sessionmaker_() as db:
        return (await db.execute(
            select(Fab.status_id).where(Fab.id == fab_id).execution_options(**{INCLUDE_REMOVED_FABS: True})
        )).scalar_one()


async def _audits(sessionmaker_, fab_id):
    async with sessionmaker_() as db:
        return (await db.execute(
            select(AuditTrail).where(AuditTrail.record_id == fab_id).order_by(AuditTrail.id)
        )).scalars().all()


# ── visibility ────────────────────────────────────────────────────────────────

async def test_removed_fabs_are_hidden_from_every_query_shape(sessionmaker_):
    async with sessionmaker_() as db:
        db.add(Fab(**_fab(901, "drafting", DELETED)))
        db.add(Fab(**_fab(902, "drafting", ARCHIVED)))
        await db.commit()

    async with sessionmaker_() as db:
        drafting_ids = (await db.execute(select(Fab.id).where(Fab.current_stage == "drafting"))).scalars().all()
        assert drafting_ids == [400]
        assert (await db.execute(select(func.count(Fab.id)))).scalar() == len(FABS)
        joined = (await db.execute(select(Drafting.fab_id).join(Fab, Fab.id == Drafting.fab_id))).scalars().all()
        assert joined == [400]
        sub = select(Fab.id).where(Fab.current_stage == "drafting")
        assert (await db.execute(select(func.count()).select_from(Fab).where(Fab.id.in_(sub)))).scalar() == 1
        alias = aliased(Fab)
        assert 901 not in (await db.execute(select(alias.id))).scalars().all()
        assert await db.get(Fab, 901) is None

        everything = (await db.execute(
            select(Fab.id).where(Fab.current_stage == "drafting").execution_options(**{INCLUDE_REMOVED_FABS: True})
        )).scalars().all()
        assert sorted(everything) == [400, 901, 902]


async def test_status_filter_for_archived_opts_into_removed_fabs(sessionmaker_):
    async with sessionmaker_() as db:
        await fabs_router._include_removed_fabs_if_requested(db, ACTIVE)
        assert not db.info.get(INCLUDE_REMOVED_FABS)
        await fabs_router._include_removed_fabs_if_requested(db, ARCHIVED)
        assert db.info.get(INCLUDE_REMOVED_FABS) is True


# ── delete / archive / restore ───────────────────────────────────────────────

async def test_delete_in_early_stage_hides_fab_and_audits_reason_and_stage(api, sessionmaker_):
    resp = await api.request("DELETE", "/fabs/16202", json={"reason": "Scope of work changed"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["stage"] == "templating"

    assert await _fab_status(sessionmaker_, 16202) == DELETED
    async with sessionmaker_() as db:
        templating_ids = (await db.execute(select(Fab.id).where(Fab.current_stage == "templating"))).scalars().all()
    assert 16202 not in templating_ids

    [audit] = await _audits(sessionmaker_, 16202)
    assert audit.operation == "fab_delete"
    assert audit.user_id == ADMIN
    assert audit.old_values["current_stage"] == "templating"
    assert audit.old_values["status_id"] == ACTIVE
    assert audit.new_values["reason"] == "Scope of work changed"


async def test_delete_reason_can_come_from_query_string(api, sessionmaker_):
    resp = await api.delete("/fabs/16202", params={"reason": "Duplicate fab form"})
    assert resp.status_code == 200, resp.text
    assert await _fab_status(sessionmaker_, 16202) == DELETED


async def test_delete_in_sct_ends_the_open_drafting_session(api, sessionmaker_):
    resp = await api.request("DELETE", "/fabs/200", json={"reason": "Customer cancelled"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["cad_sessions_ended"] == {"drafting": 1}

    async with sessionmaker_() as db:
        session = await db.get(DraftingSession, 1)
        notes = (await db.execute(select(DraftingSessionNote).where(DraftingSessionNote.session_id == 1))).scalars().all()
    assert session.status == "completed"
    assert _wall(session.session_end_time) == NOW
    assert [n.action for n in notes] == ["end"]
    assert "Customer cancelled" in notes[0].note


async def test_delete_in_shop_stops_running_timers_and_unschedules_open_plans(api, sessionmaker_):
    resp = await api.request("DELETE", "/fabs/300", json={"reason": "Scope of work changed"})
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["timers_stopped"] == {"operator_job_timer_sessions": 1, "shop_cut_plan_timer_sessions": 1}
    assert data["shop_plans_unscheduled"] == 1

    async with sessionmaker_() as db:
        operator = await db.get(OperatorJobTimerSession, 1)
        plan_timer = await db.get(ShopCutPlanTimerSession, 1)
        installer = await db.get(InstallerJobTimerSession, 1)
        open_plan, done_plan = await db.get(ShopCutPlan, 1), await db.get(ShopCutPlan, 2)
        operator_events = (await db.execute(select(OperatorJobTimerEvent))).scalars().all()
        plan_events = (await db.execute(select(ShopCutPlanTimerEvent))).scalars().all()

    # Elapsed run time is kept: 600s already banked + the 1h still running.
    assert (operator.status, _wall(operator.stopped_at), operator.total_work_seconds) == ("stopped", NOW, 600 + 3600)
    assert (plan_timer.status, plan_timer.total_work_seconds) == ("stopped", 20 * 60)
    assert [e.action for e in operator_events] == ["stop"] and operator_events[0].fab_id == 300
    assert [e.action for e in plan_events] == ["stop"]
    # An already-stopped timer and a finished plan are history: untouched.
    assert _wall(installer.stopped_at) == NOW - timedelta(hours=1) and installer.total_work_seconds == 1800
    assert open_plan.scheduled_start_date is None and open_plan.scheduled_end_date is None
    assert _wall(done_plan.scheduled_start_date) == NOW - timedelta(days=1)

    [audit] = await _audits(sessionmaker_, 300)
    assert audit.old_values["shop_plan_schedules"][0]["shop_cut_plan_id"] == 1


async def test_paused_templater_timer_banks_pause_time(api, sessionmaker_):
    resp = await api.post("/fabs/100/archive", json={"reason": "Scope of work changed"})
    assert resp.status_code == 200, resp.text
    async with sessionmaker_() as db:
        timer = await db.get(TemplaterJobTimerSession, 1)
    assert (timer.status, timer.total_pause_seconds, timer.current_pause_start_at) == ("stopped", 15 * 60, None)


@pytest.mark.parametrize("action", ["delete", "archive"])
async def test_no_open_work_is_left_in_any_stage(api, sessionmaker_, action):
    """SOW acceptance: no orphaned records. FAB 400 has open sessions in every CAD module."""
    if action == "delete":
        resp = await api.request("DELETE", "/fabs/400", json={"reason": "Scope of work changed"})
    else:
        resp = await api.post("/fabs/400/archive", json={"reason": "Scope of work changed"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["cad_sessions_ended"] == {
        "drafting": 1, "slabsmith": 1, "final_programming": 1, "cnc_programming": 1,
    }

    async with sessionmaker_() as db:
        for model in (DraftingSession, SlabSmithSession, FinalProgrammingSession, CNCDraftingSession):
            statuses = (await db.execute(select(model.status).where(model.fab_id == 400))).scalars().all()
            assert statuses == ["completed"], model.__tablename__
        for model in (OperatorJobTimerSession, TemplaterJobTimerSession, InstallerJobTimerSession):
            open_count = (await db.execute(
                select(func.count()).select_from(model).where(model.fab_id == 400, model.stopped_at.is_(None))
            )).scalar()
            assert open_count == 0, model.__tablename__
        paused = await db.get(DraftingSession, 2)
    # The 30-minute pause in progress is added to the pause total, not counted as work.
    assert paused.total_pause_duration == 30 * 60
    assert paused.total_time_spent == 90 * 60


async def test_archive_then_restore_brings_fab_back_with_its_previous_status(api, sessionmaker_):
    resp = await api.post("/fabs/16132/archive", json={"reason": "Waiting on customer to confirm scope"})
    assert resp.status_code == 200, resp.text
    assert await _fab_status(sessionmaker_, 16132) == ARCHIVED

    async with sessionmaker_() as db:
        assert 16132 not in (await db.execute(select(Fab.id).where(Fab.current_stage == "sales_ct"))).scalars().all()

    resp = await api.post("/fabs/16132/restore")
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"] == {"fab_id": 16132, "status_id": ON_HOLD, "current_stage": "sales_ct"}

    async with sessionmaker_() as db:
        assert 16132 in (await db.execute(select(Fab.id).where(Fab.current_stage == "sales_ct"))).scalars().all()
    assert [a.operation for a in await _audits(sessionmaker_, 16132)] == ["fab_archive", "fab_restore"]


async def test_deleted_fab_cannot_be_restored(api, sessionmaker_):
    await api.request("DELETE", "/fabs/100", json={"reason": "Scope of work changed"})
    resp = await api.post("/fabs/100/restore")
    assert resp.status_code == 409
    assert await _fab_status(sessionmaker_, 100) == DELETED


async def test_restore_needs_an_archived_fab(api):
    assert (await api.post("/fabs/100/restore")).status_code == 409


async def test_archived_fab_can_still_be_deleted_but_not_archived_twice(api, sessionmaker_):
    assert (await api.post("/fabs/100/archive", json={"reason": "On hold for now"})).status_code == 200
    assert (await api.post("/fabs/100/archive", json={"reason": "Again"})).status_code == 409
    resp = await api.request("DELETE", "/fabs/100", json={"reason": "Cancelled for good"})
    assert resp.status_code == 200, resp.text
    assert await _fab_status(sessionmaker_, 100) == DELETED
    assert (await api.request("DELETE", "/fabs/100", json={"reason": "Again"})).status_code == 409


@pytest.mark.parametrize("send", [
    lambda api: api.delete("/fabs/100"),
    lambda api: api.request("DELETE", "/fabs/100", json={"reason": "  "}),
    lambda api: api.post("/fabs/100/archive", json={}),
])
async def test_a_reason_is_required(api, sessionmaker_, send):
    assert (await send(api)).status_code == 422
    assert await _fab_status(sessionmaker_, 100) == ACTIVE


async def test_unknown_fab_is_404(api):
    assert (await api.request("DELETE", "/fabs/999", json={"reason": "Scope of work changed"})).status_code == 404


# ── permissions ───────────────────────────────────────────────────────────────

async def test_user_without_delete_permission_gets_403(api, sessionmaker_):
    api.as_user(READER)
    resp = await api.request("DELETE", "/fabs/100", json={"reason": "Scope of work changed"})
    assert resp.status_code == 403
    assert (await api.post("/fabs/100/archive", json={"reason": "Scope of work changed"})).status_code == 403
    assert await _fab_status(sessionmaker_, 100) == ACTIVE


async def test_write_on_fab_ids_allows_delete(api, sessionmaker_):
    api.as_user(WRITER)
    resp = await api.request("DELETE", "/fabs/100", json={"reason": "Scope of work changed"})
    assert resp.status_code == 200, resp.text
    [audit] = await _audits(sessionmaker_, 100)
    assert audit.user_id == WRITER


# ── FAB details: who removed it, when and why ────────────────────────────────

async def test_latest_removal_info_names_who_archived_and_why(api, sessionmaker_):
    from src.app.service.fab_removal import latest_removal_info

    api.as_user(WRITER)
    await api.post("/fabs/16132/archive", json={"reason": "Customer revising the kitchen layout"})
    async with sessionmaker_() as db:
        info = await latest_removal_info(db, 16132)
        assert await latest_removal_info(db, 100) is None
    assert info["action"] == "archive"
    assert info["reason"] == "Customer revising the kitchen layout"
    assert info["stage"] == "sales_ct"
    assert info["by_user_id"] == WRITER and info["by_name"] == "writer U"
