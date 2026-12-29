"""Installer and templater timers on a job with several FABs are kept apart.

Runs the real endpoints on SQLite, or on a throwaway Postgres database when
FAB_LIST_TEST_DATABASE_URL is set. Only the timer tables are created, in their own schema there.
"""
import os
import uuid
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import insert, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import NullPool, StaticPool
from sqlalchemy.schema import CreateTable

from src.app.database import get_db
from src.app.database.business_job import BusinessJob
from src.app.database.fab import Fab
from src.app.database.installer_job_timer_event import InstallerJobTimerEvent
from src.app.database.installer_job_timer_session import InstallerJobTimerSession
from src.app.database.templater_job_timer_event import TemplaterJobTimerEvent
from src.app.database.templater_job_timer_session import TemplaterJobTimerSession
from src.app.database.user import User
from src.app.interface.generated_schemas import InstallScheduling
from src.app.routers import job_timers
from src.app.utils.helpers import app_now

pytestmark = pytest.mark.asyncio

JOSE, OTHER = 34, 28
JOB = 5609
MUDROOM, BACKSPLASH, POLISH = 15938, 16295, 16284
OLD_WORK = 333370  # 3 days 20:36:10, the time on the installer's screenshot
SQFT = {
    "installer": {"sqft_installed": 20, "sqft_not_installed": 0},
    "templater": {"sqft_templated": 20, "sqft_not_templated": 0},
}
TABLES = {
    "installer": (InstallerJobTimerSession, InstallerJobTimerEvent),
    "templater": (TemplaterJobTimerSession, TemplaterJobTimerEvent),
}


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(*_args, **_kwargs):
    return "JSON"


def _row(model, **values):
    """A row with every required column filled, whatever the table asks for."""
    fillers = {int: 1, float: 0.0, bool: False, str: "x", datetime: app_now(), date: app_now().date(),
               uuid.UUID: uuid.uuid4()}
    for column in model.__table__.columns:
        if column.name in values or column.nullable or column.name == "id":
            continue
        kind = getattr(column.type, "impl_instance", column.type)  # look inside the app's own column types
        values[column.name] = fillers[kind.python_type]
    return insert(model.__table__).values(**values)


@pytest_asyncio.fixture(params=["installer", "templater"])
async def api(request, monkeypatch):
    url = os.getenv("FAB_LIST_TEST_DATABASE_URL")
    if url:
        engine = create_async_engine(
            url, poolclass=NullPool, connect_args={"server_settings": {"search_path": "timer_per_fab_test"}}
        )
    else:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)

    async with engine.begin() as connection:
        if url:
            await connection.execute(text("DROP SCHEMA IF EXISTS timer_per_fab_test CASCADE"))
            await connection.execute(text("CREATE SCHEMA timer_per_fab_test"))
        for model in (BusinessJob, Fab, InstallScheduling, User, *TABLES["installer"], *TABLES["templater"]):
            await connection.execute(CreateTable(model.__table__, include_foreign_key_constraints=[]))
        # Staging's FAB queries leave out deleted FABs by looking up this table.
        await connection.execute(CreateTable(Fab.metadata.tables["status"], include_foreign_key_constraints=[]))
        await connection.execute(_row(BusinessJob, id=JOB, job_number="21034"))
        await connection.execute(_row(User, id=JOSE, username="jose"))
        for fab_id in (MUDROOM, BACKSPLASH, POLISH):
            await connection.execute(_row(Fab, id=fab_id, job_id=JOB))
            await connection.execute(_row(InstallScheduling, fab_id=fab_id, installer_id=JOSE, extra_crew_1_id=OTHER))

    async def no_audit(*_args, **_kwargs):
        return None

    if hasattr(job_timers, "audit"):
        monkeypatch.setattr(job_timers.audit.ChangeLog, "save_timer", no_audit)
    else:
        monkeypatch.setattr(job_timers, "_audit_timer_action", no_audit)
    monkeypatch.setattr(job_timers, "assert_no_active_timer_session", no_audit)  # reads every stage's timers

    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def test_db():
        async with sessions() as session:
            yield session

    app = FastAPI()
    app.include_router(job_timers.router)
    app.dependency_overrides[get_db] = test_db
    app.dependency_overrides[job_timers.get_current_user] = lambda: SimpleNamespace(id=JOSE)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        client.sessions, client.kind = sessions, request.param
        yield client
    if url:
        async with engine.begin() as connection:
            await connection.execute(text("DROP SCHEMA timer_per_fab_test CASCADE"))
    await engine.dispose()


async def _add(api, fab_id, status, *, installer_id=JOSE, work=0, days_ago=1):
    at = app_now() - timedelta(days=days_ago)
    session_model, event_model = TABLES[api.kind]
    person = {f"{api.kind}_id": installer_id}
    async with api.sessions() as db:
        session = session_model(
            job_id=JOB, fab_id=fab_id, status=status, **person,
            session_start_at=at, created_at=at, created_by=installer_id, total_work_seconds=work,
            current_run_start_at=at if status == "running" else None,
            current_pause_start_at=at if status == "paused" else None,
            stopped_at=at if status == "stopped" else None,
        )
        db.add(session)
        await db.flush()
        db.add(event_model(session_id=session.id, job_id=JOB, fab_id=fab_id, action="start", event_at=at, **person))
        await db.commit()
        return session.id


def _params(api, fab_id=None):
    params = {"templater_id": JOSE} if api.kind == "templater" else {}
    return params if fab_id is None else {**params, "fab_id": fab_id}


async def _state(api, fab_id=None):
    response = await api.get(f"/job-timers/{api.kind}/jobs/{JOB}/timer", params=_params(api, fab_id))
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def _do(api, action, fab_id=None, expect=200, json=None):
    if action == "stop":
        json = SQFT[api.kind]
    response = await api.post(
        f"/job-timers/{api.kind}/jobs/{JOB}/timer/{action}", params=_params(api, fab_id), json=json
    )
    assert response.status_code == expect, response.text
    return response.json().get("data") if expect == 200 else response.text


async def _stored(api):
    async with api.sessions() as db:
        return {row.id: row for row in (await db.execute(select(TABLES[api.kind][0]))).scalars()}


async def test_another_fabs_paused_timer_is_not_shown_and_does_not_block(api):
    old = await _add(api, MUDROOM, "paused", work=OLD_WORK, days_ago=60)

    state = await _state(api, BACKSPLASH)
    assert state["session"] is None and state["total_actual_seconds"] == 0

    assert (await _do(api, "start", BACKSPLASH))["fab_id"] == BACKSPLASH
    assert (await _do(api, "pause", BACKSPLASH))["fab_id"] == BACKSPLASH
    assert (await _do(api, "resume", BACKSPLASH))["fab_id"] == BACKSPLASH
    assert (await _do(api, "stop", BACKSPLASH))["status"] == "stopped"

    untouched = (await _stored(api))[old]
    assert (untouched.status, untouched.total_work_seconds) == ("paused", OLD_WORK)
    mudroom = await _state(api, MUDROOM)
    assert (mudroom["session"]["id"], mudroom["total_actual_seconds"]) == (old, OLD_WORK)


async def test_older_paused_timer_resumes_after_a_newer_one_on_another_fab(api):
    old = await _add(api, MUDROOM, "paused", days_ago=9)
    newer = await _add(api, BACKSPLASH, "paused", days_ago=1)

    assert (await _do(api, "resume", MUDROOM))["id"] == old
    assert (await _state(api, MUDROOM))["session"]["status"] == "running"
    assert (await _stored(api))[newer].status == "paused"


async def test_resume_is_refused_while_another_fab_on_the_job_is_running(api):
    old = await _add(api, MUDROOM, "paused", days_ago=9)
    await _add(api, BACKSPLASH, "running")
    await _add(api, POLISH, "running", installer_id=OTHER)

    assert f"FAB {BACKSPLASH} is still running" in await _do(api, "resume", MUDROOM, expect=409)
    assert (await _stored(api))[old].status == "paused"

    await _do(api, "pause", BACKSPLASH)
    await _do(api, "resume", MUDROOM)  # someone else's running timer doesn't matter


async def test_pause_and_stop_never_touch_another_fab(api):
    running = await _add(api, MUDROOM, "running")
    await _do(api, "pause", BACKSPLASH, expect=404)
    await _do(api, "stop", BACKSPLASH, expect=404)
    assert (await _stored(api))[running].status == "running"


async def test_someone_elses_timer_is_never_used(api):
    await _add(api, MUDROOM, "paused", installer_id=OTHER)
    assert (await _state(api, MUDROOM))["session"] is None
    await _do(api, "resume", MUDROOM, expect=404)


async def test_history_lists_this_fab_and_sessions_recorded_without_a_fab(api):
    loose = await _add(api, None, "stopped", days_ago=20)
    old = await _add(api, MUDROOM, "stopped", days_ago=9)
    new = await _add(api, BACKSPLASH, "paused")

    async def history(fab_id=None):
        response = await api.get(f"/job-timers/{api.kind}/jobs/{JOB}/timer/history", params=_params(api, fab_id))
        data = response.json()["data"]
        return [s["id"] for s in data["sessions"]], [e["session_id"] for e in data["events"]]

    assert await history(BACKSPLASH) == ([loose, new], [loose, new])
    assert await history() == ([loose, old, new], [loose, old, new])
    assert await history(POLISH) == ([loose], [loose])


async def test_open_timer_without_a_fab_can_still_be_paused_and_stopped(api):
    await _add(api, MUDROOM, "stopped", days_ago=1)
    loose = await _add(api, None, "running", days_ago=9)

    assert (await _state(api, MUDROOM))["session"]["id"] == loose
    await _do(api, "pause", MUDROOM)
    assert (await _do(api, "stop", MUDROOM))["id"] == loose
    assert (await _state(api, BACKSPLASH))["session"] is None  # finished, so it no longer follows other FABs


async def test_requests_without_a_fab_use_the_latest_session(api):
    await _add(api, MUDROOM, "paused", days_ago=9)
    newer = await _add(api, BACKSPLASH, "paused", days_ago=1)
    assert (await _state(api))["session"]["id"] == newer
    assert (await _do(api, "resume"))["id"] == newer


async def test_requests_without_a_fab_show_the_running_timer_first(api):
    running = await _add(api, MUDROOM, "running", days_ago=9)
    await _add(api, BACKSPLASH, "paused", days_ago=1)
    assert (await _state(api))["session"]["id"] == running
