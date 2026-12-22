"""P3-05: the header search finds jobs by number (21076 also finds 21076-A), name or account."""
import uuid
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

import src.app.database.model_registry  # noqa: F401
from src.app.database.account import Account
from src.app.database.business_job import BusinessJob
from src.app.database.user import User
from src.app.database.user_role import UserRole
from src.app.routers import auth as auth_router
from src.app.routers import jobs as jobs_router
from src.app.service import job_crud
from src.app.utils import config as app_config

pytestmark = pytest.mark.asyncio

JOBS = [
    # id, job_number, name, account
    (1, "21076", "Smith Kitchen", 10),
    (2, "21076-A", "Smith Kitchen (redo)", 10),
    (3, "121076", "Garcia Bath", 11),
    (4, "30010", "Lake House", 12),
]
ACCOUNTS = [(10, "Smith Homes"), (11, "Garcia Remodeling"), (12, "Acme Builders")]


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    return "JSON"


@pytest_asyncio.fixture
async def engine():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync: [m.__table__.create(sync) for m in (User, UserRole, Account, BusinessJob)])
        for account_id, name in ACCOUNTS:
            await conn.execute(Account.__table__.insert(), {"id": account_id, "name": name, "status_id": 1, "created_by": 1})
        for job_id, number, name, account_id in JOBS:
            await conn.execute(BusinessJob.__table__.insert(), {
                "id": job_id, "job_number": number, "name": name, "account_id": account_id, "status_id": 1,
                "created_by": 1, "priority": "Medium", "need_to_invoice": False,
            })
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def db(engine):
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as session:
        yield session


async def _numbers(db, q):
    return [j["job_number"] for j in await job_crud.quick_search_jobs(db, q)]


async def test_a_job_number_also_finds_its_lettered_jobs_exact_match_first(db):
    assert await _numbers(db, "21076") == ["21076", "21076-A", "121076"]


@pytest.mark.parametrize("q, expected", [
    ("21076-a", ["21076-A"]),
    ("smith", ["21076-A", "21076"]),        # job name and account
    ("acme", ["30010"]),                   # account only
    ("garcia BATH", ["121076"]),
    ("   ", []),
    ("nothing like this", []),
])
async def test_search_matches_number_name_or_account(db, q, expected):
    assert await _numbers(db, q) == expected


async def test_results_carry_what_the_search_list_shows(db):
    [job] = await job_crud.quick_search_jobs(db, "30010")
    assert job == {"id": 4, "job_number": "30010", "name": "Lake House", "account_name": "Acme Builders"}


async def test_limit_caps_the_results(db):
    assert len(await job_crud.quick_search_jobs(db, "1", limit=2)) == 2


def test_quick_search_route_is_matched_before_the_job_id_route():
    paths = [r.path for r in jobs_router.router.routes]
    assert paths.index("/jobs/quick-search") < paths.index("/jobs/{job_id}")


@pytest.mark.parametrize("user, status", [
    (SimpleNamespace(id=7, is_super_admin=False, role_id=None), 403),  # no role: no jobs permission
    (SimpleNamespace(id=1, is_super_admin=True, role_id=None), 200),
])
async def test_quick_search_needs_jobs_read_permission(engine, user, status):
    app = FastAPI()
    app.include_router(jobs_router.router)

    async def _db():
        async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as session:
            yield session

    app.dependency_overrides[app_config.get_db] = _db
    app.dependency_overrides[jobs_router.get_db] = _db
    app.dependency_overrides[auth_router.get_current_user] = lambda: user
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/jobs/quick-search", params={"q": "21076"})
    assert resp.status_code == status
    if status == 200:
        assert [j["job_number"] for j in resp.json()["data"]] == ["21076", "21076-A", "121076"]
