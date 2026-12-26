"""The starting points of the custom reports give the numbers of the reports they stand for.

Needs Postgres: set FAB_LIST_TEST_DATABASE_URL to a throwaway database (never a real one:
tables are created and emptied). Skipped otherwise.
"""
import os
from datetime import date, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import Boolean, Integer, Numeric, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.app.custom_reports import service
from src.app.custom_reports.data_sets import DATA_SETS
from src.app.custom_reports.templates import TEMPLATES
from src.app.database.department import Department
from src.app.database.fab import Fab
from src.app.database.fab_notes import FabNotes
from src.app.database.installer_job_timer_session import InstallerJobTimerSession
from src.app.database.installer_rate_history import InstallerRateHistory
from src.app.database.service_level_setting import ServiceLevelSetting
from src.app.database.shop_cut_plan import ShopCutPlan
from src.app.database.templater_job_timer_session import TemplaterJobTimerSession
from src.app.database.user import User
from src.app.interface.generated_schemas import CNCDrafting, Drafting, InstallCompletion, Revision, ShopRevision, Templating
from src.app.utils.helpers import APP_TIMEZONE_NAME, app_today
from tests import test_custom_reports as base
from tests.custom_report_checks import ALL_ACCESS, mismatches

DATABASE_URL = os.getenv("FAB_LIST_TEST_DATABASE_URL")
pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(not DATABASE_URL, reason="needs a throwaway Postgres database")]

TODAY = app_today()
MONTH = TODAY.replace(day=1)


def _filler(column):
    """Something for a required column the test doesn't care about."""
    if str(column.type).startswith("DATETIME"):
        return datetime.combine(MONTH, datetime.min.time())
    if isinstance(column.type, Boolean):
        return False
    return 1 if isinstance(column.type, (Integer, Numeric)) else ""


async def _work(connection):
    """A bit of everything the reports read, finished on days of this month."""
    async def add(model, *rows):
        required = [column for column in model.__table__.columns if not (column.nullable or column.primary_key or column.default or column.server_default)]
        await connection.execute(model.__table__.insert(), [{**{column.name: _filler(column) for column in required}, **row} for row in rows])

    def day(number):
        return datetime.combine(min(MONTH + timedelta(days=number), TODAY), datetime.min.time().replace(hour=10))

    await add(Department, {"id": 1, "name": "CAD", "description": "Drawing", "status": 1}, {"id": 2, "name": "Shop", "description": "Shop", "status": 1})
    fabs = Fab.__table__
    for key in range(1, 13):
        await connection.execute(fabs.update().where(fabs.c.id == key).values(
            created_at=day(0) - timedelta(days=20), template_completed_date=day(0) - timedelta(days=15), predraft_completed_date=day(0) - timedelta(days=13),
            draft_completed_date=day(1), sales_ct_completed_date=day(2), sct_completed_date=day(2), final_programming_completed_date=day(3),
            final_programming_complete=True, shop_date_schedule=day(4), shop_est_completion_date=day(6), cost_per_sqft=12.5, no_of_pieces=key,
            current_stage="shop" if key > 8 else "drafting", template_needed=False,
        ))
    for key in (21, 22, 23):
        await connection.execute(fabs.update().where(fabs.c.id == key).values(
            fab_type="AG REDO", created_at=day(1), redo_department=1 if key == 21 else 2, redo_requested_by=base.READER, cost_per_sqft=10,
            redo_total_sqft=8.5 if key == 21 else None, no_of_pieces=2,
        ))
    await connection.execute(text("INSERT INTO planning_sections (id, plan_name, status_id, created_by, is_active, created_at, updated_at) VALUES (8, 'CUT - WJ', 1, 1, true, now(), now())"))
    await add(ShopCutPlan, *[
        {"id": 100 + key * 2 + section, "fab_id": key, "workstation_id": 1, "planning_section_id": 7 + section, "user_id": base.READER, "sequence": 1,
         "work_percentage": 100 if key < 9 else 40, "estimated_hours": 1.0, "created_by": 1, "created_at": day(1), "updated_at": day(5),
         "actual_start_date": day(4), "actual_end_date": day(5) if key < 9 else None, "scheduled_start_date": day(4)}
        for key in range(3, 12) for section in (0, 1)
    ])
    await add(Drafting, *[
        {"id": key, "fab_id": key, "drafter_id": base.WRITER, "drafter_start_date": day(0), "drafter_end_date": day(1), "status_id": 1,
         "is_completed": True, "created_at": day(0), "total_sqft_drafted": 5.0} for key in range(1, 9)
    ])
    await add(CNCDrafting, *[
        {"id": key, "fab_id": key, "drafter_id": base.READER, "drafter_end_date": day(4), "status_id": 1, "is_completed": True, "created_at": day(3)}
        for key in range(1, 5)
    ])
    await add(Templating, *[
        {"id": key, "fab_id": key, "technician_id": base.READER, "total_sqft": f"{key}.5", "actual_end_date": day(key % 5), "is_completed": key != 3,
         "status_id": 1, "created_at": day(0)} for key in range(1, 6)
    ])
    await add(Revision, *[
        {"id": key, "fab_id": key, "revision_type": kind, "requested_by": base.OFFICE, "assigned_to": base.WRITER, "revision_reason": "Sink moved",
         "is_completed": True, "actual_start_date": day(1), "actual_end_date": day(2), "status_id": 1, "created_at": day(1)}
        for key, kind in [(1, "client"), (2, "client"), (3, "cad"), (4, "sales")]
    ])
    await add(ShopRevision, {"id": 1, "fab_id": 5, "revision_note": "Wrong edge", "shop_revision_type": "cad", "requested_by": base.READER,
                             "assigned_to": base.WRITER, "revision_completed": False, "created_at": day(2), "updated_at": day(2)})
    await add(InstallCompletion, *[
        {"id": key, "fab_id": key, "installer_id": base.READER if key % 2 else base.OUTSIDER, "install_date": day(6), "completion_date": day(6 + key % 3),
         "total_sqft_installed": f"{key}0.25", "is_completed": key != 6, "status_id": 1, "created_at": day(6)} for key in range(1, 7)
    ])
    await add(InstallerJobTimerSession, *[
        {"id": key, "job_id": 1 + key % 2, "fab_id": key, "installer_id": base.READER if key % 2 else base.OUTSIDER, "installer_role": "lead", "status": "stopped",
         "session_start_at": day(6), "stopped_at": day(6) + timedelta(hours=3), "total_work_seconds": 3600 * key, "total_pause_seconds": 600,
         "sqft_installed": 10.0 * key, "sqft_not_installed": 1.0, "created_by": 1, "created_at": day(6)} for key in range(1, 5)
    ])
    await add(TemplaterJobTimerSession, {
        "id": 1, "job_id": 1, "fab_id": 1, "templater_id": base.WRITER, "status": "stopped", "session_start_at": day(1), "stopped_at": day(1) + timedelta(hours=2),
        "total_work_seconds": 7000, "total_pause_seconds": 200, "sqft_templated": 30.0, "sqft_not_templated": 0.0, "created_by": 1, "created_at": day(1)})
    await add(InstallerRateHistory, {"id": 1, "installer_id": base.READER, "hourly_rate": 25.0, "effective_from": day(0) - timedelta(days=99),
                                     "is_active": True, "created_by": 1, "created_at": day(0)})
    await add(ServiceLevelSetting, *[
        {"id": key, "fab_type": "DEFAULT", "stage_name": stage, "target_days": 1.0, "at_risk_days": risk, "is_applicable": True}
        for key, (stage, risk) in enumerate([("Pre-Draft Review", 0.0), ("Drafting", 5.0), ("SCT", 0.0), ("CNC", 0.0)], start=1)
    ])
    await add(FabNotes, {"id": 1, "fab_id": 1, "stage": "drafting", "note": "Check the sink", "created_by": base.WRITER, "created_at": day(1)},
              {"id": 2, "fab_id": 200, "stage": "drafting", "note": "Of a deleted FAB", "created_by": base.WRITER, "created_at": day(1)})
    await connection.execute(User.__table__.update().values(created_at=day(0) - timedelta(days=400)))


@pytest_asyncio.fixture
async def db():
    from tests.test_fab_list_export_postgres import _create_tables
    engine = create_async_engine(DATABASE_URL, connect_args={"server_settings": {"timezone": APP_TIMEZONE_NAME}})
    async with engine.begin() as connection:
        await connection.run_sync(_create_tables)
        await connection.execute(text("SET session_replication_role = replica"))
        names = (await connection.execute(text("SELECT string_agg(quote_ident(tablename), ', ') FROM pg_tables WHERE schemaname = 'public'"))).scalar()
        await connection.execute(text(f"TRUNCATE {names} CASCADE"))
        await base._seed(connection)
        await _work(connection)
        await connection.execute(text("SET session_replication_role = origin"))
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as session:
        yield session
    await engine.dispose()


async def _admin(db):
    return (await db.execute(select(User).where(User.id == base.ADMIN))).scalar_one()


async def test_every_starting_point_matches_its_report(db):
    last = (MONTH + timedelta(days=40)).replace(day=1) - timedelta(days=1)
    problems, compared = await mismatches(db, await _admin(db), MONTH - timedelta(days=60), last, (MONTH, last))
    assert not problems, "\n".join(problems)
    assert set(compared) == {item.key for item in TEMPLATES}
    empty = sorted(key for key, rows in compared.items() if not rows)
    assert empty == [], "nothing was compared for these"


async def _run(db, **definition):
    query = service.build_query(service.ReportDefinition(**definition), ALL_ACCESS)
    await service.prepare(db, query, await _admin(db))
    total = await service.count_rows(db, query)
    rows = await service.fetch_rows(db, query, 0, 200)
    await service.fetch_totals(db, query)
    return total, rows


async def test_every_data_set_lists_groups_filters_and_offers_choices(db):
    admin = await _admin(db)
    for data_set in DATA_SETS.values():
        filters, columns = list(data_set.default_filters), list(data_set.columns)
        for start in range(0, len(columns), 40):
            await _run(db, dataset=data_set.key, columns=columns[start:start + 40], filters=filters, totals=True)
        own = [column for column in data_set.columns.values() if column.key not in DATA_SETS["fabs"].columns or data_set.key == "fabs"]
        for start in range(0, len(own), 4):
            groups = [{"key": f"group_{column.key}"[:35], "column": column.key} for column in own[start:start + 4]]
            await _run(db, dataset=data_set.key, group_by=groups, filters=filters, totals=True, measures=[{"key": "value_n", "function": "count"}])
        choice = next((column for column in own if column.type == "choice"), None)
        if choice:
            await service.column_choices(db, data_set, choice, admin)
    total, rows = await _run(db, dataset="notes", columns=["note"])
    assert (total, rows[0]["note"]) == (1, "Check the sink")  # not the note of the deleted FAB
