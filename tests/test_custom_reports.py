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
from src.app.custom_reports.catalog import DATA_SETS
from src.app.custom_reports.models import SavedReport
from src.app.custom_reports.router import router
from src.app.database import get_db
from src.app.database.account import Account
from src.app.database.action_menu import ActionMenu
from src.app.database.business_job import BusinessJob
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
        Status, User, Role, Permission, ActionMenu, UserRole, RolePermission, Account, BusinessJob, StoneType,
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


async def test_every_column_of_every_data_set_runs_sorts_and_filters(api):
    samples = {"number": 1, "money": 1, "text": "a", "date": "2026-12-01"}
    for data_set in DATA_SETS.values():
        data = await api.run(data_set.columns, dataset=data_set.key)
        assert data["total"] > 0 and set(data["rows"][0]) >= set(data_set.columns)
        assert set(data_set.default_columns) <= set(data_set.columns)
        for column in data_set.columns.values():
            for direction in ("asc", "desc"):
                await api.run([column.key], dataset=data_set.key, sort={"column": column.key, "direction": direction})
            for operator in service.OPERATORS[column.type]:
                value = ["a"] if operator in ("in", "not_in") else 5 if operator.endswith("_days") else samples.get(column.type)
                to = {"date": "2026-12-31"}.get(column.type, 9)
                await api.run([column.key], [where(column.key, operator, value, to)], dataset=data_set.key)
            if column.type == "choice":
                await api.call("GET", f"/datasets/{data_set.key}/columns/{column.key}/choices")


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
    assert opened["definition"] == definition and opened["shared_role_ids"] == [READERS]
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
