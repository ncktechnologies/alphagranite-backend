"""P1-04: FAB IDs can only be created on Active jobs (not Completed or Inactive)."""
import json
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

import src.app.database.model_registry  # noqa: F401
from src.app.database.business_job import BusinessJob
from src.app.database.status import Status
from src.app.database.user import User
from src.app.interface.business_schemas import FabCreate
from src.app.routers import fabs as fabs_router

pytestmark = pytest.mark.asyncio

ACTIVE, INACTIVE, COMPLETED = 1, 0, 3  # Manage Jobs: 1 Active, 0 Inactive, 3 Completed


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    return "JSON"


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync: [m.__table__.create(sync) for m in (Status, User, BusinessJob)])
        await conn.execute(Status.__table__.insert(), [
            {"id": 1, "name": "On Hold", "slug": "on_hold", "value_id": 0},
            {"id": 2, "name": "Active", "slug": "active", "value_id": 1},
            {"id": 3, "name": "Deleted", "slug": "deleted", "value_id": 3},
        ])
        await conn.execute(BusinessJob.__table__.insert(), [
            {"id": job_id, "name": f"Job {job_id}", "job_number": str(job_id), "status_id": status, "created_by": 1,
             "priority": "Medium", "need_to_invoice": False}
            for job_id, status in [(21076, ACTIVE), (21077, COMPLETED), (21078, INACTIVE)]
        ])
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as session:
        yield session
    await engine.dispose()


def _payload(job_id):
    return FabCreate(job_id=job_id, fab_type="STANDARD", sales_person_id=999, stone_type_id=1, stone_color_id=1,
                     stone_thickness_id=1, edge_id=1, total_sqft=40.0)


@pytest.mark.parametrize("job_id", [21077, 21078])
async def test_creating_a_fab_on_a_completed_or_inactive_job_is_rejected(db, job_id):
    resp = await fabs_router.create_fab(_payload(job_id), db, SimpleNamespace(id=1))
    assert resp.status_code == 400
    assert f"Job {job_id} is not Active" in json.loads(resp.body)["message"]


async def test_an_active_job_passes_the_job_check(db):
    # Sales person 999 doesn't exist, so a 404 for it proves the job check passed.
    resp = await fabs_router.create_fab(_payload(21076), db, SimpleNamespace(id=1))
    assert resp.status_code == 404
    assert json.loads(resp.body)["message"] == "Sales person not found"
