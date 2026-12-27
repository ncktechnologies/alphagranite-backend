import uuid
from datetime import datetime
from types import SimpleNamespace

import pytest_asyncio
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

import src.app.database.model_registry  # noqa: F401
from src.app.database import get_db
from src.app.database.account import Account
from src.app.database.business_job import BusinessJob
from src.app.database.edge import Edge
from src.app.database.fab import Fab
from src.app.database.status import Status  # Fab queries filter on removed statuses
from src.app.database.stone_color import StoneColor
from src.app.database.stone_thickness import StoneThickness
from src.app.database.stone_type import StoneType
from src.app.database.user import User
from src.app.interface.generated_schemas import Drafting, DraftingSession, Revision, ShopRevision, Templating
from src.app.middleware.jwt_auth import get_current_user
from src.app.routers import reports
from src.app.service.report_access import require_report_access

TABLES = [Status, User, Account, BusinessJob, StoneType, StoneColor, StoneThickness, Edge, Fab, Templating,
          Drafting, DraftingSession, Revision, ShopRevision]


def _filled(model, row):
    """Give required columns with no default a placeholder so fixtures stay focused."""
    out = dict(row)
    for col in model.__table__.columns:
        if col.name in out or col.nullable or col.default is not None or col.server_default is not None or col.primary_key:
            continue
        impl = getattr(col.type, "impl", col.type)  # unwrap TypeDecorators (tz-aware timestamps)
        try:
            py = impl.python_type
        except NotImplementedError:
            py = str
        fillers = {datetime: datetime(2026, 1, 1), int: 0, float: 0.0, bool: False, uuid.UUID: uuid.uuid4()}
        out[col.name] = fillers.get(py, "")
    return out


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    return "JSON"


@pytest_asyncio.fixture
async def client():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync: [m.__table__.create(sync) for m in TABLES])

        def seed(sync):
            ins = lambda m, rows: sync.execute(m.__table__.insert(), [_filled(m, r) for r in rows])
            ins(User, [
                {"id": 1, "first_name": "Dana", "last_name": "Cad", "email": "d@x", "username": "d", "password": "x", "created_at": datetime(2026, 6, 1)},
                {"id": 2, "first_name": "Eli", "last_name": "Cad", "email": "e@x", "username": "e", "password": "x", "created_at": datetime(2026, 6, 1)},
                # Joined after go-live; picks up revisions on FABs other people drafted.
                {"id": 3, "first_name": "Robert ", "last_name": "Late", "email": "r@x", "username": "r", "password": "x", "created_at": datetime(2026, 10, 16)},
                {"id": 4, "first_name": "Sam", "last_name": "Sales", "email": "s@x", "username": "s", "password": "x", "created_at": datetime(2026, 6, 1)},
            ])
            ins(Account, [{"id": 1, "name": "Casa Metta Design"}])
            ins(BusinessJob, [{"id": 1, "name": "2229 Thurman Roberts", "job_number": "21110", "account_id": 1}])
            ins(Fab, [{"id": f, "job_id": 1, "fab_type": "standard", "status_id": 1, "template_needed": False,
                       "input_area": "Kitchen"} for f in (15001, 15002, 15003, 15004)])
            ins(Drafting, [
                # Drafted by Eli, then handed to Robert with "Reassign Drafter" for the revision
                {"id": 1, "fab_id": 15001, "drafter_id": 3, "status_id": 3, "is_completed": True, "drafter_end_date": datetime(2026, 11, 1, 14)},
                # Submitted without a timer session: the drafter on the record is all there is
                {"id": 2, "fab_id": 15002, "drafter_id": 1, "status_id": 3, "is_completed": True, "drafter_end_date": datetime(2026, 11, 2, 10)},
                # Caspio draft from 10/01, later reassigned to Robert who didn't work here yet
                {"id": 3, "fab_id": 15003, "drafter_id": 3, "status_id": 1, "is_completed": True, "drafter_end_date": datetime(2026, 10, 1, 4)},
                # Assigned but never submitted
                {"id": 4, "fab_id": 15004, "drafter_id": 1, "status_id": 1, "is_completed": False, "drafter_end_date": None},
            ])
            ins(DraftingSession, [
                {"id": 1, "fab_id": 15001, "drafter_id": 2, "status": "completed",
                 "session_start_time": datetime(2026, 11, 1, 9), "session_end_time": datetime(2026, 11, 1, 14)},
                # Robert's revision session on the same FAB, after the first submission
                {"id": 2, "fab_id": 15001, "drafter_id": 3, "status": "completed",
                 "session_start_time": datetime(2026, 11, 10, 9), "session_end_time": datetime(2026, 11, 10, 11)},
            ])
            ins(Revision, [
                {"id": f - 15000, "fab_id": f, "revision_type": "cad", "requested_by": 4, "assigned_to": 3,
                 "status_id": 1, "created_at": datetime(2026, 11, 9, f - 15000),
                 "revision_reason": reason, "revision_notes": notes, "is_completed": done}
                for f, reason, notes, done in [
                    # Requested by the old Sales CT screen, not yet picked up by the revisor
                    (15001, None, "PLEASE REMOVE SCRIBE ON PC 1 OF 4", False),
                    (15002, "FAUCET HOLE IS MISSING FROM BLOCK", "ADDED FAUCET HOLE TO ISLAND SINK", True),
                    # Submitted by the revisor with no reason on record: the notes are their reply
                    (15003, "", "Revision complete", True),
                    (15004, "Remove the bench", None, False),
                ]
            ])
            ins(ShopRevision, [
                {"id": 1, "fab_id": 15001, "revision_note": "Sink cutout off", "requested_by": 4, "assigned_to": 3,
                 "revision_completed": False, "created_at": datetime(2026, 11, 20)},
            ])
        await conn.run_sync(seed)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def db_override():
        async with factory() as db:
            yield db

    app = FastAPI()
    app.include_router(reports.router)
    app.dependency_overrides[get_db] = db_override
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1)
    app.dependency_overrides[require_report_access] = lambda: None  # tests/test_report_access.py covers who may read
    yield TestClient(app)
    await engine.dispose()


def _report(client):
    response = client.get("/reports/owner/revision-report")
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_sct_revisions_name_whoever_first_submitted_the_drawing(client):
    by_fab = {row["fab_id"]: row for row in _report(client)["sales_ct_revisions"]}
    assert set(by_fab) == {15001, 15002, 15003, 15004}
    # Eli ran the session behind the first submission; Robert only holds the FAB now.
    assert by_fab[15001]["original_drafter_name"] == "Eli Cad"
    assert by_fab[15001]["assigned_to_name"] == "Robert Late"
    assert by_fab[15002]["original_drafter_name"] == "Dana Cad"
    # Drafted before the person on the record had an account: not theirs to be named for.
    assert by_fab[15003]["original_drafter_name"] == "Legacy (Caspio)"
    assert by_fab[15004]["original_drafter_name"] is None


def test_shop_revisions_carry_the_original_drafter_too(client):
    shop = _report(client)["shop_revisions"]
    assert [(row["fab_id"], row["original_drafter_name"]) for row in shop] == [(15001, "Eli Cad")]


def test_an_open_request_saved_as_notes_shows_as_the_revision_reason(client):
    by_fab = {row["fab_id"]: row for row in _report(client)["sales_ct_revisions"]}
    reason_and_notes = lambda fab: (by_fab[fab]["revision_reason"], by_fab[fab]["revision_notes"])
    assert reason_and_notes(15001) == ("PLEASE REMOVE SCRIBE ON PC 1 OF 4", None)
    assert reason_and_notes(15002) == ("FAUCET HOLE IS MISSING FROM BLOCK", "ADDED FAUCET HOLE TO ISLAND SINK")
    assert reason_and_notes(15003) == ("", "Revision complete")
    assert reason_and_notes(15004) == ("Remove the bench", None)
