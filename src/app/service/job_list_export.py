"""What the Manage Jobs table exports to CSV (SOW M1 T2).

Column ids are the web table's; each reads a job as GET /jobs returns it and formats
it the way the table does. Unknown ids are left out and reported (see csv_export).
"""
from typing import Any, Mapping

from src.app.service.fab_list_export import display_date
from src.app.utils.csv_export import ExportColumn

JobRow = Mapping[str, Any]

JOB_EXPORT_FILENAME = "jobs"
JOB_EXPORT_DEFAULT_COLUMNS = (
    "account_name", "name", "job_number", "project_value", "sq_ft", "created_at",
    "sales_person_name", "status", "need_to_invoice", "invoiced_at", "description", "notes",
)


def _amount(value: Any, prefix: str = "") -> str:
    """"1,234.50" (or "$1,234.50"); "N/A" when there is no number."""
    if value in (None, "", "N/A"):
        return "N/A"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "N/A"
    return f"{'-' if number < 0 and prefix else ''}{prefix}{abs(number) if prefix else number:,.2f}"


def _latest_note(row: JobRow) -> str:
    notes = row.get("notes")
    if isinstance(notes, str):
        return notes
    if isinstance(notes, list) and notes:
        first = notes[0]
        return first if isinstance(first, str) else (first.get("note") or "")
    return ""


def job_export_columns(status_labels: Mapping[int, str]) -> dict[str, ExportColumn]:
    """The exportable Manage Jobs columns; ``status_labels`` names each status id."""
    return {
        "account_name": ExportColumn("ACCOUNT NAME", lambda row: row.get("account_name") or "N/A"),
        "name": ExportColumn("JOB NAME", lambda row: row.get("name") or ""),
        "job_number": ExportColumn("JOB NUMBER", lambda row: row.get("job_number") or ""),
        "project_value": ExportColumn("PROJECT VALUE", lambda row: _amount(row.get("project_value"), "$")),
        # The table shows no square footage as N/A, zero included.
        "sq_ft": ExportColumn("SQUARE FOOT", lambda row: _amount(row.get("sq_ft") or None)),
        "created_at": ExportColumn("CREATED AT", lambda row: display_date(row.get("created_at")) or "-"),
        "sales_person_name": ExportColumn("SALES PERSON", lambda row: row.get("sales_person_name") or "N/A"),
        "status": ExportColumn("STATUS", lambda row: status_labels.get(row.get("status_id")) or "N/A"),
        "need_to_invoice": ExportColumn("NEED TO INVOICE", lambda row: "Yes" if row.get("need_to_invoice") else "No"),
        "invoiced_at": ExportColumn("INVOICED", lambda row: "Invoiced" if row.get("invoiced_at") else "-"),
        "description": ExportColumn("JOB NOTE", lambda row: row.get("description") or ""),
        "notes": ExportColumn("ACCOUNTING NOTE", _latest_note),
        "priority": ExportColumn("PRIORITY", lambda row: row.get("priority") or ""),
        "due_date": ExportColumn("DUE DATE", lambda row: display_date(row.get("due_date"))),
    }
