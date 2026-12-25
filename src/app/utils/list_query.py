"""Shared contract for list endpoints that back web tables (SOW M1 T1).

A list endpoint takes ``sort_by`` and ``sort_dir`` and sorts the *whole* filtered set on
the server, so the order holds across every page:

* ``sort_by`` must be one of the columns the endpoint lists in its whitelist; anything
  else is refused with 400 (never passed to SQL).
* ties are broken on the row id, so paging never repeats or drops a row.
* blanks sort last in both directions.
* with no ``sort_by`` the endpoint keeps its own default order, unchanged.

``page`` / ``page_size`` are accepted next to the older ``skip`` / ``limit``.
"""
from typing import Mapping, Optional, Sequence

from fastapi import HTTPException

MAX_PAGE_SIZE = 1000


class SortColumn:
    """One sortable column: the SQL expression(s) to order by, in ascending form.

    Wrap text in ``func.lower(...)`` to sort without regard to case. ``joins`` names
    what the expressions need joined in (the endpoint decides what a name means).
    """

    def __init__(self, *expressions, joins: Sequence[str] = ()):
        if not expressions:
            raise ValueError("A sort column needs at least one expression")
        self.expressions = tuple(expressions)
        self.joins = tuple(joins)


def bad_request(message: str) -> HTTPException:
    return HTTPException(status_code=400, detail=message)


def sort_direction(sort_dir: Optional[str]) -> str:
    """``asc`` (default) or ``desc``; anything else is a 400."""
    direction = (sort_dir or "asc").strip().lower()
    if direction not in ("asc", "desc"):
        raise bad_request("sort_dir must be 'asc' or 'desc'")
    return direction


def sort_column_for(columns: Mapping[str, SortColumn], sort_by: Optional[str]) -> Optional[SortColumn]:
    """The whitelisted column for ``sort_by``; None when no sort was asked for; 400 when unknown."""
    if not sort_by:
        return None
    column = columns.get(sort_by)
    if column is None:
        allowed = ", ".join(sorted(columns))
        raise bad_request(f"Cannot sort by '{sort_by}'. Choose one of: {allowed}")
    return column


def order_by_for(
    columns: Mapping[str, SortColumn],
    sort_by: Optional[str],
    sort_dir: Optional[str],
    tie_breaker,
) -> Optional[list]:
    """ORDER BY clauses for a requested sort, ending with the id tie-break.

    Returns None when ``sort_by`` is empty so the caller keeps its default order.
    """
    column = sort_column_for(columns, sort_by)
    if column is None:
        return None
    descending = sort_direction(sort_dir) == "desc"
    clauses = [
        (expression.desc() if descending else expression.asc()).nulls_last()
        for expression in column.expressions
    ]
    clauses.append(tie_breaker.desc() if descending else tie_breaker.asc())
    return clauses


def resolve_pagination(
    skip: int = 0,
    limit: int = 100,
    page: Optional[int] = None,
    page_size: Optional[int] = None,
    max_page_size: int = MAX_PAGE_SIZE,
) -> tuple[int, int]:
    """(skip, limit) from either ``skip``/``limit`` or ``page``/``page_size`` (1-based page)."""
    if page_size is not None:
        if page_size < 1 or page_size > max_page_size:
            raise bad_request(f"page_size must be between 1 and {max_page_size}")
        limit = page_size
    if page is not None:
        if page < 1:
            raise bad_request("page must be 1 or more")
        skip = (page - 1) * limit
    return skip, limit
