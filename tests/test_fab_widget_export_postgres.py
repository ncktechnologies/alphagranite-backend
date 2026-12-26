"""SOW M1 T1/T2 for the FAB widgets that have their own endpoint (CNC Programming, ...).

Each list sorts over every matching FAB and exports them all, in the order its pages are in.
Runs only against a throwaway Postgres database; see test_fab_list_export_postgres.py.
"""
import csv
import io
import uuid
from datetime import datetime, timedelta

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import src.app.database.model_registry  # noqa: F401
from src.app.database import get_db
from src.app.database.account import Account
from src.app.database.business_job import BusinessJob
from src.app.database.fab import Fab
from src.app.database.status import Status
from src.app.database.user import User
from src.app.interface.generated_schemas import CNCDrafting, CNCDraftingSession
from src.app.middleware.jwt_auth import get_current_user
from src.app.routers import fabs
from tests.test_fab_list_export_postgres import DATABASE_URL, _create_tables

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not DATABASE_URL, reason="needs FAB_LIST_TEST_DATABASE_URL (a throwaway Postgres database)"),
]

ANNA, BEN = 901, 902
ACTIVE, ON_HOLD = 1, 0
NOW = datetime(2026, 1, 5, 9, 0, 0)
FAB_IDS = range(1, 1301)  # more than two export batches


def _cnc_linft(fab_id: int):
    if fab_id % 11 == 0:
        return None
    return float((fab_id * 7) % 50) / 2  # 0 for every 50th: not a CNC FAB


def _cnc_completed(fab_id: int) -> bool:
    return fab_id % 15 == 0


def in_cnc_widget(fab_id: int) -> bool:
    return bool(_cnc_linft(fab_id)) and fab_id % 17 != 0 and not _cnc_completed(fab_id)


@pytest_asyncio.fixture
async def api():
    engine = create_async_engine(DATABASE_URL)
    async with engine.begin() as conn:
        await conn.run_sync(_create_tables)
        await conn.execute(text("SET session_replication_role = replica"))  # seed without every lookup table
        await conn.execute(text(
            "TRUNCATE fabs, business_jobs, accounts, users, status, install_schedulings, cnc_draftings, "
            "cnc_drafting_sessions, shop_cut_plans CASCADE"
        ))
        for value_id, name, slug in [(ACTIVE, "Active", "active"), (ON_HOLD, "On Hold", "on-hold")]:
            await conn.execute(Status.__table__.insert(), {"value_id": value_id, "name": name, "slug": slug})
        for user_id, first in [(ANNA, "Anna"), (BEN, "Ben")]:
            await conn.execute(User.__table__.insert(), {
                "id": user_id, "first_name": first, "last_name": "Cad", "username": first.lower(),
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
                "cnc_linft": _cnc_linft(fab_id),
                "status_id": ON_HOLD if fab_id % 50 == 1 else ACTIVE,
                "current_stage": "install_completion" if fab_id % 17 == 0 else "cut_list", "created_by": ANNA,
                # Many FABs share a timestamp, so the widget's own order has ties.
                "created_at": NOW + timedelta(hours=fab_id % 7), "updated_at": NOW + timedelta(hours=fab_id % 5),
                "final_programming_completed_date": NOW - timedelta(days=fab_id % 9),
            }
            for fab_id in FAB_IDS
        ])
        await conn.execute(CNCDrafting.__table__.insert(), [
            {"fab_id": fab_id, "drafter_id": ANNA if fab_id % 2 else BEN, "scheduled_start_date": NOW,
             "scheduled_end_date": NOW, "status_id": ACTIVE, "total_sqft_required_to_draft": "10",
             "is_completed": _cnc_completed(fab_id), "created_at": NOW}
            for fab_id in FAB_IDS if fab_id % 5 == 0
        ])
        await conn.execute(CNCDraftingSession.__table__.insert(), [
            {"fab_id": fab_id, "drafter_id": ANNA, "status": "drafting" if fab_id % 16 else "paused",
             "session_start_time": NOW, "total_pause_duration": 0, "total_time_spent": 0, "work_percentage_done": 0,
             "created_at": NOW}
            for fab_id in FAB_IDS if fab_id % 8 == 0
        ])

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


async def _pages(api, path: str, page_size: int = 200, **params) -> tuple[list[dict], int]:
    """Every row of a list, read page by page, and the total the list reports."""
    rows: list[dict] = []
    total = None
    skip = 0
    while total is None or skip < total:
        response = await api.get(path, params={"skip": skip, "limit": page_size, **params})
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        total = data["total"]
        rows += data["data"]
        skip += page_size
    return rows, total


async def _export(api, path: str, **params) -> list[list[str]]:
    response = await api.get(path, params={"format": "csv", "scope": "all", **params})
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/csv")
    rows = list(csv.reader(io.StringIO(response.text.lstrip("\ufeff"))))
    assert response.headers["x-export-row-count"] == str(len(rows) - 1)
    return rows


# ---- CNC Programming ----

CNC = "/api/v1/fabs/cnc-widget"
CNC_HEADINGS = ["ON HOLD", "FAB TYPE", "FAB ID", "JOB NO", "FAB INFO", "CNC Notes", "CNC Programmer", "CNC Status", "CNC LIN FT"]
CNC_ID = CNC_HEADINGS.index("FAB ID")


@pytest.mark.parametrize("filters", [
    {},
    {"fab_type": "resurface"},
    {"cnc_operator_id": BEN},
    {"cnc_operator_id": 0},
    {"search": "21007", "type": "job_number"},
    {"sales_person_id": ANNA, "fab_type": "standard"},
])
async def test_cnc_export_has_every_fab_of_the_filtered_list(api, filters):
    listed, total = await _pages(api, CNC, **filters)
    rows = await _export(api, CNC, **filters)
    assert rows[0] == CNC_HEADINGS
    assert 'filename="cnc-programming.csv"' in (await api.get(CNC, params={"format": "csv", **filters})).headers["content-disposition"]
    assert [row[CNC_ID] for row in rows[1:]] == [str(fab["id"]) for fab in listed]
    assert len(listed) == total > 0
    assert len({fab["id"] for fab in listed}) == total  # paging never repeats or drops a FAB


async def test_cnc_list_is_the_pending_cnc_fabs_and_spans_export_batches(api):
    listed, total = await _pages(api, CNC)
    expected = {fab_id for fab_id in FAB_IDS if in_cnc_widget(fab_id)}
    assert {fab["id"] for fab in listed} == expected
    assert total == len(expected) > 1000


@pytest.mark.parametrize("sort", [
    {"sort_by": "cnc_linft", "sort_dir": "desc"},
    {"sort_by": "cnc_linft", "sort_dir": "asc"},
    {"sort_by": "fab_type", "sort_dir": "asc"},
    {"sort_by": "job_no", "sort_dir": "desc"},
    {"sort_by": "fab_id", "sort_dir": "desc"},
    {"sort_by": "on_hold_first"},
    {"sort_by": "on_hold_last"},
])
async def test_cnc_sort_covers_the_whole_list_and_the_export_follows_it(api, sort):
    listed, total = await _pages(api, CNC, **sort)
    assert len({fab["id"] for fab in listed}) == total == len(listed)
    exported = [row[CNC_ID] for row in (await _export(api, CNC, **sort))[1:]]
    assert exported == [str(fab["id"]) for fab in listed]


async def test_cnc_sorted_values_run_across_pages(api):
    listed, _ = await _pages(api, CNC, page_size=100, sort_by="cnc_linft", sort_dir="desc")
    values = [fab["cnc_linft"] for fab in listed]
    assert values == sorted(values, reverse=True)
    assert values[0] > values[-1]
    on_hold_first, _ = await _pages(api, CNC, page_size=100, sort_by="on_hold_first")
    statuses = [fab["status_id"] for fab in on_hold_first]
    assert statuses == sorted(statuses) and statuses[0] == ON_HOLD and statuses[-1] == ACTIVE


async def test_cnc_without_a_sort_keeps_the_widgets_own_order(api):
    listed, _ = await _pages(api, CNC, page_size=1000)
    keys = [(fab["updated_at"], fab["created_at"], fab["id"]) for fab in listed]
    assert keys == sorted(keys)  # updated first, then created, as before; FAB id only breaks ties


async def test_cnc_export_cells_read_as_the_table_shows_them(api):
    rows = {row[CNC_ID]: dict(zip(CNC_HEADINGS, row)) for row in (await _export(api, CNC))[1:]}
    # FAB 8: timer running by Anna, nobody assigned; 7 * 8 % 50 / 2 = 3 ln ft.
    assert rows["8"]["CNC Status"] == "Running (Anna Cad)"
    assert rows["8"]["CNC Programmer"] == "-"
    assert rows["8"]["CNC LIN FT"] == "3"
    assert rows["16"]["CNC Status"] == "Paused (Anna Cad)"
    # FAB 5: assigned to Anna, no timer; 35 / 2 = 17.5 ln ft.
    assert rows["5"]["CNC Programmer"] == "Anna Cad"
    assert rows["5"]["CNC Status"] == "Not Started"
    assert rows["5"]["CNC LIN FT"] == "17.5"
    assert rows["10"]["CNC Programmer"] == "Ben Cad"
    assert rows["101"]["ON HOLD"] == "On Hold" and rows["5"]["ON HOLD"] == "Active"
    assert rows["5"]["FAB TYPE"] == "STANDARD" and rows["5"]["JOB NO"] == "21006"


async def test_cnc_export_of_the_page_and_chosen_columns(api):
    page = (await api.get(CNC, params={"skip": 50, "limit": 25, "sort_by": "fab_id", "sort_dir": "asc"})).json()["data"]["data"]
    response = await api.get(CNC, params={
        "skip": 50, "limit": 25, "sort_by": "fab_id", "sort_dir": "asc", "format": "csv", "scope": "page",
        "columns": "fab_id,cnc_ln_ft,not_a_column", "headers": '["Fab","Feet","Nothing"]',
    })
    assert response.status_code == 200, response.text
    rows = list(csv.reader(io.StringIO(response.text.lstrip("\ufeff"))))
    assert rows[0] == ["Fab", "Feet"]
    assert response.headers["x-export-skipped-columns"] == "not_a_column"
    assert [row[0] for row in rows[1:]] == [str(fab["id"]) for fab in page]


async def test_cnc_refuses_an_unknown_sort_and_keeps_its_json_shape(api):
    assert (await api.get(CNC, params={"sort_by": "nonsense"})).status_code == 400
    assert (await api.get(CNC, params={"sort_by": "fab_id", "sort_dir": "sideways"})).status_code == 400
    assert (await api.get(CNC, params={"format": "xlsx"})).status_code == 400
    body = (await api.get(CNC, params={"limit": 5})).json()
    assert body["success"] is True
    assert {"total", "page", "per_page", "data"} <= set(body["data"])
    assert len(body["data"]["data"]) == 5
