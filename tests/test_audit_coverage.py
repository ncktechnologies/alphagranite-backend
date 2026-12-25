"""SOW M4 T1: every covered write path leaves one audit entry per record it changed,
holding the changed fields with their old and new values, who did it, and that
person's department and role."""
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi import BackgroundTasks
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

import src.app.database.model_registry  # noqa: F401
from src.app.database.account import Account
from src.app.database.audit_trail import AuditTrail
from src.app.database.business_job import BusinessJob
from src.app.database.cnc import CNCDraftingSession
from src.app.database.department import Department
from src.app.database.drafting import DraftingSession
from src.app.database.fab import Fab
from src.app.database.fab_notes import FabNotes
from src.app.database.final_programming import FinalProgrammingSession
from src.app.database.installer_job_timer_session import InstallerJobTimerSession
from src.app.database.operator_job_timer_session import OperatorJobTimerSession
from src.app.database.role import Role
from src.app.database.shop_cut_plan import ShopCutPlan
from src.app.database.shop_cut_plan_timer_session import ShopCutPlanTimerSession
from src.app.database.shop_notes import ShopNotes
from src.app.database.slab_smith import SlabSmithSession
from src.app.database.status import Status
from src.app.database.templater_job_timer_session import TemplaterJobTimerSession
from src.app.database.templating import Templating
from src.app.database.user import User
from src.app.database.user_role import UserRole
from src.app.database.work_station import WorkStation
from src.app.interface.business_schemas import (
    CostOfStoneCreate,
    CostOfStoneUpdate,
    CutListScheduleUpdate,
    CutListUpdate,
    FabStageUpdate,
    FabUpdate,
    FinalProgrammingComplete,
    FinalProgrammingScheduleShopDate,
    InstallCompletionCreate,
    InstallCompletionUpdate,
    InstallSchedulingCreate,
    InstallSchedulingUpdate,
    JobUpdate,
    RevisionCreate,
    RevisionUpdate,
    ShopCutPlanCreate,
    ShopCutPlanStageCreate,
    ShopCutPlanUpdate,
    ShopRevisionCreate,
    TemplatingCompleteRequest,
    TemplatingScheduleCreate,
)
from src.app.interface.generated_schemas import (
    CostOfStone,
    InstallCompletion,
    InstallScheduling,
    PlanningSection,
    Revision,
    ShopRevision,
)
from src.app.routers import cost_of_stone as cost_of_stone_router
from src.app.routers import cut_list as cut_list_router
from src.app.routers import fabs as fabs_router
from src.app.routers import final_programming as final_programming_router
from src.app.routers import install_completion as install_completion_router
from src.app.routers import install_scheduling as install_scheduling_router
from src.app.routers import revisions as revisions_router
from src.app.routers import shop_cut_plan as shop_cut_plan_router
from src.app.routers import shop_revisions as shop_revisions_router
from src.app.routers import templating as templating_router
from src.app.service import audit, fab_removal, job_crud

pytestmark = pytest.mark.asyncio

ADMIN, SHOP_USER, CAD_USER = 1, 2, 3
FAB, JOB = 100, 40
T0 = datetime(2026, 12, 20, 9, 0, 0)
MONDAY_8AM = datetime(2027, 1, 4, 8, 0, 0)

TABLES = [
    Status, Department, User, Role, UserRole, AuditTrail, Account, BusinessJob, Fab, FabNotes, ShopNotes,
    Templating, InstallScheduling, InstallCompletion, CostOfStone, Revision, ShopRevision,
    WorkStation, PlanningSection, ShopCutPlan, ShopCutPlanTimerSession,
    DraftingSession, CNCDraftingSession, FinalProgrammingSession, SlabSmithSession,
    OperatorJobTimerSession, InstallerJobTimerSession, TemplaterJobTimerSession,
]
# What archiving a FAB also touches: timer events and CAD session notes.
TABLES += [
    model for model in (
        fab_removal.OperatorJobTimerEvent, fab_removal.TemplaterJobTimerEvent, fab_removal.InstallerJobTimerEvent,
        fab_removal.ShopCutPlanTimerEvent, fab_removal.DraftingSessionNote, fab_removal.CNCDraftingSessionNote,
        fab_removal.FinalProgrammingSessionNote, fab_removal.SlabSmithSessionNote,
    )
]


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


def _seed(sync):
    ins = lambda m, rows: [sync.execute(m.__table__.insert(), _filled(m, r)) for r in rows]
    ins(Status, [{"id": i, "name": slug.title(), "slug": slug, "value_id": v}
                 for i, (slug, v) in enumerate([("on_hold", 0), ("active", 1), ("deleted", 3), ("archived", 6)], 1)])
    ins(Department, [{"id": 1, "name": "Office", "status": 1}, {"id": 2, "name": "Shop", "status": 1},
                     {"id": 3, "name": "CAD", "status": 1}])
    ins(User, [
        {"id": ADMIN, "first_name": "Ada", "last_name": "Admin", "username": "ada", "email": "ada@x",
         "password": "x", "department": 1, "is_super_admin": True},
        {"id": SHOP_USER, "first_name": "Sam", "last_name": "Shop", "username": "sam", "email": "sam@x",
         "password": "x", "department": 2},
        {"id": CAD_USER, "first_name": "Cara", "last_name": "Cad", "username": "cara", "email": "cara@x",
         "password": "x", "department": 3},
    ])
    ins(Role, [{"id": 1, "name": "Shop Lead", "status": 1}, {"id": 2, "name": "Drafter", "status": 1}])
    ins(UserRole, [{"id": 1, "user_id": SHOP_USER, "role_id": 1}, {"id": 2, "user_id": CAD_USER, "role_id": 2}])
    ins(BusinessJob, [{"id": JOB, "name": "Thurman Roberts", "job_number": "15234", "status_id": 1, "created_by": 1,
                       "priority": "Medium", "need_to_invoice": False, "project_value": 1000.0}])
    ins(Fab, [{"id": FAB, "job_id": JOB, "fab_type": "STANDARD", "sales_person_id": 1, "stone_type_id": 1,
               "stone_color_id": 1, "stone_thickness_id": 1, "edge_id": 1, "total_sqft": 40.0, "created_by": 1,
               "current_stage": "drafting", "status_id": 1}])
    ins(WorkStation, [{"id": 1, "name": "Saw 1", "status_id": 1}])
    ins(PlanningSection, [{"id": 1, "plan_name": "Cutting"}])


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync: [m.__table__.create(sync) for m in TABLES])
        await conn.run_sync(_seed)
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as session:
        yield session
    await engine.dispose()


@pytest_asyncio.fixture
async def user(db):
    return await db.get(User, SHOP_USER)


@pytest.fixture(autouse=True)
def _quiet_side_effects(monkeypatch):
    """Notifications and the FAB details read use their own sessions / Postgres-only SQL."""
    monkeypatch.setattr(revisions_router, "notify_fab_event", AsyncMock())
    monkeypatch.setattr(shop_revisions_router, "notify_fab_event", AsyncMock())
    monkeypatch.setattr(fabs_router, "get_fab", AsyncMock(return_value={"ok": True}))


async def _entries(db, **where):
    query = select(AuditTrail).order_by(AuditTrail.id)
    for column, value in where.items():
        query = query.where(getattr(AuditTrail, column) == value)
    return (await db.execute(query)).scalars().all()


def _who(entry):
    return entry.user_id, entry.department, entry.role


SAM = (SHOP_USER, "Shop", "Shop Lead")


# ── the helper itself ────────────────────────────────────────────────────────

async def test_diff_lists_only_the_fields_that_really_changed():
    changed, old, new = audit.diff(
        {"name": "A", "total_sqft": 40.0, "notes": None, "updated_at": T0},
        {"name": "A", "total_sqft": 55.5, "notes": "rush", "updated_at": T0 + timedelta(hours=1)},
    )
    assert changed == ["total_sqft", "notes"]
    assert old == {"total_sqft": 40.0, "notes": None}
    assert new == {"total_sqft": 55.5, "notes": "rush"}


async def test_diff_of_a_new_record_lists_what_was_entered_and_of_a_deleted_one_what_it_held():
    changed, old, new = audit.diff(None, {"fab_id": 1, "notes": None, "created_at": T0, "sequence": 2})
    assert (changed, old, new) == (["fab_id", "sequence"], None, {"fab_id": 1, "sequence": 2})

    changed, old, new = audit.diff({"fab_id": 1, "notes": None, "sequence": 2}, None)
    assert (changed, old, new) == (["fab_id", "sequence"], {"fab_id": 1, "sequence": 2}, None)


async def test_diff_stores_dates_as_text_and_treats_the_same_moment_as_unchanged():
    changed, old, new = audit.diff({"shop_date": T0, "due": T0}, {"shop_date": T0, "due": T0 + timedelta(days=1)})
    assert changed == ["due"]
    assert (old, new) == ({"due": "2026-12-20T09:00:00"}, {"due": "2026-12-21T09:00:00"})


async def test_stage_labels_are_the_names_staff_see():
    assert audit.stage_label("pre_draft_review") == "Pre-Draft Review"
    assert audit.stage_label("slab_smith_request") == "SlabSmith"
    assert audit.stage_label("something_new") == "Something New"
    assert audit.stage_label(None) == "no stage"


async def test_record_change_writes_one_entry_with_who_department_and_role(db, user):
    fab = await db.get(Fab, FAB)
    before = audit.snapshot(fab)
    fab.total_sqft = 55.5
    fab.updated_at = T0 + timedelta(days=1)

    entry = await audit.record_change(db, user, "fabs", fab.id, before, fab, "fab_update", "FAB 100 updated", fab_id=fab.id)
    await db.commit()

    [saved] = await _entries(db)
    assert saved.id == entry.id
    assert (saved.operation, saved.activity_table_name, saved.record_id, saved.fab_id) == ("fab_update", "fabs", FAB, FAB)
    assert saved.changed_fields == ["total_sqft"]
    assert (saved.old_values, saved.new_values) == ({"total_sqft": 40.0}, {"total_sqft": 55.5})
    assert _who(saved) == SAM
    assert saved.activity_message == "FAB 100 updated"


async def test_record_change_writes_nothing_when_nothing_changed(db, user):
    fab = await db.get(Fab, FAB)
    before = audit.snapshot(fab)
    fab.updated_at = T0 + timedelta(days=1)  # bookkeeping only

    assert await audit.record_change(db, user, "fabs", fab.id, before, fab, "fab_update") is None
    await db.commit()
    assert await _entries(db) == []


async def test_record_change_takes_a_user_id_and_marks_a_super_admin(db):
    fab = await db.get(Fab, FAB)
    await audit.record_change(db, ADMIN, "fabs", fab.id, {"total_sqft": 1}, {"total_sqft": 2}, "fab_update")
    await db.commit()
    [saved] = await _entries(db)
    assert _who(saved) == (ADMIN, "Office", "Super Admin")


async def test_a_failed_audit_write_never_blocks_the_change():
    # A database without the audit table: the change is still saved.
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync: [m.__table__.create(sync) for m in (Status, User, Fab)])
        await conn.run_sync(lambda sync: sync.execute(Fab.__table__.insert(), _filled(Fab, {
            "id": FAB, "job_id": JOB, "fab_type": "STANDARD", "sales_person_id": 1, "created_by": 1,
            "current_stage": "drafting", "status_id": 1})))
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as session:
        fab = await session.get(Fab, FAB)
        changes = audit.ChangeLog(session, ADMIN).watch(fab)
        fab.current_stage = "sales_ct"
        assert await changes.save() == []
        await session.commit()
    async with async_sessionmaker(engine, class_=AsyncSession)() as session:
        assert (await session.get(Fab, FAB)).current_stage == "sales_ct"
    await engine.dispose()


async def test_stand_in_sessions_are_left_alone():
    fake_db = SimpleNamespace(execute=AsyncMock(), flush=AsyncMock(), add=AsyncMock())
    changes = audit.ChangeLog(fake_db, SimpleNamespace(id=1)).watch(SimpleNamespace(id=5, current_stage="x"))
    assert await changes.save() == []
    assert await audit.record_change(fake_db, 1, "fabs", 5, {"a": 1}, {"a": 2}, "fab_update") is None
    fake_db.execute.assert_not_called()
    fake_db.flush.assert_not_called()


# ── FAB ──────────────────────────────────────────────────────────────────────

async def test_fab_stage_change_is_recorded_as_a_move_between_stage_names(db, user):
    await fabs_router.update_fab_stage(FAB, FabStageUpdate(current_stage="sales_ct"), db, user)

    [entry] = await _entries(db)
    assert entry.operation == "fab_stage_change"
    assert entry.activity_message == "FAB 100 moved from Drafting to SCT"
    assert (entry.activity_table_name, entry.record_id, entry.fab_id) == ("fabs", FAB, FAB)
    assert "current_stage" in entry.changed_fields
    assert entry.old_values["current_stage"] == "drafting" and entry.new_values["current_stage"] == "sales_ct"
    assert _who(entry) == SAM


async def test_fab_cost_of_stone_is_recorded_with_old_and_new_amounts(db, user):
    await fabs_router.update_fab_cost_of_stone(FAB, FabUpdate(cost_of_stone=250.0), db, user)

    [entry] = await _entries(db)
    assert entry.operation == "fab_cost_of_stone"
    assert set(entry.changed_fields) == {"cost_of_stone", "gp"}
    assert entry.old_values["cost_of_stone"] is None and entry.new_values["cost_of_stone"] == 250.0
    assert (entry.fab_id, _who(entry)) == (FAB, SAM)


# ── Scheduling: templating ───────────────────────────────────────────────────

async def _schedule_templating(db, user):
    await templating_router.schedule_templating(TemplatingScheduleCreate(
        fab_id=FAB, technician_id=CAD_USER, schedule_start_date=T0, schedule_due_date=T0 + timedelta(days=2),
        total_sqft="40"), db, user)
    return (await db.execute(select(Templating).where(Templating.fab_id == FAB))).scalar_one()


async def test_scheduling_templating_records_the_schedule_and_the_stage_move(db, user):
    templating = await _schedule_templating(db, user)

    [created] = await _entries(db, operation="templating_schedule")
    assert (created.activity_table_name, created.record_id, created.fab_id) == ("templatings", templating.id, FAB)
    assert created.old_values is None
    assert created.new_values["technician_id"] == CAD_USER
    assert created.new_values["schedule_start_date"].startswith("2026-12-20")
    assert _who(created) == SAM

    [moved] = await _entries(db, operation="fab_stage_change")
    assert moved.activity_message == "FAB 100 moved from Drafting to Templating"
    assert len(await _entries(db)) == 2


async def test_unscheduling_templating_is_recorded(db, user):
    templating = await _schedule_templating(db, user)
    await templating_router.unschedule_templating(templating.id, db, user)

    [entry] = await _entries(db, operation="templating_unschedule")
    assert entry.changed_fields and "is_templating_schedule" in entry.changed_fields
    assert entry.old_values["is_templating_schedule"] is True and entry.new_values["is_templating_schedule"] is False
    assert (entry.fab_id, _who(entry)) == (FAB, SAM)


async def test_completing_templating_records_the_templating_change_and_the_stage_move(db, user):
    templating = await _schedule_templating(db, user)
    await templating_router.complete_templating(
        templating.id, TemplatingCompleteRequest(actual_sqft="42", notes=["Measured twice"]), db, user)

    [entry] = await _entries(db, operation="templating_complete")
    assert {"is_completed", "total_sqft", "notes"} <= set(entry.changed_fields)
    assert (entry.old_values["total_sqft"], entry.new_values["total_sqft"]) == ("40", "42")
    assert entry.new_values["is_completed"] is True
    stage_moves = await _entries(db, operation="fab_stage_change")
    assert len(stage_moves) == 2 and stage_moves[-1].old_values["current_stage"] == "templating"


# ── Scheduling: install ──────────────────────────────────────────────────────

async def test_install_scheduling_create_update_and_unmark_are_recorded(db, user):
    await install_scheduling_router.create_install_scheduling(
        InstallSchedulingCreate(fab_id=FAB, installer_id=CAD_USER, scheduled_install_date=T0), db, user)
    record = (await db.execute(select(InstallScheduling))).scalar_one()

    [created] = await _entries(db, operation="install_schedule")
    assert (created.activity_table_name, created.record_id, created.fab_id) == ("install_schedulings", record.id, FAB)
    assert created.new_values["installer_id"] == CAD_USER
    [moved] = await _entries(db, operation="fab_stage_change")
    assert moved.activity_message == "FAB 100 moved from Drafting to Install To Schedule"

    await install_scheduling_router.update_install_scheduling(
        record.id, InstallSchedulingUpdate(installer_id=SHOP_USER, scheduled_install_date=T0 + timedelta(days=3)), db, user)
    [updated] = await _entries(db, operation="install_schedule_update")
    assert set(updated.changed_fields) == {"installer_id", "scheduled_install_date"}
    assert (updated.old_values["installer_id"], updated.new_values["installer_id"]) == (CAD_USER, SHOP_USER)
    assert _who(updated) == SAM
    assert len(await _entries(db, operation="fab_stage_change")) == 2

    record.is_completed = True
    await db.commit()
    await install_scheduling_router.unmark_install_scheduling(FAB, db, user)
    [unmarked] = await _entries(db, operation="install_schedule_unmark")
    assert unmarked.changed_fields == ["is_completed"]
    assert (unmarked.old_values, unmarked.new_values) == ({"is_completed": True}, {"is_completed": False})


async def test_install_completion_create_and_update_are_recorded(db, user):
    await install_completion_router.create_install_completion(
        InstallCompletionCreate(fab_id=FAB, installer_id=CAD_USER, install_date=T0), db, user)
    record = (await db.execute(select(InstallCompletion))).scalar_one()

    [created] = await _entries(db, operation="install_completion_create")
    assert (created.activity_table_name, created.record_id, created.fab_id) == ("install_completions", record.id, FAB)
    assert _who(created) == SAM

    await install_completion_router.update_install_completion(
        record.id, InstallCompletionUpdate(completion_notes="Sink cut out on site", install_confirm=True), db, user)
    [updated] = await _entries(db, operation="install_completion_update")
    assert set(updated.changed_fields) == {"completion_notes", "is_confirmed"}
    assert updated.new_values == {"completion_notes": "Sink cut out on site", "is_confirmed": True}


# ── Shop Planning ────────────────────────────────────────────────────────────

def _stage(start=MONDAY_8AM, hours=2.0, sequence=1):
    return ShopCutPlanStageCreate(sequence=sequence, workstation_id=1, planning_section_id=1, operator_ids=[SHOP_USER],
                                  estimated_hours=hours, scheduled_start=start)


async def _create_plan(db, user):
    await shop_cut_plan_router.create_shop_plans(
        ShopCutPlanCreate(fab_id=FAB, estimated_hours=2.0, stages=[_stage()]), db, user)
    return (await db.execute(select(ShopCutPlan))).scalar_one()


async def test_creating_a_shop_plan_is_recorded(db, user):
    plan = await _create_plan(db, user)

    [entry] = await _entries(db)
    assert entry.operation == "shop_plan_create"
    assert entry.activity_message == "Shop plan added for FAB 100: Cutting at Saw 1"
    assert (entry.activity_table_name, entry.record_id, entry.fab_id) == ("shop_cut_plans", plan.id, FAB)
    assert entry.new_values["workstation_id"] == 1 and entry.new_values["estimated_hours"] == 2.0
    assert _who(entry) == SAM


async def test_changing_a_shop_plan_records_only_what_changed(db, user):
    plan = await _create_plan(db, user)
    await shop_cut_plan_router.update_shop_plan(
        plan.id, ShopCutPlanUpdate(notes="Use the new blade", stage=_stage(hours=3.0)), db, user)

    [entry] = await _entries(db, operation="shop_plan_update")
    assert set(entry.changed_fields) == {"estimated_hours", "notes"}
    assert entry.old_values == {"estimated_hours": 2.0, "notes": None}
    assert entry.new_values == {"estimated_hours": 3.0, "notes": "Use the new blade"}
    assert (entry.record_id, entry.fab_id, _who(entry)) == (plan.id, FAB, SAM)


async def test_rescheduling_and_unscheduling_a_shop_plan_are_recorded(db, user):
    plan = await _create_plan(db, user)
    await shop_cut_plan_router.reschedule_shop_plan(
        plan.id, shop_cut_plan_router.RescheduleShopPlanRequest(scheduled_start=MONDAY_8AM + timedelta(days=1)), db, user)
    [moved] = await _entries(db, operation="shop_plan_reschedule")
    assert moved.changed_fields == ["scheduled_start_date"]
    assert moved.old_values["scheduled_start_date"].startswith("2027-01-04")
    assert moved.new_values["scheduled_start_date"].startswith("2027-01-05")

    await shop_cut_plan_router.unschedule_shop_plan(plan.id, db, user)
    [cleared] = await _entries(db, operation="shop_plan_unschedule")
    assert cleared.changed_fields == ["scheduled_start_date"]
    assert cleared.new_values == {"scheduled_start_date": None}


async def test_deleting_a_shop_plan_keeps_what_it_held(db, user):
    plan = await _create_plan(db, user)
    plan_id = plan.id
    await shop_cut_plan_router.delete_shop_plan(plan_id, db, user)

    [entry] = await _entries(db, operation="shop_plan_delete")
    assert (entry.record_id, entry.fab_id, entry.new_values) == (plan_id, FAB, None)
    assert entry.old_values["workstation_id"] == 1 and entry.old_values["user_id"] == SHOP_USER
    assert (await db.execute(select(ShopCutPlan))).scalar_one_or_none() is None


async def test_cut_list_shop_date_and_update_are_recorded(db, user):
    await cut_list_router.schedule_shop_date(
        FAB, CutListScheduleUpdate(shop_date_schedule=MONDAY_8AM, no_of_pieces=4, edging_linft=12.5), db, user)
    [scheduled] = await _entries(db, operation="shop_date_schedule")
    assert {"shop_date_schedule", "no_of_pieces", "edging_linft", "current_stage"} <= set(scheduled.changed_fields)
    assert scheduled.old_values["shop_date_schedule"] is None
    assert scheduled.new_values["shop_date_schedule"].startswith("2027-01-04")
    assert (scheduled.new_values["no_of_pieces"], scheduled.new_values["edging_linft"]) == (4, 12.5)
    assert (scheduled.fab_id, _who(scheduled)) == (FAB, SAM)

    await cut_list_router.update_cut_list(FAB, CutListUpdate(fp_not_needed=True), db, user)
    [updated] = await _entries(db, operation="cut_list_update")
    assert updated.changed_fields == ["fp_not_needed"]
    assert updated.new_values == {"fp_not_needed": True}


async def test_final_programming_shop_date_and_completion_are_recorded(db, user):
    await final_programming_router.schedule_shop_date(
        FAB, FinalProgrammingScheduleShopDate(shop_date_schedule=MONDAY_8AM, wj_linft=8.0), db, user)
    [scheduled] = await _entries(db, operation="shop_date_schedule")
    assert set(scheduled.changed_fields) == {"shop_date_schedule", "wj_linft"}
    assert scheduled.new_values["wj_linft"] == 8.0

    await final_programming_router.complete_final_programming(
        FAB, FinalProgrammingComplete(final_programming_complete=True), db, user)
    [completed] = await _entries(db, operation="final_programming_complete")
    assert {"final_programming_complete", "final_programming_completed_date"} <= set(completed.changed_fields)
    assert completed.new_values["final_programming_complete"] is True


# ── Cost of Stone ────────────────────────────────────────────────────────────

async def test_cost_of_stone_record_create_and_update_are_recorded(db, user):
    await cost_of_stone_router.create_cost_of_stone(
        CostOfStoneCreate(fab_id=FAB, total_sqft="40", cost_per_sqft="12.50"), db, user)
    record = (await db.execute(select(CostOfStone))).scalar_one()
    [created] = await _entries(db, operation="cost_of_stone_create")
    assert (created.activity_table_name, created.record_id, created.fab_id) == ("cost_of_stones", record.id, FAB)
    assert created.new_values["cost_per_sqft"] == "12.50"

    await cost_of_stone_router.update_cost_of_stone(record.id, CostOfStoneUpdate(cost_per_sqft="14.00"), db, user)
    [updated] = await _entries(db, operation="cost_of_stone_update")
    assert updated.changed_fields == ["cost_per_sqft"]
    assert (updated.old_values, updated.new_values) == ({"cost_per_sqft": "12.50"}, {"cost_per_sqft": "14.00"})
    assert _who(updated) == SAM


# ── Revisions ────────────────────────────────────────────────────────────────

async def test_requesting_and_completing_a_revision_are_recorded(db, user):
    await revisions_router.create_revision(
        RevisionCreate(fab_id=FAB, revision_type="CAD", revision_reason="Move the sink", requested_by=SHOP_USER), db, user)
    revision = (await db.execute(select(Revision))).scalar_one()

    [created] = await _entries(db, operation="revision_create")
    assert (created.activity_table_name, created.record_id, created.fab_id) == ("revisions", revision.id, FAB)
    assert created.new_values["revision_reason"] == "Move the sink"
    [to_revision] = await _entries(db, operation="fab_stage_change")
    assert to_revision.activity_message == "FAB 100 moved from Drafting to Revision"

    await revisions_router.update_revision(revision.id, RevisionUpdate(revision_notes="Done", is_completed=True), db, user)
    [completed] = await _entries(db, operation="revision_complete")
    assert {"revision_notes", "is_completed", "actual_end_date"} <= set(completed.changed_fields)
    assert completed.new_values["is_completed"] is True
    back = (await _entries(db, operation="fab_stage_change"))[-1]
    assert back.activity_message == "FAB 100 moved from Revision to SCT"
    assert _who(back) == SAM


async def test_shop_revision_request_and_completion_are_recorded(db, user):
    await shop_revisions_router.create_shop_revision(
        ShopRevisionCreate(fab_id=FAB, revision_note="Chipped edge", shop_revision_type="Recut"),
        BackgroundTasks(), db, user)
    revision = (await db.execute(select(ShopRevision))).scalar_one()
    [created] = await _entries(db, operation="shop_revision_create")
    assert (created.activity_table_name, created.record_id, created.fab_id) == ("shop_revisions", revision.id, FAB)
    assert created.new_values["revision_note"] == "Chipped edge"

    await shop_revisions_router.complete_shop_revision(revision.id, None, db, user)
    [completed] = await _entries(db, operation="shop_revision_complete")
    assert {"revision_completed", "completed_at"} <= set(completed.changed_fields)
    assert (completed.old_values["revision_completed"], completed.new_values["revision_completed"]) == (False, True)
    assert _who(completed) == SAM


# ── Jobs ─────────────────────────────────────────────────────────────────────

async def test_job_update_records_only_changed_fields_with_department(db, user):
    actor = await audit.actor_for(db, user)
    await job_crud.update_job(db, JOB, JobUpdate(name="Thurman Roberts", project_value=1500.0), SHOP_USER, actor=actor)

    [entry] = await _entries(db)
    assert (entry.operation, entry.activity_table_name, entry.record_id) == ("UPDATE", "business_jobs", JOB)
    assert entry.changed_fields == ["project_value"]
    assert (entry.old_values, entry.new_values) == ({"project_value": 1000.0}, {"project_value": 1500.0})
    assert _who(entry) == SAM


async def test_job_update_that_changes_nothing_writes_no_entry(db, user):
    await job_crud.update_job(db, JOB, JobUpdate(name="Thurman Roberts"), SHOP_USER, actor=await audit.actor_for(db, user))
    assert await _entries(db) == []


async def test_need_to_invoice_and_invoiced_are_recorded(db, user):
    actor = await audit.actor_for(db, user)
    await job_crud.toggle_job_invoice_flag(db, JOB, SHOP_USER, note="Deposit due", actor=actor)
    [flagged] = await _entries(db, operation="job_invoice_flag")
    assert set(flagged.changed_fields) == {"need_to_invoice", "invoice_note"}
    assert flagged.old_values == {"need_to_invoice": False, "invoice_note": None}
    assert flagged.new_values == {"need_to_invoice": True, "invoice_note": "Deposit due"}
    assert flagged.activity_message == "Job 15234 added to Need To Invoice"
    assert _who(flagged) == SAM

    await job_crud.mark_job_invoiced(db, JOB, SHOP_USER, actor=actor)
    [invoiced] = await _entries(db, operation="job_mark_invoiced")
    assert set(invoiced.changed_fields) == {"need_to_invoice", "invoiced_at"}
    assert invoiced.new_values["need_to_invoice"] is False and invoiced.new_values["invoiced_at"]


# ── FAB edit form, FAB removal ───────────────────────────────────────────────

async def test_editing_a_fab_records_the_changed_fields_and_a_hold_set_from_the_form(db, user):
    await fabs_router.update_fab(FAB, FabUpdate(total_sqft=55.5, status_id=0), db, user)

    [updated] = await _entries(db, operation="fab_update")
    assert updated.changed_fields == ["total_sqft"]
    assert (updated.old_values, updated.new_values) == ({"total_sqft": 40.0}, {"total_sqft": 55.5})
    assert (updated.fab_id, _who(updated)) == (FAB, SAM)

    # Putting the FAB on hold from the edit form is the same hold event as the switch.
    [held] = await _entries(db, operation="fab_hold")
    assert held.changed_fields == ["status_id"] and held.new_values["status_id"] == 0
    assert len(await _entries(db)) == 2


async def test_archiving_and_restoring_a_fab_carry_department_role_and_the_fab_link(db):
    await fab_removal.remove_fab(db, FAB, "archive", "Customer cancelled the order", SHOP_USER)
    await db.commit()
    [archived] = await _entries(db, operation="fab_archive")
    assert (archived.fab_id, _who(archived)) == (FAB, SAM)
    assert "Customer cancelled the order" in archived.activity_message

    await fab_removal.restore_fab(db, FAB, ADMIN)
    await db.commit()
    [restored] = await _entries(db, operation="fab_restore")
    assert (restored.fab_id, _who(restored)) == (FAB, (ADMIN, "Office", "Super Admin"))


async def test_clearing_the_shop_est_completion_date_is_linked_to_the_fab(db, user):
    fab = await db.get(Fab, FAB)
    fab.shop_est_completion_date = T0
    await db.commit()

    await fabs_router.update_fab(FAB, FabUpdate(shop_est_completion_date=None), db, user)

    [cleared] = await _entries(db, operation="shop_est_completion_cleared")
    assert (cleared.fab_id, cleared.record_id) == (FAB, FAB)
    # One entry for the clear, not a second generic "FAB updated" for the same fields.
    assert await _entries(db, operation="fab_update") == []
