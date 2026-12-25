"""SOW M1 T1/T2 end to end for GET /fabs: the export carries every matching FAB, in list order.

The FAB list uses Postgres-only SQL (LATERAL, greatest), so this cannot run on the
in-memory SQLite the other tests use. It runs only when FAB_LIST_TEST_DATABASE_URL points
at a throwaway Postgres database whose role may disable triggers, e.g.

    FAB_LIST_TEST_DATABASE_URL=postgresql+asyncpg://test@127.0.0.1:55432/scratch pytest tests/test_fab_list_export_postgres.py

Never point it at a real database: it creates the tables and empties fabs, jobs, accounts and users.
"""
import csv
import io
import os
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlmodel import SQLModel

import src.app.database.model_registry  # noqa: F401
import src.app.interface.generated_schemas  # noqa: F401
from src.app.database import get_db
from src.app.database.account import Account
from src.app.database.business_job import BusinessJob
from src.app.database.fab import Fab
from src.app.database.status import Status
from src.app.database.user import User
from src.app.interface.generated_schemas import InstallScheduling
from src.app.middleware.jwt_auth import get_current_user
from src.app.routers import fabs
from src.app.database.fab_visibility import REMOVED_FAB_STATUS_SLUGS

DATABASE_URL = os.getenv("FAB_LIST_TEST_DATABASE_URL")
pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not DATABASE_URL, reason="needs FAB_LIST_TEST_DATABASE_URL (a throwaway Postgres database)"),
]

ANNA, BEN = 901, 902
ACTIVE, ON_HOLD, REMOVED = 1, 0, 77
FAB_COUNT = 1203  # more than two export batches and many pages
INSTALL_START = datetime(2026, 2, 1, 15, 0, tzinfo=timezone.utc)
VIEW_ALL_COLUMNS = "fab_type,fab_id,job_no,fab_info,total_sq_ft,percent_complete,sct_completed,current_stage,on_hold"
VIEW_ALL_HEADERS = '["FAB TYPE","FAB ID","JOB NO","FAB INFO","TOTAL SQ FT","SHOP % COMPLETE","SCT COMPLETED","CURRENT STAGE","ON HOLD"]'


def _create_tables(connection):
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


@pytest_asyncio.fixture
async def api():
    engine = create_async_engine(DATABASE_URL)
    removed_slug = sorted(REMOVED_FAB_STATUS_SLUGS)[0]
    now = datetime(2026, 1, 5, 9, 0, 0)
    async with engine.begin() as conn:
        await conn.run_sync(_create_tables)
        await conn.execute(text("SET session_replication_role = replica"))  # seed without every lookup table
        await conn.execute(text("TRUNCATE fabs, business_jobs, accounts, users, status, install_schedulings CASCADE"))
        for value_id, name, slug in [(ACTIVE, "Active", "active"), (ON_HOLD, "On Hold", "on-hold"), (REMOVED, "Removed", removed_slug)]:
            await conn.execute(Status.__table__.insert(), {"value_id": value_id, "name": name, "slug": slug})
        for user_id, first in [(ANNA, "Anna"), (BEN, "ben")]:
            await conn.execute(User.__table__.insert(), {
                "id": user_id, "first_name": first, "last_name": "Sales", "username": first.lower(),
                "email": f"{first.lower()}@example.test", "password": "x", "employee_id": uuid.uuid4(),
            })
        await conn.execute(Account.__table__.insert(), {"id": 10, "name": "Smith Homes", "status_id": ACTIVE, "created_by": ANNA})
        await conn.execute(BusinessJob.__table__.insert(), [
            {"id": job_id, "job_number": str(21000 + job_id), "name": f"Job {job_id}", "account_id": 10,
             "status_id": ACTIVE, "created_by": ANNA, "priority": "Medium", "need_to_invoice": False}
            for job_id in range(1, 41)
        ])
        await conn.execute(Fab.__table__.insert(), [
            {
                "id": fab_id, "job_id": (fab_id % 40) + 1, "fab_type": "standard" if fab_id % 3 else "Resurface",
                "sales_person_id": ANNA if fab_id % 2 else BEN, "stone_type_id": 1, "stone_color_id": 1,
                "stone_thickness_id": 1, "edge_id": 1, "total_sqft": float((fab_id * 37) % 211),
                "status_id": ON_HOLD if fab_id % 50 == 0 else ACTIVE,
                "current_stage": "drafting" if fab_id % 4 == 0 else "sales_ct", "created_by": ANNA,
                "created_at": now + timedelta(minutes=fab_id), "updated_at": now + timedelta(minutes=fab_id),
                "sct_completed_date": now if fab_id % 5 == 0 else None,
            }
            for fab_id in range(1, FAB_COUNT + 1)
        ])
        # Install schedules for FABs 7, 107, ... 1107: one day later each; FAB 7 was rescheduled.
        scheduled = [fab_id for fab_id in range(1, FAB_COUNT + 1) if fab_id % 100 == 7]
        await conn.execute(InstallScheduling.__table__.insert(), [
            {"fab_id": 7, "scheduled_install_date": INSTALL_START - timedelta(days=30),
             "scheduled_end_date": INSTALL_START - timedelta(days=30), "is_completed": False, "status_id": ACTIVE,
             "created_at": now},
            *[
                {"fab_id": fab_id, "scheduled_install_date": INSTALL_START + timedelta(days=fab_id // 100),
                 "scheduled_end_date": INSTALL_START + timedelta(days=fab_id // 100), "is_completed": fab_id == 107,
                 "status_id": ACTIVE, "created_at": now}
                for fab_id in scheduled
            ],
        ])
        # A removed (deleted/archived) FAB must stay out of the list and the export.
        await conn.execute(Fab.__table__.insert(), {
            "id": 9999, "job_id": 1, "fab_type": "standard", "sales_person_id": ANNA, "stone_type_id": 1,
            "stone_color_id": 1, "stone_thickness_id": 1, "edge_id": 1, "total_sqft": 1.0, "status_id": REMOVED,
            "current_stage": "sales_ct", "created_by": ANNA, "created_at": now,
        })

    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def test_db():
        async with sessions() as session:
            yield session

    app = FastAPI()
    app.include_router(fabs.router, prefix="/api/v1")
    app.dependency_overrides[get_db] = test_db
    app.dependency_overrides[get_current_user] = lambda: type("U", (), {"id": ANNA})()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client
    await engine.dispose()


async def _total(api, **params) -> int:
    response = await api.get("/api/v1/fabs", params={"limit": 25, **params})
    assert response.status_code == 200, response.text
    return response.json()["data"]["total"]


async def _export(api, **params) -> list[list[str]]:
    response = await api.get("/api/v1/fabs", params={
        "format": "csv", "scope": "all", "list": "view_all_fabs",
        "columns": VIEW_ALL_COLUMNS, "headers": VIEW_ALL_HEADERS, **params,
    })
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/csv")
    assert 'filename="view-all-fabs.csv"' in response.headers["content-disposition"]
    return list(csv.reader(io.StringIO(response.text.lstrip("\ufeff"))))


@pytest.mark.parametrize("filters", [
    {},
    {"sales_person_id": BEN},
    {"current_stage": "drafting"},
    {"fab_type": "resurface", "sales_person_id": ANNA},
    {"status_id": ON_HOLD},
    {"search": "21007", "type": "job_number"},
])
async def test_export_has_every_filtered_fab_and_the_table_headings(api, filters):
    total = await _total(api, **filters)
    rows = await _export(api, **filters)
    assert rows[0] == ["FAB TYPE", "FAB ID", "JOB NO", "FAB INFO", "TOTAL SQ FT", "SHOP % COMPLETE", "SCT COMPLETED", "CURRENT STAGE", "ON HOLD"]
    assert len(rows) - 1 == total > 0
    assert len({row[1] for row in rows[1:]}) == total  # no FAB twice
    assert "9999" not in {row[1] for row in rows[1:]}  # removed FABs stay hidden


async def test_unfiltered_export_is_larger_than_one_page_and_one_batch(api):
    assert await _total(api) == FAB_COUNT
    assert len(await _export(api)) - 1 == FAB_COUNT


@pytest.mark.parametrize("sort", [
    {"sort_by": "total_sq_ft", "sort_dir": "desc"},
    {"sort_by": "job_no", "sort_dir": "asc"},
    {"sort_by": "sales_person_name", "sort_dir": "asc"},
    {"sort_by": "on_hold", "sort_dir": "desc"},
    {"sort_by": "sct_completed_date", "sort_dir": "asc"},
    {"sort_by": "fab_id_desc"},
    {},
])
async def test_sort_covers_the_whole_list_and_the_export_follows_it(api, sort):
    paged_ids: list[str] = []
    for skip in range(0, FAB_COUNT, 500):
        response = await api.get("/api/v1/fabs", params={"skip": skip, "limit": 500, **sort})
        assert response.status_code == 200, response.text
        paged_ids += [str(fab["id"]) for fab in response.json()["data"]["data"]]
    assert len(paged_ids) == len(set(paged_ids)) == FAB_COUNT  # paging never repeats or drops a FAB
    exported_ids = [row[1] for row in (await _export(api, **sort))[1:]]
    assert exported_ids == paged_ids


async def test_sorted_values_run_across_pages(api):
    response = await api.get("/api/v1/fabs", params={"skip": 0, "limit": 1000, "sort_by": "total_sq_ft", "sort_dir": "desc"})
    values = [fab["total_sqft"] for fab in response.json()["data"]["data"]]
    assert values == sorted(values, reverse=True)
    rest = await api.get("/api/v1/fabs", params={"skip": 1000, "limit": 1000, "sort_by": "total_sq_ft", "sort_dir": "desc"})
    assert max(fab["total_sqft"] for fab in rest.json()["data"]["data"]) <= values[-1]


async def test_cells_read_as_the_table_shows_them(api):
    rows = await _export(api, sort_by="fab_id", sort_dir="asc")
    assert rows[5] == ["STANDARD", "5", "21006", "Smith Homes - Job 6", "185", "0.00%", "Jan 05, 2026", "SCT", "Active"]
    assert rows[50][8] == "On Hold"


async def test_current_page_export_has_only_that_page(api):
    response = await api.get("/api/v1/fabs", params={
        "format": "csv", "skip": 25, "limit": 25, "sort_by": "fab_id", "sort_dir": "asc", "columns": "fab_id",
    })
    rows = list(csv.reader(io.StringIO(response.text.lstrip("\ufeff"))))
    assert rows[0] == ["FAB ID"]
    assert [row[0] for row in rows[1:]] == [str(i) for i in range(26, 51)]


async def test_unknown_columns_are_left_out_and_named_in_a_header(api):
    response = await api.get("/api/v1/fabs", params={
        "format": "csv", "scope": "all", "list": "view_all_fabs", "columns": "fab_id,actions", "sales_person_id": BEN,
    })
    assert response.headers["x-export-skipped-columns"] == "actions"
    assert response.text.lstrip("\ufeff").splitlines()[0] == '"FAB ID"'


async def test_an_export_over_the_row_limit_is_refused_with_a_clear_message(api, monkeypatch):
    within_limit = fabs.ensure_within_export_limit
    monkeypatch.setattr(fabs, "ensure_within_export_limit", lambda total: within_limit(total, limit=1000))
    response = await api.get("/api/v1/fabs", params={"format": "csv", "scope": "all"})
    assert response.status_code == 400
    assert "1,203 rows, which is more than the 1,000 row limit" in response.json()["detail"]


# ---------- Job Status ----------

JOB_STATUS_COLUMNS = "fab_id,job_no,fab_info,pieces,total_sq_ft,template,sct,slabsmith,install_date,installed"


async def _job_status_export(api, **params) -> list[list[str]]:
    response = await api.get("/api/v1/fabs", params={
        "format": "csv", "scope": "all", "list": "job_status", "columns": JOB_STATUS_COLUMNS,
        "sort_by": "job_number_desc", **params,
    })
    assert response.status_code == 200, response.text
    assert 'filename="job-status.csv"' in response.headers["content-disposition"]
    return list(csv.reader(io.StringIO(response.text.lstrip("\ufeff"))))


async def test_job_status_export_has_every_fab_in_job_number_order(api):
    rows = await _job_status_export(api)
    assert rows[0] == ["FAB ID", "JOB #", "FAB INFO", "# OF PIECES", "TOTAL SQ FT", "TEMPLATE", "SCT", "SLABSMITH COMPLETED", "INSTALL DATE", "INSTALLED"]
    assert len(rows) - 1 == await _total(api, sort_by="job_number_desc") == FAB_COUNT
    job_numbers = [int(row[1]) for row in rows[1:]]
    assert job_numbers == sorted(job_numbers, reverse=True)


async def test_job_status_cells_use_the_latest_install_schedule(api):
    rows = {row[0]: row for row in (await _job_status_export(api))[1:]}
    # FAB 7 was rescheduled: the later schedule's end date shows. The shop is in Chicago (9 am there).
    assert rows["7"] == ["7", "21008", "Smith Homes - Job 8", "\u2014", "48.00", "\u2014", "\u2014", "\u2014", "02/01/2026", "No"]
    assert rows["107"][8:] == ["02/02/2026", "Yes"]
    assert rows["8"][8:] == ["\u2014", "No"]


@pytest.mark.parametrize("dates, expected", [
    ({"install_date_start": "2026-02-01", "install_date_end": "2026-02-28"}, 12),
    ({"install_date_start": "2026-02-03", "install_date_end": "2026-02-05"}, 3),
    ({"install_date_end": "2026-02-01"}, 1),       # FAB 7 by its latest schedule, not the January one
    ({"install_date_start": "2026-03-01"}, 0),
    ({"install_date_start": "2026-01-01", "install_date_end": "2026-01-31"}, 0),  # the replaced schedule does not count
])
async def test_install_date_filter_applies_to_the_list_and_the_export(api, dates, expected):
    assert await _total(api, **dates) == expected
    assert len(await _job_status_export(api, **dates)) - 1 == expected


@pytest.mark.parametrize("sort_by", ["install_end_date", "cost_of_stone", "revised", "slabsmith_completed_date", "revenue"])
async def test_job_status_sort_columns_run(api, sort_by):
    response = await api.get("/api/v1/fabs", params={"limit": 30, "sort_by": sort_by, "sort_dir": "desc"})
    assert response.status_code == 200, response.text
    if sort_by == "install_end_date":
        # scheduled FABs first, latest install first; unscheduled FABs sort last
        assert [fab["id"] for fab in response.json()["data"]["data"]][:12] == [1107, 1007, 907, 807, 707, 607, 507, 407, 307, 207, 107, 7]


# ---------- a stage widget (Pre-draft / Drafting stage filter) ----------

async def test_stage_widget_export_matches_the_stage_list_in_its_own_order(api):
    params = {"current_stage": "drafting"}
    total = await _total(api, **params)
    assert 0 < total < FAB_COUNT
    paged_ids: list[str] = []
    for skip in range(0, total, 100):
        response = await api.get("/api/v1/fabs", params={"skip": skip, "limit": 100, **params})
        paged_ids += [str(fab["id"]) for fab in response.json()["data"]["data"]]
    response = await api.get("/api/v1/fabs", params={
        "format": "csv", "scope": "all", "list": "pre_draft", **params,
        "columns": "on_hold,template_needed,template_received,fab_type,fab_id,job_no,fab_info,total_sq_ft,pre_draft_notes,review_completed",
    })
    assert response.status_code == 200, response.text
    rows = list(csv.reader(io.StringIO(response.text.lstrip("\ufeff"))))
    assert rows[0] == ["ON HOLD", "Template not needed", "TEMPLATE RECEIVED", "FAB TYPE", "FAB ID", "JOB NO", "FAB INFO",
                       "TOTAL SQ FT", "Pre-Draft Notes", "REVIEW COMPLETED"]
    assert [row[4] for row in rows[1:]] == paged_ids  # every FAB of the stage, in the widget's order
    assert int(response.headers["x-export-row-count"]) == total


# ---------- the other stage widgets: every column of every list, against real rows ----------

@pytest.mark.parametrize("list_key, stage", [
    ("drafting", "drafting"),
    ("revisions", "drafting"),
    ("sct", "sales_ct"),
    ("templating", "drafting"),
    ("install_scheduled", "sales_ct"),
    ("cut_list", "sales_ct"),
])
async def test_each_widget_exports_all_its_columns_for_every_fab_of_the_stage(api, list_key, stage):
    from src.app.service.fab_list_export import FAB_EXPORT_LISTS

    export_list = FAB_EXPORT_LISTS[list_key]
    total = await _total(api, current_stage=stage)
    response = await api.get("/api/v1/fabs", params={
        "format": "csv", "scope": "all", "list": list_key, "current_stage": stage,
        "columns": ",".join(export_list.columns),  # every column the server knows for this table
    })
    assert response.status_code == 200, response.text
    assert "x-export-skipped-columns" not in response.headers
    rows = list(csv.reader(io.StringIO(response.text.lstrip("\ufeff"))))
    assert rows[0] == [column.label for column in export_list.columns.values()]
    assert len(rows) - 1 == total >= 300
    assert all(len(row) == len(rows[0]) for row in rows)


async def test_install_scheduled_cells_come_from_the_install_schedule(api):
    response = await api.get("/api/v1/fabs", params={
        "format": "csv", "scope": "all", "list": "install_scheduled",
        "columns": "fab_id,install_date,install_completed,installer,extra_crew",
    })
    assert response.status_code == 200, response.text
    rows = {row[0]: row[1:] for row in csv.reader(io.StringIO(response.text.lstrip("\ufeff")))}
    assert rows["107"][1] == "Yes" and rows["107"][0] not in ("", "-")
    assert rows["1107"][1] == "No" and rows["1107"][0] not in ("", "-")
    assert rows["8"] == ["-", "-", "-", "-"]  # never scheduled


async def test_drafting_sorts_by_the_job_project_value(api):
    response = await api.get("/api/v1/fabs", params={
        "skip": 0, "limit": 5, "current_stage": "drafting", "sort_by": "job_project_value", "sort_dir": "desc",
    })
    assert response.status_code == 200, response.text
    assert len(response.json()["data"]["data"]) == 5


@pytest.mark.parametrize("sort_by", ["gp", "wj_linft", "saw_miter_lnft"])
async def test_cut_list_sort_columns_run(api, sort_by):
    response = await api.get("/api/v1/fabs", params={"skip": 0, "limit": 5, "sort_by": sort_by, "sort_dir": "desc"})
    assert response.status_code == 200, response.text
    assert len(response.json()["data"]["data"]) == 5
