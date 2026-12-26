"""SOW M4 T2: the Audit Log API (filters, sorting, CSV export, who may see it)
and one FAB's activity timeline (merging, ordering, hidden values)."""
import csv
import io
import uuid
from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

import src.app.database.model_registry  # noqa: F401
from src.app.database import get_db
from src.app.database.action_menu import ActionMenu
from src.app.database.audit_trail import AuditTrail
from src.app.database.business_job import BusinessJob
from src.app.database.cnc import CNCDraftingSession
from src.app.database.department import Department
from src.app.database.drafting import DraftingSession
from src.app.database.fab import Fab
from src.app.database.fab_notes import FabNotes
from src.app.database.final_programming import FinalProgrammingSession
from src.app.database.installer_job_timer_session import InstallerJobTimerSession
from src.app.database.operator_job_timer_session import OperatorJobTimerSession
from src.app.database.permission import Permission
from src.app.database.role import Role
from src.app.database.role_permission import RolePermission
from src.app.database.shop_cut_plan import ShopCutPlan
from src.app.database.shop_cut_plan_timer_session import ShopCutPlanTimerSession
from src.app.database.shop_notes import ShopNotes
from src.app.database.slab_smith import SlabSmithSession
from src.app.database.status import Status
from src.app.database.templater_job_timer_session import TemplaterJobTimerSession
from src.app.database.user import User
from src.app.database.user_role import UserRole
from src.app.database.work_station import WorkStation
from src.app.middleware import jwt_auth
from src.app.routers import audit_trails as audit_trails_router
from src.app.routers import fab_activity as fab_activity_router
from src.app.service import audit_log, fab_activity

pytestmark = pytest.mark.asyncio

ADMIN, AUDITOR, SHOP_USER, CAD_USER, NO_ROLE = 1, 2, 3, 4, 5
FAB, OTHER_FAB, ARCHIVED_FAB, JOB, PLAN = 100, 200, 300, 40, 7
T0 = datetime(2026, 12, 20, 9, 0, 0)

TABLES = [
    Status, Department, User, Role, UserRole, ActionMenu, Permission, RolePermission, AuditTrail, BusinessJob, Fab,
    FabNotes, ShopNotes, ShopCutPlan, ShopCutPlanTimerSession, DraftingSession, CNCDraftingSession,
    FinalProgrammingSession, SlabSmithSession, OperatorJobTimerSession, InstallerJobTimerSession,
    TemplaterJobTimerSession, WorkStation,
]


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


def _hours(n):
    return T0 + timedelta(hours=n)


def _change(id_, at, user_id, operation, table, record_id, message, *, department=None, role=None, fab_id=None,
            fields=None, old=None, new=None):
    return {"id": id_, "created_at": at, "user_id": user_id, "operation": operation, "resource_type": table,
            "activity_table_name": table, "record_id": record_id, "activity_message": message,
            "department": department, "role": role, "fab_id": fab_id, "changed_fields": fields,
            "old_values": old, "new_values": new}


def _hold_request(id_, at, user_id, fab_id, on_hold, status_code=200):
    return {"id": id_, "created_at": at, "user_id": user_id, "operation": "PATCH", "resource_type": "fabs",
            "activity_table_name": "fabs", "record_id": fab_id,
            "activity_message": f"PATCH /api/v1/fabs/{fab_id}/hold -> {status_code}",
            "request_path": f"/api/v1/fabs/{fab_id}/hold", "request_method": "PATCH",
            "response_status_code": status_code, "new_values": {"query": {"on_hold": on_hold}}}


AUDIT_ROWS = [
    # Before holds were recorded: only the request log knows (id 1 on hold, id 2 released).
    _hold_request(1, _hours(-48), CAD_USER, FAB, "true"),
    _hold_request(2, _hours(-47), CAD_USER, FAB, "false"),
    _change(3, _hours(1), SHOP_USER, "fab_hold", "fabs", FAB, "FAB 100 put on hold: Waiting on customer sink",
            department="Shop", role="Shop Lead", fab_id=FAB, fields=["status_id"], old={"status_id": 1},
            new={"status_id": 0, "reason": "Waiting on customer sink", "current_stage": "drafting"}),
    # The request the switch above made: must not show as a second hold.
    _hold_request(4, _hours(1), SHOP_USER, FAB, "true"),
    _change(5, _hours(2), CAD_USER, "fab_update", "fabs", FAB, "FAB 100 updated", department="CAD", role="Drafter",
            fab_id=FAB, fields=["total_sqft", "revenue"], old={"total_sqft": 40.0, "revenue": 1000.0},
            new={"total_sqft": 55.5, "revenue": 1500.0}),
    _change(6, _hours(3), SHOP_USER, "shop_plan_create", "shop_cut_plans", PLAN,
            "Shop plan added for FAB 100: Cutting at Saw 1", department="Shop", role="Shop Lead", fab_id=FAB,
            fields=["workstation_id"], new={"workstation_id": 1}),
    # An older-style row: no department stored, the person works in Office today.
    _change(7, _hours(4), ADMIN, "UPDATE", "business_jobs", JOB, "Updated job Thurman Roberts (ID: 40)",
            fields=["project_value"], old={"project_value": 1000.0}, new={"project_value": 1500.0}),
    _change(8, _hours(5), ADMIN, "fab_release", "fabs", FAB, "FAB 100 released from hold", department="Office",
            role="Super Admin", fab_id=FAB, fields=["status_id"], old={"status_id": 0},
            new={"status_id": 1, "reason": None, "current_stage": "drafting"}),
    _change(9, _hours(6), CAD_USER, "fab_stage_change", "fabs", FAB, "FAB 100 moved from Drafting to SCT",
            department="CAD", role="Drafter", fab_id=FAB, fields=["current_stage", "next_stage"],
            old={"current_stage": "drafting", "next_stage": "sales_ct"},
            new={"current_stage": "sales_ct", "next_stage": "cut_list"}),
    _change(10, _hours(30), CAD_USER, "fab_update", "fabs", OTHER_FAB, "FAB 200 updated", department="CAD",
            role="Drafter", fab_id=OTHER_FAB, fields=["notes"], old={"notes": None}, new={"notes": "=cmd|'/c calc'!A1"}),
]
CHANGE_IDS = [3, 5, 6, 7, 8, 9, 10]


def _seed(sync):
    ins = lambda m, rows: [sync.execute(m.__table__.insert(), _filled(m, r)) for r in rows]
    ins(Status, [{"id": i, "name": slug.title(), "slug": slug, "value_id": v}
                 for i, (slug, v) in enumerate([("on_hold", 0), ("active", 1), ("deleted", 3), ("archived", 6)], 1)])
    ins(Department, [{"id": 1, "name": "Office", "status": 1}, {"id": 2, "name": "Shop", "status": 1},
                     {"id": 3, "name": "CAD", "status": 1}])
    person = lambda id_, first, last, department, **extra: {
        "id": id_, "first_name": first, "last_name": last, "username": first.lower(), "email": f"{first.lower()}@x",
        "password": "x", "department": department, **extra}
    ins(User, [person(ADMIN, "Ada", "Admin", 1, is_super_admin=True), person(AUDITOR, "Olive", "Office", 1),
               person(SHOP_USER, "Sam", "Shop", 2), person(CAD_USER, "Cara", "Cad", 3),
               person(NO_ROLE, "Nora", "Norole", 2)])
    ins(Role, [{"id": 1, "name": "Office Manager", "status": 1}, {"id": 2, "name": "Shop Lead", "status": 1},
               {"id": 3, "name": "Drafter", "status": 1}])
    ins(UserRole, [{"id": 1, "user_id": AUDITOR, "role_id": 1}, {"id": 2, "user_id": SHOP_USER, "role_id": 2},
                   {"id": 3, "user_id": CAD_USER, "role_id": 3}])
    ins(ActionMenu, [{"id": 1, "name": "Audit Log", "code": "audit_log"}, {"id": 2, "name": "FAB IDs", "code": "fab"}])
    ins(Permission, [{"id": 1, "name": "read-only", "can_read": True},
                     {"id": 2, "name": "write", "can_read": True, "can_create": True}])
    ins(RolePermission, [{"id": 1, "role_id": 1, "permission_id": 1, "action_menu_id": 1},   # Office Manager: Audit Log
                         {"id": 2, "role_id": 2, "permission_id": 2, "action_menu_id": 2}])  # Shop Lead: FAB IDs only
    ins(BusinessJob, [{"id": JOB, "name": "Thurman Roberts", "job_number": "15234", "status_id": 1, "created_by": 1,
                       "priority": "Medium", "need_to_invoice": False}])
    fab = lambda id_, status_id=1, **extra: {
        "id": id_, "job_id": JOB, "fab_type": "STANDARD", "sales_person_id": 1, "stone_type_id": 1,
        "stone_color_id": 1, "stone_thickness_id": 1, "edge_id": 1, "total_sqft": 40.0, "created_by": ADMIN,
        "created_at": _hours(-72), "current_stage": "sales_ct", "status_id": status_id, **extra}
    ins(Fab, [fab(FAB, draft_completed_date=_hours(5.5)), fab(OTHER_FAB), fab(ARCHIVED_FAB, status_id=6)])
    ins(WorkStation, [{"id": 1, "name": "Saw 1", "status_id": 1}])
    ins(AuditTrail, AUDIT_ROWS)
    ins(FabNotes, [{"id": 1, "fab_id": FAB, "stage": "drafting", "note": "Customer wants a farmhouse sink",
                    "created_by": CAD_USER, "created_at": _hours(2.5)},
                   {"id": 2, "fab_id": OTHER_FAB, "stage": "drafting", "note": "Other FAB note",
                    "created_by": CAD_USER, "created_at": _hours(2.5)}])
    ins(ShopNotes, [{"id": 1, "fab_id": FAB, "note": "Slab has a fissure, cut around it", "created_by": SHOP_USER,
                     "created_at": _hours(7)}])
    ins(ShopCutPlan, [{"id": PLAN, "fab_id": FAB, "workstation_id": 1, "planning_section_id": 1, "user_id": SHOP_USER}])
    ins(DraftingSession, [
        {"id": 1, "fab_id": FAB, "drafter_id": CAD_USER, "status": "completed", "session_start_time": _hours(-24),
         "session_end_time": _hours(-22), "total_time_spent": 4800, "created_at": _hours(-24)},
        # A CAD session paused "on hold": a timer, not the FAB's ON HOLD switch.
        {"id": 2, "fab_id": FAB, "drafter_id": CAD_USER, "status": "on_hold", "session_start_time": _hours(-20),
         "total_time_spent": 600, "created_at": _hours(-20)},
        {"id": 3, "fab_id": OTHER_FAB, "drafter_id": CAD_USER, "status": "completed", "session_start_time": _hours(-24),
         "session_end_time": _hours(-23), "total_time_spent": 3600, "created_at": _hours(-24)},
    ])
    ins(ShopCutPlanTimerSession, [{"id": 1, "shop_cut_plan_id": PLAN, "operator_id": SHOP_USER, "status": "stopped",
                                   "session_start_at": _hours(8), "stopped_at": _hours(9), "total_work_seconds": 3540,
                                   "created_at": _hours(8)}])


@pytest_asyncio.fixture
async def sessionmaker_():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync: [m.__table__.create(sync) for m in TABLES])
        await conn.run_sync(_seed)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


def _app(sessionmaker_):
    app = FastAPI()
    app.include_router(audit_trails_router.router)
    app.include_router(fab_activity_router.router)

    async def override_db():
        async with sessionmaker_() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    return app


@pytest_asyncio.fixture
async def api(sessionmaker_):
    app = _app(sessionmaker_)
    state = {"user_id": ADMIN}

    async def override_user():
        async with sessionmaker_() as session:
            return await session.get(User, state["user_id"])

    app.dependency_overrides[jwt_auth.get_current_user] = override_user
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        client.as_user = lambda user_id: state.update(user_id=user_id)
        yield client


async def _ids(api, **params):
    resp = await api.get("/audit-trails", params={"page_size": 200, **params})
    assert resp.status_code == 200, resp.text
    return [record["audit_id"] for record in resp.json()["data"]["records"]]


# ── who may see the Audit Log ────────────────────────────────────────────────

AUDIT_URLS = ["/audit-trails", "/audit-trails?format=csv", "/audit-trails/options", "/audit-trails/summary",
              "/audit-trails/3"]


@pytest.mark.parametrize("url", AUDIT_URLS)
@pytest.mark.parametrize("user_id", [SHOP_USER, NO_ROLE])
async def test_people_without_the_audit_log_permission_are_refused(api, url, user_id):
    api.as_user(user_id)  # Sam's role has Write on FAB IDs but nothing on Audit Log; Nora has no role at all
    resp = await api.get(url)
    assert resp.status_code == 403
    assert "cannot view the audit log" in resp.json()["detail"]["message"]


@pytest.mark.parametrize("url", AUDIT_URLS)
@pytest.mark.parametrize("user_id", [ADMIN, AUDITOR])
async def test_super_admins_and_roles_with_audit_log_read_get_in(api, url, user_id):
    api.as_user(user_id)
    assert (await api.get(url)).status_code == 200


@pytest.mark.parametrize("url", AUDIT_URLS + [f"/fabs/{FAB}/activity"])
async def test_signing_in_is_required(sessionmaker_, url):
    async with AsyncClient(transport=ASGITransport(app=_app(sessionmaker_)), base_url="http://test") as client:
        assert (await client.get(url)).status_code in (401, 403)


async def test_a_role_given_through_the_user_record_counts_too(sessionmaker_):
    async with sessionmaker_() as db:
        nora = await db.get(User, NO_ROLE)
        assert await audit_log.can_view_audit_log(db, nora) is False
        nora.role_id = 1  # Office Manager, set directly on the user
        assert await audit_log.can_view_audit_log(db, nora) is True
        assert await audit_log.can_view_audit_log(db, None) is False


# ── filters ──────────────────────────────────────────────────────────────────

async def test_without_filters_everything_is_listed_newest_first(api):
    assert await _ids(api) == [10, 9, 8, 7, 6, 5, 4, 3, 2, 1]


async def test_changes_and_the_raw_request_log_can_be_told_apart(api):
    assert await _ids(api, entry_type="change") == CHANGE_IDS[::-1]
    assert await _ids(api, entry_type="request") == [4, 2, 1]
    resp = await api.get("/audit-trails", params={"entry_type": "everything"})
    assert resp.status_code == 400 and "entry_type" in resp.json()["detail"]["message"]


@pytest.mark.parametrize("params, expected", [
    ({"user_id": SHOP_USER}, [6, 3]),
    ({"department": "Shop"}, [6, 3]),
    ({"department": "shop"}, [6, 3]),                       # not case sensitive
    ({"department": "Office"}, [8, 7]),                     # 7 has no department stored: Ada works in Office now
    ({"department": "Nowhere"}, []),
    ({"table": "fabs"}, [10, 9, 8, 5, 3]),
    ({"table": "shop_cut_plans"}, [6]),
    ({"record_id": PLAN}, [6]),
    ({"table": "fabs", "record_id": OTHER_FAB}, [10]),
    ({"operations": "fab_hold,fab_release"}, [8, 3]),
    ({"operations": "fab_update"}, [10, 5]),
    ({"operation": "hold"}, [3]),                           # the older "contains" filter still works
    ({"resource_type": "job"}, [7]),
    ({"fab_id": FAB}, [9, 8, 6, 5, 3]),
    ({"search": "customer sink"}, [3]),
    ({"search": "Saw 1"}, [6]),
    ({"start_date": "2026-12-20T13:00:00"}, [10, 9, 8, 7]),
    ({"end_date": "2026-12-20T11:00:00"}, [5, 3]),
    ({"start_date": "2026-12-20", "end_date": "2026-12-20"}, [9, 8, 7, 6, 5, 3]),   # a whole day, end included
    ({"start_date": "2026-12-21", "end_date": "2026-12-21"}, [10]),
    ({"department": "CAD", "table": "fabs", "start_date": "2026-12-20", "end_date": "2026-12-20"}, [9, 5]),
], ids=lambda value: "&".join(f"{k}={v}" for k, v in value.items()) if isinstance(value, dict) else None)
async def test_filters(api, params, expected):
    assert await _ids(api, entry_type="change", **params) == expected


async def test_department_filter_also_reaches_request_rows_through_the_persons_current_department(api):
    assert await _ids(api, department="Shop") == [6, 4, 3]


async def test_each_record_carries_who_department_role_and_a_before_after_table(api):
    resp = await api.get("/audit-trails", params={"operations": "fab_hold"})
    [record] = resp.json()["data"]["records"]
    assert (record["user_name"], record["department"], record["department_is_current"], record["role"]) == (
        "Sam Shop", "Shop", False, "Shop Lead")
    assert (record["entry_type"], record["fab_id"], record["record_id"], record["table"]) == ("change", FAB, FAB, "fabs")
    assert record["changes"] == [
        {"field": "status_id", "old": 1, "new": 0, "old_text": "Active", "new_text": "On hold"}]
    assert record["context"] == {"reason": "Waiting on customer sink", "current_stage": "drafting"}
    assert record["context_text"] == {"current_stage": "Drafting"}
    # What older clients read is still there.
    assert record["actor"]["full_name"] == "Sam Shop" and record["message"].startswith("FAB 100 put on hold")
    assert record["manipulated_data"]["changed_fields"] == ["status_id"]
    assert record["linked_fab"]["id"] == FAB

    resp = await api.get("/audit-trails", params={"table": "business_jobs"})
    [older] = resp.json()["data"]["records"]
    assert (older["department"], older["department_is_current"], older["role"]) == ("Office", True, None)
    assert older["changes"] == [{"field": "project_value", "old": 1000.0, "new": 1500.0}]


async def test_one_entry_by_id_has_the_same_added_fields(api):
    data = (await api.get("/audit-trails/5")).json()["data"]
    assert (data["user_name"], data["department"]) == ("Cara Cad", "CAD")
    assert {"field": "total_sqft", "old": 40.0, "new": 55.5} in data["changes"]
    assert (await api.get("/audit-trails/999")).status_code == 404


async def test_filter_options_list_what_is_in_the_log(api):
    data = (await api.get("/audit-trails/options")).json()["data"]
    assert data["operations"] == ["fab_hold", "fab_release", "fab_stage_change", "fab_update", "shop_plan_create", "UPDATE"]
    assert data["tables"] == ["business_jobs", "fabs", "shop_cut_plans"]
    assert data["departments"] == ["CAD", "Office", "Shop"]
    assert "created_at" in data["sortable"] and "user" in data["sortable"]


# ── sorting and paging ───────────────────────────────────────────────────────

@pytest.mark.parametrize("sort_by, sort_dir, expected", [
    ("created_at", "asc", CHANGE_IDS),
    ("created_at", "desc", CHANGE_IDS[::-1]),
    ("user", "asc", [7, 8, 5, 9, 10, 3, 6]),            # Ada, Cara, Sam; ties by id
    ("user", "desc", [6, 3, 10, 9, 5, 8, 7]),
    ("department", "asc", [5, 9, 10, 8, 3, 6, 7]),      # CAD, Office, Shop, then the one with none stored
    ("operation", "asc", [7, 3, 8, 9, 5, 10, 6]),
    ("record_id", "desc", [10, 9, 8, 5, 3, 7, 6]),
])
async def test_sorting(api, sort_by, sort_dir, expected):
    ids = await _ids(api, entry_type="change", sort_by=sort_by, sort_dir=sort_dir)
    if sort_by == "operation":
        # Databases order upper and lower case differently; the groups are what matters.
        assert sorted(ids) == sorted(expected) and ids.index(8) < ids.index(9) < ids.index(5) < ids.index(10)
    else:
        assert ids == expected


@pytest.mark.parametrize("params", [{"sort_by": "password"}, {"sort_by": "created_at; drop table"}, {"sort_dir": "up"}])
async def test_an_unknown_sort_is_rejected(api, params):
    resp = await api.get("/audit-trails", params=params)
    assert resp.status_code == 400
    assert "sort_" in resp.json()["detail"]["message"]


@pytest.mark.parametrize("sort_by", ["created_at", "department", "user"])
async def test_pages_do_not_repeat_or_skip_rows(api, sort_by):
    seen = []
    for page in (1, 2, 3, 4):
        resp = await api.get("/audit-trails", params={"entry_type": "change", "sort_by": sort_by, "sort_dir": "asc",
                                                      "page": page, "page_size": 2})
        data = resp.json()["data"]
        assert data["pagination"]["total"] == 7 and data["pagination"]["total_pages"] == 4
        seen += [record["audit_id"] for record in data["records"]]
    assert sorted(seen) == CHANGE_IDS and len(seen) == 7


# ── CSV export ───────────────────────────────────────────────────────────────

async def _csv(api, **params):
    resp = await api.get("/audit-trails", params={"format": "csv", **params})
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("text/csv")
    assert "attachment; filename=\"audit-log-" in resp.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(resp.text.lstrip("\ufeff"))))
    return rows[0], rows[1:]


async def test_csv_has_every_matching_row_not_just_one_page(api, monkeypatch):
    monkeypatch.setattr(audit_log, "CSV_BATCH_SIZE", 3)  # several batches
    header, rows = await _csv(api, entry_type="change", page=1, page_size=2)
    assert header == audit_log.CSV_HEADER
    total = (await api.get("/audit-trails", params={"entry_type": "change"})).json()["data"]["pagination"]["total"]
    assert len(rows) == total == 7
    assert [row[4] for row in rows] == [  # newest first, like the page
        "fab_update", "fab_stage_change", "fab_release", "UPDATE", "shop_plan_create", "fab_update", "fab_hold"]


async def test_csv_respects_filters_and_sort_and_spells_out_the_change(api):
    header, rows = await _csv(api, department="CAD", table="fabs", sort_by="created_at", sort_dir="asc",
                              start_date="2026-12-20", end_date="2026-12-20")
    assert len(rows) == 2
    first = dict(zip(header, rows[0]))
    assert first == {
        "Date and time": "2026-12-20 11:00:00", "User": "Cara Cad", "Department": "CAD", "Role": "Drafter",
        "Action": "fab_update", "Area": "fabs", "Record ID": "100", "FAB ID": "100", "Summary": "FAB 100 updated",
        "Changes": "total_sqft: 40.0 -> 55.5; revenue: 1000.0 -> 1500.0",
    }
    assert dict(zip(header, rows[1]))["Changes"] == "current_stage: Drafting -> SCT; next_stage: SCT -> Cut List"


async def test_csv_with_no_matching_rows_is_just_the_header(api):
    header, rows = await _csv(api, department="Nowhere")
    assert header == audit_log.CSV_HEADER and rows == []


async def test_csv_cells_cannot_start_a_spreadsheet_formula(sessionmaker_):
    async with sessionmaker_() as db:
        entry = await db.get(AuditTrail, 10)
        entry.activity_message = "=HYPERLINK(\"http://x\")"
        line = audit_log.csv_line_for(entry, None, {})
    [row] = list(csv.reader(io.StringIO(line)))
    assert row[8] == "'=HYPERLINK(\"http://x\")"
    assert row[6] == "200"  # plain numbers are left alone


async def test_an_unknown_format_is_rejected(api):
    assert (await api.get("/audit-trails", params={"format": "xlsx"})).status_code == 400


# ── one FAB's activity timeline ──────────────────────────────────────────────

async def _activity(api, fab_id=FAB, **params):
    resp = await api.get(f"/fabs/{fab_id}/activity", params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


async def test_timeline_merges_every_source_in_time_order(api):
    data = await _activity(api, order="asc")
    assert [(event["type"], event["summary"]) for event in data["events"]] == [
        ("created", "FAB created"),
        ("hold", "Put on hold"),                                  # from the request log, before holds were recorded
        ("hold", "Released from hold"),
        ("timer", "Drafting timer: 1 h 20 min worked"),
        ("timer", "Drafting timer started (paused (session on hold))"),
        ("hold", "Put on hold"),
        ("change", "FAB 100 updated"),
        ("note", "Customer wants a farmhouse sink"),
        ("shop_plan", "Shop plan added for FAB 100: Cutting at Saw 1"),
        ("hold", "Released from hold"),
        ("stage", "Drafting completed"),
        ("stage", "FAB 100 moved from Drafting to SCT"),
        ("note", "Slab has a fissure, cut around it"),
        ("timer", "Shop plan timer: 59 min worked"),
    ]
    times = [event["at"] for event in data["events"]]
    assert times == sorted(times)
    assert data["total"] == 14
    assert data["counts"] == {"created": 1, "hold": 4, "timer": 3, "change": 1, "note": 2, "shop_plan": 1, "stage": 2}


async def test_timeline_is_newest_first_by_default(api):
    oldest_first = (await _activity(api, order="asc"))["events"]
    newest_first = (await _activity(api))["events"]
    assert [event["id"] for event in newest_first] == [event["id"] for event in oldest_first][::-1]
    assert newest_first[0]["summary"] == "Shop plan timer: 59 min worked"


async def test_each_event_says_who_and_from_which_department(api):
    events = {event["id"]: event for event in (await _activity(api))["events"]}

    hold = events["audit-3"]
    assert (hold["user"], hold["user_id"], hold["department"], hold["department_is_current"]) == (
        "Sam Shop", SHOP_USER, "Shop", False)
    assert hold["at"].startswith("2026-12-20T10:00:00")
    assert hold["details"]["reason"] == "Waiting on customer sink"
    assert (hold["details"]["on_hold"], hold["details"]["stage_label"]) == (True, "Drafting")

    older_hold = events["request-1"]  # who is known, the department is where they work today
    assert (older_hold["user"], older_hold["department"], older_hold["department_is_current"]) == ("Cara Cad", "CAD", True)
    assert older_hold["details"] == {"source": "request_log", "audit_id": 1, "on_hold": True, "reason": None}
    assert "request-4" not in events  # the request behind a recorded hold is not a second event

    stage = events["audit-9"]
    assert (stage["details"]["from_stage_label"], stage["details"]["to_stage_label"]) == ("Drafting", "SCT")
    milestone = events["milestone-draft_completed_date"]
    assert (milestone["user"], milestone["department"], milestone["details"]["source"]) == (None, None, "fab_dates")

    timer = events["timer-drafting_sessions-1"]
    assert (timer["user"], timer["department"]) == ("Cara Cad", "CAD")
    assert (timer["details"]["worked_seconds"], timer["details"]["worked_text"], timer["details"]["status_text"]) == (
        4800, "1 h 20 min", "ended")
    paused = events["timer-drafting_sessions-2"]
    assert paused["type"] == "timer" and paused["details"]["status"] == "on_hold"

    note = events["fab-note-1"]
    assert (note["user"], note["details"]["stage_label"]) == ("Cara Cad", "Drafting")
    assert events["shop-note-1"]["details"]["stage_label"] == "Shop"
    assert (events["fab-created"]["user"], events["fab-created"]["department"]) == ("Ada Admin", "Office")


async def test_old_and_new_values_are_only_shown_to_people_who_may_see_the_audit_log(api):
    for user_id in (ADMIN, AUDITOR):
        api.as_user(user_id)
        data = await _activity(api, types="change")
        assert data["can_see_values"] is True
        [change] = data["events"]
        assert change["details"]["fields"] == ["total_sqft", "revenue"]
        assert {"field": "revenue", "old": 1000.0, "new": 1500.0} in change["details"]["changes"]

    for user_id in (SHOP_USER, NO_ROLE):
        api.as_user(user_id)
        data = await _activity(api)
        assert data["can_see_values"] is False and data["total"] == 14  # the timeline itself is open to them
        events = {event["id"]: event for event in data["events"]}
        assert events["audit-5"]["details"]["fields"] == ["total_sqft", "revenue"]
        assert all("changes" not in event["details"] for event in data["events"])
        assert "1500" not in str(data["events"])
        # Who put it on hold and why is not hidden: the FAB page shows that to everyone.
        assert events["audit-3"]["details"]["reason"] == "Waiting on customer sink"


async def test_timeline_can_be_narrowed_to_some_types_and_paged(api):
    data = await _activity(api, types="hold,note", order="asc")
    assert [event["type"] for event in data["events"]] == ["hold", "hold", "hold", "note", "hold", "note"]
    assert data["total"] == 6 and data["counts"]["timer"] == 3  # counts stay for the filter chips

    everything = [event["id"] for event in (await _activity(api))["events"]]
    paged = []
    for offset in range(0, 14, 5):
        page = await _activity(api, offset=offset, limit=5)
        assert page["total"] == 14
        paged += [event["id"] for event in page["events"]]
    assert paged == everything


async def test_timeline_only_holds_this_fabs_events(api):
    data = await _activity(api, fab_id=OTHER_FAB, order="asc")
    assert [(event["type"], event["summary"]) for event in data["events"]] == [
        ("created", "FAB created"), ("timer", "Drafting timer: 1 h worked"),
        ("note", "Other FAB note"), ("change", "FAB 200 updated")]


async def test_timeline_of_an_archived_fab_can_still_be_opened(api):
    data = await _activity(api, fab_id=ARCHIVED_FAB)
    assert [event["type"] for event in data["events"]] == ["created"]


async def test_timeline_bad_requests(api):
    assert (await api.get("/fabs/999/activity")).status_code == 404
    resp = await api.get(f"/fabs/{FAB}/activity", params={"types": "hold,gossip"})
    assert resp.status_code == 400 and "types must be chosen from" in resp.json()["detail"]["message"]
    assert (await api.get(f"/fabs/{FAB}/activity", params={"order": "sideways"})).status_code == 400
    assert (await api.get(f"/fabs/{FAB}/activity", params={"limit": 5000})).status_code == 422


@pytest.mark.parametrize("seconds, text", [(None, None), (-5, None), (20, "under a minute"), (60, "1 min"),
                                           (3540, "59 min"), (3600, "1 h"), (4800, "1 h 20 min")])
async def test_duration_text(seconds, text):
    assert fab_activity.duration_text(seconds) == text
