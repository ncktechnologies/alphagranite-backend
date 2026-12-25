"""CSV export of a whole list (SOW M1 T2).

``format=csv&scope=all`` on a list endpoint streams every row that matches the current
filters and sort, not just the page on screen. The web sends the ids of the columns its
table is showing (``columns``) and, optionally, their headings (``headers``), so the file
has the same columns and labels as the table. Each list keeps a catalogue that says how
to produce each column's text from a row.
"""
import csv
import io
import json
import re
from typing import Any, AsyncIterator, Callable, Iterable, Mapping, Optional, Sequence

from fastapi import HTTPException
from fastapi.responses import StreamingResponse

#: Most rows one export may hold. Larger exports are refused; the user narrows the filters.
EXPORT_ROW_LIMIT = 50_000
#: Rows loaded per round trip while streaming.
EXPORT_BATCH_SIZE = 500

UTF8_BOM = "\ufeff"
SKIPPED_COLUMNS_HEADER = "X-Export-Skipped-Columns"
ROW_COUNT_HEADER = "X-Export-Row-Count"

ValueGetter = Callable[[dict], Any]
ResolvedColumn = tuple[str, ValueGetter]

_NUMBER = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)$")


class ExportColumn:
    """One exportable column: its default heading and how to read its text from a row."""

    def __init__(self, label: str, value: ValueGetter):
        self.label = label
        self.value = value


def _bad_request(message: str) -> HTTPException:
    return HTTPException(status_code=400, detail=message)


def export_mode(export_format: Optional[str], scope: Optional[str]) -> Optional[str]:
    """None for the normal JSON list, ``"page"`` for a CSV of the requested page,
    ``"all"`` for a CSV of every filtered row. Unknown values are a 400."""
    fmt = (export_format or "json").strip().lower()
    wanted = (scope or "").strip().lower() or None
    if fmt not in ("json", "csv"):
        raise _bad_request("format must be 'json' or 'csv'")
    if wanted not in (None, "page", "all"):
        raise _bad_request("scope must be 'page' or 'all'")
    if fmt == "json":
        if wanted == "all":
            raise _bad_request("scope=all is only available with format=csv")
        return None
    return wanted or "page"


def ensure_within_export_limit(total: int, limit: int = EXPORT_ROW_LIMIT) -> None:
    if total > limit:
        raise _bad_request(
            f"This export has {total:,} rows, which is more than the {limit:,} row limit. "
            "Narrow the filters or the date range and export again."
        )


def resolve_export_columns(
    catalogue: Mapping[str, ExportColumn],
    default_columns: Sequence[str],
    columns: Optional[str],
    headers: Optional[str],
) -> tuple[list[ResolvedColumn], list[str]]:
    """Work out the columns of the file.

    ``columns`` is a comma-separated list of column ids in table order; without it the
    list's default columns are used. ``headers`` is an optional JSON array of headings,
    one per requested column. Ids the catalogue does not know are left out and returned
    as the second value, so the caller can tell the user rather than guess.
    """
    requested = [part.strip() for part in columns.split(",") if part.strip()] if columns else list(default_columns)

    labels: Optional[list[str]] = None
    if headers:
        try:
            parsed = json.loads(headers)
        except ValueError:
            raise _bad_request("headers must be a JSON array of column headings")
        if not isinstance(parsed, list) or not all(isinstance(item, str) for item in parsed):
            raise _bad_request("headers must be a JSON array of column headings")
        if len(parsed) != len(requested):
            raise _bad_request("headers must have one heading for each column")
        labels = parsed

    resolved: list[ResolvedColumn] = []
    skipped: list[str] = []
    for index, column_id in enumerate(requested):
        column = catalogue.get(column_id)
        if column is None:
            skipped.append(column_id)
            continue
        label = labels[index] if labels is not None and labels[index].strip() else column.label
        resolved.append((label, column.value))

    if not resolved:
        raise _bad_request("None of the requested columns can be exported")
    return resolved, skipped


def export_cell(value: Any) -> str:
    """A value as the text written to the file, matching the on-screen export:
    Yes/No for booleans, blank for nothing. Text that a spreadsheet would run as a
    formula (starting with = + - @) is written as plain text; numbers are left alone."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    text = str(value).replace("\u00a0", " ")
    # A lone "-" is the tables' placeholder for "nothing", not a formula.
    if len(text) > 1 and text[0] in ("=", "+", "-", "@") and not _NUMBER.match(text):
        return "'" + text
    return text


def _csv_line(values: Iterable[str]) -> str:
    buffer = io.StringIO()
    csv.writer(buffer, quoting=csv.QUOTE_ALL, lineterminator="\n").writerow(values)
    return buffer.getvalue()


def _row_cells(columns: Sequence[ResolvedColumn], row: dict) -> list[str]:
    cells = []
    for _, getter in columns:
        try:
            cells.append(export_cell(getter(row)))
        except Exception:
            # One unreadable value must not abort the whole export.
            cells.append("")
    return cells


async def stream_csv(
    columns: Sequence[ResolvedColumn],
    batches: AsyncIterator[Sequence[dict]],
) -> AsyncIterator[str]:
    """The CSV text, a batch of rows at a time: UTF-8 mark (for Excel), header row, rows."""
    yield UTF8_BOM + _csv_line(label for label, _ in columns)
    async for batch in batches:
        if batch:
            yield "".join(_csv_line(_row_cells(columns, row)) for row in batch)


def export_filename(name: str) -> str:
    """A safe download name ending in .csv."""
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-.") or "export"
    return f"{stem}.csv"


def csv_response(
    filename: str,
    content: AsyncIterator[str],
    skipped: Sequence[str] = (),
    row_count: Optional[int] = None,
) -> StreamingResponse:
    """The CSV download. ``row_count`` (when known up front) lets the web say how many rows are coming."""
    headers = {
        "Content-Disposition": f'attachment; filename="{export_filename(filename)}"',
        # Let the web app read the file name and any left-out columns across origins.
        "Access-Control-Expose-Headers": f"Content-Disposition, {SKIPPED_COLUMNS_HEADER}, {ROW_COUNT_HEADER}",
        "Cache-Control": "no-store",
    }
    if skipped:
        headers[SKIPPED_COLUMNS_HEADER] = ",".join(skipped)
    if row_count is not None:
        headers[ROW_COUNT_HEADER] = str(row_count)
    return StreamingResponse(content, media_type="text/csv", headers=headers)
