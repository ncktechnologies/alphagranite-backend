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
    ("get", "/api/v1/reports/owner/weekly-trends", "install_template_trends"),
    ("get", "/api/v1/reports/owner/export/service-level", "service_level"),
    ("get", "/api/v1/reports/completed-work", "completed_work_report"),
    ("get", "/api/v1/performance/static-data?year=2026", "sla_settings"),
    ("patch", "/api/v1/redos/4", "redos"),
])
def test_a_person_without_the_permission_is_refused(asked, method, path, code):
    app = FastAPI()
    for module in (reports, completed_work_report, performance_data):
        app.include_router(module.router, prefix="/api/v1")
    app.dependency_overrides[get_db] = lambda: None
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=3, is_super_admin=False)
    kwargs = {"json": {}} if method == "patch" else {}
    assert getattr(TestClient(app), method)(path, **kwargs).status_code == 403
    assert asked == [(code, "read")]
