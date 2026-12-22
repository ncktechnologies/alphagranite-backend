"""P2-07: Manage Jobs can be filtered by Sales Person, and the Project Value total follows the filter."""
import uuid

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

ACTIVE, COMPLETED = 1, 3
ANNA, BEN = 21, 22
JOBS = [
    # id, job_number, status, sales_person_id, project_value
    (1, "21076", ACTIVE, ANNA, 1000.0),
    (2, "21076-A", ACTIVE, ANNA, 250.0),
    (3, "21080", COMPLETED, ANNA, 4000.0),
    (4, "21081", ACTIVE, BEN, 500.0),
    (5, "21082", ACTIVE, None, 75.0),
]


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    return "JSON"


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync: [m.__table__.create(sync) for m in (User, Account, BusinessJob)])
        for uid, first, last in [(ANNA, "Anna", "Sales"), (BEN, "Ben", "Sales")]:
            await conn.execute(User.__table__.insert(), {
                "id": uid, "first_name": first, "last_name": last, "username": first.lower(),
                "email": f"{first.lower()}@example.test", "password": "x", "employee_id": uuid.uuid4(),
            })
        await conn.execute(Account.__table__.insert(), {"id": 10, "name": "Smith Homes", "status_id": 1, "created_by": 1})
        for job_id, number, status, sales_person, value in JOBS:
            await conn.execute(BusinessJob.__table__.insert(), {
                "id": job_id, "job_number": number, "name": f"Job {number}", "account_id": 10, "status_id": status,
                "sales_person_id": sales_person, "project_value": value, "created_by": 1, "priority": "Medium",
                "need_to_invoice": False,
            })
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as session:
        yield session
    await engine.dispose()


@pytest.mark.parametrize("filters, expected_ids", [
    ({"sales_person_id": ANNA}, {1, 2, 3}),
    ({"sales_person_id": BEN}, {4}),
    ({"sales_person_id": ANNA, "status_id": ACTIVE}, {1, 2}),
    ({"sales_person_id": ANNA, "search": "21076"}, {1, 2}),
    ({"sales_person_id": BEN, "search": "21076"}, set()),
    ({}, {1, 2, 3, 4, 5}),
])
async def test_sales_person_filter_combines_with_the_other_filters(db, filters, expected_ids):
    jobs, total = await job_crud.get_jobs(db, skip=0, limit=100, **filters)
    assert {j["id"] for j in jobs} == expected_ids
    assert total == len(expected_ids)


async def test_rows_carry_the_sales_person_name(db):
    jobs, _ = await job_crud.get_jobs(db, sales_person_id=BEN)
    assert jobs[0]["sales_person_name"] == "Ben Sales"


@pytest.mark.parametrize("filters", [{"sales_person_id": ANNA}, {"sales_person_id": ANNA, "status_id": ACTIVE}])
async def test_project_value_total_follows_the_sales_person_filter(db, filters):
    jobs, _ = await job_crud.get_jobs(db, skip=0, limit=1, **filters)  # one page only
    total = await job_crud.get_jobs_project_value_total(db, **filters)
    expected = sum(v for (_, _, status, sp, v) in JOBS
                   if sp == filters["sales_person_id"] and status == filters.get("status_id", status))
    assert total == expected


async def test_sales_person_options_are_the_people_on_jobs(db):
    # Ben and Anna each have jobs; job 5 has no sales person and adds nothing.
    assert await job_crud.get_job_sales_persons(db) == [
        {"id": ANNA, "name": "Anna Sales"},
        {"id": BEN, "name": "Ben Sales"},
    ]


def test_sales_persons_route_is_matched_before_the_job_id_route():
    from src.app.routers.jobs import router
    paths = [r.path for r in router.routes]
    assert paths.index("/jobs/sales-persons") < paths.index("/jobs/{job_id}")
