"""Checks a report definition against the catalogue, builds its query and runs it.

A report is either a list of rows (``columns``) or a summary (``group_by`` and ``measures``).
Both can have ``calculations`` and a totals row.
"""
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, AsyncIterator, Literal, Optional, Union

from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import Date, Float, and_, cast, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.expression import FunctionElement

from src.app.custom_reports.catalog import (
    CHOICE,
    COST,
    DATE,
    JOB_VALUE,
    MONEY,
    NUMBER,
    PERCENT,
    REVENUE,
    TEXT,
    YES_NO,
    DataSet,
    ReportColumn,
)
from src.app.custom_reports.data_sets import DATA_SETS
from src.app.custom_reports.report_data import ROWS, loader_window
from src.app.utils.csv_export import EXPORT_BATCH_SIZE
from src.app.utils.helpers import app_today, error_response

MAX_COLUMNS = 40
MAX_FILTERS = 20
MAX_GROUPS = 4
MAX_MEASURES = 20
MAX_CALCULATIONS = 10
MAX_CHOICES = 500
MAX_TEXT = 200

# Any one of these (menu code, action) lets a user see the money columns, the same rule the
# FAB details page uses.
MONEY_ACCESS: dict[str, tuple[tuple[str, str], ...]] = {
    REVENUE: (("view_all_fabs", "read"), ("view_all_fabs", "create")),
    COST: (("cost_of_stone", "read"), ("view_all_fabs", "create")),
    JOB_VALUE: (("jobs", "read"),),
}

_EMPTY = ("is_empty", "is_not_empty")
OPERATORS: dict[str, tuple[str, ...]] = {
    TEXT: ("contains", "not_contains", "equals", "starts_with", *_EMPTY),
    CHOICE: ("in", "not_in", *_EMPTY),
    NUMBER: ("equals", "gte", "lte", "between", *_EMPTY),
    MONEY: ("equals", "gte", "lte", "between", *_EMPTY),
    PERCENT: ("equals", "gte", "lte", "between", *_EMPTY),
    DATE: ("between", "on", "on_or_after", "on_or_before", "today", "this_week", "last_week", "this_month", "last_month",
           "this_year", "last_year", "last_days", "next_days", *_EMPTY),
    YES_NO: ("is_yes", "is_no"),
}


class ReportFilter(BaseModel):
    column: str = Field(max_length=60)
    operator: str = Field(max_length=30)
    value: Any = None
    value_to: Any = None


class ReportSort(BaseModel):
    column: str = Field(max_length=60)
    direction: Literal["asc", "desc"] = "asc"


class ReportGroup(BaseModel):
    """One row for each value of the column; a date can be grouped by period."""

    key: str = Field(pattern=r"^group_[a-z0-9_]{1,30}$")
    column: str = Field(max_length=60)
    by: Optional[Literal["day", "week", "month", "quarter", "year"]] = None


class ReportMeasure(BaseModel):
    """A figure for each group. ``where`` limits it to some of the group's rows."""

    key: str = Field(pattern=r"^value_[a-z0-9_]{1,30}$")
    function: Literal["count", "count_distinct", "sum", "avg", "min", "max"]
    column: Optional[str] = Field(default=None, max_length=60)
    where: Optional[ReportFilter] = None
    label: Optional[str] = Field(default=None, max_length=60)


class ReportCalculation(BaseModel):
    """Two figures of the same row put together. A side is a column's key or a number."""

    key: str = Field(pattern=r"^calc_[a-z0-9_]{1,30}$")
    label: str = Field(min_length=1, max_length=60)
    left: Union[float, str]
    operator: Literal["add", "subtract", "multiply", "divide", "percent"]
    right: Union[float, str]
    format: Literal["number", "money", "percent"] = "number"


class ReportChart(BaseModel):
    """Drawn from a summary: the groups along the axis, the chosen figures as bars or lines."""

    type: Literal["bar", "stacked-bar", "line"] = "bar"
    values: list[str] = Field(min_length=1, max_length=4)


class ReportDefinition(BaseModel):
    dataset: str = Field(max_length=40)
    columns: list[str] = Field(default_factory=list, max_length=MAX_COLUMNS)
    filters: list[ReportFilter] = Field(default_factory=list, max_length=MAX_FILTERS)
    sort: Optional[ReportSort] = None
    group_by: list[ReportGroup] = Field(default_factory=list, max_length=MAX_GROUPS)
    measures: list[ReportMeasure] = Field(default_factory=list, max_length=MAX_MEASURES)
    calculations: list[ReportCalculation] = Field(default_factory=list, max_length=MAX_CALCULATIONS)
    totals: bool = False
    chart: Optional[ReportChart] = None

    @field_validator("columns")
    @classmethod
    def _each_once(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("A column can be used only once")
        return value

    @property
    def is_summary(self) -> bool:
        return bool(self.group_by or self.measures)

    @model_validator(mode="after")
    def _something_to_show(self):
        if self.is_summary and not self.measures:
            raise ValueError("Add at least one figure to the summary")
        if not self.is_summary and not self.columns:
            raise ValueError("Add at least one column")
        keys = [item.key for item in (*self.group_by, *self.measures, *self.calculations)]
        if len(set(keys)) != len(keys):
            raise ValueError("Two parts of the report have the same key")
        return self


def _refuse(message: str, status: int = 400):
    return error_response(message, status)


def data_set_for(key: str) -> DataSet:
    data_set = DATA_SETS.get(key)
    if data_set is None:
        raise _refuse(f"Unknown data set '{key}'")
    return data_set


def column_for(data_set: DataSet, key: str) -> ReportColumn:
    column = data_set.columns.get(key)
    if column is None:
        raise _refuse(f"'{key}' is not a column of {data_set.label}")
    return column


def can_see(column: ReportColumn, access: set[str]) -> bool:
    return column.access is None or column.access in access


def can_open(data_set: DataSet, access: set[str]) -> bool:
    return not data_set.access or any(rule in access for rule in data_set.access)


class PeriodStart(FunctionElement):
    """The first day of the week, month, quarter or year a date is in."""

    type = Date()
    inherit_cache = False  # the period is written into the SQL


@compiles(PeriodStart)
def _period_start(element, compiler, **kw):
    period, value = element.clauses
    return f"CAST(date_trunc('{period.value}', {compiler.process(value, **kw)}) AS DATE)"


@compiles(PeriodStart, "sqlite")
def _period_start_sqlite(element, compiler, **kw):
    period, value = element.clauses
    value = compiler.process(value, **kw)
    return {
        "day": f"date({value})",
        "week": f"date({value}, '-6 days', 'weekday 1')",
        "month": f"date({value}, 'start of month')",
        "quarter": f"date({value}, 'start of month', '-' || ((strftime('%m', {value}) - 1) % 3) || ' months')",
        "year": f"date({value}, 'start of year')",
    }[period.value]


# ---------------------------------------------------------------------------- filters

def _number(value: Any, label: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise _refuse(f"Enter a number for {label}")
    if isinstance(value, bool) or number != number or number in (float("inf"), float("-inf")):
        raise _refuse(f"Enter a number for {label}")
    return number


def _date(value: Any, label: str) -> date:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        raise _refuse(f"Choose a date for {label}")


def _days(value: Any, label: str) -> int:
    number = _number(value, label)
    if number != int(number) or not 1 <= number <= 3650:
        raise _refuse(f"Enter a whole number of days between 1 and 3650 for {label}")
    return int(number)


def _text(value: Any, label: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise _refuse(f"Enter some text for {label}")
    if len(text) > MAX_TEXT:
        raise _refuse(f"The text for {label} is too long")
    return text


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _date_range(item: ReportFilter, label: str, today: date) -> tuple[Optional[date], Optional[date]]:
    """First and last day of a date filter, both included; None is open-ended.
    Relative ones are worked out from today's date, so a saved report stays current."""
    operator = item.operator
    if operator == "between":
        first, last = _date(item.value, label), _date(item.value_to, label)
        if last < first:
            raise _refuse(f"The end date is before the start date for {label}")
        return first, last
    if operator == "on":
        day = _date(item.value, label)
        return day, day
    if operator == "on_or_after":
        return _date(item.value, label), None
    if operator == "on_or_before":
        return None, _date(item.value, label)
    if operator == "today":
        return today, today
    if operator == "this_week":  # Monday to Sunday
        monday = today - timedelta(days=today.weekday())
        return monday, monday + timedelta(days=6)
    if operator == "last_week":
        monday = today - timedelta(days=today.weekday() + 7)
        return monday, monday + timedelta(days=6)
    month_start = today.replace(day=1)
    if operator == "this_month":
        return month_start, (month_start + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    if operator == "last_month":
        last = month_start - timedelta(days=1)
        return last.replace(day=1), last
    if operator == "this_year":
        return date(today.year, 1, 1), date(today.year, 12, 31)
    if operator == "last_year":
        return date(today.year - 1, 1, 1), date(today.year - 1, 12, 31)
    days = _days(item.value, label)
    if operator == "last_days":  # today counts as one of them
        return today - timedelta(days=days - 1), today
    return today, today + timedelta(days=days - 1)


def _date_condition(column: ReportColumn, first: Optional[date], last: Optional[date]):
    conditions = []
    if column.plain_date:
        if first:
            conditions.append(column.expression >= first)
        if last:
            conditions.append(column.expression <= last)
    else:
        if first:
            conditions.append(column.expression >= datetime.combine(first, time.min))
        if last:
            conditions.append(column.expression < datetime.combine(last + timedelta(days=1), time.min))
    return and_(*conditions)


def filter_condition(column: ReportColumn, item: ReportFilter, today: date):
    if item.operator not in OPERATORS[column.type]:
        raise _refuse(f"'{item.operator}' cannot be used on {column.label}")
    expression, label, operator = column.expression, column.label, item.operator

    if operator in _EMPTY:
        empty = expression.is_(None)
        if column.type in (TEXT, CHOICE):
            empty = or_(empty, expression == "")
        return empty if operator == "is_empty" else ~empty
    if column.type == YES_NO:
        wanted = func.coalesce(expression, False)
        return wanted.is_(True) if operator == "is_yes" else wanted.is_(False)
    if column.type == DATE:
        return _date_condition(column, *_date_range(item, label, today))
    if column.type in (NUMBER, MONEY, PERCENT):
        first = _number(item.value, label)
        if operator == "between":
            last = _number(item.value_to, label)
            if last < first:
                raise _refuse(f"The second number is smaller than the first for {label}")
            return expression.between(first, last)
        return {"equals": expression == first, "gte": expression >= first, "lte": expression <= first}[operator]
    if column.type == CHOICE:
        values = item.value if isinstance(item.value, list) else [item.value]
        values = [value for value in values if isinstance(value, str) and value]
        if not values:
            raise _refuse(f"Choose at least one value for {label}")
        if len(values) > MAX_CHOICES:
            raise _refuse(f"Too many values for {label}")
        # Rows with nothing in the column are "not one of" the chosen values.
        return expression.in_(values) if operator == "in" else or_(expression.is_(None), expression.notin_(values))

    text = _text(item.value, label)
    lowered = func.lower(expression)
    if operator == "equals":
        return lowered == text.lower()
    pattern = _escape_like(text.lower())
    if operator == "starts_with":
        return lowered.like(f"{pattern}%", escape="\\")
    contains = lowered.like(f"%{pattern}%", escape="\\")
    return contains if operator == "contains" else or_(expression.is_(None), ~contains)


# ---------------------------------------------------------------------------- report query

FUNCTION_LABELS = {
    "count_distinct": "Different values of {}", "sum": "Total {}", "avg": "Average {}", "min": "Lowest {}", "max": "Highest {}",
}
_DATE_LABELS = {"min": "First {}", "max": "Last {}"}
PERIOD_LABELS = {"day": "Day", "week": "Week starting", "month": "Month", "quarter": "Quarter", "year": "Year"}


@dataclass
class ResultColumn:
    """A column of the finished report."""

    key: str
    label: str
    type: str
    link: Optional[str] = None
    display: Any = None
    #: Period a grouped date stands for.
    by: Optional[str] = None
    #: Whether it has a figure in the totals row.
    total: bool = False


@dataclass
class ReportQuery:
    data_set: DataSet
    columns: list[ResultColumn]
    #: Labels of chosen columns this user may not see; they are left out.
    hidden: list[str]
    rows: Any
    count: Any
    totals: Any = None
    #: Names of the extra values after the columns: ids for links.
    extras: list[str] = field(default_factory=list)
    #: The days a loader has to cover.
    window: Optional[tuple[date, date]] = None
    parameters: dict = field(default_factory=dict)


def _allowed_columns(definition: ReportDefinition, data_set: DataSet) -> list[ReportColumn]:
    used = [*(item.column for item in definition.filters)]
    if definition.is_summary:
        used += [item.column for item in definition.group_by]
        used += [item.column for item in definition.measures if item.column]
        used += [item.where.column for item in definition.measures if item.where]
    else:
        used += definition.columns
        if definition.sort and not definition.sort.column.startswith("calc_"):
            used.append(definition.sort.column)
    return [column_for(data_set, key) for key in used]


def check_definition(definition: ReportDefinition, access: set[str]) -> None:
    """Refuses a definition with anything outside the catalogue or outside the user's access."""
    data_set = data_set_for(definition.dataset)
    if not can_open(data_set, access):
        raise _refuse(f"You don't have access to {data_set.label}", 403)
    for column in _allowed_columns(definition, data_set):
        if not can_see(column, access):
            raise _refuse(f"You don't have access to {column.label}", 403)
    check_chart(definition)
    build_query(definition, access)


def _window(definition: ReportDefinition, data_set: DataSet, today: date) -> Optional[tuple[date, date]]:
    if data_set.loader is None or data_set.period is None:
        return (today, today) if data_set.loader else None
    column = data_set.columns[data_set.period]
    bounds = [
        _date_range(item, column.label, today)
        for item in definition.filters
        if item.column == data_set.period and item.operator in OPERATORS[DATE] and item.operator not in _EMPTY
    ]
    window = loader_window(data_set, bounds)
    if window is None:
        raise _refuse(f'Add a filter on "{column.label}" with a start date. {data_set.label} is worked out for a period.')
    if not any(last for _, last in bounds):
        # No end date: as far past today as the data set allows.
        furthest = window[0] + timedelta(days=data_set.max_days - 1)
        window = (window[0], min(window[1], furthest) if furthest >= today else window[1])
    if (window[1] - window[0]).days + 1 > data_set.max_days:
        raise _refuse(f'Choose a shorter period for "{column.label}": up to {data_set.max_days} days at a time.')
    return window


def _calculate(item: ReportCalculation, side) -> Any:
    left, right = side(item.left), side(item.right)
    if item.operator == "add":
        return left + right
    if item.operator == "subtract":
        return left - right
    if item.operator == "multiply":
        return left * right
    quotient = left / func.nullif(right, 0.0)
    return quotient * 100.0 if item.operator == "percent" else quotient


class _Calculations:
    """Adds the calculated columns, in order, so one can use an earlier one."""

    def __init__(self, definition: ReportDefinition, labels: dict[str, str], hidden: list[str], missing: set[str]):
        self.items: list[ReportCalculation] = []
        known = dict(labels)
        for item in definition.calculations:
            sides = [side for side in (item.left, item.right) if isinstance(side, str)]
            if not sides:
                raise _refuse(f"{item.label} needs at least one column")
            if any(side in missing for side in sides):
                missing.add(item.key)
                hidden.append(item.label)
                continue
            for side in sides:
                if side not in known:
                    raise _refuse(f"{item.label} uses a column that is not a number in this report")
            known[item.key] = item.label
            self.items.append(item)

    def columns(self) -> list[ResultColumn]:
        kinds = {"number": NUMBER, "money": MONEY, "percent": PERCENT}
        return [ResultColumn(item.key, item.label, kinds[item.format], total=True) for item in self.items]

    def expressions(self, figures: dict[str, Any]) -> dict[str, Any]:
        """The calculated expressions, given each figure's own."""
        known = dict(figures)

        def side(value):
            return cast(known[value], Float) if isinstance(value, str) else literal(float(value), Float)

        for item in self.items:
            known[item.key] = _calculate(item, side)
        return {item.key: known[item.key] for item in self.items}


def _direction(expression, sort: ReportSort):
    return (expression.desc() if sort.direction == "desc" else expression.asc()).nulls_last()


def build_query(definition: ReportDefinition, access: set[str], sort: Optional[ReportSort] = None) -> ReportQuery:
    """The query for one user. Columns they may not see are dropped (a shared report can hold
    some); ``sort`` replaces the saved order when they sort the table."""
    data_set = data_set_for(definition.dataset)
    if not can_open(data_set, access):
        raise _refuse(f"You don't have access to {data_set.label}", 403)
    today = app_today()
    conditions = [
        *data_set.conditions,
        *(filter_condition(column_for(data_set, item.column), item, today) for item in definition.filters),
    ]
    build = _summary if definition.is_summary else _listing
    query = build(definition, data_set, access, conditions, sort or definition.sort, today)
    query.window = _window(definition, data_set, today)
    return query


def _listing(definition, data_set, access, conditions, sort, _today) -> ReportQuery:
    chosen = [column_for(data_set, key) for key in definition.columns]
    columns = [column for column in chosen if can_see(column, access)]
    if not columns:
        raise _refuse("You don't have access to any column of this report", 403)
    hidden = [column.label for column in chosen if not can_see(column, access)]

    # A calculation may use a number that isn't shown as a column.
    figures: dict[str, ReportColumn] = {}
    missing: set[str] = set()
    for item in definition.calculations:
        for side in (item.left, item.right):
            if isinstance(side, str) and not side.startswith("calc_"):
                column = column_for(data_set, side)
                if not can_see(column, access):
                    missing.add(side)
                elif column.type in (NUMBER, MONEY, PERCENT):
                    figures[side] = column
    calculations = _Calculations(definition, {key: column.label for key, column in figures.items()}, hidden, missing)
    calculated = calculations.expressions({key: column.expression for key, column in figures.items()})

    order_by = []
    if sort:
        if sort.column in calculated:
            order_by.append(_direction(calculated[sort.column], sort))
        elif not sort.column.startswith("calc_"):
            column = column_for(data_set, sort.column)
            if can_see(column, access):
                expression = func.lower(column.expression) if column.type in (TEXT, CHOICE) else column.expression
                order_by.append(_direction(expression, sort))
    # Newest first by default; the id also breaks ties so paging never repeats or drops a row.
    order_by.append(data_set.row_id.asc() if data_set.loader else data_set.row_id.desc())

    extras = {"_row_id": data_set.row_id}
    if data_set.job_id is not None:
        extras["_job_id"] = data_set.job_id
    if data_set.fab_id is not None:
        extras["_fab_id"] = data_set.fab_id
    selected = [
        *(column.expression.label(f"c{index}") for index, column in enumerate(columns)),
        *(expression.label(key) for key, expression in calculated.items()),
        *(expression.label(f"x{name}") for name, expression in extras.items()),
    ]
    results = [
        *(ResultColumn(c.key, c.label, c.type, c.link, c.display, total=c.adds_up) for c in columns),
        *calculations.columns(),
    ]
    totals = None
    if definition.totals and any(column.total for column in results):
        needed = {column.key: column for column in (*columns, *figures.values()) if column.type in (NUMBER, MONEY, PERCENT)}
        inner = data_set.source(select(
            data_set.row_id.label("row_id"),
            *(cast(column.expression, Float).label(f"n_{key}") for key, column in needed.items()),
            *(expression.label(f"n_{key}") for key, expression in calculated.items()),
        )).where(*conditions).subquery("report_rows_read")
        sums = {key: func.sum(inner.c[f"n_{key}"]) for key in (*needed, *calculated)}
        # A rate over all rows is total over total; anything else is the sum of the rows.
        rates = {item.key: item for item in calculations.items if item.operator in ("divide", "percent")}
        worked_out: dict[str, Any] = dict(sums)
        for item in calculations.items:
            if item.key in rates:
                worked_out[item.key] = _calculate(
                    item, lambda value: worked_out[value] if isinstance(value, str) else literal(float(value), Float)
                )
        totals = select(*(
            (worked_out[column.key] if column.total else literal(None)).label(f"t{index}")
            for index, column in enumerate(results)
        )).select_from(inner)
    return ReportQuery(
        data_set, results, hidden,
        rows=data_set.source(select(*selected)).where(*conditions).order_by(*order_by),
        count=data_set.source(select(func.count(data_set.row_id))).where(*conditions),
        totals=totals, extras=list(extras),
    )


def _measure_column(item: ReportMeasure, column: Optional[ReportColumn]) -> ResultColumn:
    kind = NUMBER if item.function in ("count", "count_distinct") else column.type
    if item.label:
        label = item.label
    elif column is None:
        label = "Rows"
    else:
        words = {**FUNCTION_LABELS, **(_DATE_LABELS if column.type == DATE else {})}
        label = words.get(item.function, "Rows with {}").format(column.label)
        if item.function == "sum" and column.label.lower().startswith("total "):
            label = column.label  # not "Total Total sq ft"
    return ResultColumn(item.key, label, kind, total=True)


def _summary(definition, data_set, access, conditions, sort, today) -> ReportQuery:
    hidden: list[str] = []
    missing: set[str] = set()
    groups: list[tuple[ReportGroup, ReportColumn]] = []
    for item in definition.group_by:
        column = column_for(data_set, item.column)
        if item.by and column.type != DATE:
            raise _refuse(f"{column.label} is not a date, so it can't be grouped by {item.by}")
        if can_see(column, access):
            groups.append((item, column))
        else:
            hidden.append(column.label)

    measures: list[tuple[ReportMeasure, Optional[ReportColumn], Optional[ReportColumn]]] = []
    for item in definition.measures:
        column = column_for(data_set, item.column) if item.column else None
        where = column_for(data_set, item.where.column) if item.where else None
        if column is None and item.function != "count":
            raise _refuse("Choose the column the figure is worked out from")
        if column is not None:
            allowed = (NUMBER, MONEY, PERCENT) + ((DATE,) if item.function in ("min", "max") else ())
            if item.function not in ("count", "count_distinct") and column.type not in allowed:
                raise _refuse(f"{column.label} is not a number, so it can only be counted")
        if all(can_see(used, access) for used in (column, where) if used is not None):
            measures.append((item, column, where))
        else:
            missing.add(item.key)
            hidden.append(_measure_column(item, column).label)
    if not measures:
        raise _refuse("You don't have access to any figure of this report", 403)

    # The rows are read once with everything the figures need, then grouped by plain columns.
    def group_expression(item: ReportGroup, column: ReportColumn):
        if column.type == DATE:
            return PeriodStart(literal(item.by or "day"), column.expression)
        if column.type == YES_NO:
            return func.coalesce(column.expression, False)
        # Nothing and an empty text are the same blank group.
        return func.nullif(column.expression, "") if column.type in (TEXT, CHOICE) else column.expression

    needed = {used.key: used for _, column, where in measures for used in (column, where) if used is not None}
    inner = data_set.source(select(
        data_set.row_id.label("row_id"),
        *(group_expression(item, column).label(item.key) for item, column in groups),
        *(used.expression.label(f"n_{key}") for key, used in needed.items()),
    )).where(*conditions).subquery("report_rows_read")

    def measure(item: ReportMeasure, column: Optional[ReportColumn], where: Optional[ReportColumn]):
        value = inner.c[f"n_{column.key}"] if column else inner.c.row_id
        if column is not None and column.type in (TEXT, CHOICE):
            value = func.nullif(value, "")
        if column is not None and column.type == YES_NO and item.function == "count":
            value = func.nullif(value, False)  # "how many" of a yes/no column are the yeses
        aggregate = {
            "count": lambda: func.count(value), "count_distinct": lambda: func.count(value.distinct()),
            "sum": lambda: func.sum(value), "avg": lambda: func.avg(value), "min": lambda: func.min(value), "max": lambda: func.max(value),
        }[item.function]()
        if where is not None:
            aggregate = aggregate.filter(filter_condition(replace(where, expression=inner.c[f"n_{where.key}"]), item.where, today))
        return aggregate

    figures = [measure(*item).label(item[0].key) for item in measures]
    group_columns = [inner.c[item.key] for item, _ in groups]
    grouped = select(*group_columns, *figures).select_from(inner).group_by(*group_columns).subquery("report_figures")

    results = [
        *(ResultColumn(item.key, f"{PERIOD_LABELS[item.by]} ({column.label})" if item.by else column.label, column.type,
                       column.link if column.link == "fab" else None, column.display, by=item.by) for item, column in groups),
        *(_measure_column(item, column) for item, column, _ in measures),
    ]
    numbers = {item.key: "" for item in results if item.type in (NUMBER, MONEY, PERCENT) and item.key.startswith("value_")}
    calculations = _Calculations(definition, numbers, hidden, missing)
    results += calculations.columns()

    def finished(table):
        known = {key: table.c[key] for key in numbers}
        return calculations.expressions(known)

    calculated = finished(grouped)
    extras: list[str] = []
    linked = [item.key for item, column in groups if column.key == "fab_id"]
    selected = [
        *(grouped.c[column.key].label(f"c{index}") if column.key in grouped.c else calculated[column.key].label(f"c{index}")
          for index, column in enumerate(results)),
    ]
    if linked:
        selected.append(grouped.c[linked[0]].label("x_fab_id"))
        extras.append("_fab_id")

    kinds = {column.key: column for column in results}
    order_by = []
    if sort and sort.column in kinds:
        expression = calculated[sort.column] if sort.column in calculated else grouped.c[sort.column]
        order_by.append(_direction(func.lower(expression) if kinds[sort.column].type in (TEXT, CHOICE) else expression, sort))
    order_by += [grouped.c[item.key].asc().nulls_last() for item, _ in groups]

    totals = None
    if definition.totals and groups:
        # Worked out again over all rows, so averages and rates are right too.
        whole = select(*figures).select_from(inner).subquery("report_total")
        all_calculated = finished(whole)
        totals = select(*(
            (all_calculated[column.key] if column.key in all_calculated else whole.c[column.key] if column.total else literal(None))
            .label(f"t{index}") for index, column in enumerate(results)
        )).select_from(whole)
    statement = select(*selected).select_from(grouped)
    return ReportQuery(
        data_set, results, hidden,
        rows=statement.order_by(*order_by) if order_by else statement,
        count=select(func.count()).select_from(grouped), totals=totals, extras=extras,
    )


def check_chart(definition: ReportDefinition) -> None:
    if definition.chart is None:
        return
    if not definition.group_by:
        raise _refuse("A chart needs a summary with at least one group")
    figures = {item.key for item in (*definition.measures, *definition.calculations)}
    if not set(definition.chart.values) <= figures:
        raise _refuse("The chart uses a figure that is not in the report")


# ---------------------------------------------------------------------------- running it

def _value(column: ResultColumn, value: Any) -> Any:
    if value is None:
        return False if column.type == YES_NO else None
    if column.type == YES_NO:
        return bool(value)
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if column.type == DATE:
        return str(value)[:10]
    if isinstance(value, Decimal):
        value = float(value)
    if isinstance(value, float):
        value = round(value, 2)
        return int(value) if value.is_integer() else value
    return column.display(value) if column.display else value


def export_value(column: ResultColumn, value: Any) -> Any:
    """A cell of the CSV: a grouped date says which period it is."""
    if value is None or column.by in (None, "day", "week"):
        return value
    year, month = value[:4], int(value[5:7])
    return {"month": value[:7], "quarter": f"{year} Q{(month + 2) // 3}", "year": year}[column.by]


async def prepare(db: AsyncSession, query: ReportQuery, user) -> None:
    """Loads the rows of a data set that is worked out in Python. Others need nothing."""
    if query.data_set.loader is not None:
        query.parameters = {ROWS: await query.data_set.loader(db, user, *query.window)}


async def count_rows(db: AsyncSession, query: ReportQuery) -> int:
    return int((await db.execute(query.count, query.parameters)).scalar_one())


async def fetch_rows(db: AsyncSession, query: ReportQuery, offset: int, limit: int) -> list[dict]:
    rows = []
    for record in (await db.execute(query.rows.offset(offset).limit(limit), query.parameters)).all():
        row = {column.key: _value(column, record[index]) for index, column in enumerate(query.columns)}
        row.update({name: record[len(query.columns) + index] for index, name in enumerate(query.extras)})
        rows.append(row)
    return rows


async def fetch_totals(db: AsyncSession, query: ReportQuery) -> Optional[dict]:
    if query.totals is None:
        return None
    record = (await db.execute(query.totals, query.parameters)).one()
    return {column.key: _value(column, record[index]) for index, column in enumerate(query.columns) if column.total}


async def row_batches(db: AsyncSession, query: ReportQuery, total: int) -> AsyncIterator[list[dict]]:
    for offset in range(0, total, EXPORT_BATCH_SIZE):
        yield await fetch_rows(db, query, offset, EXPORT_BATCH_SIZE)


async def column_choices(db: AsyncSession, data_set: DataSet, column: ReportColumn, user) -> list[dict]:
    """The values a choice column holds now, for the filter's list. For figures worked out for a
    period: the values of the last year (or as much of it as the data set allows)."""
    parameters = {}
    if data_set.loader is not None:
        today = app_today()
        first = today - timedelta(days=min(365, data_set.max_days - 1)) if data_set.period else today
        parameters = {ROWS: await data_set.loader(db, user, first, today)}
    statement = (
        data_set.source(select(column.expression.label("value")))
        .where(*data_set.conditions, column.expression.is_not(None), column.expression != "")
        .distinct()
        .limit(MAX_CHOICES)
    )
    values = (await db.execute(statement, parameters)).scalars().all()
    options = [{"value": value, "label": column.display(value) if column.display else value} for value in values]
    return sorted(options, key=lambda option: str(option["label"]).lower())
