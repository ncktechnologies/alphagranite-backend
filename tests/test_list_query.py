"""Shared list contract (M1 T1): whitelisted sort with a stable tie-break, and paging."""
import pytest
from fastapi import HTTPException
from sqlalchemy import Column, Integer, MetaData, String, Table, create_engine, func, select

from src.app.utils.list_query import (
    SortColumn,
    order_by_for,
    resolve_pagination,
    sort_direction,
)

metadata = MetaData()
items = Table(
    "items", metadata,
    Column("id", Integer, primary_key=True),
    Column("name", String),
    Column("size", Integer),
)

SORTS = {
    "name": SortColumn(func.lower(items.c.name)),
    "size": SortColumn(items.c.size),
}

ROWS = [
    # Many ties on both columns, so paging is only stable with the id tie-break.
    {"id": 1, "name": "oak", "size": 10},
    {"id": 2, "name": "Elm", "size": 10},
    {"id": 3, "name": "oak", "size": None},
    {"id": 4, "name": "pine", "size": 5},
    {"id": 5, "name": "elm", "size": 10},
    {"id": 6, "name": None, "size": 5},
    {"id": 7, "name": "oak", "size": 10},
    {"id": 8, "name": "ash", "size": 20},
    {"id": 9, "name": "oak", "size": 5},
]


@pytest.fixture
def connection():
    engine = create_engine("sqlite:///:memory:")
    metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(items.insert(), ROWS)
        yield conn
    engine.dispose()


def ids(connection, sort_by, sort_dir, skip=0, limit=None):
    query = select(items.c.id).order_by(*order_by_for(SORTS, sort_by, sort_dir, items.c.id))
    if limit is not None:
        query = query.offset(skip).limit(limit)
    return connection.execute(query).scalars().all()


@pytest.mark.parametrize("sort_by, sort_dir, expected", [
    # Text sorts ignore case; blanks come last in either direction; ties follow the id.
    ("name", "asc", [8, 2, 5, 1, 3, 7, 9, 4, 6]),
    ("name", "desc", [4, 9, 7, 3, 1, 5, 2, 8, 6]),
    ("size", "asc", [4, 6, 9, 1, 2, 5, 7, 8, 3]),
    ("size", "desc", [8, 7, 5, 2, 1, 9, 6, 4, 3]),
])
def test_sorts_ascending_and_descending_on_two_columns(connection, sort_by, sort_dir, expected):
    assert ids(connection, sort_by, sort_dir) == expected


@pytest.mark.parametrize("sort_by", ["name", "size"])
@pytest.mark.parametrize("sort_dir", ["asc", "desc"])
@pytest.mark.parametrize("page_size", [1, 2, 4])
def test_paging_never_repeats_or_drops_a_row(connection, sort_by, sort_dir, page_size):
    whole = ids(connection, sort_by, sort_dir)
    paged = []
    for skip in range(0, len(ROWS), page_size):
        paged.extend(ids(connection, sort_by, sort_dir, skip, page_size))
    assert paged == whole
    assert sorted(paged) == [row["id"] for row in ROWS]


def test_direction_defaults_to_ascending():
    assert sort_direction(None) == "asc"
    assert sort_direction("") == "asc"
    assert sort_direction("DESC") == "desc"
    assert sort_direction(" asc ") == "asc"


def test_no_sort_requested_leaves_the_default_order_alone():
    assert order_by_for(SORTS, None, None, items.c.id) is None
    assert order_by_for(SORTS, "", "desc", items.c.id) is None


@pytest.mark.parametrize("sort_by, sort_dir", [
    ("password", "asc"),
    ("name; drop table items", "asc"),
    ("NAME", "asc"),          # column keys are exact
    ("name", "sideways"),
])
def test_an_unknown_sort_is_refused_with_400(sort_by, sort_dir):
    with pytest.raises(HTTPException) as error:
        order_by_for(SORTS, sort_by, sort_dir, items.c.id)
    assert error.value.status_code == 400
    if sort_dir == "asc":
        # The message lists what can be sorted by, to make the fix obvious.
        assert "name" in str(error.value.detail) and "size" in str(error.value.detail)


def test_a_sort_column_may_use_several_expressions(connection):
    by_size_then_name = {"size": SortColumn(items.c.size, func.lower(items.c.name))}
    query = select(items.c.id).order_by(*order_by_for(by_size_then_name, "size", "asc", items.c.id))
    assert connection.execute(query).scalars().all() == [9, 4, 6, 2, 5, 1, 7, 8, 3]


@pytest.mark.parametrize("kwargs, expected", [
    ({"skip": 50, "limit": 25}, (50, 25)),
    ({"skip": 0, "limit": 100, "page": 3, "page_size": 20}, (40, 20)),   # page/page_size win when given
    ({"skip": 0, "limit": 100, "page": 2}, (100, 100)),                  # page alone uses the limit as its size
    ({"skip": 30, "limit": 100, "page_size": 10}, (30, 10)),
])
def test_page_and_page_size_work_alongside_skip_and_limit(kwargs, expected):
    assert resolve_pagination(**kwargs) == expected


@pytest.mark.parametrize("kwargs", [
    {"skip": 0, "limit": 100, "page": 0},
    {"skip": 0, "limit": 100, "page_size": 0},
    {"skip": 0, "limit": 100, "page_size": 5000},
])
def test_an_impossible_page_is_refused_with_400(kwargs):
    with pytest.raises(HTTPException) as error:
        resolve_pagination(**kwargs)
    assert error.value.status_code == 400
