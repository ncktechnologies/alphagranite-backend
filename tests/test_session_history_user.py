"""P2-08: Session History in Drafting, CNC, SlabSmith and Final Programming says who did each action."""
import uuid
from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

import src.app.database.model_registry  # noqa: F401
from src.app.database.fab import Fab
from src.app.database.status import Status
from src.app.database.user import User
from src.app.interface.generated_schemas import (
    CNCDraftingSession, CNCDraftingSessionNote, DraftingSession, DraftingSessionNote,
    FinalProgrammingSession, FinalProgrammingSessionNote, SlabSmithSession, SlabSmithSessionNote,
)
from src.app.routers import cnc as cnc_router
from src.app.routers import drafting as drafting_router
from src.app.routers import final_programming as fp_router
from src.app.routers import slabsmith as slabsmith_router
from src.app.service.user_names import user_names_by_id

pytestmark = pytest.mark.asyncio

FAB = 15961
ANNA, BEN, GONE = 11, 12, 99  # GONE: a user ID with no user row
T0 = datetime(2026, 12, 21, 9, 0, 0)
TABLES = [Status, User, Fab, DraftingSession, DraftingSessionNote, CNCDraftingSession, CNCDraftingSessionNote,
          SlabSmithSession, SlabSmithSessionNote, FinalProgrammingSession, FinalProgrammingSessionNote]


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
            ins(User, [{"id": ANNA, "first_name": "Anna", "last_name": "Drafter", "username": "anna", "email": "a@x", "password": "x"},
                       {"id": BEN, "first_name": "Ben", "last_name": "Programmer", "username": "ben", "email": "b@x", "password": "x"}])
            ins(Fab, [{"id": FAB, "job_id": 1, "fab_type": "STANDARD", "sales_person_id": 1, "created_by": 1,
                       "current_stage": "drafting", "status_id": 1}])
            # Drafting and CNC: one session per person; Anna drafted first, Ben took over.
            for session_model, note_model in [(DraftingSession, DraftingSessionNote), (CNCDraftingSession, CNCDraftingSessionNote)]:
                ins(session_model, [
                    {"id": 1, "fab_id": FAB, "drafter_id": ANNA, "status": "ended", "session_start_time": T0, "created_at": T0},
                    {"id": 2, "fab_id": FAB, "drafter_id": BEN, "status": "paused", "session_start_time": T0 + timedelta(hours=3),
                     "created_at": T0 + timedelta(hours=3)},
                ])
                ins(note_model, [
                    {"id": 1, "session_id": 1, "fab_id": FAB, "action": "start", "timestamp": T0},
                    {"id": 2, "session_id": 1, "fab_id": FAB, "action": "end", "timestamp": T0 + timedelta(hours=2)},
                    {"id": 3, "session_id": 2, "fab_id": FAB, "action": "start", "timestamp": T0 + timedelta(hours=3)},
                ])
            # SlabSmith and Final Programming record the user on every action.
            for session_model, note_model in [(SlabSmithSession, SlabSmithSessionNote), (FinalProgrammingSession, FinalProgrammingSessionNote)]:
                ins(session_model, [{"id": 1, "fab_id": FAB, "user_id": ANNA, "status": "ended", "session_start_time": T0,
                                     "created_at": T0}])
                ins(note_model, [
                    {"id": 1, "session_id": 1, "fab_id": FAB, "user_id": ANNA, "action": "start", "timestamp": T0},
                    {"id": 2, "session_id": 1, "fab_id": FAB, "user_id": BEN, "action": "pause", "timestamp": T0 + timedelta(hours=1)},
                    {"id": 3, "session_id": 1, "fab_id": FAB, "user_id": GONE, "action": "end", "timestamp": T0 + timedelta(hours=2)},
                ])

        await conn.run_sync(seed)
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as session:
        yield session
    await engine.dispose()


def _actions(sessions, key="notes"):
    return sorted((n["action"], n.get("user_name")) for s in sessions for n in s[key])


@pytest.mark.parametrize("route", [drafting_router.get_drafting_session_history, cnc_router.get_cnc_session_history])
async def test_drafting_and_cnc_history_name_the_person_who_ran_each_session(db, route):
    resp = await route(FAB, db=db, current_user=None)
    data = resp["data"]
    sessions = (data.model_dump() if hasattr(data, "model_dump") else data)["sessions"]
    assert {s["session_id"]: s["drafter_name"] for s in sessions} == {1: "Anna Drafter", 2: "Ben Programmer"}
    assert _actions(sessions) == [("end", "Anna Drafter"), ("start", "Anna Drafter"), ("start", "Ben Programmer")]
    assert {n["user_id"] for s in sessions for n in s["notes"]} == {ANNA, BEN}


@pytest.mark.parametrize("route", [slabsmith_router.get_slabsmith_session_history, fp_router.get_final_programming_session_history])
async def test_slabsmith_and_final_programming_history_name_the_person_on_each_action(db, route):
    resp = await route(FAB, db=db, current_user=None)
    [session] = resp["data"]["sessions"]
    assert session["user_name"] == "Anna Drafter"
    # A user ID without a user row comes back with no name rather than failing.
    assert _actions([session]) == [("end", None), ("pause", "Ben Programmer"), ("start", "Anna Drafter")]


async def test_user_names_skip_missing_and_empty_ids(db):
    assert await user_names_by_id(db, [ANNA, None, GONE, ANNA]) == {ANNA: "Anna Drafter"}
    assert await user_names_by_id(db, []) == {}
