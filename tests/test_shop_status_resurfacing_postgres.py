"""Shop Status and the shop's Resurfacing Status: date filter, sort, pages and "All pages" export (SOW M1).

Needs a throwaway Postgres (FAB_LIST_TEST_DATABASE_URL), like the other list tests.
"""
import csv
import io
import json
from datetime import date, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlmodel import SQLModel

from src.app.database.fab import Fab
from src.app.routers import reports
from src.app.utils.helpers import APP_TIMEZONE_NAME
from tests.test_fab_list_export_postgres import DATABASE_URL
from tests.test_shop_planning_export_postgres import ACTIVE, ANNA, FAB_COUNT, NOW, _plan, api  # noqa: F401

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not DATABASE_URL, reason="needs FAB_LIST_TEST_DATABASE_URL (a throwaway Postgres database)"),
]

SHOP_STATUS = {"current_stage": "shop", "group_by": "shop_est_completion_date"}


def _rows(response) -> list[list[str]]:
    assert response.status_code == 200, response.text
    assert "x-export-skipped-columns" not in response.headers
    rows = list(csv.reader(io.StringIO(response.text.lstrip("\ufeff"))))
    assert int(response.headers["x-export-row-count"]) == len(rows) - 1
    return rows


async def _pages(client, path: str, page_size: int = 10, **params) -> tuple[list[dict], int]:
    fabs, total = [], None
    while total is None or len(fabs) < total:
        response = await client.get(f"/api/v1{path}", params={**params, "skip": len(fabs), "limit": page_size})
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        total = data["total"]
        if not data["data"]:
            break
        fabs += data["data"]
    assert len(fabs) == total == len({fab["id"] for fab in fabs})
    return fabs, total


async def _export(client, path: str, **params) -> list[list[str]]:
    return _rows(await client.get(f"/api/v1{path}", params={**params, "format": "csv", "scope": "all"}))


# ---- Shop Status ----

@pytest.mark.parametrize("sort", [
    {},
    {"sort_by": "total_sq_ft", "sort_dir": "desc"},
    {"sort_by": "job_no"},
    {"sort_by": "on_hold_first"},
    {"sort_by": "shop_est_completion_date", "sort_dir": "desc"},
])
async def test_shop_status_keeps_each_day_together_across_pages_and_the_export_follows(api, sort):  # noqa: F811
    fabs, _ = await _pages(api, "/fabs", **SHOP_STATUS, **sort)
    days = [fab["shop_est_completion_date"] for fab in fabs]
    dated = [day for day in days if day]
    assert 5 < len(dated) < FAB_COUNT
    assert dated == sorted(dated, reverse=sort.get("sort_by") == "shop_est_completion_date")
    assert not any(days[len(dated):])  # FABs without a date come last, whichever way the days run
    if sort.get("sort_by") == "total_sq_ft":
        undated = [fab["total_sqft"] for fab in fabs[len(dated):]]
        assert undated == sorted(undated, reverse=True)

    rows = await _export(api, "/fabs", **SHOP_STATUS, **sort, list="shop_status")
    expected = []
    for fab in fabs:
        expected.append(str(fab["id"]))
        expected += [""] * len(fab["plans"])  # a FAB's plans follow it
    assert [row[0] for row in rows[1:]] == expected


async def test_shop_status_without_group_by_keeps_the_shops_own_order(api):  # noqa: F811
    fabs, _ = await _pages(api, "/fabs", current_stage="shop")
    office_dates = [fab["shop_date_schedule"] for fab in fabs if fab["shop_date_schedule"]]
    assert office_dates == sorted(office_dates)


async def test_shop_status_date_filter_covers_the_whole_list_its_total_and_the_export(api):  # noqa: F811
    everything, _ = await _pages(api, "/fabs", **SHOP_STATUS)
    start, end = "2026-02-10", "2026-03-10"
    expected = [fab["id"] for fab in everything if start <= (fab["shop_est_completion_date"] or "") <= end]
    dates = {"shop_est_start": start, "shop_est_end": end}
    fabs, total = await _pages(api, "/fabs", **SHOP_STATUS, **dates)
    assert [fab["id"] for fab in fabs] == expected and 3 < total < len(everything)
    # the totals of the stage follow the same filter
    totals = (await api.get("/api/v1/fabs", params={**SHOP_STATUS, **dates})).json()["data"]["stage_totals"]
    assert totals["total_sqft"] == pytest.approx(sum(fab["total_sqft"] for fab in fabs))
    rows = await _export(api, "/fabs", **SHOP_STATUS, **dates, list="shop_status")
    assert [int(row[0]) for row in rows[1:] if row[0]] == expected


async def test_shop_status_cells_read_as_the_table_shows_them(api):  # noqa: F811
    rows = await _export(api, "/fabs", **SHOP_STATUS, list="shop_status", search="4", type="fab_id")
    header, fab, first, second = rows
    cell = lambda row, title: row[header.index(title)]  # noqa: E731
    assert cell(fab, "EST. COMPLETION DATE") == "02/09/2026"
    assert cell(fab, "TOTAL SQ FT") == "148.25"
    assert cell(fab, "CUT SAW") == "148.25 SF (50.00%)"
    assert cell(fab, "HANDWORK") == "148.3 SF (0.0%)"
    assert cell(fab, "% COMPLETE") == "25.00%"
    assert cell(fab, "FAB TYPE") == "standard"
    # its plans, in sequence
    assert cell(first, "EST. COMPLETION DATE") == "CUT - WJ \u00b7 Saw 1 \u00b7 Anna Shop"
    assert cell(first, "CUT DATE SCHEDULED") == "01/12/2026"
    assert cell(first, "FAB INFO") == "Estimated hrs: 2.5h"
    assert cell(first, "CUT SAW") == "" and cell(first, "CUT WJ").endswith("(0.00%)")
    assert cell(second, "CUT SAW") == "148.25 SF (50.00%)" and cell(second, "% COMPLETE") == "50.0%"


async def test_shop_status_page_export_and_refusals(api):  # noqa: F811
    params = {**SHOP_STATUS, "format": "csv", "list": "shop_status", "limit": 5}
    rows = _rows(await api.get("/api/v1/fabs", params=params))
    assert sum(1 for row in rows[1:] if row[0]) == 5
    refused = await api.get("/api/v1/fabs", params={"current_stage": "shop", "group_by": "revenue"})
    assert refused.status_code == 400 and "group_by" in refused.json()["detail"]


async def test_shop_status_report_lists_its_stages(api):  # noqa: F811
    engine = create_async_engine(DATABASE_URL)
    async with AsyncSession(engine) as session:
        response = await reports.get_owner_shop_status_report(start_date=None, end_date=None, db=session, current_user=object())
    await engine.dispose()
    report = json.loads(response.body)["data"]
    assert len(report["stage_status"]) == report["summary"]["stage_count"] > 1
    assert all(stage["fab_count"] > 0 for stage in report["stage_status"])


# ---- Resurfacing Status ----

RESURFACE_FABS = range(201, 226)


def _resurface_plans(fab_id: int) -> list[dict]:
    """No resurfacing plan, one, one without a date, or two on different days."""
    day = datetime(2026, 4, 1, 23, 30) + timedelta(days=fab_id - 200)
    base = fab_id * 10
    return [
        [],
        [_plan(base, fab_id, 5, 1, day)],
        [_plan(base, fab_id, 5, 1, None)],
        [_plan(base, fab_id, 5, 1, day), _plan(base + 1, fab_id, 5, 2, day + timedelta(days=30)), _plan(base + 2, fab_id, 7, 3, day)],
    ][fab_id % 4]


@pytest_asyncio.fixture
async def resurfacing(api):  # noqa: F811
    engine = create_async_engine(DATABASE_URL, connect_args={"server_settings": {"timezone": APP_TIMEZONE_NAME}})
    tables = SQLModel.metadata.tables
    async with engine.begin() as conn:
        await conn.execute(text("SET session_replication_role = replica"))
        await conn.execute(tables["planning_sections"].insert(), {
            "id": 5, "plan_name": "RESURFACING", "is_active": True, "status_id": ACTIVE, "created_at": NOW, "created_by": ANNA,
        })
        await conn.execute(Fab.__table__.insert(), [{
            "id": fab_id, "job_id": fab_id % 9 + 1, "fab_type": "Resurface", "sales_person_id": ANNA, "stone_type_id": 1,
            "stone_color_id": 1, "stone_thickness_id": 1, "edge_id": 1, "input_area": "Bar", "total_sqft": float(fab_id % 7),
            "no_of_pieces": fab_id % 5, "status_id": ACTIVE, "current_stage": "shop", "created_by": ANNA, "created_at": NOW,
            "updated_at": NOW, "shop_date_schedule": NOW + timedelta(days=fab_id % 6),
            "shop_est_completion_date": datetime(2026, 6, 1) if fab_id % 8 == 1 else None,
        } for fab_id in RESURFACE_FABS])
        await conn.execute(tables["shop_cut_plans"].insert(), [p for fab_id in RESURFACE_FABS for p in _resurface_plans(fab_id)])
        await conn.execute(tables["fab_notes"].insert(), {
            "fab_id": 201, "stage": "resurfacing", "note": "Polish only", "created_by": ANNA, "created_at": NOW,
        })
        await conn.execute(text("UPDATE fabs SET shop_date_schedule = NULL WHERE id < 200"))  # only the FABs above are listed
    await engine.dispose()
    return api


PATH = "/resurface-schedule"


async def test_resurfacing_list_is_unchanged_without_the_new_parameters(resurfacing):
    fabs, total = await _pages(resurfacing, PATH)
    assert total == len(RESURFACE_FABS)
    keys = [(fab["shop_date_schedule"], -fab["id"]) for fab in fabs]
    assert keys == sorted(keys)


@pytest.mark.parametrize("sort", [
    {},
    *({"sort_by": column, "sort_dir": direction} for direction in ("asc", "desc")
      for column in ("fab_id", "fab_type", "job_no", "total_sq_ft", "pieces", "shop_date_schedule", "shop_est_date", "plan_date")),
])
async def test_resurfacing_sort_covers_the_whole_list_and_the_export_follows_it(resurfacing, sort):
    fabs, _ = await _pages(resurfacing, PATH, **sort)
    rows = await _export(resurfacing, PATH, **sort)
    expected = []
    for fab in fabs:
        expected += [str(fab["id"])] * max(1, sum(plan["planning_section_id"] == 5 for plan in fab["plans"]))
    assert [row[4] for row in rows[1:]] == expected
    shown = {"shop_est_date": "shop_est_completion_date", "total_sq_ft": "total_sqft"}.get(sort.get("sort_by"))
    if shown:  # the server sorts by the value the table shows
        values = [fab[shown] for fab in fabs if fab[shown] is not None]
        assert values == sorted(values, reverse=sort["sort_dir"] == "desc") and len(values) > 5
        assert all(fab[shown] is None for fab in fabs[len(values):])


async def test_resurfacing_date_filter_uses_the_plan_dates(resurfacing):
    everything, _ = await _pages(resurfacing, PATH)
    start, end = date(2026, 4, 5), date(2026, 4, 20)

    def in_range(plan):
        day = (plan["scheduled_start_date"] or "")[:10]
        return plan["planning_section_id"] == 5 and start.isoformat() <= day <= end.isoformat()

    dates = {"plan_date_start": start.isoformat(), "plan_date_end": end.isoformat()}
    fabs, total = await _pages(resurfacing, PATH, **dates)
    assert [fab["id"] for fab in fabs] == [fab["id"] for fab in everything if any(map(in_range, fab["plans"]))]
    assert 3 < total < len(everything)
    # a FAB with a second plan outside the dates shows only the plan inside them
    rows = await _export(resurfacing, PATH, **dates)
    assert len(rows) - 1 == total
    assert all("04/05/2026" <= row[1] <= "04/20/2026" for row in rows[1:])


async def test_resurfacing_cells_fab_type_and_refusals(resurfacing):
    rows = await _export(resurfacing, PATH, search="201", type="fab_id")
    assert rows[0][:5] == ["SHOP EST COMPLETION DATE", "SHOP CUT DATE SCHEDULED", "OFFICE CUT DATE SCHEDULED", "FAB TYPE", "FAB ID"]
    assert rows[1] == ["06/01/2026", "04/02/2026", "01/08/2026", "Resurface", "201", "21004",
                       "Kitchen 4 - Bar - Quartz - Calacatta - Gold - 3cm - Eased", "1", "5.00", "Polish only (by Anna Shop)", "No notes"]
    none = (await resurfacing.get(f"/api/v1{PATH}", params={"fab_type": "standard"})).json()["data"]
    assert none["total"] == 0 and none["data"] == []
    page = _rows(await resurfacing.get(f"/api/v1{PATH}", params={"format": "csv", "limit": 1}))
    assert len({row[4] for row in page[1:]}) == 1
    refused = await resurfacing.get(f"/api/v1{PATH}", params={"sort_by": "revenue"})
    assert refused.status_code == 400 and "Cannot sort by" in refused.json()["detail"]


