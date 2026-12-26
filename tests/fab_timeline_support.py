"""Shared database set-up for the Reporting v2 tests (time in stage, SLA delays).

One fixture FAB (9001) has a known date for every stage, a hold and weekends in between:

    Mon 2 Nov 09:00   FAB created
    Wed 4 Nov 15:00   template completed            Templating         2 days
    Thu 5 Nov 10:00   pre-draft review completed    Pre-draft review   1 day
    Mon 9 Nov 11:00   drafting completed            Drafting           3 days (49 weekday hours, part of a day = a day)
    Tue 10 Nov 16:00  SlabSmith completed           SlabSmith          1 day  (from drafting completed)
    Wed 11 Nov 09:00  revision requested
    Thu 12 Nov 14:00  revision completed            Revisions          1 day
    Fri 13 Nov 10:00  SCT completed                 SCT                4 days (from drafting completed)
    Tue 17 Nov 12:00  final programming completed   Final Programming  2 days (weekend skipped)
    Wed 18 Nov 09:00  CNC programming completed     CNC Programming    1 day
    Thu 19 Nov        shop date
    Mon 23 Nov 10:00  last cut plan finished        Cut                2 days (weekend skipped)
    Wed 25 Nov        shop est. completion          Fabrication        2 days
    Mon 30 Nov 16:00  install completed             Install            3 days (weekend skipped)

    On hold Tue 10 Nov 12:00 to Thu 12 Nov 12:00: 2 working days, inside SCT.

    Job side 2+1+3+4+2+1 = 13, Shop side 2+2 = 4, total 17.
"""
import uuid
from datetime import datetime

from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

import src.app.database.model_registry  # noqa: F401
from src.app.database.account import Account
from src.app.database.action_menu import ActionMenu
from src.app.database.audit_trail import AuditTrail
from src.app.database.business_job import BusinessJob
from src.app.database.edge import Edge
from src.app.database.fab import Fab
from src.app.database.installer_job_timer_session import InstallerJobTimerSession
from src.app.database.operator_job_timer_session import OperatorJobTimerSession
from src.app.database.permission import Permission
from src.app.database.role import Role
from src.app.database.role_permission import RolePermission
from src.app.database.service_level_setting import ServiceLevelSetting
from src.app.database.shop_cut_plan import ShopCutPlan
from src.app.database.shop_cut_plan_timer_session import ShopCutPlanTimerSession
from src.app.database.status import Status
from src.app.database.stone_color import StoneColor
from src.app.database.stone_thickness import StoneThickness
from src.app.database.stone_type import StoneType
from src.app.database.templater_job_timer_session import TemplaterJobTimerSession
from src.app.database.user import User
from src.app.database.user_role import UserRole
from src.app.database.work_station import WorkStation
from src.app.interface.generated_schemas import (
    CNCDrafting,
    CNCDraftingSession,
    DraftingSession,
    FinalProgrammingSession,
    InstallCompletion,
    PlanningSection,
    Revision,
    SlabSmithSession,
)

TABLES = [
    Status, User, Role, UserRole, ActionMenu, Permission, RolePermission, Account, BusinessJob, StoneType,
    StoneColor, StoneThickness, Edge, Fab, PlanningSection, WorkStation, ShopCutPlan, ShopCutPlanTimerSession,
    OperatorJobTimerSession, TemplaterJobTimerSession, InstallerJobTimerSession, CNCDrafting, CNCDraftingSession,
    DraftingSession, SlabSmithSession, FinalProgrammingSession, Revision, InstallCompletion, AuditTrail,
    ServiceLevelSetting,
]

# "Now" for every test: Tuesday 1 December 2026, noon.
NOW = datetime(2026, 12, 1, 12, 0)
FIXTURE_FAB_ID = 9001

FIXTURE_FAB = {
    "id": FIXTURE_FAB_ID, "job_id": 1, "fab_type": "STANDARD", "current_stage": "install_completion", "status_id": 1,
    "created_at": datetime(2026, 11, 2, 9),
    "template_completed_date": datetime(2026, 11, 4, 15),
    "predraft_completed_date": datetime(2026, 11, 5, 10),
    "draft_completed_date": datetime(2026, 11, 9, 11),
    "slabsmith_completed_date": datetime(2026, 11, 10, 16),
    "revision_completed_date": datetime(2026, 11, 12, 14),
    "sct_completed_date": datetime(2026, 11, 13, 10),
    "final_programming_completed_date": datetime(2026, 11, 17, 12),
    "shop_date_schedule": datetime(2026, 11, 19),
    "shop_est_completion_date": datetime(2026, 11, 25),
}
# Working days per stage for the fixture FAB (see the module docstring).
FIXTURE_STAGE_DAYS = {
    "templating": 2, "pre_draft_review": 1, "drafting": 3, "sales_ct": 4, "slab_smith": 1, "revision": 1,
    "final_programming": 2, "cnc_programming": 1, "cut": 2, "fabrication": 2, "install": 3,
}
FIXTURE_JOB_DAYS, FIXTURE_SHOP_DAYS = 13, 4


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
        fillers = {datetime: datetime(2026, 1, 1), int: 0, float: 0.0, bool: False, uuid.UUID: uuid.uuid4()}
        out[col.name] = fillers.get(py, "")
    return out


def fab_row(fab_id, **values):
    return {
        "id": fab_id, "job_id": 1, "fab_type": "STANDARD", "sales_person_id": 1, "stone_type_id": 1,
        "stone_color_id": 1, "stone_thickness_id": 1, "edge_id": 1, "total_sqft": 40.0, "status_id": 1,
        "created_by": 1, "created_at": datetime(2026, 11, 2, 9), "template_needed": True,
        "final_programming_needed": True, "fp_not_needed": False, "is_migrated": False,
        **values,
    }


def hold_event(fab_id, at, on_hold, status_code=200):
    return {
        "activity_message": f"PATCH /api/v1/fabs/{fab_id}/hold -> {status_code}", "operation": "PATCH", "user_id": 1,
        "resource_type": "fabs", "activity_table_name": "fabs", "record_id": fab_id,
        "request_path": f"/api/v1/fabs/{fab_id}/hold", "request_method": "PATCH",
        "response_status_code": status_code, "new_values": {"query": {"on_hold": "true" if on_hold else "false"}},
        "created_at": at,
    }


def sla_setting(stage_name, target_days, at_risk_days=0.0, fab_type="DEFAULT", is_applicable=True):
    return {"fab_type": fab_type, "stage_name": stage_name, "target_days": target_days,
            "at_risk_days": at_risk_days, "is_applicable": is_applicable, "created_at": datetime(2026, 1, 1)}


def seed_base(insert):
    """Lookups, people, one account with one job, and the fixture FAB with all its history."""
    insert(Status, [
        {"id": 1, "name": "On hold", "slug": "on_hold", "value_id": 0},
        {"id": 2, "name": "Active", "slug": "active", "value_id": 1},
        {"id": 3, "name": "Deleted", "slug": "deleted", "value_id": 3},
        {"id": 4, "name": "Archived", "slug": "archived", "value_id": 4},
    ])
    insert(User, [
        {"id": 1, "first_name": "Ada", "last_name": "Admin", "email": "ada@example.test", "username": "ada",
         "password": "x", "is_super_admin": True},
        {"id": 2, "first_name": "Sam", "last_name": "Shop", "email": "sam@example.test", "username": "sam",
         "password": "x", "is_super_admin": False},
    ])
    insert(Account, [{"id": 1, "name": "Smith Homes", "status_id": 1, "created_by": 1},
                     {"id": 2, "name": "Lake Builders", "status_id": 1, "created_by": 1}])
    insert(BusinessJob, [
        {"id": 1, "name": "12 Oak Lane", "job_number": "21076", "account_id": 1, "status_id": 1, "created_by": 1},
        {"id": 2, "name": "9 Elm Court", "job_number": "21077", "account_id": 1, "status_id": 1, "created_by": 1},
        {"id": 3, "name": "4 Lake View", "job_number": "21080", "account_id": 2, "status_id": 1, "created_by": 1},
    ])
    insert(StoneType, [{"id": 1, "name": "Quartz", "status_id": 1, "created_by": 1}])
    insert(StoneColor, [{"id": 1, "name": "Celestial Sky", "status_id": 1, "created_by": 1}])
    insert(PlanningSection, [
        {"id": 1, "plan_name": "CUT - SAW", "status_id": 1, "created_by": 1},
        {"id": 2, "plan_name": "CUT - WJ", "status_id": 1, "created_by": 1},
        {"id": 3, "plan_name": "EDGING", "status_id": 1, "created_by": 1},
    ])
    insert(WorkStation, [{"id": 1, "name": "Edger 1", "status_id": 1, "created_by": 1, "planning_section_id": 3}])

    insert(Fab, [fab_row(**{"fab_id": FIXTURE_FAB["id"], **{k: v for k, v in FIXTURE_FAB.items() if k != "id"}})])
    insert(Revision, [{"id": 1, "fab_id": FIXTURE_FAB_ID, "revision_type": "cad", "requested_by": 1, "status_id": 1,
                       "is_completed": True, "created_at": datetime(2026, 11, 11, 9),
                       "actual_end_date": datetime(2026, 11, 12, 13)}])
    insert(CNCDrafting, [{"id": 1, "fab_id": FIXTURE_FAB_ID, "drafter_id": 1, "status_id": 3, "is_completed": True,
                          "drafter_end_date": datetime(2026, 11, 18, 9)}])
    insert(ShopCutPlan, [
        {"id": 1, "fab_id": FIXTURE_FAB_ID, "workstation_id": 1, "planning_section_id": 1, "user_id": 2, "sequence": 1,
         "estimated_hours": 2.0, "work_percentage": 100, "created_by": 1,
         "actual_start_date": datetime(2026, 11, 19, 8), "actual_end_date": datetime(2026, 11, 20, 15)},
        {"id": 2, "fab_id": FIXTURE_FAB_ID, "workstation_id": 1, "planning_section_id": 2, "user_id": 2, "sequence": 2,
         "estimated_hours": 2.0, "work_percentage": 100, "created_by": 1,
         "actual_start_date": datetime(2026, 11, 20, 9), "actual_end_date": datetime(2026, 11, 23, 10)},
        {"id": 3, "fab_id": FIXTURE_FAB_ID, "workstation_id": 1, "planning_section_id": 3, "user_id": 2, "sequence": 3,
         "estimated_hours": 3.0, "work_percentage": 100, "created_by": 1,
         "actual_start_date": datetime(2026, 11, 23, 13), "actual_end_date": datetime(2026, 11, 24, 16)},
    ])
    insert(InstallCompletion, [{"id": 1, "fab_id": FIXTURE_FAB_ID, "installer_id": 2, "status_id": 1,
                                "is_completed": True, "install_date": datetime(2026, 11, 30),
                                "completion_date": datetime(2026, 11, 30, 16)}])
    # Timers: 3h templating, 5h drafting, 1h revision (drafting session after drafting was completed),
    # 30m SlabSmith, 2h final programming, 1h CNC programming, 4h cut (2h per cut plan),
    # 3h edging plan + 1h operator timer at the edger = 4h fabrication, 6h install.
    insert(TemplaterJobTimerSession, [{"id": 1, "job_id": 1, "fab_id": FIXTURE_FAB_ID, "templater_id": 2,
                                       "status": "stopped", "session_start_at": datetime(2026, 11, 3, 9),
                                       "total_work_seconds": 3 * 3600, "created_by": 2}])
    insert(DraftingSession, [
        {"id": 1, "fab_id": FIXTURE_FAB_ID, "drafter_id": 1, "status": "completed",
         "session_start_time": datetime(2026, 11, 6, 9), "total_time_spent": 5 * 3600},
        {"id": 2, "fab_id": FIXTURE_FAB_ID, "drafter_id": 1, "status": "completed",
         "session_start_time": datetime(2026, 11, 11, 10), "total_time_spent": 3600},
    ])
    insert(SlabSmithSession, [{"id": 1, "fab_id": FIXTURE_FAB_ID, "user_id": 1, "status": "completed",
                               "session_start_time": datetime(2026, 11, 10, 14), "total_time_spent": 1800}])
    insert(FinalProgrammingSession, [{"id": 1, "fab_id": FIXTURE_FAB_ID, "user_id": 1, "status": "completed",
                                      "session_start_time": datetime(2026, 11, 17, 9), "total_time_spent": 2 * 3600}])
    insert(CNCDraftingSession, [{"id": 1, "fab_id": FIXTURE_FAB_ID, "drafter_id": 1, "status": "completed",
                                 "session_start_time": datetime(2026, 11, 18, 8), "total_time_spent": 3600}])
    insert(ShopCutPlanTimerSession, [
        {"id": 1, "shop_cut_plan_id": 1, "operator_id": 2, "status": "stopped", "created_by": 2,
         "session_start_at": datetime(2026, 11, 19, 8), "total_work_seconds": 2 * 3600},
        {"id": 2, "shop_cut_plan_id": 2, "operator_id": 2, "status": "stopped", "created_by": 2,
         "session_start_at": datetime(2026, 11, 20, 9), "total_work_seconds": 2 * 3600},
        {"id": 3, "shop_cut_plan_id": 3, "operator_id": 2, "status": "stopped", "created_by": 2,
         "session_start_at": datetime(2026, 11, 23, 13), "total_work_seconds": 3 * 3600},
    ])
    insert(OperatorJobTimerSession, [{"id": 1, "job_id": 1, "fab_id": FIXTURE_FAB_ID, "operator_id": 2,
                                      "workstation_id": 1, "status": "stopped", "created_by": 2,
                                      "session_start_at": datetime(2026, 11, 24, 9), "total_work_seconds": 3600}])
    insert(InstallerJobTimerSession, [{"id": 1, "job_id": 1, "fab_id": FIXTURE_FAB_ID, "installer_id": 2,
                                       "status": "stopped", "created_by": 2,
                                       "session_start_at": datetime(2026, 11, 30, 8), "total_work_seconds": 6 * 3600}])
    insert(AuditTrail, [
        hold_event(FIXTURE_FAB_ID, datetime(2026, 11, 10, 12), True),
        hold_event(FIXTURE_FAB_ID, datetime(2026, 11, 12, 12), False),
    ])


async def make_database(extra_seed=None):
    """An in-memory database with the fixture FAB; ``extra_seed(insert)`` adds more rows."""
    engine = create_async_engine("sqlite+aiosqlite://")

    def seed(sync):
        def insert(model, rows):
            for row in rows:  # one at a time: rows of a model don't all set the same columns
                sync.execute(model.__table__.insert(), _filled(model, row))
        seed_base(insert)
        if extra_seed is not None:
            extra_seed(insert)

    async with engine.begin() as conn:
        await conn.run_sync(lambda sync: [model.__table__.create(sync) for model in TABLES])
        await conn.run_sync(seed)
    return engine, async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
