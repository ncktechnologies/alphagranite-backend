"""SOW M1 T1/T2 for the Employees table: the server sorts the whole list and exports every row."""
import csv
import io
import uuid

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel

import src.app.database.model_registry  # noqa: F401
from src.app.database.department import Department
from src.app.database.role import Role
from src.app.database.status import Status
from src.app.database.user import User
from src.app.routers import employee as employee_router
from src.app.service.employee import EmployeeService
from src.app.service.employee_list_export import EMPLOYEE_EXPORT_COLUMNS, EMPLOYEE_EXPORT_DEFAULT_COLUMNS
from src.app.utils.csv_export import resolve_export_columns

pytestmark = pytest.mark.asyncio

ACTIVE, INACTIVE = 1, 2
SALES, SHOP = 1, 2
# id, first, last, department, status, phone, hcp id
PEOPLE = [
    (1, "carla", "Stone", SHOP, ACTIVE, "555-0101", "HCP-3"),
    (2, "Adam", "Young", SALES, ACTIVE, None, None),
    (3, "Bea", "Adams", SHOP, INACTIVE, "555-0103", "hcp-1"),
    (4, "adam", "Brown", SALES, ACTIVE, "555-0104", "HCP-2"),
    (5, "Dan", "Marble", SHOP, ACTIVE, None, None),
]
ROLES = {7: "sales", 8: "Installer"}
ROLE_OF = {1: 7, 2: 8, 3: 7}  # the others have no role


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda sync: SQLModel.metadata.create_all(sync, tables=[User.__table__, Department.__table__, Role.__table__, Status.__table__])
        )
        for value_id, name in [(ACTIVE, "Active"), (INACTIVE, "Inactive")]:
            await conn.execute(Status.__table__.insert(), {"value_id": value_id, "name": name, "slug": name.lower()})
        for dept_id, name in [(SALES, "Sales"), (SHOP, "shop")]:
            await conn.execute(Department.__table__.insert(), {"id": dept_id, "name": name, "status": ACTIVE})
        for role_id, name in ROLES.items():
            await conn.execute(Role.__table__.insert(), {"id": role_id, "name": name, "status": ACTIVE})
        for user_id, first, last, department, status, phone, hcp in PEOPLE:
            await conn.execute(User.__table__.insert(), {
                "id": user_id, "first_name": first, "last_name": last, "username": f"user{user_id}",
                "email": f"{first.lower()}.{last.lower()}@example.test", "password": "x", "employee_id": uuid.uuid4(),
                "department": department, "status": status, "phone": phone, "hcp_employee_id": hcp,
                "role_id": ROLE_OF.get(user_id),
            })
    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with sessions() as session:
        yield session
    await engine.dispose()


async def _ids(db, **params) -> list[int]:
    result = await EmployeeService.get_employees(db, skip=0, limit=100, **params)
    return [row["id"] for row in result["data"]]


async def test_table_columns_sort_by_what_they_show(db):
    # EMPLOYEE NAME: first then last name, case ignored (Adam Young sorted before adam Brown by raw text).
    assert await _ids(db, sort_by="name", sort_order="asc") == [4, 2, 3, 1, 5]
    assert await _ids(db, sort_by="name", sort_order="desc") == [5, 1, 3, 2, 4]
    # DEPARTMENT and STATUS by their names, not their ids; employee id breaks ties.
    assert await _ids(db, sort_by="department_name", sort_order="asc") == [2, 4, 1, 3, 5]
    assert await _ids(db, sort_by="status_name", sort_order="desc") == [3, 1, 2, 4, 5]
    # ROLE by name; no role sorts last in both directions.
    assert await _ids(db, sort_by="role_name", sort_order="asc") == [2, 1, 3, 4, 5]
    assert await _ids(db, sort_by="role_name", sort_order="desc") == [1, 3, 2, 4, 5]
    # No HCP id sorts last in both directions.
    assert await _ids(db, sort_by="hcp_employee_id", sort_order="asc") == [3, 4, 1, 2, 5]
    assert await _ids(db, sort_by="hcp_employee_id", sort_order="desc") == [1, 4, 3, 2, 5]


async def test_the_sort_runs_over_every_page(db):
    pages = []
    for skip in range(0, 5, 2):
        result = await EmployeeService.get_employees(db, skip=skip, limit=2, sort_by="name", sort_order="asc")
        pages += [row["id"] for row in result["data"]]
        assert result["total"] == 5
    assert pages == [4, 2, 3, 1, 5]


async def test_existing_sort_fields_still_work_and_an_unknown_one_falls_back_to_id(db):
    assert await _ids(db, sort_by="email", sort_order="asc") == [4, 2, 3, 1, 5]
    assert await _ids(db, sort_by="id", sort_order="desc") == [5, 4, 3, 2, 1]
    assert await _ids(db, sort_by="nonsense", sort_order="asc") == [1, 2, 3, 4, 5]


def _cells(row: dict, columns=None) -> list[str]:
    resolved, skipped = resolve_export_columns(EMPLOYEE_EXPORT_COLUMNS, EMPLOYEE_EXPORT_DEFAULT_COLUMNS, columns, None)
    assert skipped == []
    return [value(row) for _, value in resolved]


def test_export_cells_read_as_the_table_shows_them():
    resolved, _ = resolve_export_columns(EMPLOYEE_EXPORT_COLUMNS, EMPLOYEE_EXPORT_DEFAULT_COLUMNS, None, None)
    assert [label for label, _ in resolved] == ["HCP EMPLOYEE ID", "EMPLOYEE NAME", "EMAIL", "DEPARTMENT", "PHONE NO", "ROLE", "STATUS"]
    row = {"hcp_employee_id": "HCP-3", "first_name": "Carla", "last_name": "Stone", "email": "carla@example.test",
           "department_name": "Shop", "phone": "555-0101", "status_name": "Active"}
    # An employee without a role: the table shows a dash.
    assert _cells(row) == ["HCP-3", "Carla Stone", "carla@example.test", "Shop", "555-0101", "-", "Active"]
    assert _cells({"first_name": "Dan", "last_name": "Marble"}, "hcp_employee_id,email,department,phone,status") == ["", "", "-", "-", "-"]


async def _call(db, **overrides):
    params = dict(skip=0, limit=2, search=None, department_id=None, status_id=None, role_id=None, email=None, phone=None,
                  sort_by="first_name", sort_order="asc", export_format=None, scope=None, columns=None, headers=None,
                  current_user=object(), db=db)
    params.update(overrides)
    return await employee_router.get_employees(**params)


async def _csv(response) -> list[list[str]]:
    text = "".join([chunk async for chunk in response.body_iterator])
    return list(csv.reader(io.StringIO(text.lstrip("\ufeff"))))


async def test_all_pages_export_has_every_filtered_employee_in_the_sort_order(db):
    response = await _call(db, export_format="csv", scope="all", sort_by="name", sort_order="asc",
                           columns="name,department,phone,role,status", headers='["EMPLOYEE NAME","DEPARTMENT","PHONE NO","ROLE","STATUS"]')
    assert 'filename="employees.csv"' in response.headers["content-disposition"]
    assert response.headers["x-export-row-count"] == "5"
    assert await _csv(response) == [
        ["EMPLOYEE NAME", "DEPARTMENT", "PHONE NO", "ROLE", "STATUS"],
        ["adam Brown", "Sales", "555-0104", "-", "Active"],
        ["Adam Young", "Sales", "-", "Installer", "Active"],
        ["Bea Adams", "shop", "555-0103", "sales", "Inactive"],
        ["carla Stone", "shop", "555-0101", "sales", "Active"],
        ["Dan Marble", "shop", "-", "-", "Active"],
    ]
    filtered = await _call(db, export_format="csv", scope="all", department_id=SHOP, status_id=ACTIVE, columns="name", sort_by="name")
    assert await _csv(filtered) == [["EMPLOYEE NAME"], ["carla Stone"], ["Dan Marble"]]
    searched = await _call(db, export_format="csv", scope="all", search="adam", columns="name", sort_by="name")
    assert [row[0] for row in (await _csv(searched))[1:]] == ["adam Brown", "Adam Young", "Bea Adams"]


async def test_page_export_and_refusals(db):
    page = await _call(db, skip=2, limit=2, export_format="csv", sort_by="name", columns="name,nope")
    assert page.headers["x-export-skipped-columns"] == "nope"
    assert await _csv(page) == [["EMPLOYEE NAME"], ["Bea Adams"], ["carla Stone"]]
    for bad in ({"export_format": "xlsx"}, {"export_format": "csv", "scope": "everything"}):
        with pytest.raises(HTTPException) as refused:
            await _call(db, **bad)
        assert refused.value.status_code == 400


async def test_the_json_list_is_unchanged_without_export(db, monkeypatch):
    async def no_images(_db, employees):
        return employees

    monkeypatch.setattr(employee_router, "enrich_employees_with_profile_images", no_images)
    response = await _call(db)
    body = response if isinstance(response, dict) else response.model_dump() if hasattr(response, "model_dump") else None
    if body is None:
        import json
        body = json.loads(response.body)
    assert body["data"]["total"] == 5 and body["data"]["per_page"] == 2
    # first_name ascending as the database compares it (capitals first here), as before
    assert [row["first_name"] for row in body["data"]["data"]] == ["Adam", "Bea"]
