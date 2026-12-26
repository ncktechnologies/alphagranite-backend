"""M2 T2/T3/T5: GET /reports/time-in-stage and GET /reports/sla-delays."""
import csv
import io
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.app.database import get_db
from src.app.database.action_menu import ActionMenu
from src.app.database.fab import Fab
from src.app.database.permission import Permission
from src.app.database.role import Role
from src.app.database.role_permission import RolePermission
from src.app.database.service_level_setting import ServiceLevelSetting
from src.app.database.user_role import UserRole
from src.app.routers import auth, fab_time_reports
from src.app.service.fab_timeline import STAGES
from src.app.utils.helpers import to_app_tz
from tests.fab_timeline_support import FIXTURE_FAB_ID, NOW, fab_row, make_database, sla_setting

NOVEMBER = {"start_date": "2026-11-01", "end_date": "2026-11-30"}
ADMIN = SimpleNamespace(id=1, is_super_admin=True, role_id=None)
# User 2 has a role that can read Time in Stage and nothing else.
SHOP_USER = SimpleNamespace(id=2, is_super_admin=False, role_id=None)
NO_ROLE_USER = SimpleNamespace(id=3, is_super_admin=False, role_id=None)


def _simple_fab(fab_id, job_id, drafted, sct, **values):
    """Templating 0 days, pre-draft review 1 day, then drafting and SCT up to the given dates."""
    return fab_row(
        fab_id, job_id=job_id, current_stage="cut_list", final_programming_needed=False,
        created_at=datetime(2026, 11, 2, 8),
        template_completed_date=datetime(2026, 11, 2, 9),
        predraft_completed_date=datetime(2026, 11, 3, 9),
        draft_completed_date=drafted,
        sct_completed_date=sct,
        **values,
    )


def _extra(insert):
    insert(Fab, [
        # Job 21076 (Smith Homes): drafting took 6 working days.
        _simple_fab(9003, 1, datetime(2026, 11, 11, 9), datetime(2026, 11, 12, 9)),
        # Job 21077 (Smith Homes): everything in a day.
        _simple_fab(9004, 2, datetime(2026, 11, 4, 9), datetime(2026, 11, 5, 9)),
        # Job 21080 (Lake Builders): SCT took 10 working days.
        _simple_fab(9005, 3, datetime(2026, 11, 4, 9), datetime(2026, 11, 18, 9)),
        # Deleted: must not show anywhere.
        _simple_fab(9006, 3, datetime(2026, 11, 4, 9), datetime(2026, 11, 30, 9), status_id=3),
        # AG REDO has its own SLA rows: drafting 9 days (not applicable), SCT 10 days (target 20).
        _simple_fab(9007, 3, datetime(2026, 11, 16, 9), datetime(2026, 11, 30, 9), fab_type="AG REDO"),
        # Created in October, shop est. completion in November, still waiting in pre-draft review.
        fab_row(9008, job_id=2, current_stage="pre_draft_review", created_at=datetime(2026, 10, 1, 8),
                template_completed_date=datetime(2026, 10, 2, 9), shop_est_completion_date=datetime(2026, 11, 10)),
    ])
    insert(ServiceLevelSetting, [
        sla_setting("Pre-Draft Review", 2),
        sla_setting("Drafting", 2, at_risk_days=1),
        sla_setting("SCT", 3),
        sla_setting("Final Programming", 1),
        sla_setting("SCT", 20, fab_type="AG REDO"),
        sla_setting("Drafting", 1, fab_type="AG REDO", is_applicable=False),
        sla_setting("Some Other Stage", 1),
    ])
    insert(Role, [{"id": 5, "name": "Shop Manager", "status": 1}])
    insert(UserRole, [{"id": 1, "user_id": 2, "role_id": 5}])
    insert(ActionMenu, [{"id": 1, "name": "Time in Stage", "code": "time_in_stage"},
                        {"id": 2, "name": "SLA Delays", "code": "sla_delays"}])
    insert(Permission, [{"id": 1, "name": "read", "can_read": True, "can_create": False,
                         "can_update": False, "can_delete": False}])
    insert(RolePermission, [{"id": 1, "permission_id": 1, "role_id": 5, "action_menu_id": 1}])


@pytest_asyncio.fixture
async def app_client():
    engine, factory = await make_database(_extra)

    async def db_override():
        async with factory() as db:
            yield db

    app = FastAPI()
    app.include_router(fab_time_reports.router)
    app.dependency_overrides[get_db] = db_override
    current = {"user": ADMIN}
    app.dependency_overrides[auth.get_current_user] = lambda: current["user"]
    client = TestClient(app)
    client.as_user = lambda user: current.update(user=user)
    with patch.object(fab_time_reports, "app_now", lambda: to_app_tz(NOW)):
        yield client
    await engine.dispose()


def _get(client, path, **params):
    response = client.get(path, params=params)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _fab_ids(data):
    return sorted(row["fab_id"] for row in data["rows"])


# ---------------------------------------------------------------------------------------
# Time in stage
# ---------------------------------------------------------------------------------------

def test_time_in_stage_lists_one_row_per_fab_and_hides_deleted_fabs(app_client):
    data = _get(app_client, "/reports/time-in-stage", **NOVEMBER)
    assert _fab_ids(data) == [FIXTURE_FAB_ID, 9003, 9004, 9005, 9007]
    assert data["total"] == 5 and data["truncated"] is False
    assert "Monday to Friday" in data["day_rule"]
    row = next(r for r in data["rows"] if r["fab_id"] == 9003)
    assert (row["job_number"], row["account_name"]) == ("21076", "Smith Homes")
    assert (row["job_days"], row["shop_days"], row["total_days"]) == (8, None, 8)  # 0 + 1 + 6 + 1
    assert row["top_stages"][0] == {"stage": "drafting", "label": "Drafting", "side": "job", "days": 6}
    assert row["drill"] == {"list_key": "fabs", "filters": {"fab_id": 9003}}
    for r in data["rows"]:
        assert r["total_days"] == (r["job_days"] or 0) + (r["shop_days"] or 0)


def test_time_in_stage_names_each_stage_with_its_side_and_source(app_client):
    stages = _get(app_client, "/reports/time-in-stage", **NOVEMBER)["stages"]
    assert [stage["key"] for stage in stages] == [stage.key for stage in STAGES]
    assert {stage["label"] for stage in stages} >= {"SlabSmith", "SCT", "Final Programming", "Cut", "Fabrication"}
    assert all(stage["source"] for stage in stages)


@pytest.mark.parametrize("params, expected", [
    ({"account_id": 2}, [9005, 9007]),
    ({"job_id": 1}, [FIXTURE_FAB_ID, 9003]),
    ({"job_number": "2107"}, [FIXTURE_FAB_ID, 9003, 9004]),
    ({"fab_type": "ag redo"}, [9007]),
    ({"fab_id": 9004}, [9004]),
    ({"side": "shop"}, [FIXTURE_FAB_ID]),
    ({"stage": "cnc_programming"}, [FIXTURE_FAB_ID]),
    ({"stage": "sales_ct", "account_id": 1}, [FIXTURE_FAB_ID, 9003, 9004]),
])
def test_time_in_stage_filters(app_client, params, expected):
    assert _fab_ids(_get(app_client, "/reports/time-in-stage", **NOVEMBER, **params)) == expected


def test_date_range_applies_to_the_created_date_or_the_shop_completion_date(app_client):
    assert 9008 not in _fab_ids(_get(app_client, "/reports/time-in-stage", **NOVEMBER))
    october = _get(app_client, "/reports/time-in-stage", start_date="2026-10-01", end_date="2026-10-31")
    assert _fab_ids(october) == [9008]
    by_shop_date = _get(app_client, "/reports/time-in-stage", **NOVEMBER, date_basis="shop_completion")
    assert _fab_ids(by_shop_date) == [FIXTURE_FAB_ID, 9008]


def test_a_fab_waiting_in_a_stage_is_in_progress(app_client):
    row = _get(app_client, "/reports/time-in-stage", fab_id=9008)["rows"][0]
    assert (row["in_progress"], row["open_stage"], row["open_stage_label"]) == (True, "pre_draft_review", "Pre-draft review")
    # Fri 2 Oct to Tue 1 Dec: 20 October weekdays + 21 November weekdays + 1 December.
    assert row["stage_days"]["pre_draft_review"] == 42
    assert row["over_sla_stages"] == 1


def test_summary_and_series_are_aggregates_of_the_rows(app_client):
    data = _get(app_client, "/reports/time-in-stage", **NOVEMBER)
    rows, summary = data["rows"], data["summary"]
    job_days = [r["job_days"] for r in rows if r["job_days"] is not None]
    shop_days = [r["shop_days"] for r in rows if r["shop_days"] is not None]
    assert summary["fab_count"] == len(rows) == 5
    assert summary["total_job_days"] == sum(job_days) == 13 + 8 + 3 + 12 + 20
    assert summary["avg_job_days"] == round(sum(job_days) / len(job_days), 2)
    assert summary["total_shop_days"] == sum(shop_days) == 4
    assert summary["avg_shop_days"] == 4.0 and summary["fabs_with_shop_days"] == 1
    assert summary["total_days"] == sum(r["total_days"] for r in rows)
    assert summary["fabs_over_target"] == sum(1 for r in rows if r["over_sla_stages"]) == 3
    assert summary["total_on_hold_days"] == sum(r["on_hold_days"] for r in rows) == 2

    series = {point["stage"]: point for point in data["series"]["avg_days_by_stage"]}
    for stage_key, point in series.items():
        assert point["total_days"] == sum(r["stage_days"].get(stage_key) or 0 for r in rows)
    # The stages counted in a side's total add up to that side's average.
    job_avg = sum(p["avg_days"] for p in series.values() if p["side"] == "job" and p["in_total"])
    shop_avg = sum(p["avg_days"] for p in series.values() if p["side"] == "shop" and p["in_total"])
    assert job_avg == pytest.approx(summary["avg_job_days"], abs=0.03)
    assert shop_avg == pytest.approx(summary["avg_shop_days"], abs=0.03)


def test_limit_shortens_the_json_but_the_summary_and_csv_keep_every_row(app_client):
    data = _get(app_client, "/reports/time-in-stage", **NOVEMBER, limit=2)
    assert (len(data["rows"]), data["total"], data["truncated"]) == (2, 5, True)
    assert data["summary"]["fab_count"] == 5

    response = app_client.get("/reports/time-in-stage", params={**NOVEMBER, "limit": 2, "format": "csv"})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert "attachment" in response.headers["content-disposition"]
    lines = list(csv.reader(io.StringIO(response.text.lstrip("\ufeff"))))
    header, body = lines[0], lines[1:]
    assert header[:4] == ["FAB ID", "Job #", "Job name", "Account"]
    assert "Job side (working days)" in header and "SlabSmith (working days)" in header
    assert sorted(int(line[0]) for line in body) == [FIXTURE_FAB_ID, 9003, 9004, 9005, 9007]
    fixture_line = dict(zip(header, next(line for line in body if line[0] == str(FIXTURE_FAB_ID))))
    assert fixture_line["Job side (working days)"] == "13"
    assert fixture_line["Shop side (working days)"] == "4"
    assert fixture_line["Total (working days)"] == "17"
    assert fixture_line["SCT (working days)"] == "4"


@pytest.mark.parametrize("params, status", [
    ({"start_date": "2026-11-30", "end_date": "2026-11-01"}, 400),
    ({"stage": "polishing"}, 400),
    ({"side": "office"}, 422),
    ({"date_basis": "whenever"}, 422),
    ({"start_date": "not-a-date"}, 422),
    ({"limit": 0}, 422),
    ({"format": "pdf"}, 422),
])
def test_time_in_stage_rejects_bad_input(app_client, params, status):
    assert app_client.get("/reports/time-in-stage", params=params).status_code == status


def test_fab_timeline_is_404_for_an_unknown_or_deleted_fab(app_client):
    assert app_client.get("/reports/time-in-stage/fabs/123456").status_code == 404
    assert app_client.get("/reports/time-in-stage/fabs/9006").status_code == 404


def test_fab_timeline_shows_each_stage_against_its_sla(app_client):
    data = _get(app_client, f"/reports/time-in-stage/fabs/{FIXTURE_FAB_ID}")
    sla = {interval["stage"]: interval["sla"] for interval in data["intervals"]}
    assert sla["pre_draft_review"]["status"] == "on_track"
    assert sla["drafting"] == {"target_days": 2.0, "at_risk_days": 1.0, "status": "at_risk",
                               "status_label": "At risk", "delay_days": 1.0}
    assert (sla["sales_ct"]["status"], sla["sales_ct"]["delay_days"]) == ("over_sla", 1.0)
    assert sla["slab_smith"] is None and sla["cut"] is None  # no target set
    assert data["over_sla_stages"] == 2


def test_reports_need_their_own_read_permission(app_client):
    app_client.as_user(NO_ROLE_USER)
    assert app_client.get("/reports/time-in-stage", params=NOVEMBER).status_code == 403
    assert app_client.get("/reports/sla-delays", params=NOVEMBER).status_code == 403
    assert app_client.get(f"/reports/time-in-stage/fabs/{FIXTURE_FAB_ID}").status_code == 403

    app_client.as_user(SHOP_USER)  # may read Time in Stage only
    assert app_client.get("/reports/time-in-stage", params=NOVEMBER).status_code == 200
    assert app_client.get(f"/reports/time-in-stage/fabs/{FIXTURE_FAB_ID}").status_code == 200
    assert app_client.get("/reports/time-in-stage", params={**NOVEMBER, "format": "csv"}).status_code == 200
    denied = app_client.get("/reports/sla-delays", params=NOVEMBER)
    assert denied.status_code == 403
    assert "sla_delays" in denied.json()["detail"]


# ---------------------------------------------------------------------------------------
# SLA delays
# ---------------------------------------------------------------------------------------

def test_sla_delays_by_fab_lists_each_breached_stage_with_target_and_actual(app_client):
    data = _get(app_client, "/reports/sla-delays", level="fab", **NOVEMBER)
    got = [(r["fab_id"], r["stage"], r["target_days"], r["actual_days"], r["delay_days"]) for r in data["rows"]]
    assert got == [
        (9005, "sales_ct", 3.0, 10.0, 7.0),
        (9003, "drafting", 2.0, 6.0, 4.0),
        (FIXTURE_FAB_ID, "sales_ct", 3.0, 4.0, 1.0),
        (FIXTURE_FAB_ID, "final_programming", 1.0, 2.0, 1.0),
    ]
    assert all(r["status"] == "over_sla" for r in data["rows"])
    # At risk (fixture drafting: 3 days against 2 + 1) is not a breach; AG REDO's own SCT target
    # of 20 days keeps 9007 on time, and its drafting isn't checked at all.
    assert 9007 not in {r["fab_id"] for r in data["rows"]}
    assert data["rows"][0]["drill"] == {"list_key": "fabs", "filters": {"fab_id": 9005}}


def test_sla_summary_counts_checked_stages_and_fabs(app_client):
    summary = _get(app_client, "/reports/sla-delays", **NOVEMBER)["summary"]
    assert summary["stages_checked"] == 4 + 3 + 3 + 3 + 2
    assert summary["breached_stages"] == 4
    assert summary["at_risk_stages"] == 1
    assert summary["total_delay_days"] == 13.0
    assert (summary["fabs_measured"], summary["fabs_breached"], summary["fabs_on_time"]) == (5, 3, 2)
    assert summary["on_time_percent"] == 40.0
    assert (summary["worst_stage"], summary["worst_stage_delay_days"]) == ("sales_ct", 8.0)


def test_stages_with_no_sla_target_are_left_out_and_named(app_client):
    data = _get(app_client, "/reports/sla-delays", **NOVEMBER)
    assert {r["stage"] for r in data["rows"]} <= {"pre_draft_review", "drafting", "sales_ct", "final_programming"}
    assert data["stages_without_target"] == ["Templating", "SlabSmith", "Revisions", "CNC Programming", "Cut", "Fabrication"]


def test_job_and_account_roll_ups_equal_the_sum_of_their_children(app_client):
    fabs = _get(app_client, "/reports/sla-delays", level="fab", **NOVEMBER)["rows"]
    jobs = _get(app_client, "/reports/sla-delays", level="job", **NOVEMBER)["rows"]
    accounts = _get(app_client, "/reports/sla-delays", level="account", **NOVEMBER)["rows"]

    assert [(j["job_number"], j["fabs_breached"], j["breached_stages"], j["total_delay_days"], j["worst_stage"])
            for j in jobs] == [("21080", 1, 1, 7.0, "sales_ct"), ("21076", 2, 3, 6.0, "drafting")]
    assert [(a["account_name"], a["jobs_breached"], a["fabs_breached"], a["breached_stages"], a["total_delay_days"])
            for a in accounts] == [("Lake Builders", 1, 1, 1, 7.0), ("Smith Homes", 1, 2, 3, 6.0)]

    for job in jobs:
        children = [f for f in fabs if f["job_id"] == job["job_id"]]
        assert job["breached_stages"] == len(children)
        assert job["fabs_breached"] == len({f["fab_id"] for f in children})
        assert job["total_delay_days"] == sum(f["delay_days"] for f in children)
    for account in accounts:
        children = [j for j in jobs if j["account_id"] == account["account_id"]]
        assert account["jobs_breached"] == len(children)
        for figure in ("fabs_breached", "breached_stages", "total_delay_days"):
            assert account[figure] == sum(j[figure] for j in children), figure
    summary = _get(app_client, "/reports/sla-delays", **NOVEMBER)["summary"]
    for figure in ("fabs_breached", "breached_stages", "total_delay_days"):
        assert summary[figure] == sum(a[figure] for a in accounts), figure


def test_with_on_time_groups_every_figure_rolls_up(app_client):
    jobs = _get(app_client, "/reports/sla-delays", level="job", include_on_time=True, **NOVEMBER)["rows"]
    accounts = _get(app_client, "/reports/sla-delays", level="account", include_on_time=True, **NOVEMBER)["rows"]
    assert [j["job_number"] for j in jobs] == ["21080", "21076", "21077"]  # the on-time job comes last
    for account in accounts:
        children = [j for j in jobs if j["account_id"] == account["account_id"]]
        assert account["jobs_measured"] == len(children)
        for figure in ("fabs_measured", "fabs_breached", "stages_checked", "breached_stages", "total_delay_days"):
            assert account[figure] == sum(j[figure] for j in children), figure
    assert sum(a["fabs_measured"] for a in accounts) == 5


def test_drilling_from_an_account_to_its_jobs_to_their_fabs(app_client):
    account = _get(app_client, "/reports/sla-delays", level="account", **NOVEMBER)["rows"][1]
    jobs = _get(app_client, "/reports/sla-delays", level="job", account_id=account["account_id"], **NOVEMBER)["rows"]
    assert [j["job_number"] for j in jobs] == ["21076"]
    fabs = _get(app_client, "/reports/sla-delays", level="fab", job_id=jobs[0]["job_id"], **NOVEMBER)["rows"]
    assert len(fabs) == jobs[0]["breached_stages"] == account["breached_stages"] == 3
    assert sum(f["delay_days"] for f in fabs) == account["total_delay_days"]


def test_days_on_hold_can_be_left_out_of_the_comparison(app_client):
    counted = _get(app_client, "/reports/sla-delays", fab_id=FIXTURE_FAB_ID)["rows"]
    assert [(r["stage"], r["actual_days"], r["on_hold_days"]) for r in counted] == [
        ("sales_ct", 4.0, 2), ("final_programming", 2.0, 0),
    ]
    without_hold = _get(app_client, "/reports/sla-delays", fab_id=FIXTURE_FAB_ID, exclude_hold_days=True)["rows"]
    assert [r["stage"] for r in without_hold] == ["final_programming"]  # SCT: 4 - 2 on hold = 2, within 3


def test_sla_series_are_aggregates_of_the_same_checks(app_client):
    data = _get(app_client, "/reports/sla-delays", **NOVEMBER)
    by_stage = {point["stage"]: point for point in data["series"]["breaches_by_stage"]}
    assert {key: (p["stages_checked"], p["breaches"], p["total_delay_days"]) for key, p in by_stage.items()} == {
        "pre_draft_review": (5, 0, 0.0),
        "drafting": (4, 1, 4.0),
        "sales_ct": (5, 2, 8.0),
        "final_programming": (1, 1, 1.0),
    }
    assert sum(p["breaches"] for p in by_stage.values()) == data["summary"]["breached_stages"] == len(data["rows"])
    weeks = data["series"]["on_time_by_week"]
    assert [w["week_start"] for w in weeks] == ["2026-11-02", "2026-11-09", "2026-11-16", "2026-11-30"]
    assert sum(w["stages_checked"] for w in weeks) == data["summary"]["stages_checked"]
    assert sum(w["stages_checked"] - w["stages_on_time"] for w in weeks) == data["summary"]["breached_stages"]
    assert weeks[1] == {"week_start": "2026-11-09", "stages_checked": 4, "stages_on_time": 2, "on_time_percent": 50.0}


def test_sla_stage_and_side_filters(app_client):
    drafting = _get(app_client, "/reports/sla-delays", stage="drafting", **NOVEMBER)
    assert [(r["fab_id"], r["stage"]) for r in drafting["rows"]] == [(9003, "drafting")]
    assert drafting["summary"]["stages_checked"] == 4
    assert _get(app_client, "/reports/sla-delays", side="shop", **NOVEMBER)["rows"] == []


def test_sla_delays_csv_has_every_row(app_client):
    response = app_client.get("/reports/sla-delays", params={**NOVEMBER, "level": "job", "limit": 1, "format": "csv"})
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/csv")
    lines = list(csv.reader(io.StringIO(response.text.lstrip("\ufeff"))))
    assert lines[0][:3] == ["Job #", "Job name", "Account"]
    assert [line[0] for line in lines[1:]] == ["21080", "21076"]
    fab_csv = app_client.get("/reports/sla-delays", params={**NOVEMBER, "format": "csv"}).text
    fab_lines = list(csv.reader(io.StringIO(fab_csv.lstrip("\ufeff"))))
    assert len(fab_lines) == 1 + 4 and fab_lines[1][-1] == "No"


@pytest.mark.parametrize("params, status", [
    ({"level": "region"}, 422),
    ({"side": "install"}, 422),
    ({"stage": "nope"}, 400),
    ({"start_date": "2026-12-01", "end_date": "2026-11-01"}, 400),
    ({"account_id": 0}, 422),
])
def test_sla_delays_rejects_bad_input(app_client, params, status):
    assert app_client.get("/reports/sla-delays", params=params).status_code == status
