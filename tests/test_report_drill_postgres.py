"""SOW M2: every figure in a report opens a list whose count is the figure clicked.

The FAB list and the reports use Postgres-only SQL, so these tests run only when
FAB_LIST_TEST_DATABASE_URL points at a throwaway Postgres database, e.g.

    FAB_LIST_TEST_DATABASE_URL=postgresql+asyncpg://test@127.0.0.1:55432/scratch pytest tests/test_report_drill_postgres.py

Never point it at a real database: it creates the tables and empties all of them.
"""
import os
from collections import Counter
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from src.app.database import get_db
from src.app.middleware import jwt_auth
from src.app.routers import auth, fab_time_reports, fabs, jobs, report_drill, reports
from src.app.utils.helpers import app_now, app_today
from tests.report_drill_support import ADMIN, create_tables, seed

DATABASE_URL = os.getenv("FAB_LIST_TEST_DATABASE_URL")
pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not DATABASE_URL, reason="needs FAB_LIST_TEST_DATABASE_URL (a throwaway Postgres database)"),
]
_seeded = False


@pytest_asyncio.fixture
async def api():
    global _seeded
    settings = {"server_settings": {"timezone": "America/Chicago"}}
    engine = create_async_engine(DATABASE_URL, poolclass=NullPool, connect_args=settings)
    if not _seeded:
        async with engine.begin() as connection:
            await connection.run_sync(create_tables)
            await connection.execute(text("SET LOCAL session_replication_role = replica"))  # seed without every lookup table
            await connection.run_sync(seed, app_now())
        _seeded = True
    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def test_db():
        async with sessions() as session:
            yield session

    app = FastAPI()
    for module in (reports, report_drill, fab_time_reports, fabs, jobs):
        app.include_router(module.router)
    app.dependency_overrides[get_db] = test_db
    user = SimpleNamespace(id=ADMIN, is_super_admin=True, role_id=None)
    for current_user in (jwt_auth.get_current_user, auth.get_current_user):
        app.dependency_overrides[current_user] = lambda: user
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        client.user, client.sessions = user, sessions
        yield client
    await engine.dispose()


async def _get(api, path, expect=200, **params):
    response = await api.get(path, params={key: value for key, value in params.items() if value is not None})
    assert response.status_code == expect, response.text
    return response.json().get("data")


def _figures(report):
    """Every (where, figure shown, drill) in a report: rows, chart points and summary figures."""
    found = []

    def walk(node, path):
        if isinstance(node, dict):
            for source, drills in ((node, node.get("drills")), ({**node.get("summary", {}), **node.get("widgets", {})}, node.get("summary_drills"))):
                for name, drill in (drills or {}).items():
                    found.append((f"{path}.{name}", source.get(name), drill))
            for key, value in node.items():
                if key not in {"drills", "summary_drills"}:
                    walk(value, f"{path}.{key}")
        elif isinstance(node, list):
            for index, value in enumerate(node):
                walk(value, f"{path}[{index}]")

    walk(report, "")
    return found


# Figures that are a count of records; the others (sqft, hours, money, percent) open the records they come from.
COUNTS = {
    "total_fabs", "ag_redo_fabs_period", "redo_count", "total_number_of_fabs", "total_number_of_ag_redo_fabs", "fab_count", "stage_records",
    "stalled_over_14_days", "total_stalled_over_14_days", "moving", "stalled", "completed_installs", "total_completed_installs",
    "fabs_created", "installs_completed", "installs_not_completed", "total_completed", "open_backlog_count", "sla_breach_count",
    "total_active_fab_ids", "on_track_green", "at_risk_yellow", "overdue_red", "green", "yellow", "red", "total_wip", "count",
    "fabs_over_target", "fabs_measured", "fabs_breached", "breached_stages",
}


def _range(days=45):
    return {"start_date": (app_today() - timedelta(days=days)).isoformat(), "end_date": app_today().isoformat()}


REPORTS = {
    "redo month": ("/reports/owner/redo-analysis", lambda: {}),
    "redo range": ("/reports/owner/redo-analysis", lambda: {**_range(), "top_n": 50}),
    "redo year": ("/reports/owner/redo-analysis", lambda: {"year": app_today().year, "month": app_today().month}),
    "shop status": ("/reports/owner/shop-status", lambda: {}),
    "shop status range": ("/reports/owner/shop-status", lambda: _range(30)),
    "installs": ("/reports/owner/install-performance", lambda: _range()),
    "installs top 1": ("/reports/owner/install-performance", lambda: {**_range(), "top_n": 1}),
    "installs person": ("/reports/owner/install-performance", lambda: {**_range(), "installer_name": "Pat"}),
    "trends": ("/reports/owner/weekly-trends", lambda: {}),
    "trends range": ("/reports/owner/weekly-trends", lambda: {"from_date": _range()["start_date"], "to_date": _range()["end_date"]}),
    "service level": ("/reports/owner/service-level", lambda: {}),
    "service level created": ("/reports/owner/service-level", lambda: {**_range(30), "date_basis": "created", "sla_days": 5}),
    "service level late drafting": ("/reports/owner/service-level", lambda: {"stage": "Drafting", "status": "over_sla"}),
    "time in stage": ("/reports/time-in-stage", lambda: _range(60)),
    "time in stage, templating": ("/reports/time-in-stage", lambda: {"stage": "templating", "account_id": 1}),
    "sla delays": ("/reports/sla-delays", lambda: _range(60)),
    "sla delays by job": ("/reports/sla-delays", lambda: {"level": "job", "side": "job", "exclude_hold_days": True}),
}


@pytest.mark.parametrize("name", REPORTS)
async def test_every_figure_opens_a_list_with_the_same_count(api, name):
    path, params = REPORTS[name]
    figures = _figures(await _get(api, path, **params()))
    assert sum(1 for *_, drill in figures if drill) > 0
    opened = {}
    for where, shown, drill in figures:
        column = where.rsplit(".", 1)[1]
        if column in COUNTS and shown is not None:
            assert shown == (drill["count"] if drill else 0), where
        if drill is None:
            assert not shown, f"{where} shows {shown} but opens nothing"
            continue
        opened[drill["filters"]["drill"]] = (where, drill)

    for key, (where, drill) in opened.items():
        behind = await _get(api, "/reports/drill", drill=key, limit=500)
        assert behind["count"] == drill["count"], where
        assert behind["fab_count"] + behind["missing_fab_count"] == drill["fab_count"], where
        assert behind["fab_count"] == len(behind["rows"]) == len({row["fab_id"] for row in behind["rows"]}), where
        if not behind["missing_fab_count"]:  # the records of the FABs listed add up to the figure
            assert sum(row["records"] for row in behind["rows"]) + behind["without_fab_count"] == behind["count"], where
        if behind["count"] > drill["fab_count"] + behind["without_fab_count"]:
            assert behind["why"], where
        listed = await _get(api, "/fabs", drill=key, limit=1000)
        assert listed["total"] == behind["fab_count"], where
        assert {row["id"] for row in listed["data"]} == {row["fab_id"] for row in behind["rows"]}, where
        assert (await _get(api, "/jobs", drill=key, limit=1))["total"] == behind["job_count"], where


async def test_redo_analysis_summary_and_chart_are_aggregates_of_the_rows(api):
    data = await _get(api, "/reports/owner/redo-analysis", **_range(), top_n=50)
    summary, chart = data["summary"], data["series"]["redos_by_department"]
    assert summary["ag_redo_fabs_period"] > 5 and summary["total_fabs"] > 5
    months = data["redo_annual_summary"]
    assert sum(row["total_number_of_fabs"] for row in months) > 5 and sum(row["total_number_of_ag_redo_fabs"] for row in months) > 5
    for rows in (chart, data["top_accounts_with_redo"], data["top_jobs_with_redo"]):
        assert sum(row["redo_count"] for row in rows) == summary["ag_redo_fabs_period"]
    # The table by department leaves out redos with no department; the chart shows them.
    assert {row["department_id"]: row["redo_count"] for row in chart if row["department_id"]} == {
        row["department_id"]: row["redo_count"] for row in data["redo_by_department"]
    }
    assert any(row["label"] == "No department" for row in chart)
    assert sum(row["redo_total_cost"] for row in chart) == pytest.approx(summary["redo_total_cost"], abs=0.05)
    assert summary["redo_rate_percent"] == round(summary["redo_rate_revised_fabs"] / summary["redo_rate_created_fabs"] * 100, 2)


async def test_shop_status_summary_and_chart_are_aggregates_of_the_rows(api):
    data = await _get(api, "/reports/owner/shop-status")
    rows, summary, chart = data["stage_status"], data["summary"], data["series"]["fabs_by_stage"]
    records = sum(row["fab_count"] for row in rows)
    assert summary["stage_count"] == len(rows) == len(chart) > 5
    assert summary["total_stalled_over_14_days"] == sum(row["stalled_over_14_days"] for row in rows) > 0
    assert summary["avg_age_days"] == pytest.approx(sum(row["avg_age_days"] * row["fab_count"] for row in rows) / records, abs=0.02)
    assert summary["max_age_days"] == max(row["max_age_days"] for row in rows)
    assert [(point["stage"], point["moving"] + point["stalled"], point["stalled"]) for point in chart] == [
        (row["stage"], row["fab_count"], row["stalled_over_14_days"]) for row in rows
    ]
    assert data["summary_drills"]["stage_records"]["count"] == records > summary["total_fabs"]  # some are in two stages


async def test_install_performance_summary_and_chart_are_aggregates_of_the_rows(api):
    data = await _get(api, "/reports/owner/install-performance", **_range())
    rows, summary, chart = data["installer_breakdown"], data["summary"], data["series"]["sqft_by_installer"]
    assert len(rows) == 3
    for total, column in (("total_completed_installs", "completed_installs"), ("total_sqft_installed", "sqft_installed"),
                          ("total_work_hours", "work_hours"), ("total_labor_cost", "labor_cost")):
        assert summary[total] == pytest.approx(sum(row[column] for row in rows), abs=0.01) and summary[total] > 0
    assert [(point["label"], point["sqft_installed"]) for point in chart] == [(row["installer_name"], row["sqft_installed"]) for row in rows]
    top = await _get(api, "/reports/owner/install-performance", **_range(), top_n=1)
    assert top["summary"]["total_completed_installs"] == rows[0]["completed_installs"]
    nobody = await _get(api, "/reports/owner/install-performance", **_range(), installer_name="Nobody")
    assert (nobody["series"], nobody["summary_drills"]) == ({"sqft_by_installer": []}, {})


async def test_weekly_trends_summary_and_chart_are_aggregates_of_the_rows(api):
    data = await _get(api, "/reports/owner/weekly-trends")
    rows, chart = data["weekly_trends"], data["series"]["sqft_by_week"]
    assert len(rows) > 5
    for column, total in data["summary"].items():
        assert total == pytest.approx(sum(row[column] for row in rows), abs=0.05) and total > 0, column
    columns = ("week_start", "sqft_templated", "sqft_installed")
    assert [[point[column] for column in columns] for point in chart] == [[row[column] for column in columns] for row in rows]


async def test_service_level_summary_and_chart_are_aggregates_of_the_rows(api):
    data = await _get(api, "/reports/owner/service-level")
    summary, stages = {**data["widgets"], **data["summary"]}, data["stage_bottleneck_heat_map"]
    colors = Counter(row["risk_color"] for row in data["fab_status_rows"])
    assert (summary["on_track_green"], summary["at_risk_yellow"], summary["overdue_red"]) == (colors["green"], colors["yellow"], colors["red"])
    assert summary["open_backlog_count"] == len(data["fab_status_rows"]) == sum(row["count"] for row in data["aging_backlog"])
    assert summary["total_completed"] == len(data["completed_rows"])
    assert [[point[key] for key in ("stage", "green", "yellow", "red")] for point in data["series"]["fabs_by_stage"]] == [
        [row[key] for key in ("stage", "green", "yellow", "red")] for row in stages
    ]
    assert all(row["green"] + row["yellow"] + row["red"] == row["total_wip"] for row in stages)


async def test_archived_and_deleted_fabs_are_listed_only_behind_a_figure_that_counts_them(api):
    data = await _get(api, "/reports/owner/weekly-trends")
    key = data["summary_drills"]["installs_completed"]["filters"]["drill"]
    behind = await _get(api, "/reports/drill", drill=key, limit=500)
    removed = [row for row in behind["rows"] if row["removed"]]
    assert behind["removed_count"] == len(removed) > 0 and {row["removed"] for row in removed} <= {"archived", "deleted"}
    assert behind["missing_fab_count"] == 1  # the install of a FAB that no longer exists
    everything = await _get(api, "/fabs", limit=1000)
    assert not {row["fab_id"] for row in removed} & {row["id"] for row in everything["data"]}


async def test_other_filters_still_narrow_a_list_opened_from_a_figure(api):
    data = await _get(api, "/reports/owner/weekly-trends")
    key = data["summary_drills"]["fabs_created"]["filters"]["drill"]
    rows = (await _get(api, "/reports/drill", drill=key, limit=500))["rows"]
    redos = {row["fab_id"] for row in rows if row["fab_type"] == "AG Redo"}
    listed = await _get(api, "/fabs", drill=key, fab_type="AG Redo", limit=1000)
    assert {row["id"] for row in listed["data"]} == redos and 0 < len(redos) < len(rows)
    pages = [await _get(api, "/fabs", drill=key, skip=skip, limit=50) for skip in range(0, len(rows), 50)]
    assert Counter(row["id"] for page in pages for row in page["data"]) == Counter(row["fab_id"] for row in rows)


@pytest.mark.parametrize("key", [
    "", "nonsense", "redo-analysis", "redo-analysis?start_date=2026-12-01", "redo-analysis?figure=redos&start_date=tomorrow",
    "redo-analysis?figure=redos&password=1", "payroll?figure=all",
])
async def test_a_bad_link_is_refused(api, key):
    await _get(api, "/reports/drill", expect=400, drill=key)
    if key:
        await _get(api, "/fabs", expect=400, drill=key)
        await _get(api, "/jobs", expect=400, drill=key)


async def test_a_figure_that_is_empty_now_opens_an_empty_list(api):
    key = "redo-analysis?start_date=2001-01-01&end_date=2001-01-31&figure=department:1"
    assert (await _get(api, "/reports/drill", drill=key))["count"] == 0
    assert (await _get(api, "/fabs", drill=key))["total"] == 0
    assert (await _get(api, "/jobs", drill=key))["total"] == 0


async def test_a_link_needs_the_permission_of_its_report(api):
    api.user.is_super_admin = False
    api.user.id = 99  # no role
    for report in ("time-in-stage", "sla-delays"):
        await _get(api, "/reports/drill", expect=403, drill=f"{report}?figure=fabs")
        await _get(api, "/fabs", expect=403, drill=f"{report}?figure=fabs")
    # The other reports check no permission of their own.
    await _get(api, "/reports/drill", drill="shop-status?figure=fabs")


async def test_a_figure_larger_than_the_postgres_parameter_limit_opens(api):
    many = 40_000
    async with api.sessions() as db:
        await db.execute(text("SET LOCAL session_replication_role = replica"))
        await db.execute(text(
            "INSERT INTO fabs SELECT (jsonb_populate_record(f, jsonb_build_object('id', 200000 + n, 'created_at', '2019-05-01 12:00-05', 'status_id', 1))).* "
            f"FROM fabs f CROSS JOIN generate_series(1, {many}) n WHERE f.id = (SELECT min(id) FROM fabs)"
        ))
        await db.commit()
    try:
        key = "weekly-trends?start_at=2019-05-01T00:00:00-05:00&end_at=2019-05-02T00:00:00-05:00&figure=fabs"
        behind = await _get(api, "/reports/drill", drill=key, limit=1)
        assert (behind["count"], behind["fab_count"], len(behind["rows"])) == (many, many, 1)
        assert (await _get(api, "/fabs", drill=key, limit=25))["total"] == many
        assert (await _get(api, "/jobs", drill=key))["total"] == 1
    finally:
        async with api.sessions() as db:
            await db.execute(text("DELETE FROM fabs WHERE id > 200000"))
            await db.commit()
