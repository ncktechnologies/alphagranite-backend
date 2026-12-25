"""Shared CSV export (M1 T2): the columns the table shows, every filtered row, a clear cap."""
import asyncio
import csv
import io

import pytest
from fastapi import HTTPException

from src.app.utils.csv_export import (
    EXPORT_ROW_LIMIT,
    ExportColumn,
    csv_response,
    ensure_within_export_limit,
    export_cell,
    export_mode,
    resolve_export_columns,
    stream_csv,
)

CATALOGUE = {
    "fab_id": ExportColumn("FAB ID", lambda row: row["id"]),
    "job_name": ExportColumn("JOB NAME", lambda row: row.get("job")),
    "on_hold": ExportColumn("ON HOLD", lambda row: row.get("hold")),
    "sq_ft": ExportColumn("TOTAL SQ FT", lambda row: row.get("sqft")),
}
DEFAULT = ["fab_id", "job_name", "on_hold", "sq_ft"]


async def batches(*groups):
    for group in groups:
        yield group


def collect(columns, *groups) -> str:
    async def run():
        return "".join([chunk async for chunk in stream_csv(columns, batches(*groups))])

    return asyncio.run(run())


def parse(text: str) -> list[list[str]]:
    assert text.startswith("\ufeff"), "Excel needs the UTF-8 mark to read accents correctly"
    return list(csv.reader(io.StringIO(text[1:])))


def test_default_columns_use_the_table_headings():
    columns, skipped = resolve_export_columns(CATALOGUE, DEFAULT, None, None)
    assert [label for label, _ in columns] == ["FAB ID", "JOB NAME", "ON HOLD", "TOTAL SQ FT"]
    assert skipped == []


def test_columns_follow_what_the_table_is_showing_in_its_order():
    columns, skipped = resolve_export_columns(CATALOGUE, DEFAULT, "sq_ft, fab_id", None)
    assert [label for label, _ in columns] == ["TOTAL SQ FT", "FAB ID"]
    assert skipped == []


def test_headings_can_be_sent_with_the_columns():
    columns, _ = resolve_export_columns(CATALOGUE, DEFAULT, "fab_id,job_name", '["Fab", "Job, name"]')
    assert [label for label, _ in columns] == ["Fab", "Job, name"]


def test_a_column_the_server_does_not_know_is_reported_not_guessed():
    columns, skipped = resolve_export_columns(CATALOGUE, DEFAULT, "fab_id,mystery,job_name", '["A", "B", "C"]')
    assert [label for label, _ in columns] == ["A", "C"]
    assert skipped == ["mystery"]


@pytest.mark.parametrize("columns, headers", [
    ("mystery", None),                      # nothing left to export
    ("fab_id,job_name", '["only one"]'),    # headings must line up with the columns
    ("fab_id", "not json"),
    ("fab_id", '{"fab_id": "x"}'),
    ("fab_id", "[1]"),
])
def test_bad_column_requests_are_refused_with_400(columns, headers):
    with pytest.raises(HTTPException) as error:
        resolve_export_columns(CATALOGUE, DEFAULT, columns, headers)
    assert error.value.status_code == 400


@pytest.mark.parametrize("value, expected", [
    (None, ""),
    (True, "Yes"),
    (False, "No"),
    (12, "12"),
    (12.5, "12.5"),
    ("Oak\u00a0Street", "Oak Street"),      # non-breaking space, as the on-screen export does
    ("-12.50", "-12.50"),                  # a negative number stays a number
    ("=cmd|'/c calc'!A1", "'=cmd|'/c calc'!A1"),   # never run as a spreadsheet formula
    ("+1 (512) 555-0100", "'+1 (512) 555-0100"),
    ("@handle", "'@handle"),
    ("-oak", "'-oak"),
    ("-", "-"),                            # the tables' "nothing here" placeholder
])
def test_cells_are_written_as_plain_text(value, expected):
    assert export_cell(value) == expected


def test_every_row_from_every_batch_is_written_once_in_order():
    columns, _ = resolve_export_columns(CATALOGUE, DEFAULT, None, None)
    text = collect(
        columns,
        [{"id": 1, "job": 'Smith "Kitchen"', "hold": True, "sqft": 10.5}],
        [{"id": 2, "job": "Oak, Street\nUnit 2", "hold": False, "sqft": None}, {"id": 3}],
    )
    assert parse(text) == [
        ["FAB ID", "JOB NAME", "ON HOLD", "TOTAL SQ FT"],
        ["1", 'Smith "Kitchen"', "Yes", "10.5"],
        ["2", "Oak, Street\nUnit 2", "No", ""],
        ["3", "", "", ""],
    ]


def test_an_empty_list_still_has_its_header_row():
    columns, _ = resolve_export_columns(CATALOGUE, DEFAULT, None, None)
    assert parse(collect(columns)) == [["FAB ID", "JOB NAME", "ON HOLD", "TOTAL SQ FT"]]


def test_one_bad_value_does_not_stop_the_export():
    def broken(row):
        raise KeyError("missing")

    text = collect([("FAB ID", lambda row: row["id"]), ("BROKEN", broken)], [{"id": 1}, {"id": 2}])
    assert parse(text) == [["FAB ID", "BROKEN"], ["1", ""], ["2", ""]]


def test_an_export_over_the_limit_is_refused_with_a_clear_message():
    ensure_within_export_limit(EXPORT_ROW_LIMIT)  # exactly at the limit is fine
    with pytest.raises(HTTPException) as error:
        ensure_within_export_limit(EXPORT_ROW_LIMIT + 1)
    assert error.value.status_code == 400
    message = str(error.value.detail)
    assert f"{EXPORT_ROW_LIMIT + 1:,}" in message and f"{EXPORT_ROW_LIMIT:,}" in message
    assert "filter" in message.lower()


@pytest.mark.parametrize("fmt, scope, expected", [
    (None, None, None),            # the normal JSON list
    ("json", None, None),
    ("csv", None, "page"),         # csv of the requested page
    ("csv", "page", "page"),
    ("CSV", "All", "all"),         # every filtered row
])
def test_export_mode(fmt, scope, expected):
    assert export_mode(fmt, scope) == expected


@pytest.mark.parametrize("fmt, scope", [("xlsx", None), ("csv", "everything"), (None, "all"), ("json", "all")])
def test_an_unknown_format_or_scope_is_refused_with_400(fmt, scope):
    with pytest.raises(HTTPException) as error:
        export_mode(fmt, scope)
    assert error.value.status_code == 400


def test_the_response_downloads_as_a_named_csv_file():
    response = csv_response("View All Fabs 2026/12/25", batches(), skipped=["mystery", "other"])
    assert response.media_type == "text/csv"
    assert response.headers["content-disposition"] == 'attachment; filename="View-All-Fabs-2026-12-25.csv"'
    assert response.headers["x-export-skipped-columns"] == "mystery,other"
    assert "x-export-skipped-columns" in response.headers["access-control-expose-headers"].lower()
