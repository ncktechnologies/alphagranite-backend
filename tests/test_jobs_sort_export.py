"""SOW M1 T1/T2: Manage Jobs sorts over every matching job and exports them all to CSV."""
import csv
import io
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

import src.app.database.model_registry  # noqa: F401
from src.app.database import get_db
from src.app.database.account import Account
from src.app.database.business_job import BusinessJob
from src.app.database.job_note import JobNote
from src.app.database.status import Status
from src.app.database.user import User
from src.app.database.user_role import UserRole
from src.app.routers import jobs as jobs_router
from src.app.routers.auth import get_current_user
from src.app.service import job_crud
from src.app.utils import config as app_config

pytestmark = pytest.mark.asyncio

ACTIVE, INACTIVE, COMPLETED = 1, 0, 3
ANNA, BEN = 21, 22
JOB_COUNT = 1203  # more than two export batches and many pages
HEADERS = '["ACCOUNT NAME","JOB NAME","JOB NUMBER","PROJECT VALUE","SQUARE FOOT","CREATED AT","SALES PERSON","STATUS","NEED TO INVOICE","INVOICED","JOB NOTE","ACCOUNTING NOTE"]'
COLUMNS = "account_name,name,job_number,project_value,sq_ft,created_at,sales_person_name,status,need_to_invoice,invoiced_at,description,notes"
STATUS_LABELS = '{"0": "Inactive", "1": "Active", "3": "Completed"}'


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    return "JSON"


def _job(job_id: int) -> dict:
    created = datetime(2026, 1, 5, 18, 0, tzinfo=timezone.utc) + timedelta(minutes=job_id // 7)  # ties on purpose
    return {
        "id": job_id, "job_number": str(20000 + job_id), "name": f"{'smith' if job_id % 2 else 'Adams'} Kitchen {job_id}",
        "account_id": 10 if job_id % 3 else None, "status_id": COMPLETED if job_id % 10 == 0 else ACTIVE,
        "sales_person_id": ANNA if job_id % 2 else (BEN if job_id % 4 else None),
        "project_value": None if job_id % 9 == 0 else float((job_id * 13) % 500) + 0.5,
        "sq_ft": float(job_id % 40), "created_by": 1, "priority": "Medium", "need_to_invoice": job_id % 6 == 0,
        "created_at": created, "description": "=SUM(A1)" if job_id == 5 else None,
    }


@pytest_asyncio.fixture
async def sessions():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync: [
            m.__table__.create(sync) for m in (User, Account, BusinessJob, JobNote, Status, UserRole)
        ])
        for uid, first in [(ANNA, "Anna"), (BEN, "ben")]:
            await conn.execute(User.__table__.insert(), {
                "id": uid, "first_name": first, "last_name": "Sales", "username": first.lower(),
                "email": f"{first.lower()}@example.test", "password": "x", "employee_id": uuid.uuid4(),
            })
        for value_id, name in [(ACTIVE, "Active (db)"), (INACTIVE, "On Hold (db)"), (COMPLETED, "Done (db)")]:
            await conn.execute(Status.__table__.insert(), {"value_id": value_id, "name": name, "slug": name.lower()})
        await conn.execute(Account.__table__.insert(), {"id": 10, "name": "Smith Homes", "status_id": 1, "created_by": 1})
        await conn.execute(BusinessJob.__table__.insert(), [_job(job_id) for job_id in range(1, JOB_COUNT + 1)])
        await conn.execute(JobNote.__table__.insert(), [
            {"job_id": 1, "note": "Older note", "created_by": ANNA, "created_at": datetime(2026, 1, 1, tzinfo=timezone.utc)},
            {"job_id": 1, "note": "Latest note", "created_by": ANNA, "created_at": datetime(2026, 1, 2, tzinfo=timezone.utc)},
        ])
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


def _client(sessions, user) -> httpx.AsyncClient:
    async def test_db():
        async with sessions() as session:
            yield session

    app = FastAPI()
    app.include_router(jobs_router.router, prefix="/api/v1")
    app.dependency_overrides[get_db] = test_db
    app.dependency_overrides[app_config.get_db] = test_db
    if user is not None:
        app.dependency_overrides[get_current_user] = lambda: user
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def _user(is_super_admin: bool):
    return type("U", (), {"id": 500, "is_super_admin": is_super_admin, "role_id": None})()


@pytest_asyncio.fixture
async def api(sessions):
    async with _client(sessions, _user(True)) as client:
        yield client


async def _total(api, **params) -> int:
    response = await api.get("/api/v1/jobs", params={"limit": 25, **params})
    assert response.status_code == 200, response.text
    return response.json()["data"]["total"]


async def _export(api, **params) -> list[list[str]]:
    response = await api.get("/api/v1/jobs", params={
        "format": "csv", "scope": "all", "columns": COLUMNS, "headers": HEADERS, "status_labels": STATUS_LABELS, **params,
    })
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/csv")
    assert 'filename="jobs.csv"' in response.headers["content-disposition"]
    return list(csv.reader(io.StringIO(response.text.lstrip("\ufeff"))))


# ---------- T1: sorting ----------

@pytest.mark.parametrize("sort_by, sort_dir, key", [
    ("project_value", "desc", lambda job: -(job["project_value"] if job["project_value"] is not None else -1)),
    ("project_value", "asc", lambda job: job["project_value"] if job["project_value"] is not None else 10**9),
    ("job_number", "desc", lambda job: -int(job["job_number"])),
    ("name", "asc", lambda job: job["name"].lower()),
    ("sq_ft", "asc", lambda job: job["sq_ft"]),
])
async def test_sort_covers_every_job_not_just_the_page(api, sort_by, sort_dir, key):
    seen: list[dict] = []
    for skip in range(0, JOB_COUNT, 500):
        response = await api.get("/api/v1/jobs", params={"skip": skip, "limit": 500, "sort_by": sort_by, "sort_dir": sort_dir})
        assert response.status_code == 200, response.text
        seen += response.json()["data"]["data"]
    assert len({job["id"] for job in seen}) == JOB_COUNT  # no job repeated or dropped between pages
    assert [key(job) for job in seen] == sorted(key(job) for job in seen)


async def test_jobs_without_a_value_sort_last_in_both_directions(api):
    for direction in ("asc", "desc"):
        response = await api.get("/api/v1/jobs", params={"skip": JOB_COUNT - 25, "limit": 25, "sort_by": "project_value", "sort_dir": direction})
        assert all(job["project_value"] is None for job in response.json()["data"]["data"])


async def test_ties_are_broken_on_the_id_so_pages_never_overlap(api):
    ids: list[int] = []
    for skip in range(0, JOB_COUNT, 25):
        response = await api.get("/api/v1/jobs", params={"skip": skip, "limit": 25, "sort_by": "status", "sort_dir": "asc"})
        ids += [job["id"] for job in response.json()["data"]["data"]]
    assert len(ids) == len(set(ids)) == JOB_COUNT


async def test_no_sort_keeps_newest_first(api):
    response = await api.get("/api/v1/jobs", params={"limit": 50})
    created = [job["created_at"] for job in response.json()["data"]["data"]]
    assert created == sorted(created, reverse=True)
    assert response.json()["data"]["data"][0]["id"] == JOB_COUNT


@pytest.mark.parametrize("params, message", [
    ({"sort_by": "password"}, "Cannot sort by 'password'"),
    ({"sort_by": "name", "sort_dir": "sideways"}, "sort_dir must be 'asc' or 'desc'"),
    ({"format": "pdf"}, "format must be 'json' or 'csv'"),
    ({"scope": "all"}, "scope=all is only available with format=csv"),
    ({"format": "csv", "scope": "all", "sort_by": "password"}, "Cannot sort by 'password'"),
    ({"format": "csv", "columns": "name,job_number", "headers": '["One"]'}, "one heading for each column"),
    ({"format": "csv", "columns": "nope"}, "None of the requested columns can be exported"),
    ({"format": "csv", "status_labels": "[1]"}, "status_labels must be a JSON object"),
])
async def test_bad_sort_and_export_options_are_refused_with_a_clear_message(api, params, message):
    response = await api.get("/api/v1/jobs", params=params)
    assert response.status_code == 400
    assert message in response.json()["detail"]


async def test_every_sort_column_runs(api):
    for column in job_crud.JOB_SORT_COLUMNS:
        response = await api.get("/api/v1/jobs", params={"limit": 5, "sort_by": column, "sort_dir": "desc"})
        assert response.status_code == 200, column


# ---------- T2: export ----------

@pytest.mark.parametrize("filters", [
    {},
    {"status_id": ACTIVE},
    {"sales_person_id": BEN},
    {"status_id": COMPLETED, "sales_person_id": BEN},
    {"search": "2011", "type": "job_number"},
    {"account_name": "smith"},
    {"need_to_invoice": "true"},
])
async def test_export_has_every_filtered_job_and_the_table_headings(api, filters):
    total = await _total(api, **filters)
    rows = await _export(api, **filters)
    assert rows[0] == ["ACCOUNT NAME", "JOB NAME", "JOB NUMBER", "PROJECT VALUE", "SQUARE FOOT", "CREATED AT",
                       "SALES PERSON", "STATUS", "NEED TO INVOICE", "INVOICED", "JOB NOTE", "ACCOUNTING NOTE"]
    assert len(rows) - 1 == total > 0
    assert len({row[2] for row in rows[1:]}) == total


async def test_the_export_says_how_many_rows_it_has(api):
    response = await api.get("/api/v1/jobs", params={"format": "csv", "scope": "all", "sales_person_id": BEN})
    assert int(response.headers["x-export-row-count"]) == await _total(api, sales_person_id=BEN)
    assert "X-Export-Row-Count" in response.headers["access-control-expose-headers"]


async def test_unfiltered_export_is_larger_than_one_page_and_one_batch(api):
    assert await _total(api) == JOB_COUNT
    assert len(await _export(api)) - 1 == JOB_COUNT


async def test_export_follows_the_sort_across_all_rows(api):
    rows = await _export(api, sort_by="job_number", sort_dir="asc", status_id=ACTIVE)
    numbers = [int(row[2]) for row in rows[1:]]
    assert numbers == sorted(numbers) and len(numbers) > 1000


async def test_cells_read_as_the_table_shows_them(api):
    rows = await _export(api, sort_by="job_number", sort_dir="asc")
    assert rows[1] == ["Smith Homes", "smith Kitchen 1", "20001", "$13.50", "1.00", "Jan 05, 2026",
                       "Anna Sales", "Active", "No", "-", "", "Latest note"]
    # no account, no sales person, no project value, zero square feet
    job_360 = rows[360]
    assert job_360[0] == "N/A" and job_360[3] == "N/A" and job_360[4] == "N/A" and job_360[6] == "N/A"
    assert job_360[7] == "Completed" and job_360[8] == "Yes"
    # text a spreadsheet would run as a formula is written as plain text
    assert rows[5][10] == "'=SUM(A1)"


async def test_status_names_come_from_the_database_when_the_table_sends_none(api):
    response = await api.get("/api/v1/jobs", params={"format": "csv", "scope": "all", "columns": "job_number,status", "status_id": COMPLETED})
    rows = list(csv.reader(io.StringIO(response.text.lstrip("\ufeff"))))
    assert rows[0] == ["JOB NUMBER", "STATUS"]
    assert {row[1] for row in rows[1:]} == {"Done (db)"}


async def test_current_page_export_has_only_that_page(api):
    response = await api.get("/api/v1/jobs", params={
        "format": "csv", "skip": 25, "limit": 25, "sort_by": "job_number", "sort_dir": "asc", "columns": "job_number",
    })
    rows = list(csv.reader(io.StringIO(response.text.lstrip("\ufeff"))))
    assert [row[0] for row in rows[1:]] == [str(20000 + i) for i in range(26, 51)]


async def test_unknown_columns_are_left_out_and_named_in_a_header(api):
    response = await api.get("/api/v1/jobs", params={"format": "csv", "scope": "all", "columns": "name,actions,select", "sales_person_id": BEN})
    assert response.headers["x-export-skipped-columns"] == "actions,select"
    assert response.text.lstrip("\ufeff").splitlines()[0] == '"JOB NAME"'


async def test_an_export_over_the_row_limit_is_refused_with_a_clear_message(api, monkeypatch):
    within_limit = jobs_router.ensure_within_export_limit
    monkeypatch.setattr(jobs_router, "ensure_within_export_limit", lambda total: within_limit(total, limit=1000))
    response = await api.get("/api/v1/jobs", params={"format": "csv", "scope": "all"})
    assert response.status_code == 400
    assert "1,203 rows, which is more than the 1,000 row limit" in response.json()["detail"]


# ---------- same permissions as the list ----------

async def test_export_is_refused_without_permission_to_read_jobs(sessions):
    async with _client(sessions, _user(False)) as client:
        for params in ({}, {"format": "csv", "scope": "all"}, {"sort_by": "name"}):
            response = await client.get("/api/v1/jobs", params=params)
            assert response.status_code == 403, params


async def test_export_needs_a_signed_in_user(sessions):
    async with _client(sessions, None) as client:
        response = await client.get("/api/v1/jobs", params={"format": "csv", "scope": "all"})
        assert response.status_code == 401


# ---------- Need to Invoice (both tabs export from GET /jobs) ----------

INVOICE_HEADINGS = ["JOB NAME", "JOB NUMBER", "PROJECT VALUE", "CREATED AT", "SALES PERSON", "ACCOUNT NAME",
                    "JOB NOTE", "ACCOUNTING NOTE"]


async def _csv(api, **params):
    response = await api.get("/api/v1/jobs", params={"format": "csv", "scope": "all", **params})
    assert response.status_code == 200, response.text
    return response, list(csv.reader(io.StringIO(response.text.lstrip("\ufeff"))))


async def test_need_to_invoice_exports_every_job_waiting_for_an_invoice(api):
    total = await _total(api, need_to_invoice="true")
    response, rows = await _csv(api, list="need_to_invoice", need_to_invoice="true", sort_by="job_number")
    assert 'filename="need-to-invoice.csv"' in response.headers["content-disposition"]
    assert rows[0] == INVOICE_HEADINGS
    assert len(rows) - 1 == total > 100  # more than a page
    assert rows[1] == ["Adams Kitchen 6", "20006", "$78.50", "Jan 05, 2026", "ben Sales", "N/A", "", ""]


async def test_invoiced_tab_exports_the_invoiced_jobs_with_their_status(api, sessions):
    async with sessions() as db:
        await db.execute(
            BusinessJob.__table__.update().where(BusinessJob.id.in_([6, 12]))
            .values(invoiced_at=datetime(2026, 1, 9, tzinfo=timezone.utc))
        )
        await db.commit()
    response, rows = await _csv(api, list="invoiced", is_invoiced="true", sort_by="job_number")
    assert 'filename="invoiced-jobs.csv"' in response.headers["content-disposition"]
    assert rows[0] == [*INVOICE_HEADINGS, "INVOICED STATUS"]
    assert [(row[1], row[-1]) for row in rows[1:]] == [("20006", "Invoiced"), ("20012", "Invoiced")]


async def test_an_unknown_export_list_is_refused(api):
    response = await api.get("/api/v1/jobs", params={"format": "csv", "scope": "all", "list": "nope"})
    assert response.status_code == 400
    assert "Choose one of: invoiced, jobs, need_to_invoice" in response.json()["detail"]
