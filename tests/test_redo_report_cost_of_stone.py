"""P1-13: a cost of stone that was cleared on the FAB form is unknown in the AG Redo report,
not $0: the row shows null and the total only adds known costs."""
import json
import uuid
from datetime import datetime

import pytest
import pytest_asyncio
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

import src.app.database.model_registry  # noqa: F401
from src.app.database.account import Account
from src.app.database.business_job import BusinessJob
from src.app.database.fab import Fab
from src.app.database.status import Status
from src.app.database.user import User
from src.app.routers import reports

pytestmark = pytest.mark.asyncio


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    return "JSON"


def _filled(model, row):
    out = dict(row)
    for col in model.__table__.columns:
        if col.name in out or col.nullable or col.default is not None or col.server_default is not None or col.primary_key:
            continue
        impl = getattr(col.type, "impl", col.type)
        try:
            py = impl.python_type
        except NotImplementedError:
            py = str
        out[col.name] = {datetime: datetime(2026, 1, 1), int: 0, float: 0.0, bool: False, uuid.UUID: uuid.uuid4()}.get(py, "")
    return out


# FAB id -> cost_of_stone as stored: a real cost, a real $0, cleared (NULL).
COSTS = {1: 120.5, 2: 0, 3: None}


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite://")
    tables = [Status, User, Account, BusinessJob, Fab]
    for name in ("StoneType", "StoneColor", "Edge", "StoneThickness", "Department"):
        tables.append(getattr(reports, name))
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync: [m.__table__.create(sync) for m in tables])
        await conn.execute(Status.__table__.insert(), [{"id": 1, "name": "Active", "slug": "active", "value_id": 1}])
        await conn.execute(Account.__table__.insert(), _filled(Account, {"id": 1, "name": "Acme"}))
        await conn.execute(BusinessJob.__table__.insert(), _filled(BusinessJob, {"id": 1, "name": "Job", "job_number": "21076", "account_id": 1}))
        for fab_id, cost in COSTS.items():
            await conn.execute(Fab.__table__.insert(), _filled(Fab, {
                "id": fab_id, "job_id": 1, "fab_type": "AG REDO", "status_id": 1, "total_sqft": 10.0,
                "redo_total_sqft": 10.0, "cost_per_sqft": 5.0, "cost_of_stone": cost,
                "created_at": datetime(2026, 11, fab_id, 9), "current_stage": "templating",
            }))
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as session:
        yield session
    await engine.dispose()


async def _report(db):
    resp = await reports.get_ag_redo_report(from_date=None, to_date=None, db=db, current_user=None)
    return json.loads(resp.body)["data"]


async def test_cleared_cost_of_stone_is_null_not_zero(db):
    rows = {row["fab_id"]: row for row in (await _report(db))["rows"]}
    assert rows[3]["cost_of_stone"] is None
    assert rows[1]["cost_of_stone"] == 120.5
    assert rows[2]["cost_of_stone"] == 0  # a real $0 stays $0


async def test_total_only_adds_known_costs(db):
    summary = (await _report(db))["summary"]
    assert summary["total_cost_of_stone"] == 120.5
    assert summary["cost_of_stone_known_count"] == 2


@pytest.mark.parametrize("raw, expected", [(None, False), ("", False), ("  ", False), (0, True), ("0", True), (12.5, True)])
def test_has_value(raw, expected):
    assert reports._has_value(raw) is expected
