"""Correcting the reason / department of a redo or revision from its report row.

Covers the three PATCH endpoints behind the Edit action on the AG Redo report and the
Revision Analysis report: who may use them, which values they accept, and the audit row.
"""
import uuid
from datetime import datetime
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

import src.app.database.model_registry  # noqa: F401
from src.app.database import get_db
from src.app.database.account import Account
from src.app.database.action_menu import ActionMenu
from src.app.database.audit_trail import AuditTrail
from src.app.database.business_job import BusinessJob
from src.app.database.department import Department
from src.app.database.edge import Edge
from src.app.database.fab import Fab
from src.app.database.permission import Permission
from src.app.database.role import Role
from src.app.database.role_permission import RolePermission
from src.app.database.status import Status
from src.app.database.stone_color import StoneColor
from src.app.database.stone_thickness import StoneThickness
from src.app.database.stone_type import StoneType
from src.app.database.user import User
from src.app.database.user_role import UserRole
from src.app.interface.generated_schemas import (
    CostOfStone, Drafting, DraftingSession, Revision, SalesCT, ShopRevision, Templating,
)
from src.app.middleware.jwt_auth import get_current_user
from src.app.routers import report_corrections, reports
from src.app.service.report_access import require_report_access

TABLES = [Status, Department, User, Role, UserRole, ActionMenu, Permission, RolePermission, Account, BusinessJob,
          StoneType, StoneColor, StoneThickness, Edge, Fab, Templating, Drafting, DraftingSession, Revision,
          ShopRevision, SalesCT, CostOfStone, AuditTrail]

pytestmark = pytest.mark.asyncio

EDITOR, READER, SUPER_ADMIN, NO_ROLE = 1, 2, 3, 4
EDITOR_ROLE, READER_ROLE = 10, 11


def _filled(model, row):
    """Give required columns with no default a placeholder so fixtures stay focused."""
    out = dict(row)
    for col in model.__table__.columns:
        if col.name in out or col.nullable or col.default is not None or col.server_default is not None or col.primary_key:
            continue
        impl = getattr(col.type, "impl", col.type)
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


def _seed(sync):
    def ins(model, rows):
        for row in rows:  # one at a time: rows of a table don't all set the same columns
            sync.execute(model.__table__.insert(), _filled(model, row))

    ins(Department, [{"id": 1, "name": "Fabrication"}, {"id": 2, "name": "Install"}, {"id": 3, "name": "Sales"}])
    ins(User, [
        {"id": EDITOR, "first_name": "Olive", "last_name": "Office", "email": "o@x", "username": "o", "password": "x"},
        {"id": READER, "first_name": "Rita", "last_name": "Reader", "email": "r@x", "username": "r", "password": "x"},
        {"id": SUPER_ADMIN, "first_name": "Sue", "last_name": "Admin", "email": "s@x", "username": "s", "password": "x",
         "is_super_admin": True},
        {"id": NO_ROLE, "first_name": "Nora", "last_name": "New", "email": "n@x", "username": "n", "password": "x"},
    ])
    ins(Role, [{"id": EDITOR_ROLE, "name": "Office Manager"}, {"id": READER_ROLE, "name": "Viewer"}])
    ins(UserRole, [{"id": 1, "user_id": EDITOR, "role_id": EDITOR_ROLE}, {"id": 2, "user_id": READER, "role_id": READER_ROLE}])
    # The Revision Analysis menu is keyed by its code; the Redos menu only by its name,
    # the way the web's permission lookup accepts either.
    ins(ActionMenu, [
        {"id": 1, "name": "Revision Analysis", "code": "revision_analysis"},
        {"id": 2, "name": "Redos", "code": "performance-redos"},
    ])
    ins(Permission, [
        {"id": 1, "name": "write", "can_create": True, "can_read": True},
        {"id": 2, "name": "read", "can_read": True},
    ])
    ins(RolePermission, [
        {"id": 1, "role_id": EDITOR_ROLE, "permission_id": 1, "action_menu_id": 1},
        {"id": 2, "role_id": EDITOR_ROLE, "permission_id": 1, "action_menu_id": 2},
        {"id": 3, "role_id": READER_ROLE, "permission_id": 2, "action_menu_id": 1},
        {"id": 4, "role_id": READER_ROLE, "permission_id": 2, "action_menu_id": 2},
    ])
    ins(Account, [{"id": 1, "name": "Casa Metta Design"}])
    ins(BusinessJob, [{"id": 1, "name": "2229 Thurman Roberts", "job_number": "21110", "account_id": 1}])
    ins(Fab, [{"id": f, "job_id": 1, "fab_type": "standard", "status_id": 1, "template_needed": False,
               "input_area": "Kitchen"} for f in (15001, 15002)])
    ins(Fab, [
        {"id": 16001, "job_id": 1, "fab_type": "AG REDO", "status_id": 1, "template_needed": False,
         "input_area": "Kitchen", "redo_department": 1, "redo_requested_by": READER, "notes": ["Chipped at the sink"],
         "cost_per_sqft": 100.0, "redo_total_sqft": 10.0, "total_sqft": 10.0, "revenue": -1000.0},
        {"id": 16002, "job_id": 1, "fab_type": "standard", "status_id": 1, "template_needed": False,
         "input_area": "Bath"},
    ])
    ins(Revision, [
        # Asked for on the old Sales CT screen: the request still sits in the notes.
        {"id": 1, "fab_id": 15001, "revision_type": "cad", "requested_by": READER, "status_id": 1,
         "created_at": datetime(2026, 11, 9, 9), "revision_reason": None,
         "revision_notes": "PLEASE REMOVE SCRIBE ON PC 1 OF 4", "is_completed": False},
        {"id": 2, "fab_id": 15002, "revision_type": "cad", "requested_by": READER, "status_id": 1,
         "created_at": datetime(2026, 11, 9, 10), "revision_reason": "FAUCET HOLE IS MISSING FROM BLOCK",
         "revision_notes": "ADDED FAUCET HOLE TO ISLAND SINK", "is_completed": True},
        # A later request on the same FAB: this is the one the revision queue is showing.
        {"id": 3, "fab_id": 15002, "revision_type": "sales", "requested_by": READER, "status_id": 1,
         "created_at": datetime(2026, 11, 12, 10), "revision_reason": "Add a backsplash", "revision_notes": None,
         "is_completed": False},
    ])
    ins(SalesCT, [{"id": 1, "fab_id": 15002, "revision_type": "sales", "is_revision_needed": True}])
    ins(ShopRevision, [
        {"id": 1, "fab_id": 15001, "revision_note": "Sink cutout off", "shop_revision_type": "CNC Programming",
         "requested_by": READER, "revision_completed": False, "created_at": datetime(2026, 11, 20)},
    ])


@pytest_asyncio.fixture
async def api():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync: [m.__table__.create(sync) for m in TABLES])
        await conn.run_sync(_seed)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def db_override():
        async with factory() as db:
            yield db

    who = {"id": EDITOR}

    def current_user():
        return SimpleNamespace(id=who["id"], is_super_admin=who["id"] == SUPER_ADMIN, role_id=None)

    app = FastAPI()
    app.include_router(reports.router)
    app.include_router(report_corrections.router)
    app.dependency_overrides[get_db] = db_override
    app.dependency_overrides[get_current_user] = current_user
    app.dependency_overrides[require_report_access] = lambda: None  # tests/test_report_access.py covers who may read
    client = TestClient(app)

    async def rows(model):
        async with factory() as db:
            return (await db.execute(select(model).order_by(model.id))).scalars().all()

    def as_user(user_id):
        who["id"] = user_id

    yield SimpleNamespace(client=client, rows=rows, as_user=as_user)
    await engine.dispose()


async def _one(api, model, record_id):
    return next(row for row in await api.rows(model) if row.id == record_id)


def _message(response):
    return response.json()["detail"]["message"]


REVISION_URL = "/reports/owner/revision-report/revisions/{}"
SHOP_REVISION_URL = "/reports/owner/revision-report/shop-revisions/{}"
REDO_URL = "/reports/redos/{}"


# --- Sales CT revisions -------------------------------------------------------------------

async def test_revision_type_and_reason_can_be_corrected_and_the_report_shows_them(api):
    response = api.client.patch(REVISION_URL.format(2), json={
        "revision_type": "client", "revision_reason": "  Client moved the faucet  ",
    })

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["revision_id"] == 2
    assert data["revision_type"] == "client"
    assert data["revision_type_label"] == "Client"
    assert data["revision_reason"] == "Client moved the faucet"
    assert data["changed_fields"] == ["revision_type", "revision_reason"]

    report = api.client.get("/reports/owner/revision-report").json()["data"]
    row = next(r for r in report["sales_ct_revisions"] if r["revision_id"] == 2)
    assert (row["revision_type"], row["revision_type_label"]) == ("client", "Client")
    assert row["revision_reason"] == "Client moved the faucet"
    # The revisor's reply is not part of the correction.
    assert row["revision_notes"] == "ADDED FAUCET HOLE TO ISLAND SINK"

    revision = await _one(api, Revision, 2)
    assert revision.updated_by == EDITOR
    assert revision.updated_at is not None


async def test_revision_correction_writes_an_audit_row_with_old_and_new_values(api):
    api.client.patch(REVISION_URL.format(2), json={"revision_type": "client", "revision_reason": "Client moved the faucet"})

    audits = await api.rows(AuditTrail)
    assert len(audits) == 1
    audit = audits[0]
    assert audit.user_id == EDITOR
    assert (audit.fab_id, audit.role) == (15002, "Office Manager")
    assert audit.operation == "report_correction"
    assert audit.resource_type == "revision"
    assert audit.activity_table_name == "revisions"
    assert audit.record_id == 2
    assert audit.changed_fields == ["revision_type", "revision_reason"]
    assert audit.old_values == {"revision_type": "cad", "revision_reason": "FAUCET HOLE IS MISSING FROM BLOCK"}
    assert audit.new_values == {"revision_type": "client", "revision_reason": "Client moved the faucet"}
    assert "15002" in audit.activity_message


async def test_correcting_only_the_reason_leaves_the_type_alone(api):
    response = api.client.patch(REVISION_URL.format(2), json={"revision_reason": "Faucet hole in the wrong place"})

    assert response.status_code == 200, response.text
    revision = await _one(api, Revision, 2)
    assert revision.revision_type == "cad"
    assert revision.revision_reason == "Faucet hole in the wrong place"
    audit = (await api.rows(AuditTrail))[0]
    assert audit.changed_fields == ["revision_reason"]
    assert audit.old_values == {"revision_reason": "FAUCET HOLE IS MISSING FROM BLOCK"}


async def test_revision_type_is_matched_whatever_its_case(api):
    response = api.client.patch(REVISION_URL.format(2), json={"revision_type": " Template "})

    assert response.status_code == 200, response.text
    assert (await _one(api, Revision, 2)).revision_type == "template"


async def test_sending_the_values_already_on_record_changes_nothing(api):
    response = api.client.patch(REVISION_URL.format(2), json={
        "revision_type": "CAD", "revision_reason": "FAUCET HOLE IS MISSING FROM BLOCK",
    })

    assert response.status_code == 200, response.text
    assert response.json()["data"]["changed_fields"] == []
    assert await api.rows(AuditTrail) == []
    assert (await _one(api, Revision, 2)).updated_by is None


async def test_unknown_revision_type_is_rejected_with_422(api):
    response = api.client.patch(REVISION_URL.format(2), json={"revision_type": "shop", "revision_reason": "x"})

    assert response.status_code == 422
    assert "CAD, Client, Sales, Template" in _message(response)
    revision = await _one(api, Revision, 2)
    assert (revision.revision_type, revision.revision_reason) == ("cad", "FAUCET HOLE IS MISSING FROM BLOCK")
    assert await api.rows(AuditTrail) == []


async def test_blank_reason_or_empty_request_is_rejected_with_422(api):
    assert api.client.patch(REVISION_URL.format(2), json={"revision_reason": "   "}).status_code == 422
    assert api.client.patch(REVISION_URL.format(2), json={}).status_code == 422
    assert api.client.patch(REVISION_URL.format(2), json={"revision_reason": "x" * 2001}).status_code == 422
    assert await api.rows(AuditTrail) == []


async def test_revision_correction_needs_write_access_to_the_report(api):
    for user_id in (READER, NO_ROLE):
        api.as_user(user_id)
        response = api.client.patch(REVISION_URL.format(2), json={"revision_type": "client"})
        assert response.status_code == 403, response.text
        assert "permission" in _message(response).lower()

    assert (await _one(api, Revision, 2)).revision_type == "cad"
    assert await api.rows(AuditTrail) == []


async def test_super_admin_can_correct_without_a_role(api):
    api.as_user(SUPER_ADMIN)
    response = api.client.patch(REVISION_URL.format(2), json={"revision_type": "client"})

    assert response.status_code == 200, response.text
    assert (await api.rows(AuditTrail))[0].user_id == SUPER_ADMIN


async def test_unknown_revision_is_404(api):
    assert api.client.patch(REVISION_URL.format(999), json={"revision_type": "client"}).status_code == 404


async def test_reason_held_in_the_notes_of_an_old_open_request_moves_to_the_reason(api):
    """The report shows such a request's notes as its reason, so the correction replaces them."""
    response = api.client.patch(REVISION_URL.format(1), json={"revision_reason": "Remove scribe on piece 2 of 4"})

    assert response.status_code == 200, response.text
    revision = await _one(api, Revision, 1)
    assert revision.revision_reason == "Remove scribe on piece 2 of 4"
    assert revision.revision_notes is None
    report = api.client.get("/reports/owner/revision-report").json()["data"]
    row = next(r for r in report["sales_ct_revisions"] if r["revision_id"] == 1)
    assert (row["revision_reason"], row["revision_notes"]) == ("Remove scribe on piece 2 of 4", None)
    audit = (await api.rows(AuditTrail))[0]
    assert audit.old_values == {"revision_reason": "PLEASE REMOVE SCRIBE ON PC 1 OF 4"}
    assert audit.new_values == {"revision_reason": "Remove scribe on piece 2 of 4"}


async def test_latest_revision_type_correction_also_updates_the_revision_queue(api):
    api.client.patch(REVISION_URL.format(3), json={"revision_type": "client"})

    assert (await _one(api, SalesCT, 1)).revision_type == "client"


async def test_older_revision_type_correction_leaves_the_revision_queue_alone(api):
    api.client.patch(REVISION_URL.format(2), json={"revision_type": "client"})

    assert (await _one(api, SalesCT, 1)).revision_type == "sales"


# --- Shop revisions -----------------------------------------------------------------------

async def test_shop_revision_type_and_note_can_be_corrected(api):
    response = api.client.patch(SHOP_REVISION_URL.format(1), json={
        "shop_revision_type": "Material Issue", "revision_note": "Slab cracked at the sink cutout",
    })

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["shop_revision_id"] == 1
    assert data["shop_revision_type"] == "Material Issue"
    assert data["revision_note"] == "Slab cracked at the sink cutout"

    report = api.client.get("/reports/owner/revision-report").json()["data"]
    row = next(r for r in report["shop_revisions"] if r["shop_revision_id"] == 1)
    # The report lists a shop revision's type and note under the same names as a Sales CT one.
    assert row["revision_type"] == "Material Issue"
    assert row["revision_notes"] == "Slab cracked at the sink cutout"

    audit = (await api.rows(AuditTrail))[0]
    assert (audit.user_id, audit.resource_type, audit.activity_table_name, audit.record_id) == (
        EDITOR, "shop_revision", "shop_revisions", 1)
    assert (audit.fab_id, audit.role) == (15001, "Office Manager")
    assert audit.old_values == {"shop_revision_type": "CNC Programming", "revision_note": "Sink cutout off"}
    assert audit.new_values == {"shop_revision_type": "Material Issue", "revision_note": "Slab cracked at the sink cutout"}


async def test_unknown_shop_revision_type_is_rejected_with_422(api):
    response = api.client.patch(SHOP_REVISION_URL.format(1), json={"shop_revision_type": "Install"})

    assert response.status_code == 422
    assert "Final Programming, CNC Programming, Material Issue" in _message(response)
    assert api.client.patch(SHOP_REVISION_URL.format(1), json={"revision_note": " "}).status_code == 422
    assert api.client.patch(SHOP_REVISION_URL.format(1), json={}).status_code == 422
    assert (await _one(api, ShopRevision, 1)).shop_revision_type == "CNC Programming"
    assert await api.rows(AuditTrail) == []


async def test_shop_revision_correction_needs_write_access_to_the_report(api):
    api.as_user(READER)
    response = api.client.patch(SHOP_REVISION_URL.format(1), json={"shop_revision_type": "Material Issue"})

    assert response.status_code == 403
    assert (await _one(api, ShopRevision, 1)).shop_revision_type == "CNC Programming"
    assert await api.rows(AuditTrail) == []


async def test_unknown_shop_revision_is_404(api):
    assert api.client.patch(SHOP_REVISION_URL.format(999), json={"revision_note": "x"}).status_code == 404


# --- AG Redo report -----------------------------------------------------------------------

async def test_redo_department_and_reason_can_be_corrected_without_touching_costs(api):
    response = api.client.patch(REDO_URL.format(16001), json={"department": "Install", "reason": "Measured wrong on site"})

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["department"] == "Install"
    assert data["reason"] == "Measured wrong on site"

    fab = await _one(api, Fab, 16001)
    assert fab.redo_department == 2
    assert fab.notes == ["Measured wrong on site"]
    assert (fab.cost_per_sqft, fab.revenue, fab.cost_of_stone_id) == (100.0, -1000.0, None)
    assert await api.rows(CostOfStone) == []

    row = next(r for r in api.client.get("/reports/redos").json()["data"]["rows"] if r["fab_id"] == 16001)
    assert (row["department"], row["reason"]) == ("Install", "Measured wrong on site")


async def test_redo_correction_writes_an_audit_row_with_old_and_new_values(api):
    api.client.patch(REDO_URL.format(16001), json={"department": "Install", "reason": "Measured wrong on site"})

    audits = await api.rows(AuditTrail)
    assert len(audits) == 1
    audit = audits[0]
    assert audit.user_id == EDITOR
    assert (audit.fab_id, audit.role) == (16001, "Office Manager")
    assert audit.operation == "report_correction"
    assert (audit.resource_type, audit.activity_table_name, audit.record_id) == ("redo", "fabs", 16001)
    assert audit.changed_fields == ["department", "reason"]
    assert audit.old_values == {"department": "Fabrication", "redo_department": 1, "reason": "Chipped at the sink"}
    assert audit.new_values == {"department": "Install", "redo_department": 2, "reason": "Measured wrong on site"}


async def test_redo_patch_with_nothing_new_writes_no_audit_row(api):
    response = api.client.patch(REDO_URL.format(16001), json={"department": "fabrication", "reason": "Chipped at the sink"})

    assert response.status_code == 200, response.text
    assert await api.rows(AuditTrail) == []


async def test_unknown_redo_department_is_rejected_with_422(api):
    response = api.client.patch(REDO_URL.format(16001), json={"department": "Marketing", "reason": "x"})

    assert response.status_code == 422
    assert "department" in _message(response).lower()
    fab = await _one(api, Fab, 16001)
    assert (fab.redo_department, fab.notes) == (1, ["Chipped at the sink"])
    assert await api.rows(AuditTrail) == []


async def test_redo_correction_needs_write_access_to_the_redos_report(api):
    for user_id in (READER, NO_ROLE):
        api.as_user(user_id)
        for url in (REDO_URL.format(16001), "/redos/16001"):
            response = api.client.patch(url, json={"department": "Install"})
            assert response.status_code == 403, response.text

    assert (await _one(api, Fab, 16001)).redo_department == 1
    assert await api.rows(AuditTrail) == []


async def test_redo_cost_edit_is_audited_too(api):
    api.as_user(SUPER_ADMIN)
    response = api.client.patch(REDO_URL.format(16001), json={"cost_per_sqft": 120})

    assert response.status_code == 200, response.text
    audit = (await api.rows(AuditTrail))[0]
    assert audit.changed_fields == ["cost_per_sqft"]
    assert audit.old_values == {"cost_per_sqft": 100.0}
    assert audit.new_values == {"cost_per_sqft": 120.0}


async def test_redo_patch_still_refuses_a_fab_that_is_not_a_redo(api):
    assert api.client.patch(REDO_URL.format(16002), json={"reason": "x"}).status_code == 400
    assert api.client.patch(REDO_URL.format(99999), json={"reason": "x"}).status_code == 404
