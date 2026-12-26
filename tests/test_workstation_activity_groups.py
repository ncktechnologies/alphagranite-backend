"""M3-T2: the Shop Plan calendar's workstation filter lists machines under their shop activity.

A machine's shop activity is its planning section (work_stations.planning_section_id).
"""
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

import src.app.database.model_registry  # noqa: F401
from src.app.database.user import User
from src.app.database.work_station import WorkStation
from src.app.interface.generated_schemas import PlanningSection
from src.app.routers import workstation as workstation_router
from src.app.routers.fabs import ACCEPTED_PLAN_NAMES, HANDWORK_PLAN, SHOP_PLAN_RULES
from src.app.service.workstation_activity import SHOP_ACTIVITY_GROUPS, group_workstations_by_activity

AG_HEADINGS = ["All Cut - WJ", "All Cut - Saw", "All Edging", "All CNC", "All Miter", "All Handwork"]


def section(section_id, plan_name, is_active=True):
    return SimpleNamespace(id=section_id, plan_name=plan_name, is_active=is_active)


def station(station_id, name, planning_section_id=None, is_active=True):
    return SimpleNamespace(id=station_id, name=name, planning_section_id=planning_section_id, is_active=is_active)


def grouped(stations, sections):
    return group_workstations_by_activity(stations, {s.id: s for s in sections})


def summary(groups):
    return [(g["label"], [w["name"] for w in g["workstations"]]) for g in groups]


# ── Grouping rule ────────────────────────────────────────────────────────────

def test_headings_follow_ags_shop_activity_order_whatever_the_ids_are():
    # Section ids deliberately run against AG's order: the order comes from the activity, not the id.
    sections = [
        section(1, "HANDWORK"), section(2, "MITER"), section(3, "CNC"),
        section(4, "EDGING"), section(5, "CUT - SAW"), section(6, "CUT - WJ"),
    ]
    stations = [
        station(10, "Hand Bench", 1), station(11, "Miter Saw", 2), station(12, "CNC 1", 3),
        station(13, "Edger", 4), station(14, "Bridge Saw", 5), station(15, "Waterjet", 6),
    ]

    assert summary(grouped(stations, sections)) == [
        ("All Cut - WJ", ["Waterjet"]),
        ("All Cut - Saw", ["Bridge Saw"]),
        ("All Edging", ["Edger"]),
        ("All CNC", ["CNC 1"]),
        ("All Miter", ["Miter Saw"]),
        ("All Handwork", ["Hand Bench"]),
    ]


def test_ag_order_matches_the_shop_plan_rules():
    # One shop order across the app: the FAB "missing plans" check and this filter agree.
    assert [name for name, _label, _legacy in SHOP_ACTIVITY_GROUPS] == [
        *[activity for activity, _fields in SHOP_PLAN_RULES], HANDWORK_PLAN,
    ]
    assert [label for _name, label, _legacy in SHOP_ACTIVITY_GROUPS] == AG_HEADINGS
    for name, _label, legacy in SHOP_ACTIVITY_GROUPS:
        assert ACCEPTED_PLAN_NAMES.get(name, {name}) <= {name, *legacy}


def test_machines_in_a_group_are_listed_by_name_in_natural_order():
    sections = [section(1, "CNC")]
    stations = [station(1, "CNC 10", 1), station(2, "cnc 2", 1), station(3, "CNC 1", 1)]

    assert summary(grouped(stations, sections)) == [("All CNC", ["CNC 1", "cnc 2", "CNC 10"])]


def test_spelling_and_legacy_activity_names_land_under_the_same_heading():
    sections = [
        section(1, "cut-wj"), section(2, "WJ"), section(3, "Cut - Saw"), section(4, "CUT"),
        section(5, "Handwork/Touchup"),
    ]
    stations = [
        station(1, "WJ 2", 2), station(2, "WJ 1", 1), station(3, "Saw B", 4), station(4, "Saw A", 3),
        station(5, "Bench", 5),
    ]

    groups = grouped(stations, sections)

    assert summary(groups) == [
        ("All Cut - WJ", ["WJ 1", "WJ 2"]),
        ("All Cut - Saw", ["Saw A", "Saw B"]),
        ("All Handwork", ["Bench"]),
    ]
    assert groups[0]["activity_name"] == "CUT - WJ"
    assert groups[0]["planning_section_ids"] == [1, 2]


def test_other_shop_activities_come_after_ags_six_by_name():
    sections = [section(1, "RESURFACING"), section(2, "CNC"), section(3, "Polishing")]
    stations = [station(1, "Resurfacer", 1), station(2, "CNC 1", 2), station(3, "Polisher", 3)]

    groups = grouped(stations, sections)

    assert summary(groups) == [
        ("All CNC", ["CNC 1"]),
        ("All Polishing", ["Polisher"]),
        ("All RESURFACING", ["Resurfacer"]),
    ]
    assert groups[1]["activity_name"] == "Polishing"


def test_machines_without_a_shop_activity_go_under_other_at_the_end():
    sections = [section(1, "CNC")]
    stations = [
        station(1, "Forklift"),                 # never assigned
        station(2, "CNC 1", 1),
        station(3, "Old Saw", 99),              # points at a shop activity that no longer exists
    ]

    groups = grouped(stations, sections)

    assert summary(groups) == [("All CNC", ["CNC 1"]), ("Other", ["Forklift", "Old Saw"])]
    assert groups[-1]["key"] == "other"
    assert groups[-1]["activity_name"] is None
    assert groups[-1]["planning_section_ids"] == []


def test_activities_with_no_machines_are_left_out():
    sections = [section(1, "CNC"), section(2, "MITER"), section(3, "EDGING")]

    assert summary(grouped([station(1, "Miter Saw", 2)], sections)) == [("All Miter", ["Miter Saw"])]
    assert grouped([], sections) == []


def test_each_group_and_machine_carries_what_the_filter_needs():
    [group] = grouped([station(7, "CNC 1", 3)], [section(3, "CNC")])

    assert group == {
        "key": "activity-CNC",
        "label": "All CNC",
        "activity_name": "CNC",
        "planning_section_ids": [3],
        "workstations": [
            {"id": 7, "name": "CNC 1", "is_active": True, "planning_section_id": 3, "planning_section_name": "CNC"},
        ],
    }


def test_group_keys_are_unique_even_for_an_activity_called_other():
    groups = grouped([station(1, "A", 1), station(2, "B")], [section(1, "Other")])

    assert [g["key"] for g in groups] == ["activity-OTHER", "other"]
    assert [g["label"] for g in groups] == ["All Other", "Other"]


# ── GET /workstation/by-activity ─────────────────────────────────────────────

@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    return "JSON"


SECTIONS = [(1, "CNC"), (2, "CUT - WJ"), (3, "MITER")]
STATIONS = [
    # id, name, planning_section_id, is_active
    (1, "CNC 2", 1, True),
    (2, "CNC 1", 1, True),
    (3, "Waterjet", 2, True),
    (4, "Retired CNC", 1, False),
    (5, "Forklift", None, True),
    (6, "Old Miter Saw", 3, False),
]


@pytest_asyncio.fixture
async def engine():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda sync: [m.__table__.create(sync) for m in (User, PlanningSection, WorkStation)]
        )
        for section_id, plan_name in SECTIONS:
            await conn.execute(PlanningSection.__table__.insert(), {
                "id": section_id, "plan_name": plan_name, "is_active": True, "status_id": 1, "created_by": 1,
            })
        for station_id, name, planning_section_id, is_active in STATIONS:
            await conn.execute(WorkStation.__table__.insert(), {
                "id": station_id, "name": name, "planning_section_id": planning_section_id,
                "is_active": is_active, "attendance_required": False, "status_id": 1 if is_active else 2,
                "operator_ids": [], "created_by": 1,
            })
    yield engine
    await engine.dispose()


def _app(engine, user=None):
    app = FastAPI()
    app.include_router(workstation_router.router)

    async def _db():
        async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as session:
            yield session

    app.dependency_overrides[workstation_router.get_db] = _db
    if user is not None:
        app.dependency_overrides[workstation_router.get_current_user] = lambda: user
    return app


async def _get(app, **params):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return await client.get("/workstation/by-activity", params=params)


OPERATOR = SimpleNamespace(id=7, is_super_admin=False, role_id=None)


def test_by_activity_route_is_matched_before_the_workstation_id_route():
    paths = [r.path for r in workstation_router.router.routes if "GET" in r.methods]
    assert paths.index("/workstation/by-activity") < paths.index("/workstation/{ws_id}")


@pytest.mark.asyncio
async def test_api_returns_active_workstations_grouped_by_shop_activity(engine):
    resp = await _get(_app(engine, OPERATOR))

    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    data = body["data"]
    assert summary(data["groups"]) == [
        ("All Cut - WJ", ["Waterjet"]),
        ("All CNC", ["CNC 1", "CNC 2"]),
        ("Other", ["Forklift"]),
    ]
    assert data["total"] == 4
    assert data["groups"][1]["planning_section_ids"] == [1]
    assert data["groups"][1]["workstations"][0] == {
        "id": 2, "name": "CNC 1", "is_active": True, "planning_section_id": 1, "planning_section_name": "CNC",
    }


@pytest.mark.asyncio
async def test_api_can_include_switched_off_workstations(engine):
    resp = await _get(_app(engine, OPERATOR), include_inactive="true")

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert summary(data["groups"]) == [
        ("All Cut - WJ", ["Waterjet"]),
        ("All CNC", ["CNC 1", "CNC 2", "Retired CNC"]),
        ("All Miter", ["Old Miter Saw"]),
        ("Other", ["Forklift"]),
    ]
    assert data["total"] == 6
    retired = data["groups"][1]["workstations"][2]
    assert retired["is_active"] is False


@pytest.mark.asyncio
async def test_api_rejects_a_bad_include_inactive_value(engine):
    resp = await _get(_app(engine, OPERATOR), include_inactive="sometimes")

    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_api_needs_a_signed_in_user(engine):
    resp = await _get(_app(engine))

    assert resp.status_code in (401, 403)
