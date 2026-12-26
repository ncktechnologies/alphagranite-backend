"""Customizable reports (SOW M7): the switch, access, building, filters, sharing and export.

Runs on in-memory SQLite. Set FAB_LIST_TEST_DATABASE_URL to a throwaway Postgres database
(never a real one: tables are created and emptied) to run the same tests there.
"""
import csv
import io
import os
import uuid
from datetime import date, datetime, timedelta

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

import src.app.database.model_registry  # noqa: F401
import src.app.interface.generated_schemas  # noqa: F401
from src.app.custom_reports import FLAG, service
from src.app.custom_reports.data_sets import DATA_SETS
from src.app.custom_reports.models import SavedReport
from src.app.custom_reports.templates import TEMPLATES
from src.app.custom_reports.router import router
from src.app.database import get_db
from src.app.database.account import Account
from src.app.database.action_menu import ActionMenu
from src.app.database.business_job import BusinessJob
from src.app.database.department import Department
from src.app.database.edge import Edge
from src.app.database.fab import Fab
from src.app.database.permission import Permission
from src.app.database.role import Role
from src.app.database.role_permission import RolePermission
from src.app.database.shop_cut_plan import ShopCutPlan
from src.app.database.status import Status
from src.app.database.stone_color import StoneColor
from src.app.database.stone_thickness import StoneThickness
from src.app.database.stone_type import StoneType
from src.app.database.user import User
from src.app.database.user_role import UserRole
from src.app.database.work_station import WorkStation
from src.app.interface.generated_schemas import InstallScheduling, PlanningSection
from src.app.middleware.jwt_auth import get_current_user
from src.app.middleware.request_logger import RequestLoggerMiddleware
from src.app.routers.auth import get_current_user as auth_current_user

pytestmark = pytest.mark.asyncio
DATABASE_URL = os.getenv("FAB_LIST_TEST_DATABASE_URL") or "sqlite+aiosqlite://"
TABLES = [
    model.__table__ for model in (
        Status, Department, User, Role, Permission, ActionMenu, UserRole, RolePermission, Account, BusinessJob, StoneType,
        StoneColor, StoneThickness, Edge, Fab, InstallScheduling, PlanningSection, WorkStation, ShopCutPlan, SavedReport,
    )
]


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(_type, _compiler, **_kw):
    return "JSON"


ADMIN, WRITER, READER, OUTSIDER, OFFICE = 1, 2, 3, 4, 5
WRITERS, READERS, OTHERS, MONEY = 11, 12, 13, 14
TODAY = date(2026, 12, 16)  # a Wednesday
NOW = datetime(2026, 12, 16, 9, 0)


async def _seed(connection):
    async def add(model, *rows):
        await connection.execute(model.__table__.insert(), list(rows))

    await add(Status, *[
        {"value_id": value, "name": name, "slug": slug}
        for value, name, slug in [(0, "On Hold", "on_hold"), (1, "Active", "active"), (3, "Deleted", "deleted"), (6, "Archived", "archived")]
    ])
    await add(User, *[
        {"id": user_id, "first_name": first, "last_name": last, "username": first.lower(), "email": f"{first}@example.test",
         "password": "x", "employee_id": uuid.uuid4(), "department": 1, "is_super_admin": user_id == ADMIN}
        for user_id, first, last in [(ADMIN, "Ada", "Admin"), (WRITER, "Wes", "Writer"), (READER, "Rae", "Reader"),
                                     (OUTSIDER, "Otto", "Out"), (OFFICE, "Olga", "Office")]
    ])
    await add(Role, *[{"id": role, "name": f"Role {role}", "status": 1} for role in (WRITERS, READERS, OTHERS, MONEY)])
    await add(UserRole, *[
        {"user_id": user, "role_id": role}
        for user, role in [(WRITER, WRITERS), (READER, READERS), (OUTSIDER, OTHERS), (OFFICE, WRITERS), (OFFICE, MONEY)]
    ])
    await add(Permission,
              {"id": 1, "name": "read", "can_read": True, "can_create": False},
              {"id": 2, "name": "write", "can_read": True, "can_create": True})
    await add(ActionMenu, *[
        {"id": index, "name": code, "code": code}
        for index, code in enumerate(["custom_reports", "view_all_fabs", "cost_of_stone", "jobs"], start=1)
    ])
    await add(RolePermission, *[
        {"role_id": role, "permission_id": permission, "action_menu_id": menu}
        for role, permission, menu in [(WRITERS, 2, 1), (READERS, 1, 1), (MONEY, 1, 2), (MONEY, 1, 4)]
    ])
    await add(Account, *[
        {"id": key, "name": name, "account_number": str(key), "status_id": 1, "created_by": ADMIN, "is_active": True}
        for key, name in [(1, "Smith Homes"), (2, "100% Stone_Co")]
    ])
    await add(BusinessJob, *[
        {"id": key, "job_number": f"2100{key}", "name": name, "account_id": account, "status_id": status, "created_by": ADMIN,
         "sales_person_id": WRITER, "need_to_invoice": key == 1, "project_value": 1000.5 * key, "priority": "Medium",
         "created_at": NOW, "due_date": TODAY + timedelta(days=key)}
        for key, name, account, status in [(1, "Kitchen", 1, 1), (2, "Bath", 2, 1), (3, "Gone", 1, 3)]
    ])
    await add(StoneType, {"id": 1, "name": "Quartz", "status_id": 1, "created_by": ADMIN})
    await add(StoneColor, {"id": 1, "name": "White", "stone_type_id": 1, "status_id": 1, "created_by": ADMIN})
    await add(StoneThickness, {"id": 1, "thickness": "3 CM", "status_id": 1, "created_by": ADMIN})
    await add(Edge, {"id": 1, "name": "Flat", "edge_type": "Polished", "status_id": 1, "created_by": ADMIN})
    # FABs 1 to 120, one created each day back from today; 200 is deleted and 201 archived.
    await add(Fab, *[
        {"id": key, "job_id": 1 if key % 2 else 2, "fab_type": "Standard" if key % 3 else "resurface",
         "sales_person_id": WRITER if key % 4 else READER, "stone_type_id": 1, "stone_color_id": 1, "stone_thickness_id": 1,
         "edge_id": 1, "total_sqft": float(key % 7), "status_id": {10: 0, 200: 3, 201: 6}.get(key, 1),
         "current_stage": "sales_ct" if key % 5 else None, "created_by": ADMIN,
         "created_at": NOW - timedelta(days=key - 1 if key < 200 else 0), "input_area": "Island" if key % 2 else None,
         "revenue": 100.0 * key, "gp": 10.0 * key, "cost_of_stone": 5.0 * key}
        for key in [*range(1, 121), 200, 201]
    ])
    await add(InstallScheduling, *[
        {"id": key, "fab_id": fab, "installer_id": READER if key == 1 else None, "status_id": 1, "created_at": NOW,
         "is_completed": key == 1, "scheduled_install_date": NOW + timedelta(days=key)}
        for key, fab in [(1, 1), (2, 2), (3, 200)]
    ])
    await add(PlanningSection, {"id": 7, "plan_name": "CUT - SAW", "status_id": 1, "created_by": ADMIN, "is_active": True})
    await add(WorkStation, {"id": 1, "name": "Saw 1", "status_id": 1, "created_by": ADMIN, "is_active": True, "planning_section_id": 7})
    await add(ShopCutPlan, *[
        {"id": key, "fab_id": fab, "workstation_id": 1, "planning_section_id": 7, "user_id": READER, "estimated_hours": 1.5,
         "sequence": 1, "work_percentage": 50, "created_by": ADMIN, "created_at": NOW}
        for key, fab in [(1, 1), (2, 201)]
    ])


class Api:
    def __init__(self, client):
        self.client = client
        self.user_id = ADMIN

    def as_user(self, user_id):
        self.user_id = user_id
        return self

    async def call(self, method, path, expect=200, **kwargs):
        response = await self.client.request(method, f"/api/v1/custom-reports{path}", **kwargs)
        assert response.status_code == expect, response.text
        return response

    async def data(self, method, path, expect=200, **kwargs):
        return (await self.call(method, path, expect, **kwargs)).json().get("data")

    async def run(self, columns, filters=(), dataset="fabs", sort=None, expect=200, **params):
        definition = {"dataset": dataset, "columns": list(columns), "filters": list(filters), "sort": sort}
        response = await self.call("POST", "/run", expect, json={"definition": definition}, params=params)
        return response.json().get("data") or response.json()

    async def ids(self, *filters, dataset="fabs", **kwargs):
        data = await self.run(["fab_id"], filters, dataset=dataset, page_size=200, **kwargs)
        assert data["total"] == len(data["rows"])
        return sorted(row["fab_id"] for row in data["rows"])

    async def save(self, name="My report", columns=("fab_id", "account"), expect=201, **extra):
        body = {"name": name, "definition": {"dataset": "fabs", "columns": list(columns)}, **extra}
        return await self.data("POST", "/reports", expect, json=body)


def where(column, operator, value=None, value_to=None):
    return {"column": column, "operator": operator, "value": value, "value_to": value_to}


@pytest_asyncio.fixture
async def api(monkeypatch):
    monkeypatch.setenv(FLAG, "true")
    monkeypatch.setattr(service, "app_today", lambda: TODAY)
    engine = create_async_engine(DATABASE_URL)
    postgres = engine.dialect.name == "postgresql"
    async with engine.begin() as connection:
        if postgres:
            from tests.test_fab_list_export_postgres import _create_tables
            await connection.run_sync(_create_tables)
            await connection.execute(text("SET session_replication_role = replica"))
            await connection.execute(text(f"TRUNCATE {', '.join(table.name for table in TABLES)} CASCADE"))
        else:
            for table in TABLES:
                await connection.run_sync(lambda sync, table=table: table.create(sync))
        await _seed(connection)
        if postgres:
            await connection.execute(text("SET session_replication_role = origin"))
    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    app = FastAPI()
    # The real app logs request bodies this way, and that changes what a POST's response may do.
    app.add_middleware(RequestLoggerMiddleware)
    app.include_router(router, prefix="/api/v1")

    async def test_db():
        async with sessions() as session:
            yield session

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        helper = Api(client)
        helper.sessions = sessions

        async def current():
            async with sessions() as session:
                return await session.get(User, helper.user_id)

        app.dependency_overrides[get_db] = test_db
        app.dependency_overrides[get_current_user] = current
        app.dependency_overrides[auth_current_user] = current
        yield helper
    await engine.dispose()


# ---------------------------------------------------------------- the switch

@pytest.mark.parametrize("value", [None, "", "false", "0", "no"])
async def test_when_off_only_the_status_answers(api, monkeypatch, value):
    saved = await api.save()
    monkeypatch.delenv(FLAG) if value is None else monkeypatch.setenv(FLAG, value)
    assert await api.data("GET", "/status") == {"enabled": False}
    body = {"definition": {"dataset": "fabs", "columns": ["fab_id"]}}
    for method, path in [("GET", "/catalog"), ("GET", "/reports"), ("GET", f"/reports/{saved['id']}"),
                         ("DELETE", f"/reports/{saved['id']}"), ("GET", "/datasets/fabs/columns/account/choices")]:
        await api.call(method, path, 404)
    await api.call("POST", "/run", 404, json=body)
    await api.call("POST", "/export", 404, json=body)
    # nothing is lost: it is back when the feature is on again
    monkeypatch.setenv(FLAG, "TRUE")
    assert await api.data("GET", "/status") == {"enabled": True}
    assert [report["id"] for report in await api.data("GET", "/reports")] == [saved["id"]]


async def test_off_works_before_the_migration_has_run(api, monkeypatch):
    monkeypatch.setenv(FLAG, "false")
    async with api.sessions() as session:
        await session.execute(text("DROP TABLE saved_reports"))
        await session.commit()
    assert await api.data("GET", "/status") == {"enabled": False}
    await api.call("GET", "/reports", 404)


# ---------------------------------------------------------------- access

async def test_without_the_permission_nothing_opens(api):
    api.as_user(OUTSIDER)
    for path in ("/catalog", "/reports", "/reports/1"):
        await api.call("GET", path, 403)
    await api.run(["fab_id"], expect=403)


async def test_read_opens_shared_reports_but_does_not_build(api):
    shared = await api.as_user(WRITER).save(shared_role_ids=[READERS])
    private = await api.save(name="Private")
    api.as_user(READER)
    assert [report["name"] for report in await api.data("GET", "/reports")] == ["My report"]
    catalog = await api.data("GET", "/catalog")
    assert catalog["can_build"] is False and catalog["roles"] == []
    assert (await api.data("POST", "/run", json={"report_id": shared["id"]}))["total"] == 120
    await api.call("POST", "/run", 404, json={"report_id": private["id"]})
    await api.call("GET", f"/reports/{private['id']}", 404)
    await api.run(["fab_id"], expect=403)
    await api.save(expect=403)
    await api.call("DELETE", f"/reports/{shared['id']}", 403)


async def test_only_the_owner_or_a_super_admin_changes_a_report(api):
    report = await api.as_user(WRITER).save(shared_role_ids=[WRITERS])
    body = {"name": "Changed", "definition": report["definition"], "shared_role_ids": []}
    listed = (await api.as_user(OFFICE).data("GET", "/reports"))[0]
    assert (listed["is_mine"], listed["can_edit"], listed["owner_name"]) == (False, False, "Wes Writer")
    await api.call("PUT", f"/reports/{report['id']}", 403, json=body)
    await api.call("DELETE", f"/reports/{report['id']}", 403)
    assert (await api.as_user(WRITER).data("PUT", f"/reports/{report['id']}", json=body))["name"] == "Changed"
    assert await api.as_user(OFFICE).data("GET", "/reports") == []  # no longer shared
    await api.as_user(ADMIN).call("DELETE", f"/reports/{report['id']}")
    assert await api.as_user(WRITER).data("GET", "/reports") == []


async def test_money_columns_follow_the_permissions_that_already_guard_them(api):
    def keys(catalog, dataset):
        return {column["key"] for item in catalog["datasets"] if item["key"] == dataset for column in item["columns"]}

    catalog = await api.as_user(WRITER).data("GET", "/catalog")
    assert not keys(catalog, "fabs") & {"revenue", "gp", "cost_of_stone"}
    assert "project_value" not in keys(catalog, "jobs")
    await api.run(["fab_id", "revenue"], expect=403)
    await api.run(["fab_id"], [where("revenue", "gte", 5000)], expect=403)
    await api.run(["fab_id"], sort={"column": "gp"}, expect=403)
    await api.save(columns=["fab_id", "revenue"], expect=403)
    # View All Fabs shows revenue and GP but not the cost of stone
    catalog = await api.as_user(OFFICE).data("GET", "/catalog")
    assert {"revenue", "gp"} <= keys(catalog, "fabs") and "cost_of_stone" not in keys(catalog, "fabs")
    assert "project_value" in keys(catalog, "jobs")
    assert "cost_of_stone" in keys(await api.as_user(ADMIN).data("GET", "/catalog"), "fabs")


async def test_a_shared_report_leaves_out_money_the_reader_may_not_see(api):
    report = await api.as_user(OFFICE).save(columns=["fab_id", "revenue"], shared_role_ids=[READERS])
    api.as_user(READER)
    data = await api.data("POST", "/run", json={"report_id": report["id"]})
    assert [column["key"] for column in data["columns"]] == ["fab_id"]
    assert data["hidden_columns"] == ["Revenue"] and "revenue" not in data["rows"][0]
    exported = await api.call("POST", "/export", json={"report_id": report["id"]})
    assert "Revenue" not in exported.text
    only_money = await api.as_user(OFFICE).save(columns=["revenue"], shared_role_ids=[READERS])
    await api.as_user(READER).call("POST", "/run", 403, json={"report_id": only_money["id"]})


# ---------------------------------------------------------------- building

@pytest.mark.parametrize("definition", [
    {"dataset": "users", "columns": ["password"]},
    {"dataset": "fabs", "columns": ["fab_id", "users.password"]},
    {"dataset": "fabs", "columns": ["fab_id"], "filters": [where("fab_id); drop table fabs", "equals", 1)]},
    {"dataset": "fabs", "columns": ["fab_id"], "sort": {"column": "password"}},
    {"dataset": "fabs", "columns": ["fab_id"], "filters": [where("fab_id", "contains", "1")]},
    {"dataset": "fabs", "columns": ["fab_id"], "filters": [where("fab_id", "equals", "abc")]},
    {"dataset": "fabs", "columns": ["fab_id"], "filters": [where("fab_id", "between", 9, 2)]},
    {"dataset": "fabs", "columns": ["fab_id"], "filters": [where("created_at", "on", "soon")]},
    {"dataset": "fabs", "columns": ["fab_id"], "filters": [where("created_at", "last_days", 0)]},
    {"dataset": "fabs", "columns": ["fab_id"], "filters": [where("job_name", "contains", "  ")]},
    {"dataset": "fabs", "columns": ["fab_id"], "filters": [where("fab_type", "in", [])]},
])
async def test_anything_outside_the_catalogue_is_refused_on_run_and_on_save(api, definition):
    await api.call("POST", "/run", 400, json={"definition": definition})
    await api.call("POST", "/reports", 400, json={"name": "Bad", "definition": definition})


async def test_empty_repeated_and_unnamed_are_refused(api):
    for columns in ([], ["fab_id", "fab_id"]):
        await api.run(columns, expect=422)
    await api.save(name="   ", expect=422)
    await api.save(shared_role_ids=[999], expect=400)
    await api.call("POST", "/run", 422, json={})


async def test_every_column_runs_sorts_and_filters(api):
    samples = {"number": 1, "money": 1, "percent": 1, "text": "a", "date": "2026-12-01"}
    for key in ("fabs", "jobs", "installs", "shop_activity"):
        data_set = DATA_SETS[key]
        # A report holds 40 columns, so the wide ones are read in parts.
        columns = list(data_set.columns)
        for start in range(0, len(columns), 40):
            data = await api.run(columns[start:start + 40], dataset=key)
            assert data["total"] > 0 and set(data["rows"][0]) >= set(columns[start:start + 40])
        for column in data_set.columns.values():
            for direction in ("asc", "desc"):
                await api.run([column.key], dataset=key, sort={"column": column.key, "direction": direction}, page_size=1)
            for operator in service.OPERATORS[column.type]:
                value = ["a"] if operator in ("in", "not_in") else 5 if operator.endswith("_days") else samples.get(column.type)
                to = {"date": "2026-12-31"}.get(column.type, 9)
                await api.run([column.key], [where(column.key, operator, value, to)], dataset=key, page_size=1)
            if column.type == "choice":
                await api.call("GET", f"/datasets/{key}/columns/{column.key}/choices")


def test_the_catalogue_is_sound():
    secrets = ("password", "otp", "token", "secret", "gender", "home_address", "old_values", "new_values")
    for data_set in DATA_SETS.values():
        labels = [column.label for column in data_set.columns.values()]
        assert len(set(labels)) == len(labels), data_set.key
        assert set(data_set.default_columns) <= set(data_set.columns), data_set.key
        assert not any(word in key for key in data_set.columns for word in secrets), data_set.key
        if data_set.loader:
            assert data_set.access, f"{data_set.key} shows a report's figures without its permission"


# ---------------------------------------------------------------- summaries

def group(column, by=None):
    return {"key": f"group_{column}", "column": column, "by": by}


def figure(name, function, column=None, only=None, label=None):
    return {"key": f"value_{name}", "function": function, "column": column, "where": only, "label": label}


def calc(name, left, operator, right, kind="number"):
    return {"key": f"calc_{name}", "label": name, "left": left, "operator": operator, "right": right, "format": kind}


async def summary(api, expect=200, params=None, dataset="fabs", **definition):
    response = await api.call("POST", "/run", expect, json={"definition": {"dataset": dataset, **definition}}, params=params or {})
    return response.json().get("data")


FIRST_TEN = [where("fab_id", "between", 1, 10)]


async def test_a_summary_groups_counts_and_adds_up(api):
    data = await summary(
        api, filters=FIRST_TEN, group_by=[group("account")], totals=True, sort={"column": "value_revenue", "direction": "desc"},
        measures=[figure("count", "count"), figure("revenue", "sum", "revenue"), figure("avg", "avg", "revenue"),
                  figure("held", "count", "on_hold"), figure("types", "count_distinct", "fab_type"), figure("first", "min", "created_at"),
                  figure("big", "count", None, where("revenue", "gte", 500))],
        calculations=[calc("margin", "value_revenue", "percent", "value_count", "percent"), calc("each", "value_revenue", "divide", "value_count", "money"),
                      calc("twice", "calc_each", "multiply", 2)],
    )
    # Account 2 has FABs 2, 4, 6, 8, 10; account 1 has 1, 3, 5, 7, 9.
    assert [row["group_account"] for row in data["rows"]] == ["100% Stone_Co", "Smith Homes"]
    assert data["rows"][0] == {
        "group_account": "100% Stone_Co", "value_count": 5, "value_revenue": 3000, "value_avg": 600, "value_held": 1, "value_types": 2,
        "value_first": "2026-12-07", "value_big": 3, "calc_margin": 60000, "calc_each": 600, "calc_twice": 1200,
    }
    # The average of all rows, not the sum or the average of the averages.
    assert data["totals"]["value_count"] == 10 and data["totals"]["value_revenue"] == 5500
    assert data["totals"]["value_avg"] == data["totals"]["calc_each"] == 550 and "group_account" not in data["totals"]
    assert [column["type"] for column in data["columns"]] == [
        "choice", "number", "money", "money", "number", "number", "date", "number", "percent", "money", "number"]


@pytest.mark.parametrize("by, first, count", [
    ("day", "2026-12-16", 120), ("week", "2026-12-14", 18), ("month", "2026-12-01", 5), ("quarter", "2026-10-01", 2), ("year", "2026-01-01", 1),
])
async def test_dates_group_by_period(api, by, first, count):
    data = await summary(api, group_by=[group("created_at", by)], measures=[figure("count", "count")],
                         sort={"column": "group_created_at", "direction": "desc"}, params={"page_size": 200})
    assert (data["total"], data["rows"][0]["group_created_at"], data["columns"][0]["by"]) == (count, first, by)
    assert sum(row["value_count"] for row in data["rows"]) == 120


async def test_blank_groups_two_groups_and_no_group(api):
    data = await summary(api, group_by=[group("current_stage"), group("on_hold")], measures=[figure("count", "count")])
    found = {(row["group_current_stage"], row["group_on_hold"]): row["value_count"] for row in data["rows"]}
    assert found == {("SCT", False): 96, (None, False): 23, (None, True): 1}
    whole = await summary(api, measures=[figure("count", "count"), figure("sqft", "sum", "total_sqft")], totals=True)
    assert whole["total"] == 1 and whole["rows"][0]["value_count"] == 120 and whole["totals"] is None


async def test_a_list_can_have_totals_and_calculations(api):
    data = await api.data("POST", "/run", json={"definition": {
        "dataset": "fabs", "columns": ["fab_id", "account", "revenue"], "filters": FIRST_TEN, "totals": True,
        "sort": {"column": "calc_margin", "direction": "asc"},
        "calculations": [calc("margin", "gp", "percent", "revenue", "percent"), calc("per_sqft", "revenue", "divide", "total_sqft", "money"),
                         calc("left", "revenue", "subtract", "gp", "money")],
    }})
    row = next(row for row in data["rows"] if row["fab_id"] == 7)
    assert (row["calc_margin"], row["calc_per_sqft"], row["calc_left"]) == (10, None, 630)  # FAB 7 has 0 sq ft
    # Revenue over square feet of all ten, and no total of the FAB ids.
    assert data["totals"] == {"revenue": 5500, "calc_margin": 10, "calc_per_sqft": round(5500 / 27, 2), "calc_left": 4950}


@pytest.mark.parametrize("definition", [
    {"group_by": [group("account")]},  # no figure
    {"measures": [figure("x", "count")], "group_by": [{**group("account"), "key": "account"}]},  # a key of another kind
    {"measures": [figure("x", "count"), figure("x", "count")]},
    {"measures": [figure("x", "median", "revenue")]},
    {"columns": ["fab_id"], "calculations": [calc("x", "revenue", "power", 2)]},
])
async def test_malformed_summaries_are_refused(api, definition):
    await api.call("POST", "/run", 422, json={"definition": {"dataset": "fabs", **definition}})


@pytest.mark.parametrize("definition", [
    {"measures": [figure("x", "sum", "account")]},
    {"measures": [figure("x", "sum")]},
    {"measures": [figure("x", "sum", "password")]},
    {"measures": [figure("x", "count", None, where("password", "is_empty"))]},
    {"measures": [figure("x", "count")], "group_by": [group("account", "month")]},
    {"measures": [figure("x", "count")], "calculations": [calc("y", "value_z", "divide", 2)]},
    {"measures": [figure("x", "count")], "calculations": [calc("y", "revenue", "divide", 2)]},
    {"columns": ["fab_id"], "calculations": [calc("y", "account", "divide", 2)]},
    {"columns": ["fab_id"], "calculations": [calc("y", 1, "divide", 2)]},
    {"measures": [figure("x", "count")], "chart": {"type": "bar", "values": ["value_x"]}},
    {"measures": [figure("x", "count")], "group_by": [group("account")], "chart": {"type": "bar", "values": ["value_y"]}},
])
async def test_impossible_summaries_are_refused(api, definition):
    await api.call("POST", "/run", 400, json={"definition": {"dataset": "fabs", **definition}})


async def test_a_shared_summary_leaves_out_money_the_reader_may_not_see(api):
    definition = {"dataset": "fabs", "group_by": [group("account")], "measures": [figure("count", "count"), figure("money", "sum", "revenue")],
                  "calculations": [calc("each", "value_money", "divide", "value_count"), calc("twice", "calc_each", "multiply", 2)], "totals": True}
    saved = await api.as_user(OFFICE).data("POST", "/reports", 201, json={"name": "Money", "definition": definition, "shared_role_ids": [READERS]})
    data = await api.as_user(READER).data("POST", "/run", json={"report_id": saved["id"]})
    assert [column["key"] for column in data["columns"]] == ["group_account", "value_count"]
    assert data["hidden_columns"] == ["Total Revenue", "each", "twice"] and set(data["totals"]) == {"value_count"}
    await api.as_user(WRITER).call("POST", "/run", 403, json={"definition": definition})


async def test_a_summary_export_names_its_periods_and_ends_with_the_total(api):
    response = await api.call("POST", "/export", json={"definition": {
        "dataset": "fabs", "group_by": [group("created_at", "month"), group("account")], "totals": True, "filters": FIRST_TEN,
        "measures": [figure("count", "count", label="FABs")]}})
    rows = list(csv.reader(io.StringIO(response.text.lstrip("\ufeff"))))
    assert rows == [["Month (Created)", "Account", "FABs"], ["2026-12", "100% Stone_Co", "5"], ["2026-12", "Smith Homes", "5"], ["Total", "", "10"]]


async def test_starting_points_and_data_follow_their_reports_permission(api):
    catalog = await api.as_user(WRITER).data("GET", "/catalog")
    offered = {item["key"] for item in catalog["datasets"]}
    assert {"fabs", "drafting", "notes"} <= offered
    assert not offered & {"audit_log", "shop_labor_weeks", "installer_rates", "cost_of_stone", "time_entries", "redos"}
    assert catalog["templates"] == []
    definition = {"dataset": "shop_labor_weeks", "columns": ["week_ending"]}
    await api.call("POST", "/run", 403, json={"definition": definition})
    await api.call("POST", "/reports", 403, json={"name": "Wages", "definition": definition})
    await api.call("GET", "/datasets/audit_log/columns/person/choices", 403)

    catalog = await api.as_user(ADMIN).data("GET", "/catalog")
    assert {item["key"] for item in catalog["datasets"]} == set(DATA_SETS)
    assert {item["key"] for item in catalog["templates"]} == {item.key for item in TEMPLATES}
    # A shared report on data the reader has no permission for stays closed.
    saved = await api.data("POST", "/reports", 201, json={"name": "Changes", "definition": {"dataset": "audit_log", "columns": ["person"]}, "shared_role_ids": [READERS]})
    await api.as_user(READER).call("POST", "/run", 403, json={"report_id": saved["id"]})
    assert (await api.as_user(READER).data("GET", "/catalog"))["templates"] == []


async def test_worked_out_figures_need_a_period(api):
    for filters, words in (([], "start date"), ([where("date", "on_or_before", "2026-12-01")], "start date"),
                           ([where("date", "between", "2020-01-01", "2026-12-01")], "shorter period")):
        response = await api.call("POST", "/run", 400, json={"definition": {"dataset": "daily_completion", "columns": ["date"], "filters": filters}})
        assert words in response.text


async def test_values_come_back_ready_to_show(api):
    data = await api.run(
        ["fab_id", "created_at", "current_stage", "on_hold", "sales_person", "total_sqft", "account", "revenue"],
        [where("fab_id", "equals", 10)],
    )
    row = data["rows"][0]
    assert (row["created_at"], row["on_hold"], row["sales_person"], row["total_sqft"]) == ("2026-12-07", True, "Wes Writer", 3)
    assert (row["current_stage"], row["account"], row["revenue"]) == (None, "100% Stone_Co", 1000)
    assert (row["_fab_id"], row["_job_id"]) == (10, 2)
    shown = (await api.run(["current_stage"], [where("fab_id", "equals", 1)]))["rows"][0]
    assert shown["current_stage"] == "SCT"
    choices = await api.data("GET", "/datasets/fabs/columns/current_stage/choices")
    assert choices == [{"value": "sales_ct", "label": "SCT"}]


async def test_deleted_and_archived_records_stay_out_of_every_data_set(api):
    assert await api.ids() == list(range(1, 121))
    assert await api.ids(dataset="installs") == [1, 2]
    assert await api.ids(dataset="shop_activity") == [1]
    jobs = await api.run(["job_name", "fab_count", "fab_revenue"], dataset="jobs", sort={"column": "job_name"})
    assert [(row["job_name"], row["fab_count"]) for row in jobs["rows"]] == [("Bath", 60), ("Kitchen", 60)]
    assert jobs["rows"][1]["fab_revenue"] == 100 * sum(range(1, 121, 2))


async def test_filters(api):
    assert await api.ids(where("fab_id", "between", 3, 5)) == [3, 4, 5]
    assert await api.ids(where("fab_id", "gte", 119)) == [119, 120]
    assert await api.ids(where("on_hold", "is_yes")) == [10]
    assert len(await api.ids(where("on_hold", "is_no"))) == 119
    assert len(await api.ids(where("fab_type", "in", ["resurface"]))) == 40
    assert len(await api.ids(where("fab_type", "not_in", ["resurface"]))) == 80
    assert len(await api.ids(where("current_stage", "is_empty"))) == 24
    assert len(await api.ids(where("current_stage", "not_in", ["sales_ct"]))) == 24  # blanks are "not SCT"
    assert len(await api.ids(where("input_area", "not_contains", "isl"))) == 60
    assert len(await api.ids(where("job_name", "contains", "KITCH"))) == 60
    # % and _ are plain characters, not wildcards
    assert await api.ids(where("job_name", "contains", "%")) == []
    assert await api.ids(where("job_name", "contains", "B_th")) == []
    # filters add up
    assert await api.ids(where("fab_id", "lte", 10), where("fab_type", "in", ["resurface"]), where("job_name", "equals", "bath")) == [6]


async def test_date_filters_count_whole_days_and_move_with_today(api):
    # FAB n was created n - 1 days before Wednesday 16 December 2026
    assert await api.ids(where("created_at", "today")) == [1]
    assert await api.ids(where("created_at", "on", "2026-12-15")) == [2]
    assert await api.ids(where("created_at", "between", "2026-12-14", "2026-12-15")) == [2, 3]
    assert await api.ids(where("created_at", "this_week")) == [1, 2, 3]
    assert await api.ids(where("created_at", "last_days", 7)) == list(range(1, 8))
    assert await api.ids(where("created_at", "this_month")) == list(range(1, 17))
    assert await api.ids(where("created_at", "last_month")) == list(range(17, 47))
    assert await api.ids(where("created_at", "on_or_before", "2026-08-20")) == [119, 120]
    jobs = await api.run(["job_name"], [where("due_date", "next_days", 2)], dataset="jobs")
    assert [row["job_name"] for row in jobs["rows"]] == ["Kitchen"]


async def test_pages_follow_the_sort_and_never_repeat_or_drop_a_row(api):
    seen = []
    for page in range(1, 6):
        data = await api.run(["fab_id", "total_sqft"], sort={"column": "total_sqft", "direction": "desc"}, page=page, page_size=25)
        seen += [(row["total_sqft"], row["fab_id"]) for row in data["rows"]]
    assert len(seen) == 120 == len({fab_id for _, fab_id in seen})
    assert [sqft for sqft, _ in seen] == sorted((sqft for sqft, _ in seen), reverse=True)
    blanks_last = await api.run(["current_stage"], sort={"column": "current_stage"}, page_size=200)
    assert blanks_last["rows"][0]["current_stage"] == "SCT" and blanks_last["rows"][-1]["current_stage"] is None


async def test_the_export_has_every_row_in_the_same_order(api, monkeypatch):
    monkeypatch.setattr(service, "EXPORT_BATCH_SIZE", 50)
    report = await api.save(name="Sizes: a/b", columns=["fab_id", "account", "on_hold", "current_stage"])
    sort = {"column": "fab_id", "direction": "asc"}
    response = await api.call("POST", "/export", json={"report_id": report["id"], "sort": sort})
    rows = list(csv.reader(io.StringIO(response.text.lstrip("\ufeff"))))
    assert rows[0] == ["FAB ID", "Account", "On hold", "Current stage"]
    assert [int(row[0]) for row in rows[1:]] == list(range(1, 121))
    assert rows[10] == ["10", "100% Stone_Co", "Yes", ""]
    assert 'filename="Sizes-a-b.csv"' in response.headers["content-disposition"]


async def test_a_saved_report_reopens_as_it_was_built(api):
    definition = {"dataset": "fabs", "columns": ["account", "fab_id"], "filters": [where("created_at", "last_days", 7)],
                  "sort": {"column": "fab_id", "direction": "asc"}}
    saved = await api.as_user(WRITER).data("POST", "/reports", 201, json={
        "name": " Last week ", "description": " New FABs ", "definition": definition, "shared_role_ids": [READERS, READERS]})
    opened = await api.data("GET", f"/reports/{saved['id']}")
    assert (opened["name"], opened["description"], opened["dataset_label"]) == ("Last week", "New FABs", "FABs")
    assert {key: opened["definition"][key] for key in definition} == definition and opened["shared_role_ids"] == [READERS]
    data = await api.data("POST", "/run", json={"report_id": saved["id"]})
    assert [column["key"] for column in data["columns"]] == ["account", "fab_id"]
    assert [row["fab_id"] for row in data["rows"]] == list(range(1, 8))


async def test_coded_filter_values_come_with_the_text_people_know(api):
    definition = {"dataset": "fabs", "columns": ["fab_id"], "filters": [where("current_stage", "in", ["sales_ct"])]}
    saved = await api.as_user(WRITER).data("POST", "/reports", 201, json={"name": "SCT", "definition": definition})
    assert saved["value_labels"] == {"current_stage": {"sales_ct": "SCT"}}


async def test_a_user_can_keep_only_so_many_reports(api, monkeypatch):
    monkeypatch.setattr("src.app.custom_reports.router.MAX_REPORTS_PER_USER", 1)
    await api.save()
    await api.save(name="Second", expect=400)


async def test_a_total_of_a_total_column_is_not_called_total_twice():
    column = service.column_for(service.DATA_SETS["fabs"], "total_sqft")
    label = lambda function: service._measure_column(service.ReportMeasure(key="value_x", function=function, column="total_sqft"), column).label
    assert (label("sum"), label("avg")) == ("Total sq ft", "Average Total sq ft")
