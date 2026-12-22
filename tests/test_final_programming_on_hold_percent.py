"""P3-07: putting a FAB on hold in Final Programming records the % complete in Session History."""
import uuid
from datetime import datetime
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

import src.app.database.model_registry  # noqa: F401
from src.app.database.fab import Fab
from src.app.database.status import Status
from src.app.database.user import User
from src.app.interface.business_schemas import FinalProgrammingSessionUpdate
from src.app.interface.generated_schemas import FinalProgrammingSession, FinalProgrammingSessionNote
from src.app.routers import final_programming as fp_router

pytestmark = pytest.mark.asyncio

FAB, JANE = 15961, 11
T0 = datetime(2026, 12, 22, 9, 0, 0)
TABLES = [Status, User, Fab, FinalProgrammingSession, FinalProgrammingSessionNote]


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
        out[col.name] = {datetime: T0, int: 0, float: 0.0, bool: False, uuid.UUID: uuid.uuid4()}.get(py, "")
    return out


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync: [m.__table__.create(sync) for m in TABLES])

        def seed(sync):
            ins = lambda m, rows: [sync.execute(m.__table__.insert(), _filled(m, r)) for r in rows]
            ins(Status, [{"id": i, "name": slug.title(), "slug": slug, "value_id": v}
                         for i, (slug, v) in enumerate([("active", 1), ("deleted", 3), ("archived", 6)], 1)])
            ins(User, [{"id": JANE, "first_name": "Jane", "last_name": "Smith", "username": "jane", "email": "j@x",
                        "password": "x", "employee_id": uuid.uuid4()}])
            ins(Fab, [{"id": FAB, "job_id": 1, "fab_type": "STANDARD", "sales_person_id": 1, "created_by": 1,
                       "current_stage": "final_programming", "status_id": 1}])
            ins(FinalProgrammingSession, [{"id": 1, "fab_id": FAB, "user_id": JANE, "status": "active",
                                           "session_start_time": T0, "created_at": T0}])

        await conn.run_sync(seed)
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as session:
        yield session
    await engine.dispose()


async def test_on_hold_pause_stores_the_percent_and_history_returns_it(db):
    # The web's On Hold sends a pause marked "[On Hold]" with the % from the new required field.
    payload = FinalProgrammingSessionUpdate(action="pause", note="[On Hold] waiting on customer",
                                            sqft_completed="42.5", work_percentage_done="60")
    await fp_router.manage_programming_session(FAB, payload, db=db,
                                               current_user=SimpleNamespace(id=JANE, is_super_admin=True))

    history = await fp_router.get_final_programming_session_history(FAB, db=db, current_user=None)
    [session] = history["data"]["sessions"]
    [note] = [n for n in session["notes"] if n["action"] == "pause"]
    assert note["note"] == "[On Hold] waiting on customer"
    assert note["work_percentage_done"] == 60
    assert note["sqft_completed"] == 42.5
    assert note["user_name"] == "Jane Smith"
