"""The current reports as starting points for a custom report.

Opening one fills the builder; saving makes the user's own report and never changes the
original. Each follows the original's permission. A report with several tables has a starting
point for each table.
"""
from dataclasses import dataclass
from typing import Any, Optional

from fastapi import HTTPException

from src.app.custom_reports.data_sets import DATA_SETS
from src.app.custom_reports.service import ReportDefinition, check_definition


@dataclass(frozen=True)
class Template:
    key: str
    #: The current report's name, as on the Reports page.
    report: str
    name: str
    description: str
    path: str
    access: tuple[str, ...]
    definition: ReportDefinition

    def usable(self, access: set[str]) -> bool:
        if not any(rule in access for rule in self.access):
            return False
        try:
            check_definition(self.definition, access)
        except HTTPException:
            return False  # it needs a money column this user can't see
        return True


def _where(column: str, operator: str, value: Any = None, value_to: Any = None) -> dict:
    return {"column": column, "operator": operator, "value": value, "value_to": value_to}


def _group(column: str, by: Optional[str] = None) -> dict:
    return {"key": f"group_{column}", "column": column, "by": by}


def _figure(name: str, function: str, column: Optional[str] = None, label: Optional[str] = None, where: Optional[dict] = None) -> dict:
    return {"key": f"value_{name}", "function": function, "column": column, "label": label, "where": where}


def _sum(column: str, label: Optional[str] = None) -> dict:
    return _figure(column, "sum", column, label)


def _calc(name: str, label: str, left, operator: str, right, kind: str = "number") -> dict:
    return {"key": f"calc_{name}", "label": label, "left": left, "operator": operator, "right": right, "format": kind}


COUNT = _figure("count", "count", None, "FABs")


def _down(column: str) -> dict:
    return {"column": column, "direction": "desc"}


def _up(column: str) -> dict:
    return {"column": column, "direction": "asc"}


TEMPLATES: list[Template] = []


def _add(report: str, path: str, permission: str, key: str, name: str, description: str, dataset: str, *,
         columns: Any = None, filters: Optional[list] = None, **definition) -> None:
    """``columns=None`` on a list uses the data set's own; ``filters=None`` its usual period."""
    source = DATA_SETS[dataset]
    if columns is None and not definition.get("measures"):
        columns = source.default_columns
    TEMPLATES.append(Template(key, report, name, description, path, (f"{permission}:read",), ReportDefinition(
        dataset=dataset, columns=list(columns or ()),
        filters=list(source.default_filters) if filters is None else filters, **definition,
    )))


# ---------------------------------------------------------------- completion
_REPORT = ("Completion Report", "/report/daily-completion", "completion_report")
_add(*_REPORT, "completion", "Completion Report", "Square feet completed each day by stage, with revenue and GP. Last 7 days.",
     "daily_completion", sort=_up("date"), totals=True)
_add(*_REPORT, "completion_by_month", "Completion by month", "The same figures added up for each month of this year.",
     "daily_completion", filters=[_where("date", "this_year")], group_by=[_group("date", "month")], totals=True, measures=[
         _sum("template_sqft", "Template sq ft"), _sum("draft_sqft", "Draft sq ft"), _sum("sct_sqft", "SCT sq ft"),
         _sum("final_programming_sqft", "Final programming sq ft"), _sum("resurface_sqft", "Resurface sq ft"),
         _sum("cut_sqft", "Cut sq ft"), _sum("fab_sqft", "Fab sq ft"), _sum("revenue", "Revenue"), _sum("gp", "Gross profit"),
     ], chart={"type": "bar", "values": ["value_cut_sqft", "value_fab_sqft"]})

_REPORT = ("Completed Work by Department", "/report/completed-work", "completed_work_report")
_add(*_REPORT, "completed_work", "Completed Work by Department", "Every piece of finished work and who did it. Last 30 days.",
     "completed_work", sort=_down("completed_on"), totals=True)
_add(*_REPORT, "completed_work_by_person", "Completed work by person", "FABs and square feet for each person in each department.",
     "completed_work", group_by=[_group("department"), _group("employee_name")], totals=True, sort=_down("value_total_sqft"),
     measures=[COUNT, _sum("total_sqft", "Sq ft")])

_DAY_FIGURES = [_figure("count", "count", None, "Installs"), _sum("pieces", "Pieces"), _sum("sq_ft", "Sq ft"), _sum("revenue", "Revenue"),
                _sum("cost_of_stone", "Cost of stone"), _sum("gp", "Gross profit")]
_PER_SQFT = [_calc("per_sqft", "Revenue per sq ft", "value_revenue", "divide", "value_sq_ft", "money")]

_REPORT = ("Install Completion", "/report/daily-install-completion", "install_completion")
_add(*_REPORT, "install_completion", "Install Completion", "Every completed install. Last 7 days.", "installs_completed",
     filters=[_where("install_date", "last_days", 7)], sort=_down("install_date"), totals=True)
_add(*_REPORT, "install_completion_by_day", "Installs completed each day", "The daily totals of the report.", "installs_completed",
     filters=[_where("install_date", "last_days", 7)], group_by=[_group("install_date")], measures=_DAY_FIGURES,
     calculations=_PER_SQFT, totals=True, sort=_down("group_install_date"))

_REPORT = ("Install Performance", "/report/install-performance", "install_performance")
_add(*_REPORT, "install_performance", "Install Performance", "Output, hours and labor cost for each installer. Last 7 days.",
     "installer_days", group_by=[_group("installer")], totals=True, sort=_down("value_sqft_installed"), measures=[
         _sum("completed_installs", "Completed installs"), _sum("sqft_installed", "Sq ft installed"), _sum("work_hours", "Work hours"),
         _sum("pause_hours", "Paused hours"), _figure("hourly_rate", "max", "hourly_rate", "Hourly rate"), _sum("labor_cost", "Labor cost"),
         _figure("first", "min", "completion_date", "First completion"), _figure("last", "max", "completion_date", "Last completion"),
     ], calculations=[
         _calc("sqft_per_hour", "Sq ft per hour", "value_sqft_installed", "divide", "value_work_hours"),
         _calc("cost_per_sqft", "Labor cost per sq ft", "value_labor_cost", "divide", "value_sqft_installed", "money"),
     ], chart={"type": "bar", "values": ["value_sqft_installed"]})

_REPORT = ("Shop Cut Completion - Monthly", "/report/monthly-cut-completion", "shop_cut_completion_monthly")
_add(*_REPORT, "cut_completion", "Shop Cut Completion - Monthly", "Every FAB cut this month.", "cuts_completed",
     sort=_up("cut_date"), totals=True)
_add(*_REPORT, "cut_completion_by_day", "Cutting completed each day", "The daily totals of the report.", "cuts_completed",
     group_by=[_group("cut_date")], measures=[{**_DAY_FIGURES[0], "label": "FABs"}, *_DAY_FIGURES[1:]], calculations=_PER_SQFT,
     totals=True, sort=_up("group_cut_date"))

_REPORT = ("Install Completion - Monthly", "/report/monthly-install-completion", "install_completion_monthly")
_add(*_REPORT, "install_completion_monthly", "Install Completion - Monthly", "Every install completed this month.", "installs_completed",
     sort=_up("install_date"), totals=True)
_add(*_REPORT, "install_completion_monthly_by_day", "Installs completed each day this month", "The daily totals of the report.",
     "installs_completed", group_by=[_group("install_date")], measures=_DAY_FIGURES, calculations=_PER_SQFT, totals=True,
     sort=_up("group_install_date"))

# ---------------------------------------------------------------- redos and revisions
_REPORT = ("Redo Analysis", "/report/redo-analysis", "redo_analysis")
_REDO_FIGURES = [_figure("count", "count", None, "Redos"), _sum("redo_sqft", "Redo sq ft"), _sum("redo_total_cost", "Redo total cost")]
for _key, _column, _name in (("department", "redo_department", "Redos by department"), ("employee", "redo_person", "Redos by employee"),
                             ("account", "account", "Redos by account")):
    _add(*_REPORT, f"redo_by_{_key}", _name, "Count, square feet and total cost. This month.", "redos", group_by=[_group(_column)],
         measures=_REDO_FIGURES, totals=True, sort=_down("value_count"), chart={"type": "bar", "values": ["value_count"]})
_add(*_REPORT, "redo_by_job", "Redos by job", "Count, square feet and total cost. This month.", "redos",
     group_by=[_group("job_number"), _group("job_name")], measures=_REDO_FIGURES, totals=True, sort=_down("value_count"))
_add(*_REPORT, "redo_by_stage", "Redos by stage", "Where the redo FABs are now. This month.", "redos",
     group_by=[_group("current_stage")], measures=_REDO_FIGURES[:1], totals=True, sort=_down("value_count"))
_add(*_REPORT, "redo_costs", "Redo total cost by FAB", "What each redo cost, highest first. This month.", "redos",
     columns=["fab_id", "job_number", "job_name", "account", "input_area", "stone_type", "stone_color", "stone_thickness", "edge",
              "cost_per_sqft", "redo_sqft", "redo_total_cost"], totals=True, sort=_down("redo_total_cost"))
_add(*_REPORT, "redo_by_month", "Redos by month", "The yearly summary: FABs cut, redos, redo rate and value for each month.",
     "redo_months", sort=_up("month_start"), totals=True)

_REPORT = ("Redos", "/performance/redos", "reportredo")
_add(*_REPORT, "redos", "Redos", "Every AG redo FAB with its reason and cost. This month.", "redos", totals=True, columns=[
    "created", "fab_type", "fab_id", "job_number", "account", "job_name", "stone_type", "stone_color", "edge", "stone_thickness",
    "input_area", "no_of_pieces", "sqft", "cost_per_sqft", "page_total_cost", "cost_of_stone", "redo_department", "redo_person", "reason", "note",
], sort=_down("created"))

_REPORT = ("Revision Analysis", "/report/report-revision", "revision_analysis")
_REVISION_COLUMNS = ["created_at", "revision_type_label", "fab_id", "fab_type", "job_number", "job_name", "account", "input_area",
                     "reason", "notes", "requested_by_name", "assigned_to_name", "original_drafter_name"]
_THIS_MONTH = _where("created_at", "this_month")
for _key, _kind in (("sales", "Sales CT"), ("shop", "Shop")):
    _add(*_REPORT, f"revisions_{_key}", f"{_kind} revisions", f"Every {_kind} revision asked for this month.", "revisions",
         columns=_REVISION_COLUMNS, filters=[_THIS_MONTH, _where("kind", "in", [_kind])], sort=_down("created_at"))
_add(*_REPORT, "revisions_by_drafter", "Revisions by original drafter", "How many of each drafter's FABs came back, by kind.", "revisions",
     group_by=[_group("original_drafter_name")], totals=True, sort=_down("value_count"), measures=[
         _figure("count", "count", None, "Revisions"),
         _figure("sales", "count", None, "Sales CT revisions", _where("kind", "in", ["Sales CT"])),
         _figure("shop", "count", None, "Shop revisions", _where("kind", "in", ["Shop"])),
         _figure("fabs", "count_distinct", "fab_id", "FABs"),
     ])
for _key, _groups in (("accounts", [_group("account")]), ("jobs", [_group("job_number"), _group("job_name")])):
    _add(*_REPORT, f"client_revisions_{_key}", f"{_key.capitalize()} with the most client revisions", "Client revisions asked for this month.",
         "revisions", filters=[_THIS_MONTH, _where("kind", "in", ["Sales CT"]), _where("revision_type_label", "in", ["Client"])],
         group_by=_groups, measures=[_figure("count", "count", None, "Client revisions")], totals=True, sort=_down("value_count"))

# ---------------------------------------------------------------- service level and time
_REPORT = ("Service Level", "/report/service-level", "service_level")
_add(*_REPORT, "service_level", "Open FABs by SLA", "Every FAB in progress with its SLA color.", "open_fabs", sort=_down("days_in_stage"))
_SLA_STAGES = ["Pre-Draft Review", "Drafting", "SCT", "Revisions", "SlabSmith", "Final Programming", "CNC"]
_add(*_REPORT, "service_level_by_stage", "SLA by stage", "Green, yellow and red FABs in each office stage.", "open_fabs",
     filters=[_where("stage", "in", _SLA_STAGES)],
     group_by=[_group("stage")], totals=True, measures=[
         *(_figure(color.lower(), "count", None, color, _where("color", "in", [color])) for color in ("Green", "Yellow", "Red")),
         _figure("count", "count", None, "In progress"), _figure("avg_days", "avg", "days_in_stage", "Average days"),
     ], calculations=[_calc("over", "Over SLA %", "value_red", "percent", "value_count", "percent")],
     chart={"type": "stacked-bar", "values": ["value_green", "value_yellow", "value_red"]})
_add(*_REPORT, "on_time", "On-time completion by month", "Completed FABs, how many were on time and the average cycle time.",
     "completed_fabs", group_by=[_group("completion_date", "month")], totals=True, sort=_up("group_completion_date"), measures=[
         _figure("count", "count", None, "Completed"), _figure("with_due", "count", "due_date", "With a due date"),
         _figure("on_time", "count", "is_on_time", "On time"), _figure("cycle", "avg", "cycle_days", "Average cycle days"),
     ], calculations=[_calc("on_time", "On time %", "value_on_time", "percent", "value_with_due", "percent")])

_REPORT = ("Time in Stage", "/report/time-in-stage", "time_in_stage")
_add(*_REPORT, "time_in_stage", "Time in Stage", "Working days each FAB spent on the Job side, the Shop side and in each stage. FABs created in the last 90 days.",
     "time_in_stage", sort=_down("total_days"), columns=[
         "fab_id", "job_number", "job_name", "account", "fab_type", "open_stage", "job_days", "shop_days", "total_days", "install_days",
         "hold_days", "hands_on_hours", *(key for key in DATA_SETS["time_in_stage"].columns if key.startswith("days_")),
     ])
_add(*_REPORT, "stage_averages", "Average days by stage", "The average time in each stage. FABs created in the last 90 days.", "stage_times",
     group_by=[_group("side"), _group("stage")], sort=_up("value_order"), measures=[
         _figure("order", "min", "stage_order", "Stage order"), _figure("fabs", "count", "days", "FABs"),
         _figure("avg", "avg", "days", "Average days"), _figure("max", "max", "days", "Longest"), _sum("days", "Total days"),
     ], chart={"type": "bar", "values": ["value_avg"]})

_REPORT = ("SLA Delays", "/report/sla-delays", "sla_delays")
_OVER = [_where("created", "last_days", 90), _where("over_sla", "is_yes")]
_CHECKED = [_where("created", "last_days", 90), _where("has_target", "is_yes")]
_add(*_REPORT, "sla_delays", "SLA delays by FAB", "Every stage that went over its target, worst first.", "stage_times", filters=_OVER,
     sort=_down("days_over"), columns=["fab_id", "job_number", "job_name", "account", "fab_type", "stage", "side", "target_days", "days",
                                       "days_over", "hold_days", "started", "finished", "still_open"])
_SLA_FIGURES = [
    _figure("fabs", "count_distinct", "fab_id", "FABs checked"),
    _figure("fabs_over", "count_distinct", "fab_id", "FABs over SLA", _where("over_sla", "is_yes")),
    _figure("stages_over", "count", "over_sla", "Stages over SLA"), _sum("days_over", "Total days over target"),
]
_add(*_REPORT, "sla_delays_by_job", "SLA delays by job", "FABs and stages over their target for each job.", "stage_times",
     filters=_CHECKED, group_by=[_group("job_number"), _group("job_name"), _group("account")], measures=_SLA_FIGURES,
     sort=_down("value_days_over"))
_add(*_REPORT, "sla_delays_by_account", "SLA delays by account", "FABs and stages over their target for each account.", "stage_times",
     filters=_CHECKED, group_by=[_group("account")], sort=_down("value_days_over"),
     measures=[_figure("jobs", "count_distinct", "job_number", "Jobs checked"), *_SLA_FIGURES])
_add(*_REPORT, "sla_delays_by_stage", "SLA delays by stage", "Which stages go over their target most.", "stage_times", filters=_CHECKED,
     group_by=[_group("stage")], sort=_down("value_days_over"), measures=[_figure("count", "count", None, "Checked"), *_SLA_FIGURES[2:]],
     calculations=[_calc("rate", "Over SLA %", "value_stages_over", "percent", "value_count", "percent")],
     chart={"type": "bar", "values": ["value_days_over"]})

_REPORT = ("Turnaround Times", "/report/turnaround-times", "turnaround_times")
_add(*_REPORT, "turnaround", "Turnaround Times", "Working days between each step for every FAB finished this month.", "turnaround",
     sort=_down("fab_id"))
_DAY_COLUMNS = ("predraft_days", "draft_days", "slabsmith_days", "revision_days", "sct_days", "final_prog_days", "cnc_days", "cut_days",
                "fab_days", "total_days")
_add(*_REPORT, "turnaround_averages", "Average turnaround by month", "The average days for each step, by month of this year.", "turnaround",
     filters=[_where("fab_complete_date", "this_year")], group_by=[_group("fab_complete_date", "month")], totals=True, measures=[
         COUNT, *(_figure(key, "avg", key) for key in _DAY_COLUMNS),
     ], chart={"type": "line", "values": ["value_total_days"]})

# ---------------------------------------------------------------- shop and overview
_REPORT = ("Shop Production Summary", "/report/shop-production-summary", "shop_production_summary")
_add(*_REPORT, "shop_production", "Shop production by stage", "FABs, square feet and progress at each shop stage now.", "shop_production",
     group_by=[_group("shop_current_stage")], totals=True, sort=_down("value_count"), measures=[
         COUNT, _sum("total_sqft", "Sq ft"), _sum("pieces", "Pieces"), _figure("work", "avg", "avg_work_percentage", "Work done"),
         _figure("done", "count", "is_completed", "Completed"), _figure("progress", "count", "in_progress", "In progress"),
     ], chart={"type": "bar", "values": ["value_count"]})
_add(*_REPORT, "shop_production_fabs", "FABs in the shop now", "Every active FAB in the shop with its shop stage and progress.",
     "shop_production", totals=True, sort=_up("shop_current_stage"))

_REPORT = ("Stage Status", "/report/owner-overview", "stage_status")
_add(*_REPORT, "stage_status", "FABs in each stage", "How many FABs wait in each stage now.", "stage_status", totals=True,
     group_by=[_group("stage")], measures=[_sum("count", "FABs")], sort=_down("value_count"), chart={"type": "bar", "values": ["value_count"]})
_add(*_REPORT, "fab_money", "FABs, revenue and gross profit by month", "FABs created each month of this year, with the margin.", "fabs",
     filters=[_where("created_at", "this_year")], group_by=[_group("created_at", "month")], totals=True, measures=[
         COUNT, _figure("jobs", "count_distinct", "job_number", "Jobs"), _sum("total_sqft", "Sq ft"), _sum("revenue", "Revenue"), _sum("gp", "Gross profit"),
     ], calculations=[_calc("margin", "Gross margin %", "value_gp", "percent", "value_revenue", "percent")],
     chart={"type": "bar", "values": ["value_revenue", "value_gp"]})

_REPORT = ("Shop Status", "/report/shop-status", "shop_status")
_add(*_REPORT, "shop_status", "Shop Status", "The totals of the report as they are now.", "shop_status")
_add(*_REPORT, "shop_status_stages", "Shop Status by stage", "The table of the report: FABs, age and square feet in each shop stage now.",
     "shop_status_stages", totals=True, sort=_down("fab_count"))

_REPORT = ("Install & Template Trends", "/report/weekly-trends", "install_template_trends")
_add(*_REPORT, "weekly_trends", "Install & Template Trends", "Each week's FABs, installs, revenue and square feet. Last 12 weeks.",
     "weekly_trends", sort=_up("week_start"), totals=True)
_add(*_REPORT, "weekly_trends_chart", "Square feet installed and templated by week", "The same weeks as a line chart.", "weekly_trends",
     group_by=[_group("week_start", "week")], totals=True, sort=_up("group_week_start"),
     measures=[_sum("sqft_installed", "Sq ft installed"), _sum("sqft_templated", "Sq ft templated"), _sum("sqft_not_templated", "Sq ft not templated")],
     chart={"type": "line", "values": ["value_sqft_installed", "value_sqft_templated"]})

_REPORT = ("Installation & Template", "/performance/installation-template", "installation_template")
_add(*_REPORT, "installation_template", "Installation & Template", "Hours and square feet for each person and job. Timers started in the last 7 days.",
     "site_work", totals=True, sort=_down("activity_date"))
_add(*_REPORT, "installation_template_people", "Installation & Template by person", "Hours, jobs and square feet for each templater and installer.",
     "site_work", group_by=[_group("department"), _group("installer")], totals=True, sort=_down("value_hours"), measures=[
         _figure("count", "count", None, "Jobs"), _sum("hours", "Hours"), _sum("sq_ft_installed", "Sq ft done"),
         _sum("sq_ft_incomplete", "Sq ft not done"),
     ], calculations=[_calc("rate", "Sq ft per hour", "value_sq_ft_installed", "divide", "value_hours")])

# ---------------------------------------------------------------- labor cost
_REPORT = ("Shop Labor Costs - Weekly", "/report/weekly-fabrication-cost", "shop_labor_costs_weekly")
_SHOP_KEYS = [key for key in DATA_SETS["shop_labor_weeks"].columns if key not in ("report_month", "week_ending")]
_add(*_REPORT, "shop_labor", "Shop Labor Costs - Weekly", "Every figure of the report, one row for each week of this month.",
     "shop_labor_weeks", columns=["week_ending", *_SHOP_KEYS], sort=_up("week_ending"))
_add(*_REPORT, "shop_labor_months", "Shop labor costs by month", "The yearly table: one row for each month.", "shop_labor_months",
     columns=["report_month", *(key for key in _SHOP_KEYS)], sort=_up("report_month"))

_INSTALL_KEYS = [key for key in DATA_SETS["installer_labor_weeks"].columns if key not in ("team", "report_month", "week_ending")]
_THIS = _where("report_month", "this_month")
for _team, _path in (("Alpha Granite", ""), ("Subs", "-subs"), ("Combined", "-combined")):
    _REPORT = (f"Installer Labor Costs - Weekly - {_team}", f"/report/weekly-installer-cost{_path}", "installer_labor_costs_weekly")
    _slug = _team.lower().replace(" ", "_")
    _add(*_REPORT, f"installer_labor_{_slug}", f"Installer Labor Costs - {_team}", "Every figure of the report, one row for each week of this month.",
         "installer_labor_weeks", columns=["week_ending", *_INSTALL_KEYS], filters=[_THIS, _where("team", "in", [_team])], sort=_up("week_ending"))
    _add(*_REPORT, f"installer_labor_months_{_slug}", f"Installer labor costs by month - {_team}", "The yearly table: one row for each month.",
         "installer_labor_months", columns=["report_month", *_INSTALL_KEYS],
         filters=[_where("report_month", "this_year"), _where("team", "in", [_team])], sort=_up("report_month"))
