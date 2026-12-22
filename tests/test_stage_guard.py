"""P2-05: a FAB can't change stage while someone has a timer running on it."""
import uuid
from types import SimpleNamespace
from datetime import datetime

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

import src.app.database.model_registry  # noqa: F401
from src.app.database.cnc import CNCDraftingSession
from src.app.database.drafting import DraftingSession
from src.app.database.fab import Fab
from src.app.database.final_programming import FinalProgrammingSession
from src.app.database.installer_job_timer_session import InstallerJobTimerSession
from src.app.database.operator_job_timer_session import OperatorJobTimerSession
from src.app.database.shop_cut_plan import ShopCutPlan
from src.app.database.shop_cut_plan_timer_session import ShopCutPlanTimerSession
from src.app.database.slab_smith import SlabSmithSession
from src.app.database.status import Status
from src.app.database.templater_job_timer_session import TemplaterJobTimerSession
from src.app.database.user import User
from src.app.interface.business_schemas import FabStageUpdate
from src.app.routers import fabs as fabs_router
from src.app.service.stage_guard import assert_no_running_timers_for_stage_move

pytestmark = pytest.mark.asyncio

FAB, OTHER_FAB, JOB, OTHER_JOB, PLAN = 501, 502, 40, 41, 7
JANE = 11
T0 = datetime(2026, 12, 22, 9, 0, 0)

# (timer key, label, model, person column, running status)
TIMERS = [
    ("drafting", "Drafting", DraftingSession, "drafter_id", "drafting"),
    ("cnc", "CNC Programming", CNCDraftingSession, "drafter_id", "drafting"),
    ("final_programming", "Final Programming", FinalProgrammingSession, "user_id", "active"),
    ("slabsmith", "SlabSmith", SlabSmithSession, "user_id", "active"),
    ("operator", "Shop", OperatorJobTimerSession, "operator_id", "running"),
    ("installer", "Install", InstallerJobTimerSession, "installer_id", "running"),
    ("templater", "Templating", TemplaterJobTimerSession, "templater_id", "running"),
    ("shop_cut_plan", "Shop cut plan", ShopCutPlanTimerSession, "operator_id", "running"),
]
JOB_TIMERS = [t for t in TIMERS if t[0] in {"operator", "installer", "templater"}]
TABLES = [Status, User, Fab, ShopCutPlan] + [t[2] for t in TIMERS]


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    return "JSON"


def _filled(model, row):
    out = dict(row)
    for col in model.__table__.columns:
        if col.name in out or col.nullable or col.default is not None or col.server_default is not None or col.primary_key:
            continue
        impl = getattr(col.type, "impl", col.type)
        try:
            py = impl.python_type
        except NotImplementedError:
            py = str
        out[col.name] = {datetime: T0, int: 0, float: 0.0, bool: False, uuid.UUID: uuid.uuid4()}.get(py, "")
    return out


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync: [m.__table__.create(sync) for m in TABLES])

        def seed(sync):
            ins = lambda m, rows: [sync.execute(m.__table__.insert(), _filled(m, r)) for r in rows]
            ins(Status, [{"id": i, "name": slug.title(), "slug": slug, "value_id": v}
                         for i, (slug, v) in enumerate([("active", 1), ("deleted", 3), ("archived", 6)], 1)])
            ins(User, [{"id": JANE, "first_name": "Jane", "last_name": "Smith", "username": "jane", "email": "j@x",
                        "password": "x", "employee_id": uuid.uuid4()}])
            ins(Fab, [{"id": FAB, "job_id": JOB, "fab_type": "STANDARD", "sales_person_id": 1, "created_by": 1,
                       "current_stage": "drafting", "status_id": 1},
                      {"id": OTHER_FAB, "job_id": OTHER_JOB, "fab_type": "STANDARD", "sales_person_id": 1, "created_by": 1,
                       "current_stage": "drafting", "status_id": 1}])
            ins(ShopCutPlan, [{"id": PLAN, "fab_id": FAB, "workstation_id": 1, "planning_section_id": 1, "user_id": JANE}])

        await conn.run_sync(seed)
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as session:
        yield session
    await engine.dispose()


async def _start_timer(db, timer, status, fab_id=FAB, job_id=JOB):
    key, _label, model, person, _running = timer
    row = {person: JANE, "status": status}
    columns = model.__table__.columns.keys()
    if key == "shop_cut_plan":
        row["shop_cut_plan_id"] = PLAN
    else:
        row["fab_id"] = fab_id
    if "job_id" in columns:
        row["job_id"] = job_id
    for time_column in ("session_start_time", "started_at", "created_at", "current_run_start_at"):
        if time_column in columns:
            row.setdefault(time_column, T0)
    await db.execute(model.__table__.insert().values(**_filled(model, row)))
    await db.commit()


async def _fab(db, fab_id=FAB):
    fab = await db.get(Fab, fab_id)
    await db.refresh(fab)
    return fab


@pytest.mark.parametrize("timer", TIMERS, ids=[t[0] for t in TIMERS])
async def test_running_timer_blocks_a_stage_move_and_names_who_runs_it(db, timer):
    key, label, _model, _person, running = timer
    await _start_timer(db, timer, running)

    with pytest.raises(HTTPException) as exc:
        await assert_no_running_timers_for_stage_move(db, await _fab(db), "sales_ct")

    assert exc.value.status_code == 409
    assert f"{label} timer running – Jane Smith" in exc.value.detail["message"]
    assert exc.value.detail["details"]["running_timers"] == [
        {"timer": key, "label": label, "fab_id": FAB, "user_id": JANE, "user_name": "Jane Smith"}
    ]


@pytest.mark.parametrize("timer", TIMERS, ids=[t[0] for t in TIMERS])
@pytest.mark.parametrize("status", ["paused", "on_hold", "stopped", "completed", "IN_PROGRESS"])
async def test_paused_stopped_and_legacy_timers_do_not_block(db, timer, status):
    await _start_timer(db, timer, status)
    await assert_no_running_timers_for_stage_move(db, await _fab(db), "sales_ct")


async def test_staying_in_the_same_stage_is_not_a_move(db):
    await _start_timer(db, TIMERS[0], "drafting")
    await assert_no_running_timers_for_stage_move(db, await _fab(db), "drafting")
    await assert_no_running_timers_for_stage_move(db, await _fab(db), None)
    await assert_no_running_timers_for_stage_move(db, None, "sales_ct")


async def test_timers_on_other_fabs_do_not_block(db):
    for timer in TIMERS[:4]:
        await _start_timer(db, timer, timer[4], fab_id=OTHER_FAB, job_id=OTHER_JOB)
    await assert_no_running_timers_for_stage_move(db, await _fab(db), "sales_ct")


@pytest.mark.parametrize("timer", JOB_TIMERS, ids=[t[0] for t in JOB_TIMERS])
async def test_a_job_level_timer_blocks_every_fab_on_that_job_only(db, timer):
    await _start_timer(db, timer, "running", fab_id=None, job_id=JOB)

    with pytest.raises(HTTPException):
        await assert_no_running_timers_for_stage_move(db, await _fab(db), "sales_ct")
    await assert_no_running_timers_for_stage_move(db, await _fab(db, OTHER_FAB), "sales_ct")


async def test_several_running_timers_are_all_listed(db):
    await _start_timer(db, TIMERS[0], "drafting")
    await _start_timer(db, TIMERS[4], "running")

    with pytest.raises(HTTPException) as exc:
        await assert_no_running_timers_for_stage_move(db, await _fab(db), "sales_ct")

    message = exc.value.detail["message"]
    assert message.startswith(f"FAB #{FAB} can't change stage while timers are running:")
    assert "Drafting timer running – Jane Smith" in message and "Shop timer running – Jane Smith" in message


async def test_stage_endpoint_refuses_while_a_timer_runs_and_moves_once_it_stops(db, monkeypatch):
    async def _get_fab_stub(fab_id, db, current_user):
        return {"id": fab_id}

    monkeypatch.setattr(fabs_router, "get_fab", _get_fab_stub)
    user = SimpleNamespace(id=JANE, is_super_admin=False)
    await _start_timer(db, TIMERS[0], "drafting")

    with pytest.raises(HTTPException) as exc:
        await fabs_router.update_fab_stage(FAB, FabStageUpdate(current_stage="sales_ct"), db=db, current_user=user)
    assert exc.value.status_code == 409
    await db.rollback()
    assert (await _fab(db)).current_stage == "drafting"

    await db.execute(update(DraftingSession).values(status="completed"))
    await db.commit()
    await fabs_router.update_fab_stage(FAB, FabStageUpdate(current_stage="sales_ct"), db=db, current_user=user)
    assert (await _fab(db)).current_stage == "sales_ct"
