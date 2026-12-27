"""Faults found while testing on staging: request log, session renewal, file removal, drafter change."""
import importlib
import inspect
import json
import pkgutil
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from src.app import routers
from src.app.database import get_db
from src.app.middleware import request_logger
from src.app.middleware.jwt_auth import get_current_user
from src.app.routers import auth, cnc, drafting, job_extras
from src.app.utils.helpers import app_now


# ---- request log ----

@pytest.fixture
def logged(monkeypatch):
    lines = []
    for level in ("info", "error", "warning"):
        monkeypatch.setattr(request_logger.logger, level, lambda message, *a, **k: lines.append(str(message)))
    app = FastAPI()
    app.add_middleware(request_logger.RequestLoggerMiddleware)

    @app.post("/echo")
    async def echo(request: Request):
        return {"size": len(await request.body())}

    return TestClient(app), lines


SECRET = "Hunter2-secret"


@pytest.mark.parametrize("request_args", [
    {"json": {"username": "ada", "password": SECRET}},
    {"json": {"data": [{"new_password": SECRET, "refresh_token": SECRET, "otp": SECRET}], "username": "ada"}},
    {"data": {"username": "ada", "password": SECRET}},
    {"content": f'{{"password": "{SECRET}"', "headers": {"content-type": "application/json"}},
    {"content": SECRET, "headers": {"content-type": "text/plain"}},
    {"files": {"file": ("a.txt", SECRET.encode())}},
    {"params": {"token": SECRET}},
])
def test_secrets_never_reach_the_log_and_the_body_still_arrives(logged, request_args):
    client, lines = logged
    response = client.post("/echo", **request_args)
    assert response.status_code == 200
    assert (response.json()["size"] > 0) == ("params" not in request_args)
    assert SECRET not in "\n".join(lines)


def test_ordinary_fields_are_still_logged(logged):
    client, lines = logged
    client.post("/echo", json={"username": "ada", "password": SECRET})
    text = "\n".join(lines)
    assert "ada" in text and '"password": "***"' in text


# ---- records behind the endpoints ----

def _client(router, record, user=None):
    app = FastAPI()
    app.include_router(router)
    result = MagicMock()
    result.scalar_one_or_none.return_value = record
    result.scalars.return_value.first.return_value = record
    db = SimpleNamespace(execute=AsyncMock(return_value=result), commit=AsyncMock(), refresh=AsyncMock(), add=MagicMock(),
                         flush=AsyncMock(), get=AsyncMock(return_value=record), add_all=MagicMock())
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: user or SimpleNamespace(id=3)
    return TestClient(app)


def _record():
    return SimpleNamespace(id=5, fab_id=9, file_ids="1,22,2", updated_at=None, updated_by=None)


@pytest.mark.parametrize("router, path", [
    (job_extras.router, "/finalprogramming/5/files/{}"),
    (job_extras.router, "/slabsmith/5/files/{}"),
    (job_extras.router, "/drafting/5/files/{}"),
    (cnc.router, "/CNC/5/file/{}"),
])
def test_a_file_is_removed_and_the_others_stay(router, path, monkeypatch):
    if hasattr(job_extras, "audit"):
        monkeypatch.setattr(job_extras.audit, "record_files", AsyncMock())
    record = _record()
    client = _client(router, record)
    assert client.delete(path.format(2)).status_code == 200
    assert record.file_ids == "1,22"
    assert client.delete(path.format(77)).status_code == 404


def test_adding_a_file_to_drafting_answers(monkeypatch):
    if hasattr(drafting, "audit"):
        monkeypatch.setattr(drafting.audit, "record_files", AsyncMock())
    record = _record()
    response = _client(drafting.router, record).post("/drafting/5/add-file", params={"file_id": 40})
    assert response.status_code == 200 and response.json()["data"]["file_id"] == 40
    assert record.file_ids == "1,22,2,40"


# ---- session renewal ----

@pytest.mark.parametrize("idle_hours, expected", [(1, 200), (9, 401)])
def test_a_session_is_renewed_unless_the_person_was_idle(idle_hours, expected, monkeypatch):
    monkeypatch.setattr(auth.auth_service, "SECRET_KEY", "x" * 32)
    user = SimpleNamespace(id=3, username="ada", role_id=1, is_super_admin=False, status=1,
                           created_at=app_now() - timedelta(days=9), updated_at=app_now() - timedelta(hours=idle_hours))
    token = auth.auth_service.create_refresh_token({"sub": "ada", "user_id": 3})
    response = _client(auth.auth_router, user).post("/auth/refresh-token", json={"refresh_token": token})
    assert response.status_code == expected, json.dumps(response.json())
    if expected == 200:
        assert response.json()["data"]["access_token"] and response.json()["data"]["refresh_token"]


# ---- error replies ----

@pytest.mark.parametrize("name", sorted(m.name for m in pkgutil.iter_modules(routers.__path__)))
def test_error_replies_are_raised_or_returned_as_their_kind_allows(name):
    """Two helpers are called error_response: one makes an exception, the other a reply."""
    try:
        module = importlib.import_module(f"src.app.routers.{name}")
    except ModuleNotFoundError:
        pytest.skip("an old router that is not part of the app")
    if not hasattr(module, "error_response"):
        return
    source = "\n".join(line for line in inspect.getsource(module).splitlines() if not line.lstrip().startswith("#"))
    wrong = "return" if isinstance(module.error_response("x"), Exception) else "raise"
    assert f"{wrong} error_response(" not in source
