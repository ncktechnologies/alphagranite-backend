"""Every report endpoint is opened by the permission that lists the report in the web."""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.app.database import get_db
from src.app.middleware.jwt_auth import get_current_user
from src.app.routers import completed_work_report, performance_data, reports
from src.app.service import report_access

ROUTES = [route for module in (reports, completed_work_report, performance_data) for route in module.router.routes]


@pytest.mark.parametrize("route", ROUTES, ids=lambda route: f"{min(route.methods)} {route.path}")
def test_every_report_endpoint_has_a_permission(route):
    assert any(d.dependency is report_access.require_report_access for d in route.dependencies)
    if "{report_key}" not in route.path:
        assert report_access.permission_for("/api/v1" + route.path, {})


def test_an_export_needs_the_permission_of_the_report_it_holds():
    path = "/api/v1/reports/owner/export/{report_key}"
    assert report_access.permission_for(path, {"report_key": " Redo-Analysis "}) == "redo_analysis"
    assert report_access.permission_for(path, {"report_key": "nonsense"}) is None


MENUS = [SimpleNamespace(code="reportredo", name="Redos"), SimpleNamespace(code="install_performance", name="Install Perfomance"),
         SimpleNamespace(code="old_trends", name="Install & Template Trends"), SimpleNamespace(code="install_template_trends", name="Trends")]


class _Db:
    async def execute(self, query):
        return SimpleNamespace(all=lambda: MENUS)


@pytest.fixture
def asked(monkeypatch):
    codes = []

    def checker(code, action):
        async def check(db, current_user):
            codes.append((code, action))
            raise HTTPException(status_code=403, detail="no")
        return check

    monkeypatch.setattr(report_access, "PermissionChecker", checker)
    return codes


@pytest.mark.parametrize("method, path, code", [
    ("get", "/api/v1/reports/owner/install-performance", "install_performance"),
    ("get", "/api/v1/reports/owner/export/service-level", "service_level"),
    ("get", "/api/v1/reports/completed-work", "completed_work_report"),
    ("get", "/api/v1/performance/static-data?year=2026", "sla_settings"),
    ("patch", "/api/v1/redos/4", "reportredo"),
])
def test_a_person_without_the_permission_is_refused(asked, method, path, code):
    app = FastAPI()
    for module in (reports, completed_work_report, performance_data):
        app.include_router(module.router, prefix="/api/v1")
    app.dependency_overrides[get_db] = _Db
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=3, is_super_admin=False)
    kwargs = {"json": {}} if method == "patch" else {}
    assert getattr(TestClient(app), method)(path, **kwargs).status_code == 403
    assert asked == [(code, "read")]


async def _ask(monkeypatch, key, readable, super_admin=False):
    def checker(code, action):
        async def check(db, current_user):
            if code not in readable:
                raise HTTPException(status_code=403, detail="no")
        return check

    monkeypatch.setattr(report_access, "PermissionChecker", checker)
    await report_access.check_report_permission(key, _Db(), SimpleNamespace(id=3, is_super_admin=super_admin))


@pytest.mark.asyncio
@pytest.mark.parametrize("key, readable", [
    ("redos", {"reportredo"}),  # found by its name
    ("install_performance", {"install_performance"}),  # found by its code
    ("install_template_trends", {"old_trends"}),  # two permissions match: either one will do
    ("install_template_trends", {"install_template_trends"}),
])
async def test_a_permission_is_found_by_code_or_by_name(monkeypatch, key, readable):
    await _ask(monkeypatch, key, readable)
    with pytest.raises(HTTPException):
        await _ask(monkeypatch, key, {"something_else"})


@pytest.mark.asyncio
async def test_a_super_admin_needs_no_permission(monkeypatch):
    await _ask(monkeypatch, "redos", set(), super_admin=True)
