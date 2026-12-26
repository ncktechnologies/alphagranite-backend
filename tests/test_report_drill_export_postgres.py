"""Exporting or sorting a list opened from a report figure keeps to the figure (M1 lists with M2 drill-down).

Needs FAB_LIST_TEST_DATABASE_URL, as tests/test_report_drill_postgres.py does.
"""
import csv
import io

from tests.test_report_drill_postgres import _get, api, pytestmark  # noqa: F401


async def _csv_rows(api, path, **params):
    response = await api.get(path, params={"format": "csv", **params})
    assert response.status_code == 200, response.text
    return list(csv.reader(io.StringIO(response.text.lstrip("\ufeff"))))[1:]


async def test_all_pages_export_of_a_drilled_list_holds_the_figure(api):  # noqa: F811
    report = await _get(api, "/reports/owner/redo-analysis")
    key = report["summary_drills"]["total_fabs"]["filters"]["drill"]
    fabs = await _get(api, "/fabs", drill=key, limit=1)
    jobs = await _get(api, "/jobs", drill=key, limit=1)
    assert fabs["total"] > 1 and jobs["total"] > 1
    assert (await _get(api, "/fabs", limit=1))["total"] > fabs["total"]
    assert (await _get(api, "/jobs", limit=1))["total"] > jobs["total"]

    assert len(await _csv_rows(api, "/fabs", drill=key, scope="all")) == fabs["total"]
    assert len(await _csv_rows(api, "/jobs", drill=key, scope="all")) == jobs["total"]


async def test_a_drilled_list_can_be_sorted(api):  # noqa: F811
    report = await _get(api, "/reports/owner/redo-analysis")
    key = report["summary_drills"]["total_fabs"]["filters"]["drill"]
    ids = [row["id"] for row in (await _get(api, "/fabs", drill=key, sort_by="fab_id", sort_dir="asc", limit=1000))["data"]]
    assert ids and ids == sorted(ids)
