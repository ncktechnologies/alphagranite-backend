"""R06: who put a FAB ON HOLD, from which department, when and why."""
import uuid
from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

import src.app.database.model_registry  # noqa: F401
from src.app.database import get_db
from src.app.database.audit_trail import AuditTrail
from src.app.database.department import Department
from src.app.database.fab import Fab
from src.app.database.role import Role
from src.app.database.status import Status
from src.app.database.user import User
from src.app.database.user_role import UserRole
from src.app.interface.business_schemas import FabResponse
from src.app.middleware import jwt_auth
from src.app.routers import fabs as fabs_router
from src.app.service import fab_hold

pytestmark = pytest.mark.asyncio

ON_HOLD, ACTIVE = 0, 1
ADMIN, SHOP_USER, CAD_USER = 1, 2, 3
T0 = datetime(2026, 12, 20, 9, 0, 0)
TABLES = [Status, Department, User, Role, UserRole, AuditTrail, Fab]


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


def _fab(fab_id, status_id=ACTIVE, stage="drafting"):
    return {"id": fab_id, "job_id": 1, "fab_type": "STANDARD", "sales_person_id": 1, "stone_type_id": 1,
            "stone_color_id": 1, "stone_thickness_id": 1, "edge_id": 1, "total_sqft": 40.0, "created_by": 1,
            "current_stage": stage, "status_id": status_id}


@pytest_asyncio.fixture
async def sessionmaker_():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync: [m.__table__.create(sync) for m in TABLES])

        def seed(sync):
            ins = lambda m, rows: [sync.execute(m.__table__.insert(), _filled(m, r)) for r in rows]
            ins(Status, [{"id": i, "name": slug.title(), "slug": slug, "value_id": v}
                         for i, (slug, v) in enumerate([("on_hold", ON_HOLD), ("active", ACTIVE)], 1)])
            ins(Department, [{"id": 1, "name": "Office", "status": 1}, {"id": 2, "name": "Shop", "status": 1},
                             {"id": 3, "name": "CAD", "status": 1}])
            ins(User, [
                {"id": ADMIN, "first_name": "Ada", "last_name": "Admin", "username": "ada", "email": "ada@x",
                 "password": "x", "department": 1, "is_super_admin": True},
                {"id": SHOP_USER, "first_name": "Sam", "last_name": "Shop", "username": "sam", "email": "sam@x",
                 "password": "x", "department": 2},
                {"id": CAD_USER, "first_name": "Cara", "last_name": "Cad", "username": "cara", "email": "cara@x",
                 "password": "x", "department": 3},
            ])
            ins(Role, [{"id": 1, "name": "Shop Lead", "status": 1}, {"id": 2, "name": "Drafter", "status": 1}])
            ins(UserRole, [{"id": 1, "user_id": SHOP_USER, "role_id": 1}, {"id": 2, "user_id": CAD_USER, "role_id": 2}])
            # 100 active · 200 already on hold with nothing recorded · 300 on hold, only the old request log knows who.
            ins(Fab, [_fab(100), _fab(200, ON_HOLD), _fab(300, ON_HOLD, "shop")])
            ins(AuditTrail, [
                {"id": 1, "activity_message": "PATCH /api/v1/fabs/300/hold -> 200", "operation": "PATCH",
                 "user_id": CAD_USER, "resource_type": "fabs", "activity_table_name": "fabs", "record_id": 300,
                 "request_path": "/api/v1/fabs/300/hold", "request_method": "PATCH", "response_status_code": 200,
                 "new_values": {"query": {"on_hold": "true"}}, "created_at": T0},
            ])

        await conn.run_sync(seed)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest_asyncio.fixture
async def api(sessionmaker_):
    app = FastAPI()
    app.include_router(fabs_router.router)
    state = {"user_id": SHOP_USER}

    async def override_db():
        async with sessionmaker_() as session:
            yield session

    async def override_user():
        async with sessionmaker_() as session:
            return await session.get(User, state["user_id"])

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[jwt_auth.get_current_user] = override_user

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        client.as_user = lambda user_id: state.update(user_id=user_id)
        yield client


async def _hold_events(sessionmaker_, fab_id):
    async with sessionmaker_() as db:
        return (await db.execute(
            select(AuditTrail)
            .where(AuditTrail.fab_id == fab_id, AuditTrail.operation.in_(fab_hold.HOLD_OPERATIONS))
            .order_by(AuditTrail.id)
        )).scalars().all()


async def _hold_info(sessionmaker_, fab_id):
    async with sessionmaker_() as db:
        fab = await db.get(Fab, fab_id)
        return await fab_hold.get_hold_info(db, fab_id, fab.status_id)


# ── the switch records who, which department, when and why ───────────────────

async def test_hold_records_user_department_role_and_reason(api, sessionmaker_):
    resp = await api.patch("/fabs/100/hold", params={"on_hold": "true"}, json={"reason": "  Waiting on customer sink  "})
    assert resp.status_code == 200, resp.text

    [event] = await _hold_events(sessionmaker_, 100)
    assert event.operation == "fab_hold"
    assert (event.user_id, event.department, event.role) == (SHOP_USER, "Shop", "Shop Lead")
    assert (event.activity_table_name, event.record_id, event.fab_id) == ("fabs", 100, 100)
    assert event.changed_fields == ["status_id"]
    assert event.old_values == {"status_id": ACTIVE}
    assert event.new_values == {"status_id": ON_HOLD, "reason": "Waiting on customer sink", "current_stage": "drafting"}
    assert "Waiting on customer sink" in event.activity_message

    info = resp.json()["data"]["hold_info"]
    assert info["on_hold"] is True
    assert (info["set_by_user"], info["set_by_user_id"], info["department"], info["role"]) == (
        "Sam Shop", SHOP_USER, "Shop", "Shop Lead")
    assert info["reason"] == "Waiting on customer sink"
    assert info["set_at"] and info["source"] == "hold_event"


async def test_reason_can_come_from_the_query_string(api, sessionmaker_):
    resp = await api.patch("/fabs/100/hold", params={"on_hold": "true", "reason": "Slab cracked"})
    assert resp.status_code == 200, resp.text
    assert (await _hold_info(sessionmaker_, 100))["reason"] == "Slab cracked"


async def test_hold_without_a_reason_still_works_for_older_callers(api, sessionmaker_):
    # The Installer App and older web builds send only ?on_hold=.
    resp = await api.patch("/fabs/100/hold", params={"on_hold": "true"})
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert (data["fab_id"], data["on_hold"], data["status_id"]) == (100, True, ON_HOLD)

    [event] = await _hold_events(sessionmaker_, 100)
    assert event.new_values["reason"] is None
    info = await _hold_info(sessionmaker_, 100)
    assert info["set_by_user"] == "Sam Shop" and info["reason"] is None


async def test_release_clears_the_active_hold_and_is_recorded(api, sessionmaker_):
    await api.patch("/fabs/100/hold", params={"on_hold": "true"}, json={"reason": "Waiting on customer"})
    api.as_user(ADMIN)
    resp = await api.patch("/fabs/100/hold", params={"on_hold": "false"}, json={"reason": "Customer confirmed"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["hold_info"] == {
        "on_hold": False, "set_by_user": None, "set_by_user_id": None, "department": None, "role": None,
        "set_at": None, "reason": None, "source": None,
    }

    hold, release = await _hold_events(sessionmaker_, 100)
    assert (hold.operation, release.operation) == ("fab_hold", "fab_release")
    assert (release.user_id, release.department, release.role) == (ADMIN, "Office", "Super Admin")
    assert release.old_values == {"status_id": ON_HOLD}
    assert release.new_values["status_id"] == ACTIVE and release.new_values["reason"] == "Customer confirmed"


async def test_a_new_hold_after_a_release_shows_the_new_person(api, sessionmaker_):
    await api.patch("/fabs/100/hold", params={"on_hold": "true"}, json={"reason": "First hold"})
    await api.patch("/fabs/100/hold", params={"on_hold": "false"})
    api.as_user(CAD_USER)
    await api.patch("/fabs/100/hold", params={"on_hold": "true"}, json={"reason": "Second hold"})

    info = await _hold_info(sessionmaker_, 100)
    assert (info["set_by_user"], info["department"], info["reason"]) == ("Cara Cad", "CAD", "Second hold")


async def test_holding_a_fab_that_is_already_on_hold_adds_no_event(api, sessionmaker_):
    await api.patch("/fabs/100/hold", params={"on_hold": "true"}, json={"reason": "Original reason"})
    api.as_user(CAD_USER)
    resp = await api.patch("/fabs/100/hold", params={"on_hold": "true"}, json={"reason": "Someone else clicked"})
    assert resp.status_code == 200
    assert len(await _hold_events(sessionmaker_, 100)) == 1
    assert (await _hold_info(sessionmaker_, 100))["set_by_user"] == "Sam Shop"


async def test_department_is_kept_as_it_was_when_the_hold_was_set(api, sessionmaker_):
    await api.patch("/fabs/100/hold", params={"on_hold": "true"})
    async with sessionmaker_() as db:
        (await db.get(User, SHOP_USER)).department = 1  # Sam later moves to the Office
        await db.commit()
    assert (await _hold_info(sessionmaker_, 100))["department"] == "Shop"


# ── validation and errors ────────────────────────────────────────────────────

async def test_reason_longer_than_the_limit_is_rejected(api, sessionmaker_):
    too_long = "x" * (fab_hold.MAX_REASON_LENGTH + 1)
    assert (await api.patch("/fabs/100/hold", params={"on_hold": "true"}, json={"reason": too_long})).status_code == 422
    assert (await api.patch("/fabs/100/hold", params={"on_hold": "true", "reason": too_long})).status_code == 422
    assert await _hold_events(sessionmaker_, 100) == []
    assert (await _hold_info(sessionmaker_, 100))["on_hold"] is False


async def test_on_hold_flag_is_required(api):
    assert (await api.patch("/fabs/100/hold", json={"reason": "No flag"})).status_code == 422


async def test_unknown_fab_is_404_and_writes_nothing(api, sessionmaker_):
    resp = await api.patch("/fabs/999/hold", params={"on_hold": "true"})
    assert resp.status_code == 404
    assert await _hold_events(sessionmaker_, 999) == []


async def test_hold_needs_a_signed_in_user(sessionmaker_):
    """The switch has no extra permission (unchanged), but it is not open to anonymous callers."""
    app = FastAPI()
    app.include_router(fabs_router.router)

    async def override_db():
        async with sessionmaker_() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch("/fabs/100/hold", params={"on_hold": "true"})
    assert resp.status_code in (401, 403)
    assert await _hold_events(sessionmaker_, 100) == []


# ── FABs that were on hold before this was recorded ──────────────────────────

async def test_fab_on_hold_with_no_record_shows_no_name(sessionmaker_):
    info = await _hold_info(sessionmaker_, 200)
    assert info == {"on_hold": True, "set_by_user": None, "set_by_user_id": None, "department": None,
                    "role": None, "set_at": None, "reason": None, "source": None}


async def test_older_hold_is_named_from_the_request_log(sessionmaker_):
    info = await _hold_info(sessionmaker_, 300)
    assert (info["on_hold"], info["set_by_user"], info["set_by_user_id"]) == (True, "Cara Cad", CAD_USER)
    assert info["department"] == "CAD"  # the person's current department: the old log kept none
    assert info["reason"] is None and info["source"] == "request_log"
    assert info["set_at"].startswith("2026-12-20T09:00:00")


async def test_request_log_is_ignored_when_its_last_call_was_a_release(sessionmaker_):
    async with sessionmaker_() as db:
        db.add(AuditTrail(
            activity_message="PATCH /api/v1/fabs/300/hold -> 200", operation="PATCH", user_id=ADMIN,
            request_path="/api/v1/fabs/300/hold", request_method="PATCH", response_status_code=200,
            new_values={"query": {"on_hold": "false"}}, created_at=T0 + timedelta(hours=1),
        ))
        await db.commit()
    info = await _hold_info(sessionmaker_, 300)
    assert info["on_hold"] is True and info["set_by_user"] is None and info["source"] is None


async def test_failed_hold_requests_in_the_log_are_not_used(sessionmaker_):
    async with sessionmaker_() as db:
        db.add(Fab(**_fab(400, ON_HOLD)))
        db.add(AuditTrail(
            activity_message="PATCH /api/v1/fabs/400/hold -> 500", operation="PATCH", user_id=CAD_USER,
            request_path="/api/v1/fabs/400/hold", request_method="PATCH", response_status_code=500,
            new_values={"query": {"on_hold": "true"}}, created_at=T0,
        ))
        await db.commit()
    assert (await _hold_info(sessionmaker_, 400))["set_by_user"] is None


async def test_recorded_release_beats_an_older_request_log_entry(api, sessionmaker_):
    # FAB 300 is released (recorded), then put on hold again by some path that records nothing.
    await api.patch("/fabs/300/hold", params={"on_hold": "false"})
    async with sessionmaker_() as db:
        (await db.get(Fab, 300)).status_id = ON_HOLD
        await db.commit()
    info = await _hold_info(sessionmaker_, 300)
    assert info["on_hold"] is True and info["set_by_user"] is None


# ── FAB details response ─────────────────────────────────────────────────────

async def test_fab_details_response_carries_hold_info():
    assert "hold_info" in FabResponse.model_fields
    assert FabResponse.model_fields["hold_info"].default is None  # optional: older clients are unaffected
