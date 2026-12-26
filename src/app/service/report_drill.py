"""Drill-down: from a figure in a report to the FABs (and jobs) behind it.

While a report is worked out it notes, for each figure, the FAB of every record it counts
(``ReportFigures``). A figure is then addressed by a *drill key*, which is the report, the
filters it was run with and the figure's name:

    redo-analysis?start_date=2026-12-01&end_date=2026-12-31&figure=department:4

``GET /reports/drill``, ``GET /fabs?drill=`` and ``GET /jobs?drill=`` run the same report code
again with those filters and take the records it noted, so a list is always exactly the set
the figure counts, whatever its size. Nothing is stored, and the key can sit in a page's URL.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Awaitable, Callable, Iterable, Optional
from urllib.parse import parse_qsl, urlencode

from sqlalchemy import bindparam, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.database.fab import Fab
from src.app.database.fab_visibility import INCLUDE_REMOVED_FABS
from src.app.utils.helpers import error_response
from src.app.utils.permissions import PermissionChecker

FAB_UNIT = ("FAB", "FABs")


@dataclass
class Figure:
    label: str
    unit: tuple[str, str] = FAB_UNIT  # what the figure counts, singular and plural
    # Why one FAB can be counted more than once; shown when the record and FAB counts differ.
    why: Optional[str] = None
    fab_ids: list[Optional[int]] = field(default_factory=list)  # one entry per record counted

    @property
    def count(self) -> int:
        return len(self.fab_ids)

    @property
    def distinct_fab_ids(self) -> list[int]:
        return sorted({fab_id for fab_id in self.fab_ids if fab_id is not None})


class ReportFigures:
    """The records behind each figure of one run of a report."""

    def __init__(self, report: str, period: str = "All dates", **filters: Any):
        self.report = report
        self.period = period
        self.filters = {key: _as_text(value) for key, value in filters.items() if value is not None}
        self.figures: dict[str, Figure] = {}

    def define(self, name: str, label: str, unit: tuple[str, str] = FAB_UNIT, why: Optional[str] = None) -> Figure:
        return self.figures.setdefault(name, Figure(label, unit, why))

    def add(self, name: str, fab_ids: Iterable[Optional[int]]) -> None:
        self.figures[name].fab_ids.extend(fab_ids)

    def key(self, name: str) -> str:
        return f"{self.report}?{urlencode({**self.filters, 'figure': name})}"

    def drill(self, name: str, list_key: str = "fabs") -> Optional[dict]:
        """Where a figure's records can be opened, or None when it counts nothing."""
        figure = self.figures.get(name)
        if figure is None or not figure.count:
            return None
        return {
            "list_key": list_key,
            "filters": {"drill": self.key(name)},
            "count": figure.count,
            "fab_count": len(figure.distinct_fab_ids),
        }

    def drills(self, **names: str) -> dict:
        """Drills for several figures at once: ``drills(redo_count="department:4")``."""
        return {field_name: self.drill(name) for field_name, name in names.items()}


def _as_text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return value.isoformat() if isinstance(value, (date, datetime)) else str(value)


def day_text(day: date) -> str:
    return f"{day:%b} {day.day}, {day.year}"


def period_text(start: Optional[date], end: Optional[date]) -> str:
    if start and end:
        return day_text(start) if start == end else f"{day_text(start)} to {day_text(end)}"
    if start:
        return f"From {day_text(start)}"
    return f"Until {day_text(end)}" if end else "All dates"


def without_drills(value: Any) -> Any:
    """The report without its drill keys, for exports and other readers that only want figures."""
    if isinstance(value, dict):
        return {key: without_drills(item) for key, item in value.items() if key not in {"drills", "summary_drills"}}
    if isinstance(value, list):
        return [without_drills(item) for item in value]
    return value


# --------------------------------------------------------------------------------------
# Opening a drill key
# --------------------------------------------------------------------------------------

@dataclass
class DrillReport:
    title: str
    build: Callable[..., Awaitable[ReportFigures]]
    params: dict[str, Callable[[str], Any]]
    permission: Optional[str] = None  # action menu code, for reports that check one


_REPORTS: dict[str, DrillReport] = {}


def register_report(name: str, **values: Any) -> None:
    """Called by each report's router, so that this module need not import the routers."""
    _REPORTS[name] = DrillReport(**values)


def read_bool(value: str) -> bool:
    return value == "true"


async def open_figure(db: AsyncSession, key: str, user: Any) -> tuple[DrillReport, ReportFigures, Figure]:
    name, _, query = key.partition("?")
    report = _REPORTS.get(name)
    values = dict(parse_qsl(query))
    figure_name = values.pop("figure", None)
    if report is None or not figure_name or not values.keys() <= report.params.keys():
        raise error_response("This report link is not valid. Open the figure from the report again.", 400)
    try:
        params = {param: report.params[param](value) for param, value in values.items()}
    except ValueError:
        raise error_response("This report link is not valid. Open the figure from the report again.", 400)
    if report.permission:
        await PermissionChecker(report.permission, "read")(db=db, current_user=user)
    figures = await report.build(db, **params)
    # A figure that has dropped to nothing since the link was made is an empty list, not an error.
    return report, figures, figures.figures.get(figure_name) or Figure("No records")


def fab_ids_condition(fab_ids: list[int]):
    # Written into the statement: a figure can cover more FABs than Postgres allows parameters.
    return Fab.id.in_(bindparam("drill_fab_ids", value=fab_ids, expanding=True, literal_execute=True))


async def fabs_behind(db: AsyncSession, key: str, user: Any):
    """Condition limiting a FAB query to the figure's FABs.

    Some reports count installs and templates of FABs archived or deleted since. The list
    includes those too, or it would be shorter than the figure.
    """
    _, _, figure = await open_figure(db, key, user)
    db.info[INCLUDE_REMOVED_FABS] = True
    return fab_ids_condition(figure.distinct_fab_ids)


async def jobs_behind(db: AsyncSession, key: str, user: Any) -> list[int]:
    """IDs of the jobs that the figure's FABs belong to."""
    condition = await fabs_behind(db, key, user)
    return list((await db.execute(select(Fab.job_id).where(condition, Fab.job_id.is_not(None)).distinct())).scalars())
