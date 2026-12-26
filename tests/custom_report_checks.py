"""Compares every starting point of the custom reports with the current report it stands for.

``mismatches`` runs both on the same database and only reads, so it can also be pointed at a
copy of real data.
"""
import json
import inspect
from collections import Counter
from datetime import date, timedelta
from typing import Any, Callable, Optional

from fastapi.params import Param

from src.app.custom_reports import service
from src.app.custom_reports.data_sets import DATA_SETS
from src.app.custom_reports.templates import TEMPLATES
from src.app.routers import completed_work_report, fab_time_reports, reports
from src.app.service.fab_timeline import TimelineFilters

BY_KEY = {template.key: template for template in TEMPLATES}
ALL_ACCESS = {
    *service.MONEY_ACCESS, *(rule for item in DATA_SETS.values() for rule in item.access),
    *(rule for item in TEMPLATES for rule in item.access),
}


async def endpoint(function: Callable, db, user, **given) -> dict:
    values = {}
    for name, parameter in inspect.signature(function).parameters.items():
        default = parameter.default
        values[name] = given.get(name, default.default if isinstance(default, Param) else None)
    values.update({"db": db, "current_user": user})
    answer = await function(**values)
    return (json.loads(answer.body) if hasattr(answer, "body") else answer)["data"]


async def template(key: str, db, user, first: date, last: date, extra: Optional[list] = None) -> tuple[list[dict], dict]:
    """The rows and totals of a starting point, for this period."""
    item = BY_KEY[key]
    period = DATA_SETS[item.definition.dataset].period or {"time_entries": "started_at", "fabs": "created_at"}.get(item.definition.dataset)
    filters = [
        {**f.model_dump(), "operator": "between", "value": first.isoformat(), "value_to": last.isoformat()} if f.column == period else f.model_dump()
        for f in item.definition.filters
    ]
    definition = service.ReportDefinition.model_validate({
        **item.definition.model_dump(), "filters": [*filters, *(extra or [])], "totals": True,
    })
    query = service.build_query(definition, ALL_ACCESS)
    await service.prepare(db, query, user)
    total = await service.count_rows(db, query)
    rows = await service.fetch_rows(db, query, 0, max(total, 1))
    assert len(rows) == total
    return rows, await service.fetch_totals(db, query) or {}


def _same(value: Any) -> Any:
    if value in ("", None):
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return round(float(value), 1) + 0.0
    text = str(value)
    return text[:10] if len(text) >= 10 and text[4] == "-" and text[7] == "-" else text


def difference(name: str, ours: list[dict], theirs: list[dict], columns: dict[str, str]) -> list[str]:
    """Rows only one side has. ``columns``: our key -> the report's."""
    mine = Counter(json.dumps([_same(row[key]) for key in columns]) for row in ours)
    other = Counter(json.dumps([_same(row.get(key)) for key in columns.values()]) for row in theirs)
    if mine == other:
        return []
    return [f"{name}: {len(ours)} rows here, {len(theirs)} in the report; only here {list(mine - other)[:3]}; only there {list(other - mine)[:3]}"]


def same_keys(*keys: str, **renamed: str) -> dict[str, str]:
    return {**{key: key for key in keys}, **renamed}


async def mismatches(db, user, first: date, last: date, labor: tuple[date, date]) -> tuple[list[str], dict[str, int]]:
    """What differs, and how many rows each starting point was compared on."""
    problems: list[str] = []
    counted: dict[str, int] = {}

    async def ours(key, period=None, extra=None):
        rows, totals = await template(key, db, user, *(period or (first, last)), extra)
        counted[key] = len(rows)
        return rows, totals

    async def check(key, theirs, columns, *, period=None, extra=None, keep=None, totals=None):
        rows, sums = await ours(key, period, extra)
        problems.extend(difference(key, [row for row in rows if keep is None or keep(row)], theirs, columns))
        for mine, value in (totals or {}).items():
            if _same(sums.get(mine)) != _same(value) and not (sums.get(mine) is None and not value):
                problems.append(f"{key}: total {mine} is {sums.get(mine)}, the report has {value}")

    dates = {"from_date": first, "to_date": last}
    period = {"start_date": first, "end_date": last}

    # Completion Report
    data = await endpoint(reports.get_owner_daily_completion_report, db, user, **dates)
    names = [key for key in data["rows"][0] if key != "date"]
    await check("completion", data["rows"], same_keys("date", *names), totals=data["summary"]["totals"])
    _, sums = await ours("completion_by_month")
    problems += [f"completion_by_month: {n}" for n in names if _same(sums[f"value_{n}"]) != _same(data["summary"]["totals"][n])]

    # Completed Work by Department
    everyone = []
    for key, department in completed_work_report.DEPARTMENTS.items():
        data = await endpoint(completed_work_report.completed_work_report, db, user, department=key, limit=5000, **period)
        everyone += [{**item, "department": department.label} for item in data["items"]]
        await check("completed_work", data["items"], same_keys(
            "completed_on", "fab_id", "fab_type", "job_number", "job_name", "employee_name", account="account_name", total_sqft="sqft",
        ), extra=[{"column": "department", "operator": "in", "value": [department.label]}], totals={"total_sqft": data["total_sqft"]})
    by_person: dict = {}
    for item in everyone:
        row = by_person.setdefault((item["department"], item["employee_name"]), {"n": 0, "sqft": 0, "d": item["department"], "e": item["employee_name"]})
        row["n"] += 1
        row["sqft"] += item["sqft"] or 0
    await check("completed_work_by_person", list(by_person.values()), {
        "group_department": "d", "group_employee_name": "e", "value_count": "n", "value_total_sqft": "sqft"})

    # Install and cut completion
    detail = same_keys("fab_id", "fab_type", "job_number", "job_name", "input_area", "sq_ft", "revenue", "cost_of_stone", "gp", "pieces",
                       "revenue_per_sq_ft", account="account_name", stone_type="stone_type_name", stone_color="stone_color_name",
                       edge="edge_name", stone_thickness="stone_thickness_value")
    by_day = {"value_count": "row_count", "value_pieces": "pieces", "value_sq_ft": "sq_ft", "value_revenue": "revenue",
              "calc_per_sqft": "revenue_per_sq_ft", "value_cost_of_stone": "cost_of_stone", "value_gp": "gp"}
    for name, function, day in (("install_completion_monthly", reports.get_owner_monthly_install_completion_report, "install_date"),
                                ("cut_completion", reports.get_owner_monthly_cut_completion_report, "cut_date")):
        data = await endpoint(function, db, user, year=last.year, month=last.month, **dates)
        whole = data["summary"]
        await check(name, data["rows"], {day: day, **detail}, totals={
            key: whole[key] for key in ("pieces", "sq_ft", "revenue", "cost_of_stone", "gp")})
        await check(f"{name}_by_day", data["daily_totals"], {f"group_{day}": day, **by_day}, totals={
            "value_sq_ft": whole["sq_ft"], "value_revenue": whole["revenue"], "value_gp": whole["gp"]})
    data = await endpoint(reports.get_daily_install_completion_report, db, user, **period)
    entry = {key: value for key, value in detail.items() if key not in ("pieces", "revenue_per_sq_ft", "sq_ft")}
    await check("install_completion", data["entries"], {**entry, "install_date": "install_date", "installer_name": "installer_name", "sq_ft": "sqft"},
                totals={"sq_ft": data["grand_totals"]["total_sqft"], "revenue": data["grand_totals"]["total_revenue"], "gp": data["grand_totals"]["total_gp"]})
    await check("install_completion_by_day", data["daily_totals"], {
        "group_install_date": "install_date", "value_count": "entry_count", "value_sq_ft": "total_sqft", "value_revenue": "total_revenue",
        "value_cost_of_stone": "total_cost_of_stone", "value_gp": "total_gp"})

    # Install Performance
    data = await endpoint(reports.get_owner_install_performance_report, db, user, top_n=100, **period)
    # Asked one installer at a time: without a filter the report leaves out the hours of all but
    # one of them (its loop reuses the name of the filter).
    people = [row["installer_id"] for row in data["installer_breakdown"]]
    data["installer_breakdown"] = [
        row for person in people
        for row in (await endpoint(reports.get_owner_install_performance_report, db, user, installer_id=person, **period))["installer_breakdown"]
        if row["installer_id"] == person
    ]
    for row in data["installer_breakdown"]:
        row["sqft_per_hour"], row["labor_cost_per_sqft"] = row["sqft_per_hour"] or None, row["labor_cost_per_sqft"] or None
    rows, sums = await ours("install_performance")
    for row in rows:
        row["calc_sqft_per_hour"], row["calc_cost_per_sqft"] = row["calc_sqft_per_hour"] or None, row["calc_cost_per_sqft"] or None
        # The report rounds the hours before it multiplies; that can move the cost by a few cents.
        match = next((r for r in data["installer_breakdown"] if r["installer_name"] == row["group_installer"]), None)
        if match and abs(match["labor_cost"] - (row["value_labor_cost"] or 0)) < 1:
            row["value_labor_cost"] = match["labor_cost"]
    problems += difference("install_performance", rows, data["installer_breakdown"], {
        "group_installer": "installer_name", "value_completed_installs": "completed_installs", "value_sqft_installed": "sqft_installed",
        "value_work_hours": "work_hours", "value_pause_hours": "pause_hours", "value_hourly_rate": "hourly_rate", "value_labor_cost": "labor_cost",
        "value_first": "first_completion_at", "value_last": "last_completion_at"})

    # Redos
    data = await endpoint(reports.get_owner_redo_analysis_report, db, user, top_n=50, **period)
    money = {"value_count": "redo_count", "value_redo_sqft": "redo_sqft", "value_redo_total_cost": "redo_total_cost"}
    await check("redo_by_department", data["redo_by_department"], {"group_redo_department": "department_name", **money}, keep=lambda r: r["group_redo_department"],
                totals={"value_redo_sqft": data["summary"]["total_ag_redo_sq_ft"], "value_redo_total_cost": data["summary"]["redo_total_cost"]})
    await check("redo_by_employee", data["redo_by_employee"], {"group_redo_person": "employee_name", **money}, keep=lambda r: r["group_redo_person"])
    await check("redo_by_account", data["top_accounts_with_redo"], {"group_account": "account_name", "value_count": "redo_count"}, keep=lambda r: r["group_account"])
    await check("redo_by_job", data["top_jobs_with_redo"], {"group_job_number": "job_number", "group_job_name": "job_name", "value_count": "redo_count"})
    for row in data["redo_by_stage"]:
        row["stage"] = None if row["stage"] == "unknown" else service.DATA_SETS["fabs"].columns["current_stage"].display(row["stage"])
    await check("redo_by_stage", data["redo_by_stage"], {"group_current_stage": "stage", "value_count": "redo_count"})
    await check("redo_costs", data["redo_total_cost_rows"], same_keys(
        "fab_id", "job_number", "job_name", "input_area", "cost_per_sqft", redo_sqft="redo_total_sqft", redo_total_cost="redo_total_cost", account="account_name"))
    annual = (await endpoint(reports.get_owner_redo_analysis_report, db, user, start_date=date(last.year, 1, 1), end_date=date(last.year, 12, 31)))["redo_annual_summary"]
    await check("redo_by_month", annual, same_keys(*(key for key in annual[0] if key not in ("month", "month_number"))),
                period=(date(last.year, 1, 1), date(last.year, 12, 31)))
    data = await endpoint(reports.get_ag_redo_report, db, user, **dates)
    await check("redos", data["rows"], same_keys(
        "fab_id", "fab_type", "job_number", "job_name", "input_area", "no_of_pieces", "sqft", "cost_per_sqft", "cost_of_stone", "reason", "note",
        created="fab_created_date", page_total_cost="total_cost", redo_department="department", redo_person="person_name", account="account_name"),
        totals={"page_total_cost": data["summary"]["total_cost"], "cost_of_stone": data["summary"]["total_cost_of_stone"]})

    # Revisions
    data = await endpoint(reports.get_owner_revision_report, db, user, top_n=100, **period)
    revision = same_keys("created_at", "revision_type_label", "fab_id", "job_number", "job_name", "requested_by_name", "assigned_to_name",
                         "original_drafter_name", account="account_name")
    await check("revisions_sales", data["sales_ct_revisions"], {**revision, "reason": "revision_reason", "notes": "revision_notes"})
    await check("revisions_shop", data["shop_revisions"], {**revision, "reason": "revision_notes", "notes": "revision_feedback"})
    await check("client_revisions_accounts", data["top_accounts_with_client_revisions"], {"group_account": "account_name", "value_count": "client_revision_count"})
    await check("client_revisions_jobs", data["top_jobs_with_client_revisions"], {"group_job_number": "job_number", "value_count": "client_revision_count"})
    _, sums = await ours("revisions_by_drafter")
    if (sums["value_sales"], sums["value_shop"]) != (len(data["sales_ct_revisions"]), len(data["shop_revisions"])):
        problems.append(f"revisions_by_drafter: {sums}")

    # Service Level
    data = await endpoint(reports.get_owner_service_level_report, db, user, breach_limit=5000, **period)
    for row in data["fab_status_rows"]:
        row["risk_color"] = row["risk_color"].capitalize()
    await check("service_level", data["fab_status_rows"], same_keys(
        "fab_id", "job_number", "job_name", "days_in_stage", "stage_target_days", "assigned_user", stage="current_stage", color="risk_color", account="account_name"))
    await check("service_level_by_stage", [row for row in data["stage_bottleneck_heat_map"] if row["total_wip"]], {
        "group_stage": "stage", "value_green": "green", "value_yellow": "yellow", "value_red": "red", "value_count": "total_wip",
        "value_avg_days": "avg_days", "calc_over": "sla_breach_percent"})
    whole = data["summary"]
    _, sums = await ours("on_time")
    if data["completed_rows"] and [_same(sums[key]) for key in ("value_count", "value_with_due", "value_on_time", "value_cycle", "calc_on_time")] != [
        _same(whole[key]) for key in ("total_completed", "on_time_eligible", "on_time_count", "cycle_time_avg_days", "on_time_percent")
    ]:
        problems.append(f"on_time: {sums} but the report has {whole}")

    # Time in Stage and SLA Delays
    window = TimelineFilters(**period)
    data = await endpoint(fab_time_reports.get_time_in_stage_report, db, user, filters=window, limit=10000)
    rows = [{**row, **{f"days_{key}": value for key, value in row["stage_days"].items()}, "hours": row["active_work_minutes"] / 60} for row in data["rows"]]
    stages = [stage["key"] for stage in data["stages"]]
    await check("time_in_stage", rows, same_keys(
        "fab_id", "job_number", "job_name", "job_days", "shop_days", "total_days", "install_days", *(f"days_{key}" for key in stages),
        hold_days="on_hold_days", open_stage="open_stage_label", hands_on_hours="hours", account="account_name"))
    # Of the FABs that have been in the stage, as on the report's chart.
    averages = [
        {"label": stage["label"], "count": len(values), "total": sum(values), "max": max(values)}
        for stage in data["stages"]
        if (values := [row["stage_days"][stage["key"]] for row in data["rows"] if row["stage_days"].get(stage["key"]) is not None])
    ]
    await check("stage_averages", averages, {"group_stage": "label", "value_fabs": "count", "value_days": "total", "value_max": "max"},
                keep=lambda row: row["value_fabs"])
    for level, key, columns in (
        ("fab", "sla_delays", same_keys("fab_id", "job_number", "target_days", days_over="delay_days", days="actual_days", stage="stage_label", hold_days="on_hold_days")),
        ("job", "sla_delays_by_job", {"group_job_number": "job_number", "value_fabs": "fabs_measured", "value_fabs_over": "fabs_breached",
                                      "value_stages_over": "breached_stages", "value_days_over": "total_delay_days"}),
        ("account", "sla_delays_by_account", {"group_account": "account_name", "value_jobs": "jobs_measured", "value_fabs": "fabs_measured",
                                              "value_fabs_over": "fabs_breached", "value_stages_over": "breached_stages", "value_days_over": "total_delay_days"}),
    ):
        data = await endpoint(fab_time_reports.get_sla_delays_report, db, user, level=level, filters=window, limit=10000)
        await check(key, data["rows"], columns, keep=lambda row: row.get("value_stages_over", 1))
        if level == "account":
            _, sums = await ours("sla_delays_by_stage")
            if _same(sums.get("value_days_over") or 0) != _same(sum(row["total_delay_days"] for row in data["rows"])):
                problems.append("sla_delays_by_stage: another total")

    # Turnaround Times
    data = await endpoint(reports.get_owner_turnaround_times_report, db, user, limit=10000, **dates)
    if data["rows"]:
        days = [key for key in data["rows"][0] if key.endswith("_days")]
        await check("turnaround", data["rows"], same_keys("fab_id", "job_number", "fab_info", *days))
        _, sums = await ours("turnaround_averages")
        problems += [f"turnaround_averages: {key} {sums[f'value_{key}']}" for key in days
                     if (data["summary"][key] or {}).get("average_days") and _same(sums[f"value_{key}"]) != _same(data["summary"][key]["average_days"])]

    # Shop and overview
    data = await endpoint(reports.get_shop_production_summary_report, db, user)
    label = DATA_SETS["shop_production"].columns["shop_current_stage"].display
    counts = [{**row, "stage": label(row["shop_current_stage"])} for row in data["shop_current_stage_counts"]]
    await check("shop_production", counts, {
        "group_shop_current_stage": "stage", "value_count": "fab_count", "value_total_sqft": "total_sqft", "value_pieces": "total_pieces",
        "value_work": "avg_work_percentage", "value_done": "completed_fab_count", "value_progress": "in_progress_fab_count"})
    for row in data["fabs"]:
        row["no_of_pieces"] = row["no_of_pieces"] or None  # the report shows a missing count as 0
    await check("shop_production_fabs", data["fabs"], same_keys("fab_id", "job_number", "total_sqft", "avg_work_percentage", "is_completed", pieces="no_of_pieces"))
    data = await endpoint(reports.get_owner_overview_report, db, user)
    await check("stage_status", [{**row, "stage": label(row["stage"])} for row in data["stage_breakdown"]], {"group_stage": "stage", "value_count": "count"})
    kpis = (await endpoint(reports.get_owner_overview_report, db, user, **period))["kpis"]
    _, sums = await ours("fab_money")
    problems += [f"fab_money: {mine} is {sums[mine]}, the report has {kpis[key]}" for mine, key in (
        ("value_count", "total_fabs"), ("value_revenue", "total_revenue"), ("value_gp", "gross_profit"), ("calc_margin", "gross_margin_percent"),
    ) if (sums[mine] or 0) != 0 and _same(sums[mine]) != _same(kpis[key])]
    data = await endpoint(reports.get_owner_shop_status_report, db, user)
    await check("shop_status", [data["summary"]], same_keys(*data["summary"]))
    # Whole weeks: the custom report lists the weeks that start in the period.
    monday, sunday = first + timedelta(days=-first.weekday() % 7), last + timedelta(days=6 - last.weekday())
    data = await endpoint(reports.get_owner_weekly_trends_report, db, user, from_date=monday, to_date=sunday)
    weeks = data["weekly_trends"]
    if weeks:
        await check("weekly_trends", weeks, same_keys(*weeks[0]))
        await check("weekly_trends_chart", weeks, {"group_week_start": "week_start", "value_sqft_installed": "sqft_installed",
                                                   "value_sqft_templated": "sqft_templated", "value_sqft_not_templated": "sqft_not_templated"})
    data = await endpoint(reports.get_owner_installation_template_dashboard_report, db, user, **dates)
    await check("installation_template", data["rows"], same_keys(
        "activity_date", "department", "installer", "job_number", "job_name", "account_name", "activity_complete", "sq_ft_installed",
        "sq_ft_incomplete", "reason_if_not_complete", hours="installer_hours"), totals={"sq_ft_incomplete": data["summary"]["sqft_not_installed"]})
    await check("installation_template_people", data["groups"], {
        "group_department": "department", "group_installer": "installer", "value_count": "job_count", "value_hours": "installer_hours"})

    # Labor cost
    start, end = labor
    for key, function in (
        ("shop_labor", reports.get_owner_weekly_fabrication_labor_cost_report),
        ("installer_labor_alpha_granite", reports.get_owner_weekly_installer_labor_cost_report),
        ("installer_labor_subs", reports.get_owner_weekly_installer_labor_cost_subs_report),
        ("installer_labor_combined", reports.get_owner_weekly_installer_labor_cost_combined_report),
    ):
        data = await endpoint(function, db, user, year=start.year, month=start.month)
        weeks = data["monthly_report"]["weekly_breakdown"]
        shown = [key_ for key_ in BY_KEY[key].definition.columns if key_ != "week_ending"]
        await check(key, weeks, same_keys("week_ending", *shown), period=(start, end))
        months = data["annual_report"]["monthly_breakdown"]
        for row in months:
            row["report_month"] = f"{start.year}-{row['month_number']:02d}-01"
        monthly = "shop_labor_months" if key == "shop_labor" else key.replace("installer_labor_", "installer_labor_months_")
        await check(monthly, months, same_keys("report_month", *shown), period=(date(start.year, 1, 1), date(start.year, 12, 31)))
    return problems, counted
