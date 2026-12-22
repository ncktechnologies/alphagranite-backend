"""P1-09: Manage Jobs shows the Project Value total for the current filters, across all pages."""
import pytest
import pytest_asyncio
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

import src.app.database.model_registry  # noqa: F401
from src.app.database.account import Account
from src.app.database.business_job import BusinessJob
from src.app.database.user import User
from src.app.service import job_crud

pytestmark = pytest.mark.asyncio

ACTIVE, INACTIVE, COMPLETED = 1, 0, 3
JOBS = [
    # id, job_number, name, account, status, project_value
    (1, "21076", "Smith Kitchen", 10, ACTIVE, 1000.50),
    (2, "21076-A", "Smith Kitchen add-on", 10, ACTIVE, 250.25),
    (3, "21080", "Jones Bath", 11, COMPLETED, 4000.00),
    (4, "21081", "Lee Vanity", 11, ACTIVE, None),  # no value: adds nothing
    (5, "21082", "Park Island", 12, INACTIVE, 99.99),
]


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    return "JSON"


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync: [m.__table__.create(sync) for m in (User, Account, BusinessJob)])
        for acc_id, name in [(10, "Smith Homes"), (11, "Jones Builders"), (12, "Park Remodel")]:
            await conn.execute(Account.__table__.insert(), {"id": acc_id, "name": name, "status_id": 1, "created_by": 1})
        for job_id, number, name, account_id, status, value in JOBS:
            await conn.execute(BusinessJob.__table__.insert(), {
                "id": job_id, "job_number": number, "name": name, "account_id": account_id, "status_id": status,
                "project_value": value, "created_by": 1, "priority": "Medium", "need_to_invoice": False,
            })
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as session:
        yield session
    await engine.dispose()


def _expected(rows):
    return round(sum(r[5] or 0 for r in rows), 2)


async def test_total_without_filters_covers_every_job(db):
    assert await job_crud.get_jobs_project_value_total(db) == _expected(JOBS)


async def test_total_is_for_all_pages_not_just_the_visible_rows(db):
    jobs, total = await job_crud.get_jobs(db, skip=0, limit=2)
    assert len(jobs) == 2 and total == 5
    assert await job_crud.get_jobs_project_value_total(db) == _expected(JOBS)


@pytest.mark.parametrize("filters, expected_ids", [
    ({"status_id": ACTIVE}, {1, 2, 4}),
    ({"account_id": 11}, {3, 4}),
    ({"search": "21076"}, {1, 2}),
    ({"account_name": "jones"}, {3, 4}),
    ({"status_id": ACTIVE, "account_id": 10}, {1, 2}),
])
async def test_total_matches_the_sum_of_the_filtered_jobs(db, filters, expected_ids):
    jobs, _ = await job_crud.get_jobs(db, skip=0, limit=100, **filters)
    assert {j["id"] for j in jobs} == expected_ids
    total = await job_crud.get_jobs_project_value_total(db, **filters)
    assert total == round(sum(j["project_value"] or 0 for j in jobs), 2)


async def test_total_is_zero_when_nothing_matches(db):
    assert await job_crud.get_jobs_project_value_total(db, search="no-such-job") == 0.0
