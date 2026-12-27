"""Drill keys: how a report figure is noted, addressed and read back (no database needed)."""
from datetime import date, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from src.app.routers import fab_time_reports, reports  # noqa: F401  (register their reports)
from src.app.service import report_drill
from src.app.service.report_drill import ReportFigures, open_figure, period_text, read_bool, register_report, without_drills


def _figures(**filters):
    figures = ReportFigures("made-up", **filters)
    figures.define("installs", "Installs", ("install", "installs"), "Counted once for each.")
    figures.define("empty", "Nothing")
    figures.add("installs", [7, 7, 9, None])
    return figures


def test_a_drill_counts_records_and_the_fabs_behind_them():
    drill = _figures().drill("installs")
    assert drill == {"list_key": "fabs", "filters": {"drill": "made-up?figure=installs"}, "count": 4, "fab_count": 2}
    assert _figures().drills(a="installs", b="empty", c="unknown") == {"a": drill, "b": None, "c": None}


@pytest.mark.asyncio
async def test_the_filters_come_back_from_the_key_as_they_went_in(monkeypatch):
    monkeypatch.setattr(report_drill, "_REPORTS", {})
    given = {"at": datetime(2026, 12, 1, 9, 30, tzinfo=ZoneInfo("America/Chicago")), "day": date(2026, 12, 1), "name": "O'Neil & Sons, 50% + 1", "hold": False, "top": 5}
    received = {}

    async def build(db, **params):
        received.update(params)
        return _figures(**params)

    register_report("made-up", title="Made up", build=build, params={"at": datetime.fromisoformat, "day": date.fromisoformat, "name": str, "hold": read_bool, "top": int})
    report, _figures_again, figure = await open_figure(None, _figures(**given, stage=None).key("installs"), SimpleNamespace())
    assert (report.title, received, figure.count) == ("Made up", given, 4)


def test_exports_do_not_carry_drill_keys():
    report = {"summary": {"n": 1}, "summary_drills": {"n": 1}, "rows": [{"a": 1, "drills": {"a": None}, "drill": {"list_key": "fabs"}}]}
    assert without_drills(report) == {"summary": {"n": 1}, "rows": [{"a": 1, "drill": {"list_key": "fabs"}}]}


def test_period_text():
    first, last = date(2026, 12, 1), date(2026, 12, 31)
    assert period_text(first, last) == "Dec 1, 2026 to Dec 31, 2026"
    assert (period_text(first, first), period_text(first, None), period_text(None, last), period_text(None, None)) == (
        "Dec 1, 2026", "From Dec 1, 2026", "Until Dec 31, 2026", "All dates")


def test_every_report_with_figures_can_be_opened_again():
    assert set(report_drill._REPORTS) == {
        "redo-analysis", "shop-status", "install-performance", "weekly-trends", "service-level", "time-in-stage", "sla-delays"}
    assert report_drill._REPORTS["time-in-stage"].permission == "time_in_stage"
    assert report_drill._REPORTS["sla-delays"].permission == "sla_delays"


def test_every_drill_needs_the_permission_of_its_report():
    assert report_drill._REPORTS["redo-analysis"].permission == "redo_analysis"
    assert [name for name, report in report_drill._REPORTS.items() if not report.permission] == []
