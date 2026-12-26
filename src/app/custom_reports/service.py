"""Checks a report definition against the catalogue, builds its query and runs it."""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, AsyncIterator, Literal, Optional

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.custom_reports.catalog import (
    CHOICE,
    COST,
    DATA_SETS,
    DATE,
    JOB_VALUE,
    MONEY,
    NUMBER,
    REVENUE,
    TEXT,
    YES_NO,
    DataSet,
    ReportColumn,
)
from src.app.utils.csv_export import EXPORT_BATCH_SIZE
from src.app.utils.helpers import app_today, error_response

MAX_COLUMNS = 40
MAX_FILTERS = 20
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
    DATE: ("between", "on", "on_or_after", "on_or_before", "today", "this_week", "this_month", "last_month",
           "this_year", "last_days", "next_days", *_EMPTY),
    YES_NO: ("is_yes", "is_no"),
}
NO_VALUE = {*_EMPTY, "is_yes", "is_no", "today", "this_week", "this_month", "last_month", "this_year"}


class ReportFilter(BaseModel):
    column: str = Field(max_length=60)
    operator: str = Field(max_length=30)
    value: Any = None
    value_to: Any = None


class ReportSort(BaseModel):
    column: str = Field(max_length=60)
    direction: Literal["asc", "desc"] = "asc"


class ReportDefinition(BaseModel):
    dataset: str = Field(max_length=40)
    columns: list[str] = Field(min_length=1, max_length=MAX_COLUMNS)
    filters: list[ReportFilter] = Field(default_factory=list, max_length=MAX_FILTERS)
    sort: Optional[ReportSort] = None

    @field_validator("columns")
    @classmethod
    def _each_once(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("A column can be used only once")
        return value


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
    month_start = today.replace(day=1)
    if operator == "this_month":
        return month_start, (month_start + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    if operator == "last_month":
        last = month_start - timedelta(days=1)
        return last.replace(day=1), last
    if operator == "this_year":
        return date(today.year, 1, 1), date(today.year, 12, 31)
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
    if column.type in (NUMBER, MONEY):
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

@dataclass
class ReportQuery:
    data_set: DataSet
    columns: list[ReportColumn]
    #: Labels of chosen columns this user may not see; they are left out.
    hidden: list[str]
    conditions: list
    order_by: list


def check_definition(definition: ReportDefinition, access: set[str]) -> None:
    """Refuses a definition with anything outside the catalogue or outside the user's access."""
    data_set = data_set_for(definition.dataset)
    used = [*definition.columns, *(item.column for item in definition.filters)]
    if definition.sort:
        used.append(definition.sort.column)
    for key in used:
        column = column_for(data_set, key)
        if not can_see(column, access):
            raise _refuse(f"You don't have access to {column.label}", 403)
    build_query(definition, access)


def build_query(definition: ReportDefinition, access: set[str], sort: Optional[ReportSort] = None) -> ReportQuery:
    """The query for one user. Columns they may not see are dropped (a shared report can hold
    some); ``sort`` replaces the saved order when they sort the table."""
    data_set = data_set_for(definition.dataset)
    chosen = [column_for(data_set, key) for key in definition.columns]
    columns = [column for column in chosen if can_see(column, access)]
    if not columns:
        raise _refuse("You don't have access to any column of this report", 403)

    today = app_today()
    conditions = [*data_set.conditions]
    for item in definition.filters:
        conditions.append(filter_condition(column_for(data_set, item.column), item, today))

    order_by = []
    wanted = sort or definition.sort
    if wanted:
        column = column_for(data_set, wanted.column)
        if can_see(column, access):
            expression = func.lower(column.expression) if column.type in (TEXT, CHOICE) else column.expression
            order_by.append((expression.desc() if wanted.direction == "desc" else expression.asc()).nulls_last())
    # Newest first by default; the id also breaks ties so paging never repeats or drops a row.
    order_by.append(data_set.row_id.desc())
    return ReportQuery(
        data_set, columns, [column.label for column in chosen if not can_see(column, access)], conditions, order_by
    )


def _value(column: ReportColumn, value: Any) -> Any:
    if column.type == YES_NO:
        return bool(value)
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        value = float(value)
    if isinstance(value, float):
        value = round(value, 2)
        return int(value) if value.is_integer() else value
    return column.display(value) if column.display else value


async def count_rows(db: AsyncSession, query: ReportQuery) -> int:
    statement = query.data_set.source(select(func.count(query.data_set.row_id))).where(*query.conditions)
    return int((await db.execute(statement)).scalar_one())


async def fetch_rows(db: AsyncSession, query: ReportQuery, offset: int, limit: int) -> list[dict]:
    data_set = query.data_set
    links = [("_row_id", data_set.row_id), ("_job_id", data_set.job_id)]
    if data_set.fab_id is not None:
        links.append(("_fab_id", data_set.fab_id))
    selected = [column.expression.label(f"c{index}") for index, column in enumerate(query.columns)]
    selected += [expression.label(name.strip("_") + "_link") for name, expression in links]
    statement = (
        data_set.source(select(*selected)).where(*query.conditions).order_by(*query.order_by).offset(offset).limit(limit)
    )
    rows = []
    for record in (await db.execute(statement)).all():
        row = {column.key: _value(column, record[index]) for index, column in enumerate(query.columns)}
        row.update({name: record[len(query.columns) + index] for index, (name, _) in enumerate(links)})
        rows.append(row)
    return rows


async def row_batches(db: AsyncSession, query: ReportQuery, total: int) -> AsyncIterator[list[dict]]:
    for offset in range(0, total, EXPORT_BATCH_SIZE):
        yield await fetch_rows(db, query, offset, EXPORT_BATCH_SIZE)


async def column_choices(db: AsyncSession, data_set: DataSet, column: ReportColumn) -> list[dict]:
    """The values a choice column holds now, for the filter's list."""
    statement = (
        data_set.source(select(column.expression.label("value")))
        .where(*data_set.conditions, column.expression.is_not(None), column.expression != "")
        .distinct()
        .limit(MAX_CHOICES)
    )
    values = (await db.execute(statement)).scalars().all()
    options = [{"value": value, "label": column.display(value) if column.display else value} for value in values]
    return sorted(options, key=lambda option: str(option["label"]).lower())
