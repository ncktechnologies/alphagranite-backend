"""Shop Planning "All pages" export == the rows the web table builds (SOW M1 T2).

Shop Planning shows one row per FAB, with SHOP CUT DATE SCHEDULED taken from the FAB's
first cut plan. The server ports that rule (fab_list_export.first_cut_plan), so this test
proves the port against the web's own code on synthetic FABs with no plan, one plan and
several plans:

1. seeds a throwaway Postgres (FAB_LIST_TEST_DATABASE_URL), reads every page of
   GET /fabs?current_stage=shop as the table does, and the "All pages" CSV;
2. hands both to the web repository's src/lib/shop-planning-rows.test.ts, which builds the
   table's rows and "Current page" cells from the JSON and compares them, cell for cell
   and heading for heading, with the CSV.

Step 2 needs the web repository next to this one (or WEB_REPO) with node_modules; it is
skipped otherwise. UPDATE_SHOP_PLANNING_FIXTURE=1 also records the JSON and CSV as the
web test's own fixture, so the web half stays checked on every web test run.
"""
import csv
import io
import json
import os
import subprocess
import tempfile
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlmodel import SQLModel

from src.app.database.account import Account
from src.app.database.business_job import BusinessJob
from src.app.database.fab import Fab
from src.app.database.status import Status
from src.app.database.user import User
from src.app.middleware.jwt_auth import get_current_user
from src.app.routers import fabs
from src.app.service.fab_list_export import FAB_EXPORT_LISTS, SHOP_CUT_SECTION_IDS
from src.app.utils.config import get_db
from src.app.utils.helpers import APP_TIMEZONE_NAME
from tests.test_fab_list_export_postgres import DATABASE_URL, _create_tables

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not DATABASE_URL, reason="needs FAB_LIST_TEST_DATABASE_URL (a throwaway Postgres database)"),
]

ANNA, BEN = 901, 902
ACTIVE, ON_HOLD = 1, 0
SAW, WJ = SHOP_CUT_SECTION_IDS
EDGING, CNC = 3, 4
FAB_COUNT = 64
NOW = datetime(2026, 1, 5, 9, 0, 0)
WEB_TEST = Path("src") / "lib" / "shop-planning-rows.test.ts"
WEB_FIXTURE = Path("src") / "lib" / "fixtures" / "shop-planning-export.json"


def _plan(plan_id, fab_id, section, sequence, start, percent=0):
    return {
        "id": plan_id, "fab_id": fab_id, "workstation_id": 1, "planning_section_id": section, "user_id": ANNA,
        "sequence": sequence, "estimated_hours": 2.5, "scheduled_start_date": start, "work_percentage": percent,
        "created_at": NOW, "created_by": ANNA,
    }


def _plans_for(fab_id: int) -> list[dict]:
    """Eight kinds of FAB: no plan, one plan, several plans (ties, cut and other activities)."""
    day = NOW + timedelta(days=fab_id)
    base = fab_id * 10
    kind = fab_id % 8
    if kind == 0:  # no plan at all
        return []
    if kind == 1:  # one cut plan on the saw, scheduled
        return [_plan(base, fab_id, SAW, 1, day)]
    if kind == 2:  # one cut plan, waterjet only, not scheduled yet
        return [_plan(base, fab_id, WJ, 1, None, 40)]
    if kind == 3:  # edging first, then the saw, then the waterjet: the saw plan is the first cut
        return [_plan(base, fab_id, EDGING, 1, day, 100), _plan(base + 1, fab_id, SAW, 2, day + timedelta(days=1), 33),
                _plan(base + 2, fab_id, WJ, 3, day + timedelta(days=2))]
    if kind == 4:  # two cut plans share a sequence: the earlier date wins, whatever the plan id
        return [_plan(base, fab_id, WJ, 1, day + timedelta(days=3)), _plan(base + 1, fab_id, SAW, 1, day + timedelta(hours=1), 50)]
    if kind == 5:  # same sequence and date: the lower plan id; an unscheduled plan of that sequence comes last
        return [_plan(base, fab_id, SAW, 2, None), _plan(base + 2, fab_id, WJ, 2, day), _plan(base + 1, fab_id, SAW, 2, day),
                _plan(base + 3, fab_id, CNC, 1, day - timedelta(days=1), 100)]
    if kind == 6:  # plans, but none of them a cut
        return [_plan(base, fab_id, EDGING, 1, day, 10), _plan(base + 1, fab_id, CNC, 2, day, 20)]
    # every plan done: "Date needed" until the shop estimate is set; scheduled late in the evening
    return [_plan(base, fab_id, SAW, 1, day.replace(hour=23, minute=59), 100), _plan(base + 1, fab_id, EDGING, 2, day, 100)]


def _fab(fab_id: int) -> dict:
    measures = [None, 0.0, 0.125, 10.005, 1234.5, 7.0, 2.675, 99.999]
    return {
        # every 13th FAB points at a job that is not there: JOB NO and the job name read "N/A"
        "id": fab_id, "job_id": 99 if fab_id % 13 == 0 else (fab_id % 9) + 1, "fab_type": ["standard", "Resurface", "FAB only", "ag redo"][fab_id % 4],
        "sales_person_id": ANNA, # id 99 is a stone type / colour / thickness / edge that is not there, so the FAB has none to show
        "stone_type_id": (fab_id % 3) or 99, "stone_color_id": (fab_id % 2) or 99,
        "stone_thickness_id": 1 if fab_id % 5 else 99, "edge_id": 1 if fab_id % 4 else 99,
        "input_area": "" if fab_id % 7 == 0 else f"Area {fab_id}",
        "total_sqft": float((fab_id * 37) % 211) + (0.005 if fab_id % 3 == 0 else 0.25),
        "no_of_pieces": None if fab_id % 6 == 0 else fab_id % 11,
        "wj_linft": measures[fab_id % 8], "wj_miter_lnft": measures[(fab_id + 1) % 8],
        "saw_cut_lnft": measures[(fab_id + 2) % 8], "saw_miter_lnft": measures[(fab_id + 3) % 8],
        "edging_linft": measures[(fab_id + 4) % 8], "cnc_linft": measures[(fab_id + 5) % 8],
        "miter_linft": measures[(fab_id + 6) % 8],
        "status_id": ON_HOLD if fab_id % 10 == 0 else ACTIVE, "current_stage": "shop", "created_by": ANNA,
        "created_at": NOW + timedelta(minutes=fab_id), "updated_at": NOW + timedelta(minutes=fab_id % 5),
        # office cut date: none for every fifth FAB, otherwise some late in the evening
        "shop_date_schedule": None if fab_id % 5 == 0 else NOW + timedelta(days=fab_id % 12, hours=14 if fab_id % 2 else 0),
        # a FAB with unfinished plans stays on the list after its estimate is set
        "shop_est_completion_date": NOW + timedelta(days=30 + fab_id, hours=15) if fab_id % 8 in (1, 3, 4) and fab_id % 3 else None,
    }


@pytest_asyncio.fixture
async def api():
    # The session time zone the app itself uses (see src/app/utils/config.py).
    engine = create_async_engine(DATABASE_URL, connect_args={"server_settings": {"timezone": APP_TIMEZONE_NAME}})
    tables = SQLModel.metadata.tables
    async with engine.begin() as conn:
        await conn.run_sync(_create_tables)
        await conn.execute(text("SET session_replication_role = replica"))  # seed without every lookup table
        await conn.execute(text(
            "TRUNCATE fabs, business_jobs, accounts, users, status, install_schedulings, shop_cut_plans, fab_notes, "
            "planning_sections, work_stations, stone_types, stone_colors, stone_thickness, edges CASCADE"
        ))
        for value_id, name, slug in [(ACTIVE, "Active", "active"), (ON_HOLD, "On Hold", "on-hold")]:
            await conn.execute(Status.__table__.insert(), {"value_id": value_id, "name": name, "slug": slug})
        for user_id, first in [(ANNA, "Anna"), (BEN, "ben")]:
            await conn.execute(User.__table__.insert(), {
                "id": user_id, "first_name": first, "last_name": "Shop", "username": first.lower(),
                "email": f"{first.lower()}@example.test", "password": "x", "employee_id": uuid.uuid4(),
            })
        stamp = {"status_id": ACTIVE, "created_at": NOW, "created_by": ANNA}
        await conn.execute(tables["stone_types"].insert(), [{"id": 1, "name": "Quartz", **stamp}, {"id": 2, "name": "Granite", **stamp}])
        await conn.execute(tables["stone_colors"].insert(), [{"id": 1, "name": "Calacatta - Gold", **stamp}])
        await conn.execute(tables["edges"].insert(), [{"id": 1, "name": "Eased", "edge_type": "standard", **stamp}])
        thickness = tables["stone_thickness"]
        await conn.execute(thickness.insert(), [{
            column.name: 1 if column.name == "id" else stamp.get(column.name, "3cm")
            for column in thickness.columns if not column.nullable or column.name in ("thickness", "value", "name")
        }])
        for section_id, name in [(SAW, "CUT - SAW"), (WJ, "CUT - WJ"), (EDGING, "EDGING"), (CNC, "CNC")]:
            await conn.execute(tables["planning_sections"].insert(), {"id": section_id, "plan_name": name, "is_active": True, **stamp})
        await conn.execute(tables["work_stations"].insert(), {"id": 1, "name": "Saw 1", "is_active": True, "attendance_required": False, **stamp})
        await conn.execute(Account.__table__.insert(), {"id": 10, "name": "Smith Homes", "status_id": ACTIVE, "created_by": ANNA})
        await conn.execute(BusinessJob.__table__.insert(), [
            {"id": job_id, "job_number": str(21000 + job_id), "name": f"Kitchen {job_id}",
             "account_id": None if job_id % 4 == 0 else 10, "status_id": ACTIVE, "created_by": ANNA,
             "priority": "Medium", "need_to_invoice": False}
            for job_id in range(1, 10)
        ])
        await conn.execute(Fab.__table__.insert(), [_fab(fab_id) for fab_id in range(1, FAB_COUNT + 1)])
        plans = [plan for fab_id in range(1, FAB_COUNT + 1) for plan in _plans_for(fab_id)]
        await conn.execute(tables["shop_cut_plans"].insert(), plans)
        notes = []
        for fab_id in range(1, FAB_COUNT + 1):
            if fab_id % 3 == 0:  # two shop notes (the later one shows) and a note from another stage
                notes += [
                    {"fab_id": fab_id, "stage": "shop", "note": f"Older shop note {fab_id}", "created_by": ANNA, "created_at": NOW},
                    {"fab_id": fab_id, "stage": "shop", "note": "=SUM(A1)" if fab_id == 9 else f"Cut \"island\" first, then {fab_id}",
                     "created_by": 555 if fab_id % 2 else BEN, "created_at": NOW + timedelta(hours=1)},
                    {"fab_id": fab_id, "stage": "cut_list", "note": "Not a shop note", "created_by": ANNA,
                     "created_at": NOW + timedelta(hours=2)},
                ]
            elif fab_id % 3 == 1:
                notes.append({"fab_id": fab_id, "stage": "drafting", "note": "Only a drafting note", "created_by": ANNA, "created_at": NOW})
        await conn.execute(tables["fab_notes"].insert(), notes)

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


async def _pages(api, **params) -> list[dict]:
    """Every page of the list, 25 FABs at a time, as the table loads them."""
    rows: list[dict] = []
    total = None
    while total is None or len(rows) < total:
        response = await api.get("/api/v1/fabs", params={"current_stage": "shop", "skip": len(rows), "limit": 25, **params})
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        total = data["total"]
        assert data["data"], "an empty page before the end of the list"
        rows += data["data"]
    return rows


async def _csv(api, **params) -> list[list[str]]:
    response = await api.get("/api/v1/fabs", params={
        "current_stage": "shop", "format": "csv", "scope": "all", "list": "shop_planning", **params,
    })
    assert response.status_code == 200, response.text
    assert "x-export-skipped-columns" not in response.headers
    assert 'filename="shop-cut-planning.csv"' in response.headers["content-disposition"]
    return list(csv.reader(io.StringIO(response.text.lstrip("\ufeff"))))


def _web_repo() -> Path | None:
    backend = Path(__file__).resolve().parents[1]
    for candidate in (os.getenv("WEB_REPO"), backend.parent / "web", backend.parent.parent / "Web" / "alphagranite-web"):
        if candidate and (Path(candidate) / WEB_TEST).is_file() and (Path(candidate) / "node_modules").exists():
            return Path(candidate)
    return None


async def test_the_export_has_one_row_per_fab_in_the_list_order(api):
    fabs_on_screen = await _pages(api)
    rows = await _csv(api)
    assert len(fabs_on_screen) == FAB_COUNT > 50  # several pages
    assert [row[3] for row in rows[1:]] == [str(fab["id"]) for fab in fabs_on_screen]
    shop_planning = FAB_EXPORT_LISTS["shop_planning"]
    assert rows[0] == [shop_planning.columns[column].label for column in shop_planning.default_columns]
    cut_dates = {row[3]: row[1] for row in rows[1:]}
    assert cut_dates["8"] == "-"            # no plan
    assert cut_dates["1"] == "01/06/2026"   # one plan
    assert cut_dates["2"] == "-"            # one plan, not scheduled
    assert cut_dates["3"] == "01/09/2026"   # the saw plan (sequence 2), not edging (1) or the waterjet (3)
    assert cut_dates["4"] == "01/09/2026"   # same sequence: the earlier date
    assert cut_dates["6"] == "-"            # no cut plan among its plans
    assert {row[3]: row[0] for row in rows[1:]}["7"] == "Date needed"


@pytest.mark.parametrize("sort", [
    {"sort_by": "shop_cut_date", "sort_dir": "asc"},
    {"sort_by": "shop_cut_date", "sort_dir": "desc"},
    {"sort_by": "total_cut_lnft", "sort_dir": "desc"},
    {"sort_by": "shop_date_schedule", "sort_dir": "asc"},
])
async def test_a_sorted_list_and_its_export_agree(api, sort):
    fabs_on_screen = await _pages(api, **sort)
    rows = await _csv(api, **sort)
    assert [row[3] for row in rows[1:]] == [str(fab["id"]) for fab in fabs_on_screen]
    assert len({fab["id"] for fab in fabs_on_screen}) == FAB_COUNT
    if sort["sort_by"] == "total_cut_lnft":
        totals = [fab["total_cut_lnft"] for fab in fabs_on_screen]
        assert totals == sorted(totals, reverse=True)
    if sort == {"sort_by": "shop_cut_date", "sort_dir": "asc"}:
        dates = [datetime.strptime(row[1], "%m/%d/%Y") for row in rows[1:] if row[1] != "-"]
        assert dates == sorted(dates) and len(dates) > 20
        assert all(row[1] == "-" for row in rows[1 + len(dates):])  # FABs without a cut date come last


@pytest.mark.parametrize("params", [
    {},
    {"sort_by": "shop_cut_date", "sort_dir": "desc"},
    {"fab_type": "standard"},
    {"search": "21003", "type": "job_number"},
])
async def test_the_export_equals_the_rows_the_web_table_builds(api, params):
    web = _web_repo()
    payload = {"params": params, "fabs": await _pages(api, **params), "csv": await _csv(api, **params)}
    assert len(payload["csv"]) - 1 == len(payload["fabs"]) > 0
    if os.getenv("UPDATE_SHOP_PLANNING_FIXTURE") and web is not None and not params:
        (web / WEB_FIXTURE).parent.mkdir(parents=True, exist_ok=True)
        (web / WEB_FIXTURE).write_text(json.dumps(payload, indent=1) + "\n")
    if web is None:
        pytest.skip("web repository (with node_modules) not found next to this one; set WEB_REPO to compare")
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "shop-planning-export.json"
        path.write_text(json.dumps(payload))
        result = subprocess.run(
            ["npx", "vitest", "run", str(WEB_TEST)], cwd=web, capture_output=True, text=True, timeout=300,
            env={**os.environ, "SHOP_PLANNING_EXPORT_FILE": str(path)},
        )
    assert result.returncode == 0, f"the web's rows differ from the export:\n{result.stdout[-6000:]}\n{result.stderr[-2000:]}"
