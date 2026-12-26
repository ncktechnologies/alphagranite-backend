"""Reporting v2: time per FAB on the Job side vs the Shop side, and SLA delays.

* ``GET /reports/time-in-stage``                 one row per FAB
* ``GET /reports/time-in-stage/fabs/{fab_id}``   one FAB's stage-by-stage timeline
* ``GET /reports/sla-delays?level=fab|job|account``

All figures come from ``service/fab_timeline.py`` (see its docstring for the source of
every stage) and ``service/sla_delays.py``. Days are working days, Monday to Friday.
``format=csv`` streams every row that matches the filters, not only the first ``limit``.
"""
from __future__ import annotations

import csv
import io
from dataclasses import asdict
from datetime import date, datetime
from typing import Callable, Iterable, Optional, Sequence

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.database import get_db
from src.app.database.user import User
from src.app.service import sla_delays
from src.app.service.fab_timeline import (
    INSTALL_SIDE,
    JOB_SIDE,
    SHOP_SIDE,
    SIDE_LABELS,
    STAGE_BY_KEY,
    STAGES,
    FabTimeline,
    TimelineFilters,
    load_fab_timelines,
)
from src.app.service.report_drill import ReportFigures, period_text, read_bool, register_report
from src.app.utils.helpers import app_now, error_response, success_response
from src.app.utils.permissions import PermissionChecker

router = APIRouter(prefix="/reports", tags=["Reports"])

# Action menu codes (Roles & Permissions); seeded by the 20261226_12xxxx migrations.
TIME_IN_STAGE_PERMISSION = "time_in_stage"
SLA_DELAYS_PERMISSION = "sla_delays"

DAY_RULE = "Working days: Monday to Friday. Saturdays and Sundays are not counted."
_SIDE_PATTERN = f"^({JOB_SIDE}|{SHOP_SIDE}|{INSTALL_SIDE})$"


def _timeline_filters(
    start_date: Optional[date] = Query(None, description="Inclusive start date (YYYY-MM-DD)"),
    end_date: Optional[date] = Query(None, description="Inclusive end date (YYYY-MM-DD)"),
    date_basis: str = Query(
        "created",
        pattern="^(created|shop_completion)$",
        description="Which date the range applies to: the FAB's created date, or its shop est. completion "
                    "date (the date Turnaround Times uses)",
    ),
    account_id: Optional[int] = Query(None, gt=0),
    job_id: Optional[int] = Query(None, gt=0),
    job_number: Optional[str] = Query(None, description="Job number (contains)"),
    fab_id: Optional[int] = Query(None, gt=0),
    fab_type: Optional[str] = Query(None, description="FAB type (exact, any case)"),
) -> TimelineFilters:
    if start_date is not None and end_date is not None and start_date > end_date:
        raise error_response("The start date must be on or before the end date.", 400)
    return TimelineFilters(
        start_date=start_date,
        end_date=end_date,
        date_basis=date_basis,
        account_id=account_id,
        job_id=job_id,
        job_number=job_number,
        fab_id=fab_id,
        fab_type=fab_type,
    )


def _checked_stage(stage: Optional[str]) -> Optional[str]:
    if stage is None or not stage.strip():
        return None
    key = stage.strip().lower()
    if key not in STAGE_BY_KEY:
        raise error_response(
            f"Unknown stage '{stage}'. Use one of: {', '.join(s.key for s in STAGES)}.", 400
        )
    return key


def _filters_echo(filters: TimelineFilters, **extra) -> dict:
    return {
        "start_date": filters.start_date.isoformat() if filters.start_date else None,
        "end_date": filters.end_date.isoformat() if filters.end_date else None,
        "date_basis": filters.date_basis,
        "account_id": filters.account_id,
        "job_id": filters.job_id,
        "job_number": filters.job_number,
        "fab_id": filters.fab_id,
        "fab_type": filters.fab_type,
        **extra,
    }


def _stage_catalogue() -> list[dict]:
    return [
        {
            "key": stage.key,
            "label": stage.label,
            "side": stage.side,
            "side_label": SIDE_LABELS[stage.side],
            "in_total": stage.in_total,
            "source": stage.source,
            "note": stage.inside_note,
            "turnaround_field": stage.turnaround_field,
        }
        for stage in STAGES
    ]


def _csv_response(filename: str, headers: Sequence[str], rows: Iterable[Sequence]) -> StreamingResponse:
    def generate():
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        buffer.write("\ufeff")  # so Excel reads it as UTF-8
        writer.writerow(headers)
        for row in rows:
            writer.writerow(["" if value is None else value for value in row])
            if buffer.tell() > 64_000:
                yield buffer.getvalue()
                buffer.seek(0)
                buffer.truncate(0)
        yield buffer.getvalue()

    return StreamingResponse(
        generate(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}-{app_now().date().isoformat()}.csv"'},
    )


def _fab_drill(**filters) -> dict:
    """Where a figure's records can be opened: the View All Fabs list, pre-filtered."""
    return {"list_key": "fabs", "filters": {key: value for key, value in filters.items() if value is not None}}


# --------------------------------------------------------------------------------------
# Time in stage
# --------------------------------------------------------------------------------------

def time_in_stage_row(timeline: FabTimeline, over_sla_stages: int = 0) -> dict:
    facts = timeline.facts
    open_interval = timeline.open_interval
    return {
        "fab_id": facts.fab_id,
        "job_id": facts.job_id,
        "job_number": facts.job_number,
        "job_name": facts.job_name,
        "account_id": facts.account_id,
        "account_name": facts.account_name,
        "fab_type": facts.fab_type,
        "input_area": facts.input_area,
        "current_stage": facts.current_stage,
        "created_at": facts.created_at.isoformat(timespec="seconds") if facts.created_at else None,
        "on_hold_now": facts.on_hold_now,
        "in_progress": open_interval is not None,
        "open_stage": open_interval.stage if open_interval else None,
        "open_stage_label": open_interval.label if open_interval else None,
        "job_days": timeline.job_days,
        "shop_days": timeline.shop_days,
        "total_days": timeline.total_days,
        "install_days": timeline.install_days,
        "on_hold_days": timeline.on_hold_days,
        "active_work_minutes": timeline.active_work_minutes,
        "job_active_work_minutes": timeline.job_active_work_minutes,
        "shop_active_work_minutes": timeline.shop_active_work_minutes,
        "waiting_minutes": timeline.waiting_minutes,
        "top_stages": timeline.top_stages(3),
        "stage_days": timeline.stage_days(),
        "over_sla_stages": over_sla_stages,
        "notes": timeline.notes,
        "drill": _fab_drill(fab_id=facts.fab_id),
    }


def summarize_time_in_stage(rows: Sequence[dict]) -> dict:
    """Figures for the widgets: sums and averages of the rows, nothing else."""
    def average(key: str) -> tuple[Optional[float], int, int]:
        values = [row[key] for row in rows if row[key] is not None]
        return (round(sum(values) / len(values), 2) if values else None), len(values), sum(values)

    avg_job, job_count, job_total = average("job_days")
    avg_shop, shop_count, shop_total = average("shop_days")
    avg_total, total_count, total_total = average("total_days")
    return {
        "fab_count": len(rows),
        "in_progress_count": sum(1 for row in rows if row["in_progress"]),
        "on_hold_now_count": sum(1 for row in rows if row["on_hold_now"]),
        "fabs_with_job_days": job_count,
        "fabs_with_shop_days": shop_count,
        "fabs_with_total_days": total_count,
        "total_job_days": job_total,
        "total_shop_days": shop_total,
        "total_days": total_total,
        "avg_job_days": avg_job,
        "avg_shop_days": avg_shop,
        "avg_total_days": avg_total,
        "total_on_hold_days": sum(row["on_hold_days"] for row in rows),
        "fabs_over_target": sum(1 for row in rows if row["over_sla_stages"] > 0),
    }


def time_in_stage_series(rows: Sequence[dict]) -> dict:
    """Average days per stage. Each stage is averaged over the FABs that have time on its
    side, so the stages counted in a side's total add up to that side's average."""
    side_counts = {
        JOB_SIDE: sum(1 for row in rows if row["job_days"] is not None),
        SHOP_SIDE: sum(1 for row in rows if row["shop_days"] is not None),
        INSTALL_SIDE: sum(1 for row in rows if row["install_days"] is not None),
    }
    series = []
    for stage in STAGES:
        days = [row["stage_days"].get(stage.key) for row in rows]
        days = [value for value in days if value is not None]
        denominator = side_counts[stage.side]
        series.append({
            "stage": stage.key,
            "label": stage.label,
            "side": stage.side,
            "in_total": stage.in_total,
            "fab_count": len(days),
            "total_days": sum(days),
            "avg_days": round(sum(days) / denominator, 2) if denominator else None,
        })
    return {"avg_days_by_stage": series}


def _time_in_stage_csv(rows: Sequence[dict]) -> StreamingResponse:
    stage_columns = [stage for stage in STAGES]
    headers = [
        "FAB ID", "Job #", "Job name", "Account", "FAB type", "Current stage", "On hold now", "Still in progress",
        "Job side (working days)", "Shop side (working days)", "Total (working days)", "Install (working days)",
        "On hold (working days)", "Hands-on time (hours)", "Waiting (hours, weekdays)",
        "Longest stages",
        *[f"{stage.label} (working days)" for stage in stage_columns],
        "Notes",
    ]

    def lines():
        for row in rows:
            yield [
                row["fab_id"], row["job_number"], row["job_name"], row["account_name"], row["fab_type"],
                row["open_stage_label"] or row["current_stage"],
                "Yes" if row["on_hold_now"] else "No",
                "Yes" if row["in_progress"] else "No",
                row["job_days"], row["shop_days"], row["total_days"], row["install_days"], row["on_hold_days"],
                round(row["active_work_minutes"] / 60, 2), round(row["waiting_minutes"] / 60, 2),
                "; ".join(f"{top['label']} {top['days']}" for top in row["top_stages"]),
                *[row["stage_days"].get(stage.key) for stage in stage_columns],
                " ".join(row["notes"]),
            ]

    return _csv_response("time-in-stage", headers, lines())


@router.get("/time-in-stage")
async def get_time_in_stage_report(
    filters: TimelineFilters = Depends(_timeline_filters),
    stage: Optional[str] = Query(None, description="Only FABs with time recorded in this stage (stage key)"),
    side: Optional[str] = Query(None, pattern=_SIDE_PATTERN, description="Only FABs with time on this side"),
    limit: int = Query(2000, ge=1, le=10000, description="Most rows to return as JSON (CSV returns every row)"),
    format: str = Query("json", pattern="^(json|csv)$"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(PermissionChecker(TIME_IN_STAGE_PERMISSION, "read")),
):
    """Time each FAB spent on the Job side and the Shop side, in working days."""
    _ = current_user
    stage_key = _checked_stage(stage)
    now = app_now()
    rows, figures = await _time_in_stage(db, filters, stage_key, side, now)

    if format == "csv":
        return _time_in_stage_csv(rows)

    return success_response(
        {
            "title": "Time in Stage",
            "day_rule": DAY_RULE,
            "generated_at": now.isoformat(timespec="seconds"),
            "filters": _filters_echo(filters, stage=stage_key, side=side),
            "stages": _stage_catalogue(),
            "summary": summarize_time_in_stage(rows),
            "summary_drills": figures.drills(fab_count="fabs", fabs_over_target="over_target"),
            "series": time_in_stage_series(rows),
            "total": len(rows),
            "truncated": len(rows) > limit,
            "rows": rows[:limit],
        },
        "Time in stage report generated",
    )


def _report_figures(report: str, filters: TimelineFilters, **extra) -> ReportFigures:
    dates = "Shop completion" if filters.date_basis == "shop_completion" else "FABs created"
    has_dates = filters.start_date or filters.end_date
    period = f"{dates} {period_text(filters.start_date, filters.end_date)}" if has_dates else "All dates"
    return ReportFigures(report, period, **asdict(filters), **extra)


async def _time_in_stage(
    db: AsyncSession, filters: TimelineFilters, stage_key: Optional[str], side: Optional[str], now: datetime
) -> tuple[list[dict], ReportFigures]:
    timelines = await load_fab_timelines(db, filters, now)
    targets = await sla_delays.load_sla_targets(db)

    rows = []
    for timeline in timelines:
        if stage_key is not None and timeline.stage_days().get(stage_key) is None:
            continue
        if side is not None and {
            JOB_SIDE: timeline.job_days, SHOP_SIDE: timeline.shop_days, INSTALL_SIDE: timeline.install_days,
        }[side] is None:
            continue
        over_sla = sum(1 for check in sla_delays.check_timeline(timeline, targets) if check.breached)
        rows.append(time_in_stage_row(timeline, over_sla))

    figures = _report_figures("time-in-stage", filters, stage=stage_key, side=side)
    where = f" with time in {STAGE_BY_KEY[stage_key].label}" if stage_key else f" with time on the {SIDE_LABELS[side]}" if side else ""
    figures.define("fabs", f"FABs{where}")
    figures.define("over_target", f"FABs{where} with a stage over its SLA target")
    figures.add("fabs", [row["fab_id"] for row in rows])
    figures.add("over_target", [row["fab_id"] for row in rows if row["over_sla_stages"] > 0])
    return rows, figures


@router.get("/time-in-stage/fabs/{fab_id}")
async def get_fab_stage_timeline(
    fab_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(PermissionChecker(TIME_IN_STAGE_PERMISSION, "read")),
):
    """One FAB's stage-by-stage timeline, with hold periods and each stage's SLA result."""
    _ = current_user
    now = app_now()
    timelines = await load_fab_timelines(db, TimelineFilters(fab_id=fab_id), now)
    if not timelines:
        raise error_response("FAB not found", 404)
    timeline = timelines[0]
    targets = await sla_delays.load_sla_targets(db)
    checks = {check.interval.stage: check for check in sla_delays.check_timeline(timeline, targets)}

    intervals = []
    for interval in timeline.intervals:
        check = checks.get(interval.stage)
        intervals.append({
            **interval.as_dict(),
            "sla": {
                "target_days": check.target.target_days,
                "at_risk_days": check.target.at_risk_days,
                "status": check.status,
                "status_label": sla_delays.STATUS_LABELS[check.status],
                "delay_days": check.delay_days,
            } if check else None,
        })

    return success_response(
        {
            **time_in_stage_row(timeline, sum(1 for check in checks.values() if check.breached)),
            "day_rule": DAY_RULE,
            "generated_at": now.isoformat(timespec="seconds"),
            "intervals": intervals,
            "hold_periods": [
                {
                    "started_at": start.isoformat(timespec="seconds"),
                    "ended_at": end.isoformat(timespec="seconds") if end else None,
                }
                for start, end in timeline.facts.hold_periods
            ],
        },
        "FAB stage timeline generated",
    )


# --------------------------------------------------------------------------------------
# SLA delays
# --------------------------------------------------------------------------------------

_SLA_LEVELS: dict[str, tuple[Callable, list[tuple[str, str]]]] = {
    "fab": (sla_delays.fab_rows, [
        ("FAB ID", "fab_id"), ("Job #", "job_number"), ("Job name", "job_name"), ("Account", "account_name"),
        ("FAB type", "fab_type"), ("Stage", "stage_label"), ("Side", "side"),
        ("Target (working days)", "target_days"), ("Actual (working days)", "actual_days"),
        ("Days over target", "delay_days"), ("On hold (working days)", "on_hold_days"),
        ("Stage started", "entered_at"), ("Stage finished", "exited_at"), ("Still in progress", "is_open"),
    ]),
    "job": (sla_delays.job_rows, [
        ("Job #", "job_number"), ("Job name", "job_name"), ("Account", "account_name"),
        ("FABs checked", "fabs_measured"), ("FABs over SLA", "fabs_breached"),
        ("Stages over SLA", "breached_stages"), ("Total days over target", "total_delay_days"),
        ("Worst stage", "worst_stage_label"), ("Worst stage days over target", "worst_stage_delay_days"),
    ]),
    "account": (sla_delays.account_rows, [
        ("Account", "account_name"), ("Jobs checked", "jobs_measured"), ("Jobs over SLA", "jobs_breached"),
        ("FABs checked", "fabs_measured"), ("FABs over SLA", "fabs_breached"),
        ("Stages over SLA", "breached_stages"), ("Total days over target", "total_delay_days"),
        ("Worst stage", "worst_stage_label"), ("Worst stage days over target", "worst_stage_delay_days"),
    ]),
}


def _sla_drill(level: str, row: dict) -> dict:
    if level == "account":
        return _fab_drill(account_id=row["account_id"])
    if level == "job":
        return _fab_drill(job_id=row["job_id"])
    return _fab_drill(fab_id=row["fab_id"])


@router.get("/sla-delays")
async def get_sla_delays_report(
    level: str = Query("fab", pattern="^(fab|job|account)$", description="fab, job or account"),
    filters: TimelineFilters = Depends(_timeline_filters),
    stage: Optional[str] = Query(None, description="Only this stage (stage key)"),
    side: Optional[str] = Query(None, pattern=f"^({JOB_SIDE}|{SHOP_SIDE})$", description="Only stages on this side"),
    exclude_hold_days: bool = Query(False, description="Take days on hold out of each stage before comparing"),
    include_on_time: bool = Query(
        False, description="Job and account levels: also list the ones with no stage over SLA"
    ),
    limit: int = Query(2000, ge=1, le=10000, description="Most rows to return as JSON (CSV returns every row)"),
    format: str = Query("json", pattern="^(json|csv)$"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(PermissionChecker(SLA_DELAYS_PERMISSION, "read")),
):
    """Stages that went over their SLA target, per FAB, rolled up per job or per account."""
    _ = current_user
    stage_key = _checked_stage(stage)
    now = app_now()
    checks, targets, figures = await _sla_delays(db, filters, stage_key, side, exclude_hold_days, now)

    build_rows, csv_columns = _SLA_LEVELS[level]
    rows = build_rows(checks) if level == "fab" else build_rows(checks, include_on_time)
    for row in rows:
        row["drill"] = _sla_drill(level, row)

    if format == "csv":
        def lines():
            for row in rows:
                yield [
                    ("Yes" if row[key] else "No") if isinstance(row[key], bool) else row[key]
                    for _header, key in csv_columns
                ]
        return _csv_response(f"sla-delays-by-{level}", [header for header, _key in csv_columns], lines())

    return success_response(
        {
            "title": "SLA Delays",
            "level": level,
            "day_rule": DAY_RULE,
            "generated_at": now.isoformat(timespec="seconds"),
            "filters": _filters_echo(
                filters, stage=stage_key, side=side, exclude_hold_days=exclude_hold_days,
                include_on_time=include_on_time,
            ),
            "stages": _stage_catalogue(),
            "stages_without_target": sla_delays.stages_without_target(targets),
            "summary": sla_delays.summarize(checks),
            # At job level the rows are jobs, so the figures open Manage Jobs.
            "summary_drills": {
                name: figures.drill(figure, "jobs" if level == "job" else "fabs")
                for name, figure in (
                    ("fabs_measured", "checked"), ("fabs_breached", "breached"), ("breached_stages", "breached_stages"),
                )
            },
            "series": sla_delays.build_series(checks, now),
            "total": len(rows),
            "truncated": len(rows) > limit,
            "rows": rows[:limit],
        },
        "SLA delays report generated",
    )


async def _sla_delays(
    db: AsyncSession, filters: TimelineFilters, stage_key: Optional[str], side: Optional[str], exclude_hold_days: bool,
    now: datetime,
) -> tuple[list[sla_delays.StageCheck], sla_delays.SlaTargets, ReportFigures]:
    timelines = await load_fab_timelines(db, filters, now)
    targets = await sla_delays.load_sla_targets(db)

    checks = []
    for timeline in timelines:
        for check in sla_delays.check_timeline(timeline, targets, exclude_hold_days):
            if stage_key is not None and check.interval.stage != stage_key:
                continue
            if side is not None and check.interval.side != side:
                continue
            checks.append(check)

    figures = _report_figures("sla-delays", filters, stage=stage_key, side=side, exclude_hold_days=exclude_hold_days)
    where = f" in {STAGE_BY_KEY[stage_key].label}" if stage_key else f" on the {SIDE_LABELS[side]}" if side else ""
    figures.define("checked", f"FABs checked against SLA targets{where}")
    figures.define("breached", f"FABs over SLA{where}")
    figures.define(
        "breached_stages", f"Stages over SLA{where}", ("stage", "stages"),
        "A FAB is counted once for each of its stages over SLA.",
    )
    breaches = [check.timeline.facts.fab_id for check in checks if check.breached]
    figures.add("checked", {check.timeline.facts.fab_id for check in checks})
    figures.add("breached", set(breaches))
    figures.add("breached_stages", breaches)
    return checks, targets, figures


async def _time_in_stage_figures(
    db: AsyncSession, stage: Optional[str] = None, side: Optional[str] = None, **filters
) -> ReportFigures:
    return (await _time_in_stage(db, TimelineFilters(**filters), _checked_stage(stage), side, app_now()))[1]


async def _sla_delays_figures(
    db: AsyncSession, stage: Optional[str] = None, side: Optional[str] = None, exclude_hold_days: bool = False, **filters
) -> ReportFigures:
    return (await _sla_delays(
        db, TimelineFilters(**filters), _checked_stage(stage), side, exclude_hold_days, app_now()
    ))[2]


_FILTER_PARAMS = {
    "start_date": date.fromisoformat, "end_date": date.fromisoformat, "date_basis": str, "account_id": int,
    "job_id": int, "job_number": str, "fab_id": int, "fab_type": str, "stage": str, "side": str,
}
register_report(
    "time-in-stage", title="Time in Stage", build=_time_in_stage_figures, params=_FILTER_PARAMS,
    permission=TIME_IN_STAGE_PERMISSION,
)
register_report(
    "sla-delays", title="SLA Delays", build=_sla_delays_figures,
    params={**_FILTER_PARAMS, "exclude_hold_days": read_bool}, permission=SLA_DELAYS_PERMISSION,
)
