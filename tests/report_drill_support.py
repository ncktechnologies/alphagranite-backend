"""Made-up work for the report drill-down tests: random but repeatable, spread over the last 70 days.

Every case in which a figure and a FAB list could disagree is in it: FABs archived or deleted
after they were installed, FABs with several installs, templates, revisions or timer sessions,
a FAB in two shop stages at once, and an install whose FAB no longer exists.
"""
import random
from datetime import datetime, timedelta

from sqlalchemy import text
from sqlmodel import SQLModel

from src.app.database.department import Department
from src.app.database.installer_rate_history import InstallerRateHistory
from src.app.interface.generated_schemas import Templating
from tests.fab_timeline_support import (
    Account, BusinessJob, Edge, Fab, InstallCompletion, InstallerJobTimerSession, PlanningSection, Revision,
    ServiceLevelSetting, ShopCutPlan, Status, StoneColor, StoneThickness, StoneType, User, WorkStation, _filled, fab_row, sla_setting,
)

ADMIN, SALES, INSTALLERS = 1, (2, 3), (4, 5, 6)
ACTIVE, ON_HOLD, ARCHIVED, DELETED = 1, 0, 8, 9
FAB_IDS = range(1001, 1161)
SECTIONS = {1: "Cut - Saw", 2: "Cut - WJ", 3: "Edging", 4: "Miter", 5: "CNC", 6: "Resurfacing"}
STAGES = [
    "templating", "pre_draft_review", "drafting", "sales_ct", "slab_smith_request", "revisions", "final_programming",
    "cut_list", "shop", "shop", "shop", "install_scheduling", "install_completion",
]


def create_tables(connection):
    metadata = SQLModel.metadata
    for table in metadata.tables.values():
        for foreign_key in list(table.foreign_keys):
            try:
                foreign_key.column
            except Exception:  # points at a table the models do not define
                table.constraints.discard(foreign_key.constraint)
                foreign_key.parent.foreign_keys.discard(foreign_key)
                table.foreign_keys.discard(foreign_key)
    # The unused legacy `jobs` table ships multi-statement index DDL that asyncpg refuses.
    legacy = {"jobs"} | {
        table.name for table in metadata.tables.values()
        if any(foreign_key.target_fullname.startswith("jobs.") for foreign_key in table.foreign_keys)
    }
    metadata.create_all(connection, tables=[table for table in metadata.tables.values() if table.name not in legacy])


def seed(connection, now: datetime):
    """Empties the database and fills it. ``now`` is the time of the test run."""
    pick = random.Random(20261226)
    names = connection.execute(text("SELECT string_agg(quote_ident(tablename), ', ') FROM pg_tables WHERE schemaname = 'public'"))
    connection.execute(text(f"TRUNCATE {names.scalar()} CASCADE"))

    def insert(model, rows):
        for row in rows:
            connection.execute(model.__table__.insert(), _filled(model, row))

    def ago(low, high):
        return now - timedelta(days=pick.randint(low, high), hours=pick.randint(0, 5))

    insert(Status, [{"id": n, "value_id": value, "name": slug.title(), "slug": slug} for n, (value, slug) in enumerate(
        [(ACTIVE, "active"), (ON_HOLD, "on-hold"), (ARCHIVED, "archived"), (DELETED, "deleted")], 1)])
    people = ["Alex Morgan", "Dana Reed", "Sam Ortiz", "Chris Lane", "Pat Quinn", "Robin Hale"]
    insert(User, [{"id": n, "first_name": name.split()[0], "last_name": name.split()[1], "username": name.split()[0].lower(),
                   "email": f"user{n}@example.test", "is_super_admin": n == ADMIN} for n, name in enumerate(people, 1)])
    insert(Department, [{"id": n, "name": name, "status_id": 1, "created_by": 1} for n, name in enumerate(["Fabrication", "Install", "Templating"], 1)])
    insert(Account, [{"id": n, "name": name, "status_id": 1, "created_by": 1} for n, name in enumerate(["Lakeside Homes", "Cedar Creek Builders", "Harbor Kitchens"], 1)])
    insert(BusinessJob, [{"id": n, "job_number": str(21000 + n), "name": f"Kitchen {n}", "account_id": n % 3 + 1, "priority": "Medium", "need_to_invoice": False,
                          "status_id": 2 if n % 7 == 0 else 1, "created_by": 1, "created_at": now - timedelta(days=90)} for n in range(1, 41)])
    lookup = {"id": 1, "status_id": 1, "created_by": 1}
    insert(StoneType, [{**lookup, "name": "Quartz"}])
    insert(StoneColor, [{**lookup, "name": "Celestial Sky"}])
    insert(StoneThickness, [{**lookup, "thickness": "3CM"}])
    insert(Edge, [{**lookup, "name": "Eased"}])
    insert(PlanningSection, [{**lookup, "id": n, "plan_name": name} for n, name in SECTIONS.items()])
    insert(WorkStation, [{**lookup, "id": n, "name": name, "planning_section_id": n} for n, name in SECTIONS.items()])
    insert(ServiceLevelSetting, [sla_setting(stage, days, 2.0) for stage, days in [("Pre-Draft Review", 3.0), ("Drafting", 5.0), ("SCT", 8.0)]])
    insert(InstallerRateHistory, [{"id": n, "installer_id": n, "hourly_rate": 20.0 + n, "effective_from": datetime(2020, 1, 1), "is_active": True,
                                   "created_by": 1} for n in INSTALLERS])

    fabs, installs, templates, plans, revisions, sessions = [], [], [], [], [], []
    for fab_id in FAB_IDS:
        stage, created = pick.choice(STAGES), ago(2, 70)
        redo = pick.random() < 0.25
        fabs.append(fab_row(
            fab_id, job_id=pick.randint(1, 40), fab_type="AG Redo" if redo else pick.choice(["Standard", "Standard", "Fab Only", "Resurface"]),
            current_stage=stage, created_at=created, updated_at=min(created + timedelta(days=pick.randint(0, 40)), now - timedelta(hours=1)),
            status_id=pick.choices([ACTIVE, ON_HOLD, ARCHIVED, DELETED], [84, 6, 5, 5])[0], sales_person_id=pick.choice(SALES),
            total_sqft=round(pick.uniform(18, 95), 2), saw_cut_lnft=round(pick.uniform(5, 40), 2), revenue=round(pick.uniform(1500, 9000), 2),
            gp=round(pick.uniform(300, 3000), 2), cost_per_sqft=round(pick.uniform(9, 30), 2), template_needed=pick.random() < 0.8,
            revised=pick.random() < 0.2, input_area=pick.choice(["Kitchen", "Bar", "Laundry"]),
            redo_department=pick.choice([None, 1, 2, 3]) if redo else None, redo_requested_by=pick.choice([None, *SALES]) if redo else None,
            redo_total_sqft=round(pick.uniform(5, 40), 2) if redo else None, template_completed_date=created + timedelta(days=1),
        ))
        if stage == "revisions":
            revisions += [{"fab_id": fab_id, "revision_type": "cad", "requested_by": 1, "status_id": 1, "created_at": created + timedelta(days=1 + n)}
                          for n in range(pick.choice([1, 2, 3]))]
        for section in pick.sample(list(SECTIONS), pick.choice([1, 2, 3])) if stage == "shop" else [1, 2] if pick.random() < 0.6 else []:
            done = pick.random() < 0.8
            plans.append({"fab_id": fab_id, "workstation_id": section, "planning_section_id": section, "user_id": 1, "estimated_hours": 2.0, "created_by": 1,
                          "work_percentage": 100 if done else 40, "actual_end_date": ago(0, 40) if done else None, "updated_at": ago(0, 40), "created_at": created})
        for _ in range(pick.choice([1, 1, 2])):
            templates.append({"fab_id": fab_id, "technician_id": 4, "status_id": 1, "created_at": created, "actual_end_date": ago(0, 60),
                              "total_sqft": str(round(pick.uniform(18, 95), 2)), "is_completed": pick.random() < 0.8})
        if stage == "install_completion" or pick.random() < 0.15:
            for _ in range(pick.choice([1, 1, 2])):
                at, installer = ago(0, 45), pick.choice(INSTALLERS)
                installs.append({"fab_id": fab_id, "installer_id": installer, "install_date": at, "completion_date": at if pick.random() < 0.9 else None,
                                 "total_sqft_installed": str(round(pick.uniform(18, 95), 2)), "is_completed": pick.random() < 0.85, "status_id": 1, "created_at": at})
                sessions += [{"job_id": 1, "fab_id": fab_id, "installer_id": installer, "installer_role": "lead", "status": "stopped", "session_start_at": at,
                              "total_work_seconds": pick.randint(1, 5) * 1800, "total_pause_seconds": 600, "sqft_installed": 10.0, "sqft_not_installed": 0.0,
                              "created_by": 1, "created_at": at} for _ in range(pick.choice([1, 2]))]
    # The FAB of this install is gone from the database.
    installs.append({"fab_id": 99999, "installer_id": 4, "install_date": now, "completion_date": now, "total_sqft_installed": "12.5",
                     "is_completed": True, "status_id": 1, "created_at": now})
    for model, rows in ((Fab, fabs), (InstallCompletion, installs), (Templating, templates), (ShopCutPlan, plans), (Revision, revisions), (InstallerJobTimerSession, sessions)):
        insert(model, rows)
