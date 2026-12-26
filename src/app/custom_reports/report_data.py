"""Data sets that hold the figures of the current reports.

Each one calls the report's own function and hands the rows to the report builder, so a figure
here is the same figure the report shows, and stays so when the report changes. They follow the
report's own permission.
"""
import inspect
import json
from datetime import date, datetime, timedelta
from typing import Any, Optional

from fastapi.params import Param
from sqlalchemy import Boolean, Date, Float, Integer, Text, and_, bindparam, cast, column as sql_column, func, or_, select
from sqlalchemy.dialects.postgresql import JSONB

from src.app.custom_reports.catalog import (
    CHOICE, DATE, MONEY, NUMBER, PERCENT, TEXT, YES_NO, DataSet, ReportColumn, _index, fab_details, fab_kept_or_none,
    with_fab_columns,
)
from src.app.database.fab import Fab
from src.app.database.installer_job_timer_session import InstallerJobTimerSession
from src.app.database.installer_rate_history import InstallerRateHistory
from src.app.database.user import User
from src.app.interface.generated_schemas import InstallCompletion
from src.app.routers import completed_work_report, reports
from src.app.service import sla_delays
from src.app.service.fab_list_export import stage_label
from src.app.service.fab_timeline import SIDE_LABELS, STAGES, TimelineFilters, load_fab_timelines
from src.app.service.labor_cost_report_rows import INSTALLER_VARIANT_COMBINED, fabrication_metric_rows, installer_metric_rows
from src.app.utils.helpers import app_now, app_today

GROUP = "Figures of the current reports"
ROWS = "report_rows"  # the bound parameter that carries a loader's rows
_SQL_TYPES = {TEXT: Text, CHOICE: Text, NUMBER: Float, MONEY: Float, PERCENT: Float, DATE: Date, YES_NO: Boolean}


async def _report(function, db, user, **given) -> dict:
    """The data a report's endpoint answers with, using its defaults for everything not given."""
    values = {}
    for name, parameter in inspect.signature(function).parameters.items():
        default = parameter.default
        values[name] = given.get(name, default.default if isinstance(default, Param) else None)
    values.update({"db": db, "current_user": user})
    answer = await function(**values)
    if hasattr(answer, "body"):
        answer = json.loads(answer.body)
    return answer["data"]


def rows_parameter(rows: list[dict], fields: dict[str, Any]) -> str:
    """The rows as the JSON the query reads. Dates lose their time, the way the reports show them."""
    dates = {key for key, kind in fields.items() if kind is Date}

    def clean(key, value):
        if key in dates and value is not None:
            return value.date().isoformat() if isinstance(value, datetime) else str(value)[:10]
        return value

    return json.dumps([
        {"row_no": number, **{key: clean(key, row.get(key)) for key in fields if key != "row_no"}}
        for number, row in enumerate(rows, start=1)
    ], default=str)


def _figures(key: str, label: str, description: str, access: tuple[str, ...], loader, fields: list[tuple],
             default: tuple[str, ...], group: str, period: Optional[str] = None, first_look: Optional[dict] = None,
             fab: bool = True, max_days: int = 1100) -> DataSet:
    """``fields``: (key in the loader's rows, label, type[, options]). With ``fab`` the rows carry
    a ``fab_id`` and every FAB column can be added."""
    kinds = {"row_no": Integer, **({"fab_id": Integer} if fab else {})}
    kinds.update({name: _SQL_TYPES[kind] for name, _, kind, *_ in fields})
    rows = (
        func.jsonb_to_recordset(cast(bindparam(ROWS, type_=Text), JSONB))
        .table_valued(*[sql_column(name, kind) for name, kind in kinds.items()])
        .render_derived(name="figures", with_types=True)
    )
    own = [
        ReportColumn(name, text, kind, rows.c[name], group, plain_date=kind == DATE, **(options[0] if options else {}))
        for name, text, kind, *options in fields
    ]
    if fab:
        def source(statement):
            return fab_details(statement.select_from(rows).join(Fab, Fab.id == rows.c.fab_id, isouter=True))
    else:
        def source(statement):
            return statement.select_from(rows)

    async def load(db, user, first, last) -> str:
        return rows_parameter(await loader(db, user, first, last), kinds)

    return DataSet(
        key=key, label=label, description=description, group=GROUP, access=access, source=source, loader=load,
        row_id=rows.c.row_no, fab_id=Fab.id if fab else None, job_id=Fab.job_id if fab else None,
        conditions=(fab_kept_or_none(rows.c.fab_id),) if fab else (),
        columns=with_fab_columns(*own) if fab else _index(*own), default_columns=default, period=period, max_days=max_days,
        default_filters=({"column": period, "value": None, "value_to": None, **first_look},) if first_look else (),
    )


def _last(days: int) -> dict:
    return {"operator": "last_days", "value": days}


NO_TOTAL = {"total": False}
WEEK = _last(7)
MONTH = {"operator": "this_month"}


# ---------------------------------------------------------------- completion

async def _daily_completion(db, user, first, last):
    return (await _report(reports.get_owner_daily_completion_report, db, user, from_date=first, to_date=last))["rows"]


async def _completed_work(db, user, first, last):
    rows = []
    for key, department in completed_work_report.DEPARTMENTS.items():
        skip = 0
        while True:
            page = await _report(completed_work_report.completed_work_report, db, user, department=key,
                                 start_date=first, end_date=last, skip=skip, limit=5000)
            rows += [{**item, "department": department.label} for item in page["items"]]
            skip += 5000
            if skip >= page["total"]:
                break
    return rows


async def _install_completion(db, user, first, last):
    data = await _report(reports.get_owner_monthly_install_completion_report, db, user, year=last.year, month=last.month,
                         from_date=first, to_date=last)
    return data["rows"]


async def _cut_completion(db, user, first, last):
    data = await _report(reports.get_owner_monthly_cut_completion_report, db, user, year=last.year, month=last.month,
                         from_date=first, to_date=last)
    return data["rows"]


_COMPLETION_MONEY = [
    ("pieces", "Pieces", NUMBER), ("sq_ft", "Sq ft", NUMBER), ("revenue", "Revenue", MONEY),
    ("revenue_per_sq_ft", "Revenue per sq ft", MONEY, NO_TOTAL), ("cost_of_stone", "Cost of stone", MONEY),
    ("gp", "Gross profit", MONEY),
]
_COMPLETION_COLUMNS = (
    "fab_type", "fab_id", "job_number", "job_name", "account", "stone_type", "stone_color", "edge", "stone_thickness",
    "input_area", "pieces", "sq_ft", "revenue", "revenue_per_sq_ft", "cost_of_stone", "gp",
)


# ---------------------------------------------------------------- installers

async def _installer_days(db, user, first, last):
    """Install Performance by installer and day: completions on their completion date, hours on
    the day the timer started, and the hourly rate the report uses for the period."""
    start, end = reports._range_bounds(first, last)
    names = {
        row[0]: f"{(row[1] or '').strip()} {(row[2] or '').strip()}".strip() or f"User {row[0]}"
        for row in (await db.execute(select(User.id, User.first_name, User.last_name))).all()
    }
    rates: dict[int, float] = {}
    for installer, rate in (await db.execute(
        select(InstallerRateHistory.installer_id, InstallerRateHistory.hourly_rate)
        .where(
            InstallerRateHistory.is_active.is_(True), InstallerRateHistory.effective_from <= end,
            or_(InstallerRateHistory.effective_to.is_(None), InstallerRateHistory.effective_to >= start),
        )
        .order_by(InstallerRateHistory.installer_id, InstallerRateHistory.effective_from.desc())
    )).all():
        rates.setdefault(installer, reports._to_float(rate))

    days: dict[tuple, dict] = {}

    def day(installer, when) -> dict:
        return days.setdefault((installer, when.date()), {
            "work_date": when.date(), "installer": names.get(installer, f"User {installer}" if installer else "Unknown"),
            "completed_installs": 0, "sqft_installed": 0.0, "work_hours": 0.0, "pause_hours": 0.0,
            "hourly_rate": rates.get(installer, 0.0), "labor_cost": 0.0, "completion_date": None,
        })

    for installer, sqft, when in (await db.execute(
        select(InstallCompletion.installer_id, InstallCompletion.total_sqft_installed, InstallCompletion.completion_date)
        .where(and_(InstallCompletion.completion_date >= start, InstallCompletion.completion_date <= end))
    )).all():
        row = day(installer, when)
        row["completed_installs"] += 1
        row["sqft_installed"] += reports._to_float(sqft)
        row["completion_date"] = when.date()
    timer = InstallerJobTimerSession
    for installer, when, work, pause in (await db.execute(
        select(timer.installer_id, timer.session_start_at, timer.total_work_seconds, timer.total_pause_seconds)
        .where(and_(timer.session_start_at >= start, timer.session_start_at <= end))
    )).all():
        row = day(installer, when)
        row["work_hours"] += reports._to_float(work) / 3600
        row["pause_hours"] += reports._to_float(pause) / 3600
        row["labor_cost"] = row["work_hours"] * row["hourly_rate"]
    return list(days.values())


async def _site_work(db, user, first, last):
    data = await _report(reports.get_owner_installation_template_dashboard_report, db, user, from_date=first, to_date=last)
    rows = []
    for row in data["rows"]:
        finished = row["activity_date"] and date.fromisoformat(row["activity_date"][:10])
        rows.append({
            **row, "hours": row["total_work_seconds"] / 3600,
            # The report picks timers by their start; one stopped after the period still belongs to it.
            "worked_on": min(finished, last) if finished else last, "activity_date": finished,
        })
    return rows


# ---------------------------------------------------------------- redos and revisions

async def _redos(db, user, first, last):
    rows = (await _report(reports.get_ag_redo_report, db, user, from_date=first, to_date=last))["rows"]
    analysis = await _report(reports.get_owner_redo_analysis_report, db, user, start_date=first, end_date=last)
    costs = {row["fab_id"]: row for row in analysis["redo_total_cost_rows"]}
    return [
        {
            **row,
            "created": row["fab_created_date"],
            "redo_department": row["department"],
            "redo_person": row["person_name"],
            "redo_sqft": costs.get(row["fab_id"], {}).get("redo_total_sqft"),
            "redo_total_cost": costs.get(row["fab_id"], {}).get("redo_total_cost"),
            "page_total_cost": row["total_cost"],
        }
        for row in rows
    ]


async def _redo_months(db, user, first, last):
    rows = []
    for year in range(first.year, last.year + 1):
        data = await _report(reports.get_owner_redo_analysis_report, db, user, start_date=date(year, 1, 1), end_date=date(year, 12, 31))
        rows += [{**row, "month_start": date(year, row["month_number"], 1)} for row in data["redo_annual_summary"]]
    return rows


async def _revisions(db, user, first, last):
    data = await _report(reports.get_owner_revision_report, db, user, start_date=first, end_date=last)
    return [
        *({**row, "kind": "Sales CT", "reason": row["revision_reason"], "notes": row["revision_notes"]}
          for row in data["sales_ct_revisions"]),
        *({**row, "kind": "Shop", "reason": row["revision_notes"], "notes": row["revision_feedback"]}
          for row in data["shop_revisions"]),
    ]


# ---------------------------------------------------------------- service level and stages

async def _open_fabs(db, user, _first, _last_day):
    data = await _report(reports.get_owner_service_level_report, db, user, breach_limit=5000)
    ages = {row["fab_id"]: row for row in data["breach_details"]}
    return [
        {**row, "stage": row["current_stage"], "days_over": (ages.get(row["fab_id"]) or {}).get("days_over_sla"),
         "due": (ages.get(row["fab_id"]) or {}).get("due_date"), "color": (row["risk_color"] or "").capitalize()}
        for row in data["fab_status_rows"]
    ]


async def _completed_fabs(db, user, first, last):
    data = await _report(reports.get_owner_service_level_report, db, user, start_date=first, end_date=last, breach_limit=1)
    return data["completed_rows"]


_STAGE_FIELDS = [(f"days_{stage.key}", f"{stage.label} (days)", NUMBER) for stage in STAGES]


async def _time_in_stage(db, _user, first, last):
    rows = []
    for item in await load_fab_timelines(db, TimelineFilters(start_date=first, end_date=last), app_now()):
        days = item.stage_days()
        open_stage = item.open_interval
        rows.append({
            "fab_id": item.facts.fab_id, "created": item.facts.created_at, "in_progress": open_stage is not None,
            "open_stage": open_stage.label if open_stage else None, "job_days": item.job_days, "shop_days": item.shop_days,
            "total_days": item.total_days, "install_days": item.install_days, "hold_days": item.on_hold_days,
            "hands_on_hours": item.active_work_minutes / 60, "waiting_hours": (item.waiting_minutes or 0) / 60,
            **{f"days_{stage.key}": days.get(stage.key) for stage in STAGES},
        })
    return rows


async def _stage_times(db, _user, first, last):
    targets = await sla_delays.load_sla_targets(db)
    order = {stage.key: number for number, stage in enumerate(STAGES, start=1)}
    rows = []
    for item in await load_fab_timelines(db, TimelineFilters(start_date=first, end_date=last), app_now()):
        checks = {check.interval.stage: check for check in sla_delays.check_timeline(item, targets)}
        for interval in item.intervals:
            if interval.kind == "shop_activity":
                continue  # already inside Cut and Fabrication
            check = checks.get(interval.stage)
            rows.append({
                "fab_id": item.facts.fab_id, "created": item.facts.created_at, "stage": interval.label,
                "stage_order": order.get(interval.stage), "side": SIDE_LABELS.get(interval.side, interval.side),
                "days": interval.working_days, "hold_days": interval.on_hold_days,
                "hands_on_hours": interval.active_work_minutes / 60, "started": interval.entered_at,
                "finished": interval.exited_at, "still_open": interval.is_open,
                "target_days": check.target.target_days if check else None,
                # Like the report: a stage inside its at-risk days is not over yet.
                "days_over": (check.delay_days if check.breached else 0) if check else None, "has_target": check is not None,
                "over_sla": bool(check and check.breached),
                "sla_status": sla_delays.STATUS_LABELS[check.status] if check else None,
            })
    return rows


async def _turnaround(db, user, first, last):
    data = await _report(reports.get_owner_turnaround_times_report, db, user, from_date=first, to_date=last, limit=10000)
    return data["rows"]


# ---------------------------------------------------------------- overview

async def _shop_production(db, user, _first, _last_day):
    return [
        {**row, "in_progress": row["plan_count"] > 0 and not row["is_completed"], "planned": row["plan_count"] > 0}
        for row in (await _report(reports.get_shop_production_summary_report, db, user))["fabs"]
    ]


async def _stage_status(db, user, _first, _last_day):
    return (await _report(reports.get_owner_overview_report, db, user))["stage_breakdown"]


async def _shop_status(db, user, _first, _last_day):
    return [(await _report(reports.get_owner_shop_status_report, db, user))["summary"]]


async def _shop_status_stages(db, user, _first, _last_day):
    return (await _report(reports.get_owner_shop_status_report, db, user))["stage_status"]


async def _weekly_trends(db, user, first, last):
    # Whole weeks, Monday to Sunday, so a week never shows part of its figures.
    monday = first - timedelta(days=first.weekday())
    sunday = last + timedelta(days=6 - last.weekday())
    return (await _report(reports.get_owner_weekly_trends_report, db, user, from_date=monday, to_date=sunday))["weekly_trends"]


# ---------------------------------------------------------------- labor cost

_LABOR_TYPES = {"currency": MONEY, "percent": PERCENT}
#: The figures that can be added up over weeks or months; the others are averages and rates.
_LABOR_SUMS = {
    "number_of_days", "cut_sqft_saw", "completed_sqft", "gross_revenue", "gross_profit", "wages_basic_shop_yard",
    "overtime_shop_yard", "total_labor_cost", "regular_hours", "overtime_hours", "total_hours", "number_of_days_per_week",
    "install_sqft_per_week", "completed_sqft_per_week", "wages_sub_contractor", "wages_basic_installer", "overtime_installer",
    "overhead_per_week",
}


def _labor_fields(metric_rows, *extra) -> list[tuple]:
    fields = [(row["key"], row["label"], _LABOR_TYPES.get(row["format"], NUMBER), {"total": row["key"] in _LABOR_SUMS}) for row in metric_rows]
    known = {field[0] for field in fields}
    return [*fields, *(field for field in extra if field[0] not in known)]


_OVERHEAD = ("overhead_per_week", "Overhead per week", MONEY)
_SHOP_LABOR = _labor_fields(fabrication_metric_rows(), _OVERHEAD)
_INSTALL_LABOR = _labor_fields(installer_metric_rows(INSTALLER_VARIANT_COMBINED), _OVERHEAD)
_INSTALL_REPORTS = {
    "Alpha Granite": reports.get_owner_weekly_installer_labor_cost_report,
    "Subs": reports.get_owner_weekly_installer_labor_cost_subs_report,
    "Combined": reports.get_owner_weekly_installer_labor_cost_combined_report,
}


def _months(first: date, last: date):
    year, month = first.year, first.month
    while (year, month) <= (last.year, last.month):
        yield year, month
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)


async def _labor_weeks(function, db, user, first, last, **extra):
    rows = []
    for year, month in _months(first, last):
        data = await _report(function, db, user, year=year, month=month)
        rows += [{**row, **extra, "report_month": date(year, month, 1)} for row in data["monthly_report"]["weekly_breakdown"]]
    return rows


async def _labor_months(function, db, user, first, last, **extra):
    rows = []
    for year in range(first.year, last.year + 1):
        data = await _report(function, db, user, year=year, month=1)
        rows += [
            {**row, **extra, "report_month": date(year, row["month_number"], 1)}
            for row in data["annual_report"]["monthly_breakdown"]
        ]
    return rows


async def _shop_labor_weeks(db, user, first, last):
    return await _labor_weeks(reports.get_owner_weekly_fabrication_labor_cost_report, db, user, first, last)


async def _shop_labor_months(db, user, first, last):
    return await _labor_months(reports.get_owner_weekly_fabrication_labor_cost_report, db, user, first, last)


async def _install_labor_weeks(db, user, first, last):
    return [row for team, function in _INSTALL_REPORTS.items() for row in await _labor_weeks(function, db, user, first, last, team=team)]


async def _install_labor_months(db, user, first, last):
    return [row for team, function in _INSTALL_REPORTS.items() for row in await _labor_months(function, db, user, first, last, team=team)]


_REPORT_MONTH = ("report_month", "Report month", DATE)
_WEEK_ENDING = ("week_ending", "Week ending", DATE)
_TEAM = ("team", "Installers", CHOICE)
_TEAM_NOTE = ' Choose one kind of installers: "Combined" is Alpha Granite and Subs together.'


REPORT_DATA: list[DataSet] = [
    _figures("daily_completion", "Completion by day", "One row for each day: the square feet each stage completed, revenue and GP.",
             ("completion_report:read",), _daily_completion, [
        ("date", "Date", DATE), ("template_sqft", "Template sq ft", NUMBER), ("draft_sqft", "Draft sq ft", NUMBER),
        ("sct_sqft", "SCT sq ft", NUMBER), ("final_programming_sqft", "Final programming sq ft", NUMBER),
        ("resurface_sqft", "Resurface sq ft", NUMBER), ("cut_sqft", "Cut sq ft", NUMBER), ("fab_sqft", "Fab sq ft", NUMBER),
        ("revenue", "Revenue", MONEY), ("gp", "Gross profit", MONEY),
    ], ("date", "template_sqft", "draft_sqft", "sct_sqft", "final_programming_sqft", "resurface_sqft", "cut_sqft", "fab_sqft", "revenue", "gp"),
             "Completion", period="date", first_look=WEEK, fab=False),
    _figures("completed_work", "Completed work by department", "One row for each piece of work finished in CAD, revisions, CNC, SlabSmith and final programming, with who did it.",
             ("completed_work_report:read",), _completed_work, [
        ("completed_on", "Completed on", DATE), ("department", "Department", CHOICE),
        ("employee_name", "Completed by", CHOICE), ("is_legacy", "From Caspio", YES_NO),
    ], ("completed_on", "department", "employee_name", "fab_id", "fab_type", "job_number", "job_name", "account", "total_sqft"),
             "Completed work", period="completed_on", first_look=_last(30)),
    _figures("installs_completed", "Completed installs", "One row for each completed install, with its square feet, revenue, cost of stone and GP.",
             ("install_completion:read", "install_completion_monthly:read"), _install_completion, [
        ("install_date", "Install date", DATE), ("installer_name", "Installer", CHOICE), *_COMPLETION_MONEY,
    ], ("install_date", "installer_name", *_COMPLETION_COLUMNS), "Completed install", period="install_date", first_look=MONTH),
    _figures("cuts_completed", "Completed cuts", "One row for each FAB whose cutting is complete, with its square feet, revenue, cost of stone and GP.",
             ("shop_cut_completion_monthly:read",), _cut_completion, [("cut_date", "Cut date", DATE), *_COMPLETION_MONEY],
             ("cut_date", *_COMPLETION_COLUMNS), "Completed cut", period="cut_date", first_look=MONTH),
    _figures("installer_days", "Installer output by day", "One row for each installer and day: installs, square feet, hours and labor cost.",
             ("install_performance:read",), _installer_days, [
        ("work_date", "Date", DATE), ("installer", "Installer", CHOICE), ("completed_installs", "Completed installs", NUMBER),
        ("sqft_installed", "Sq ft installed", NUMBER), ("work_hours", "Work hours", NUMBER), ("pause_hours", "Paused hours", NUMBER),
        ("hourly_rate", "Hourly rate", MONEY, NO_TOTAL), ("labor_cost", "Labor cost", MONEY), ("completion_date", "Completion date", DATE),
    ], ("work_date", "installer", "completed_installs", "sqft_installed", "work_hours", "labor_cost"), "Installer",
             period="work_date", first_look=WEEK, fab=False),
    _figures("site_work", "Installation and template work", "One row for each templater or installer and job: hours and square feet from their timers.",
             ("installation_template:read",), _site_work, [
        ("worked_on", "Worked on", DATE), ("department", "Kind of work", CHOICE), ("installer", "Person", CHOICE),
        ("job_number", "Job number", TEXT), ("job_name", "Job name", TEXT), ("account_name", "Account name", CHOICE),
        ("hours", "Hours", NUMBER), ("activity_complete", "Complete", YES_NO), ("activity_date", "Last timer stopped", DATE),
        ("sq_ft_installed", "Sq ft done", NUMBER), ("sq_ft_incomplete", "Sq ft not done", NUMBER),
        ("reason_if_not_complete", "Reason if not complete", TEXT),
    ], ("activity_date", "department", "installer", "job_number", "job_name", "account_name", "hours", "activity_complete",
        "sq_ft_installed", "sq_ft_incomplete", "reason_if_not_complete"), "Site work", period="worked_on", first_look=WEEK),
    _figures("redos", "AG redos", "One row for each AG redo FAB: who asked for it, why, and what it cost.",
             ("redo_analysis:read", "reportredo:read"), _redos, [
        ("created", "FAB created on", DATE), ("redo_department", "Redo department", CHOICE), ("redo_person", "Redo requested by", CHOICE),
        ("reason", "Reason", TEXT), ("note", "Redo note", TEXT), ("sqft", "Sq ft", NUMBER), ("no_of_pieces", "No. of pieces", NUMBER),
        ("cost_per_sqft", "Cost per sq ft", MONEY, NO_TOTAL), ("redo_sqft", "Redo sq ft", NUMBER),
        ("page_total_cost", "Total cost (Redos page)", MONEY), ("redo_total_cost", "Redo total cost", MONEY),
        ("cost_of_stone", "Cost of stone", MONEY),
    ], ("created", "fab_id", "job_number", "job_name", "account", "redo_department", "redo_person", "reason", "redo_sqft", "redo_total_cost"),
             "Redo", period="created", first_look=MONTH),
    _figures("redo_months", "AG redos by month", "One row for each month: FABs cut, AG redos, redo rate and redo value.",
             ("redo_analysis:read",), _redo_months, [
        ("month_start", "Month", DATE), ("total_number_of_fabs", "FABs cut", NUMBER), ("total_number_of_ag_redo_fabs", "AG redo FABs", NUMBER),
        ("change_in_number_of_redos_value", "Change in redos", NUMBER, NO_TOTAL), ("redo_percent_value", "Redo %", PERCENT, NO_TOTAL),
        ("total_square_footage", "Redo sq ft", NUMBER), ("total_redo_value", "Redo value", MONEY),
        ("increase_decrease_value", "Change in value", MONEY, NO_TOTAL),
    ], ("month_start", "total_number_of_fabs", "total_number_of_ag_redo_fabs", "change_in_number_of_redos_value", "redo_percent_value",
        "total_square_footage", "total_redo_value", "increase_decrease_value"), "Month", period="month_start",
             first_look={"operator": "this_year"}, fab=False),
    _figures("revisions", "Revisions", "One row for each Sales CT and shop revision: reason, who asked and who revised.",
             ("revision_analysis:read",), _revisions, [
        ("created_at", "Requested on", DATE), ("kind", "Kind of revision", CHOICE), ("revision_type_label", "Revision type", CHOICE),
        ("reason", "Reason", TEXT), ("notes", "Revisor's notes", TEXT), ("requested_by_name", "Requested by", CHOICE),
        ("assigned_to_name", "Assigned to", CHOICE), ("original_drafter_name", "Original drafter", CHOICE),
    ], ("created_at", "kind", "revision_type_label", "fab_id", "job_number", "job_name", "account", "reason", "requested_by_name",
        "assigned_to_name", "original_drafter_name"), "Revision", period="created_at", first_look=MONTH),
    _figures("open_fabs", "Open FABs against the SLA", "One row for each FAB in progress today: its stage, days in it and SLA color.",
             ("service_level:read",), _open_fabs, [
        ("stage", "SLA stage", CHOICE), ("color", "SLA color", CHOICE), ("status", "SLA status", CHOICE),
        ("days_in_stage", "Days in stage", NUMBER, NO_TOTAL), ("stage_target_days", "Target days", NUMBER, NO_TOTAL),
        ("days_over", "Days over target", NUMBER), ("due", "Due", DATE), ("days_since_template", "Days since template", NUMBER, NO_TOTAL),
        ("revision_type", "Revision type", CHOICE), ("assigned_user", "Assigned to", CHOICE), ("priority_flag", "Priority", CHOICE),
    ], ("fab_id", "fab_type", "job_number", "job_name", "account", "stage", "days_in_stage", "stage_target_days", "color", "assigned_user"),
             "Service level"),
    _figures("completed_fabs", "Completed FABs against the SLA", "One row for each FAB whose install was completed: cycle days and whether it was on time.",
             ("service_level:read",), _completed_fabs, [
        ("completion_date", "Completed on", DATE), ("template_completed_at", "Template completed", DATE), ("due_date", "Due", DATE),
        ("cycle_days", "Cycle days", NUMBER, NO_TOTAL), ("is_on_time", "On time", YES_NO), ("total_sqft_installed", "Sq ft installed", NUMBER),
    ], ("completion_date", "fab_id", "job_number", "job_name", "account", "due_date", "cycle_days", "is_on_time", "total_sqft_installed"),
             "Service level", period="completion_date", first_look=_last(90)),
    _figures("time_in_stage", "Time in stage by FAB", "One row for each FAB: working days on the Job side, the Shop side and in each stage.",
             ("time_in_stage:read",), _time_in_stage, [
        ("created", "FAB created on", DATE), ("in_progress", "Still in progress", YES_NO), ("open_stage", "Stage now", CHOICE),
        ("job_days", "Job side (days)", NUMBER), ("shop_days", "Shop side (days)", NUMBER), ("total_days", "Total (days)", NUMBER),
        ("install_days", "Install side (days)", NUMBER), ("hold_days", "On hold (days)", NUMBER),
        ("hands_on_hours", "Hands-on time (hours)", NUMBER), ("waiting_hours", "Waiting (hours, weekdays)", NUMBER),
        *_STAGE_FIELDS,
    ], ("fab_id", "job_number", "job_name", "account", "fab_type", "open_stage", "job_days", "shop_days", "total_days", "hold_days"),
             "Time in stage", period="created", first_look=_last(90), max_days=740),
    _figures("stage_times", "Time in stage by stage", "One row for each FAB and stage it went through, with its SLA target and days over it.",
             ("time_in_stage:read", "sla_delays:read"), _stage_times, [
        ("created", "FAB created on", DATE), ("stage", "Stage", CHOICE), ("stage_order", "Stage order", NUMBER, NO_TOTAL),
        ("side", "Side", CHOICE), ("days", "Working days", NUMBER), ("hold_days", "Days on hold", NUMBER),
        ("hands_on_hours", "Hands-on time (hours)", NUMBER), ("started", "Stage started", DATE), ("finished", "Stage finished", DATE),
        ("still_open", "Still in the stage", YES_NO), ("has_target", "Has an SLA target", YES_NO),
        ("target_days", "Target days", NUMBER, NO_TOTAL), ("days_over", "Days over target", NUMBER),
        ("over_sla", "Over SLA", YES_NO), ("sla_status", "SLA status", CHOICE),
    ], ("fab_id", "job_number", "job_name", "account", "stage", "side", "days", "target_days", "days_over", "sla_status"),
             "Stage", period="created", first_look=_last(90), max_days=740),
    _figures("turnaround", "Turnaround times", "One row for each FAB: the working days between each step, by shop est. completion date.",
             ("turnaround_times:read",), _turnaround, [
        ("fab_complete_date", "Fab complete", DATE), ("fab_info", "FAB info", TEXT), ("template_date", "Template date", DATE),
        ("predraft_date", "Pre-draft date", DATE), ("predraft_days", "Pre-draft days", NUMBER), ("draft_date", "Draft date", DATE),
        ("draft_days", "Draft days", NUMBER), ("slabsmith_date", "SlabSmith date", DATE), ("slabsmith_days", "SlabSmith days", NUMBER),
        ("revision_date", "Revision date", DATE), ("revision_days", "Revision days", NUMBER), ("sct_date", "SCT date", DATE),
        ("sct_days", "SCT days", NUMBER), ("final_prog_date", "Final programming date", DATE),
        ("final_prog_days", "Final programming days", NUMBER), ("cnc_date", "CNC date", DATE), ("cnc_days", "CNC days", NUMBER),
        ("cut_date", "Cut date", DATE), ("cut_end_date", "Cut end date", DATE), ("cut_days", "Cut days", NUMBER),
        ("fab_days", "Fab days", NUMBER), ("total_days", "Total days", NUMBER),
    ], ("fab_id", "job_number", "fab_info", "predraft_days", "draft_days", "slabsmith_days", "revision_days", "sct_days",
        "final_prog_days", "cnc_days", "cut_days", "fab_days", "total_days"), "Turnaround", period="fab_complete_date", first_look=MONTH),
    _figures("shop_production", "FABs in the shop now", "One row for each active FAB in the shop: its shop stage and progress.",
             ("shop_production_summary:read",), _shop_production, [
        ("shop_current_stage", "Shop stage", CHOICE, {"display": stage_label}), ("avg_work_percentage", "Work done", PERCENT, NO_TOTAL),
        ("plan_count", "Planned steps", NUMBER), ("planned", "Planned", YES_NO), ("in_progress", "In progress", YES_NO),
        ("is_completed", "Shop work complete", YES_NO), ("stale_days", "Days since last change", NUMBER, NO_TOTAL),
    ], ("fab_id", "job_number", "job_name", "fab_type", "shop_current_stage", "total_sqft", "pieces", "avg_work_percentage", "is_completed"),
             "Shop production"),
    _figures("stage_status", "FABs in each stage now", "One row for each stage: how many FABs wait there, counted the way Stage Status does.",
             ("stage_status:read",), _stage_status, [
        ("stage", "Stage", CHOICE, {"display": stage_label}), ("count", "FABs", NUMBER),
    ], ("stage", "count"), "Stage status", fab=False),
    _figures("shop_status", "Shop status now", "One row: the totals of the Shop Status report.", ("shop_status:read",), _shop_status, [
        ("total_fabs", "FABs", NUMBER), ("total_sqft", "Total sq ft", NUMBER), ("total_linear_ft", "Total ln ft", NUMBER),
        ("total_stalled_over_14_days", "Stalled over 14 days", NUMBER), ("stage_count", "Stages", NUMBER),
        ("avg_age_days", "Average age (days)", NUMBER, NO_TOTAL), ("max_age_days", "Oldest (days)", NUMBER, NO_TOTAL),
    ], ("total_fabs", "total_sqft", "total_linear_ft", "total_stalled_over_14_days", "avg_age_days", "max_age_days", "stage_count"),
             "Shop status", fab=False),
    _figures("shop_status_stages", "Shop status by stage", "One row for each shop stage: FABs, their age and size. A FAB with work in two stages is in both.",
             ("shop_status:read",), _shop_status_stages, [
        ("stage", "Stage", CHOICE, {"display": stage_label}), ("fab_count", "FABs", NUMBER),
        ("avg_age_days", "Average age (days)", NUMBER, NO_TOTAL), ("max_age_days", "Oldest (days)", NUMBER, NO_TOTAL),
        ("stalled_over_14_days", "Stalled over 14 days", NUMBER), ("total_sqft", "Total sq ft", NUMBER),
        ("total_linear_ft", "Total ln ft", NUMBER),
    ], ("stage", "fab_count", "avg_age_days", "max_age_days", "stalled_over_14_days", "total_sqft", "total_linear_ft"),
             "Shop status", fab=False),
    _figures("weekly_trends", "Install and template trends by week", "One row for each week, Monday to Sunday: FABs, revenue, GP, installs and templates.",
             ("install_template_trends:read",), _weekly_trends, [
        ("week_start", "Week starting", DATE), ("fabs_created", "FABs created", NUMBER), ("installs_completed", "Installs completed", NUMBER),
        ("installs_not_completed", "Installs not completed", NUMBER), ("revenue", "Revenue", MONEY), ("gross_profit", "Gross profit", MONEY),
        ("sqft_installed", "Sq ft installed", NUMBER), ("sqft_templated", "Sq ft templated", NUMBER),
        ("sqft_not_templated", "Sq ft not templated", NUMBER),
    ], ("week_start", "fabs_created", "installs_completed", "installs_not_completed", "revenue", "gross_profit", "sqft_installed",
        "sqft_templated", "sqft_not_templated"), "Week", period="week_start", first_look=_last(84), fab=False),
    _figures("shop_labor_weeks", "Shop labor cost by week", "One row for each week of a report month: wages, hours, square feet and cost.",
             ("shop_labor_costs_weekly:read",), _shop_labor_weeks, [_REPORT_MONTH, _WEEK_ENDING, *_SHOP_LABOR],
             ("report_month", "week_ending", "completed_sqft", "gross_revenue", "gross_profit", "total_labor_cost", "total_hours",
              "labor_cost_per_sq_ft", "labor_cost_pct_per_dollar_sold"), "Shop labor", period="report_month", first_look=MONTH,
             fab=False, max_days=190),
    _figures("shop_labor_months", "Shop labor cost by month", "One row for each month: wages, hours, square feet and cost.",
             ("shop_labor_costs_weekly:read",), _shop_labor_months, [_REPORT_MONTH, *_SHOP_LABOR],
             ("report_month", "completed_sqft", "gross_revenue", "gross_profit", "total_labor_cost", "total_hours",
              "labor_cost_per_sq_ft", "labor_cost_pct_per_dollar_sold"), "Shop labor", period="report_month",
             first_look={"operator": "this_year"}, fab=False),
    _figures("installer_labor_weeks", "Installer labor cost by week", "One row for each week of a report month." + _TEAM_NOTE,
             ("installer_labor_costs_weekly:read",), _install_labor_weeks, [_TEAM, _REPORT_MONTH, _WEEK_ENDING, *_INSTALL_LABOR],
             ("team", "report_month", "week_ending", "install_sqft_per_week", "gross_revenue", "total_labor_cost", "total_hours",
              "labor_cost_per_sq_ft", "cost_to_install_per_sqft"), "Installer labor", period="report_month", first_look=MONTH,
             fab=False, max_days=100),
    _figures("installer_labor_months", "Installer labor cost by month", "One row for each month." + _TEAM_NOTE,
             ("installer_labor_costs_weekly:read",), _install_labor_months, [_TEAM, _REPORT_MONTH, *_INSTALL_LABOR],
             ("team", "report_month", "install_sqft_per_week", "gross_revenue", "total_labor_cost", "total_hours",
              "labor_cost_per_sq_ft", "cost_to_install_per_sqft"), "Installer labor", period="report_month",
             first_look={"operator": "this_year"}, fab=False),
]


def loader_window(data_set: DataSet, bounds: list[tuple[Optional[date], Optional[date]]]) -> Optional[tuple[date, date]]:
    """The first and last day to load, from the date filters on the data set's period column.
    None when nothing gives it a start. An open end reaches a year ahead."""
    starts = [first for first, _ in bounds if first]
    ends = [last for _, last in bounds if last]
    if not starts:
        return None
    first = max(starts)
    return first, max(first, min(ends) if ends else app_today() + timedelta(days=366))
