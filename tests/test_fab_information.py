"""The "All FAB information" view: names for the people and the department a FAB only stores as ids."""
import uuid
from datetime import datetime

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import src.app.database.model_registry  # noqa: F401
from src.app.database.department import Department
from src.app.database.user import User
from src.app.interface.business_schemas import FabResponse
from src.app.service import fab_information

pytestmark = pytest.mark.asyncio

T0 = datetime(2026, 12, 20, 9, 0, 0)
TABLES = [Department, User]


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
        out[col.name] = {datetime: T0, int: 0, float: 0.0, bool: False, uuid.UUID: uuid.uuid4()}.get(py, "")
    return out


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync: [m.__table__.create(sync) for m in TABLES])

        def seed(sync):
            ins = lambda m, rows: [sync.execute(m.__table__.insert(), _filled(m, r)) for r in rows]
            ins(Department, [{"id": 1, "name": "Office", "status": 1}, {"id": 2, "name": "Shop", "status": 1}])
            ins(User, [
                {"id": 1, "first_name": "Ada", "last_name": "Admin", "username": "ada", "email": "ada@x", "password": "x"},
                {"id": 2, "first_name": "Sam", "last_name": "Shop", "username": "sam", "email": "sam@x", "password": "x"},
                # Left the company: still named on the FABs they worked on.
                {"id": 3, "first_name": "Lee", "last_name": "Left", "username": "lee", "email": "lee@x", "password": "x",
                 "status_id": 2},
                {"id": 4, "first_name": "", "last_name": "", "username": "nameless", "email": "n@x", "password": "x"},
            ])

        await conn.run_sync(seed)
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as session:
        yield session
    await engine.dispose()


async def test_names_are_added_for_every_id_the_fab_stores(db):
    fab = {"id": 100, "created_by": 1, "updated_by": 2, "redo_requested_by": 3, "redo_department": 2}

    await fab_information.add_display_names(db, fab)

    assert fab["created_by_name"] == "Ada Admin"
    assert fab["updated_by_name"] == "Sam Shop"
    assert fab["redo_requested_by_name"] == "Lee Left"
    assert fab["redo_department_name"] == "Shop"
    # The ids the API already sends are left as they are.
    assert (fab["created_by"], fab["updated_by"], fab["redo_requested_by"], fab["redo_department"]) == (1, 2, 3, 2)


async def test_missing_ids_and_unknown_ids_give_no_name(db):
    fab = {"id": 100, "created_by": 999, "updated_by": None, "redo_department": 999}

    await fab_information.add_display_names(db, fab)

    assert fab["created_by_name"] is None
    assert fab["updated_by_name"] is None
    assert fab["redo_requested_by_name"] is None
    assert fab["redo_department_name"] is None


async def test_a_person_without_a_name_is_shown_by_username(db):
    fab = {"id": 100, "created_by": 4}

    await fab_information.add_display_names(db, fab)

    assert fab["created_by_name"] == "nameless"


async def test_a_stand_in_session_is_left_alone():
    class StandIn:
        """What older tests pass instead of a database session."""

    fab = {"id": 100, "created_by": 1, "redo_department": 2}

    await fab_information.add_display_names(StandIn(), fab)

    assert fab["created_by_name"] is None
    assert fab["redo_department_name"] is None


async def test_a_failed_lookup_never_breaks_the_fab_details():
    # A database without the users and departments tables: every lookup fails.
    engine = create_async_engine("sqlite+aiosqlite://")
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as session:
        fab = {"id": 100, "created_by": 1, "redo_department": 2}

        await fab_information.add_display_names(session, fab)

        assert fab["created_by_name"] is None
        assert fab["redo_department_name"] is None
        # The session is still usable for the rest of the request.
        assert (await session.execute(text("select 1"))).scalar() == 1
    await engine.dispose()


async def test_the_fab_response_schema_carries_the_names():
    fields = FabResponse.model_fields
    for name in fab_information.NAME_FIELDS:
        assert name in fields, name
        assert fields[name].is_required() is False
