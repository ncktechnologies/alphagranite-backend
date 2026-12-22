"""P1-10: searching a job number in Job Status (and other FAB lists) matches Manage Jobs:
"21076" also finds 21076-A and 21076-B."""
import inspect

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

import src.app.database.model_registry  # noqa: F401
from src.app.database.account import Account
from src.app.database.business_job import BusinessJob
from src.app.database.user import User
from src.app.routers import fabs as fabs_router
from src.app.routers import slabsmith_sales_ct
from src.app.service import job_crud

pytestmark = pytest.mark.asyncio

JOB_NUMBERS = ["21076", "21076-A", "21076-b", "121076", "21077", "2107"]


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    return "JSON"


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync: [m.__table__.create(sync) for m in (User, Account, BusinessJob)])
        for i, number in enumerate(JOB_NUMBERS, start=1):
            await conn.execute(BusinessJob.__table__.insert(), {
                "id": i, "job_number": number, "name": f"Job {number}", "status_id": 1,
                "created_by": 1, "priority": "Medium", "need_to_invoice": False,
            })
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as session:
        yield session
    await engine.dispose()


async def _job_number_search(db, term):
    rows = await db.execute(select(BusinessJob.job_number).where(job_crud.job_number_search_condition(term)))
    return set(rows.scalars().all())


async def test_21076_finds_its_suffix_jobs(db):
    found = await _job_number_search(db, "21076")
    assert {"21076", "21076-A", "21076-b"} <= found
    assert "21077" not in found


async def test_matches_manage_jobs_exactly(db):
    for term in ["21076", "21076-a", "076", "2107", "-B"]:
        manage_jobs, _ = await job_crud.get_jobs(db, skip=0, limit=100, search=term)
        # Manage Jobs also matches job names; every name here is "Job <number>", so the sets line up.
        assert await _job_number_search(db, term) == {j["job_number"] for j in manage_jobs}, term


async def test_includes_121076_because_manage_jobs_does(db):
    assert "121076" in await _job_number_search(db, "21076")


def test_fab_lists_use_the_shared_job_number_search():
    # Every "search by Job Number" branch in the FAB lists must use the Manage Jobs rule.
    for module in (fabs_router, slabsmith_sales_ct):
        source = inspect.getsource(module)
        branches = source.count('== "job_number":')
        assert branches > 0
        assert source.count("search_filter = job_number_search_condition(") == branches, module.__name__
