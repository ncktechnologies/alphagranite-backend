"""What the FAB list tables export to CSV (SOW M1 T2).

The web sends the ids of the columns its table is showing (``columns``) with the
headings on screen (``headers``) and the name of the list (``list``). Each id is looked
up here to read that column's text from a FAB as the list endpoint returns it, so the
file carries the same columns as the table for every matching FAB, not only one page.

The same column id can mean different things on different pages (for example
``sct_completed`` is a date on View All Fabs and Yes/No on the SCT widget), so each
list may override single columns. A column id that is not known is left out of the
file and reported back to the web, which tells the user; it is never guessed.
"""
import re
from datetime import date, datetime
from typing import Any, Callable, Mapping, Optional, Sequence

from src.app.utils.csv_export import ExportColumn
from src.app.utils.helpers import APP_TZ

FabRow = Mapping[str, Any]

# The stage names the web tables show (web: pages/reports/OwnerReview formatStage).
STAGE_LABELS = {
    "cnc": "CNC Programming",
    "pre_draft_review": "Pre-Draft Review",
    "install_scheduling": "Install To Schedule",
    "install_completion": "Install Scheduled",
    "sales_ct": "SCT",
}
_SLABSMITH = re.compile(r"\bslab[\s_-]*smith(?:[\s_-]+request)?\b", re.IGNORECASE)


def stage_label(stage: Optional[str]) -> str:
    """A stage key as the tables show it: "sales_ct" -> "SCT", "slab_smith_request" -> "SlabSmith"."""
    if not stage:
        return ""
    normalized = re.sub(r"[\s-]+", "_", stage.lower()).strip()
    if normalized in STAGE_LABELS:
        return STAGE_LABELS[normalized]
    words = re.sub(r"\b\w", lambda match: match.group().upper(), stage.replace("_", " "))
    return _SLABSMITH.sub("SlabSmith", words)


def display_date(value: Any) -> str:
    """A date as the tables show it ("Jan 05, 2026"); blank when there is none."""
    if value in (None, ""):
        return ""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return value
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(APP_TZ)
        value = value.date()
    if isinstance(value, date):
        return value.strftime("%b %d, %Y")
    return str(value)


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _number(value: Any) -> str:
    """Whole numbers without a trailing ".0", as JavaScript prints them."""
    if value is None or value == "":
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _job(row: FabRow) -> Mapping[str, Any]:
    return row.get("job_details") or {}


def _install(row: FabRow) -> Mapping[str, Any]:
    return row.get("install_details") or {}


def fab_info(row: FabRow) -> str:
    """Account, job, stone and material on one line, in the order the FAB INFO cell reads."""
    parts = [
        row.get("account_name"),
        _job(row).get("name"),
        row.get("stone_type_name"),
        row.get("stone_color_name"),
        row.get("stone_thickness_value"),
        row.get("input_area"),
        row.get("edge_name"),
    ]
    return " - ".join(str(part) for part in parts if part)


def current_stage(row: FabRow) -> str:
    """The stage as shown, with the shop stage in brackets while the FAB is in the shop."""
    if _install(row).get("is_completed") is True and (row.get("percentage_completion") or 0) == 100:
        return "Install Complete"
    stage = row.get("current_stage") or "-"
    shop_stage = row.get("shop_current_stage")
    return stage_label(f"{stage} ({shop_stage})" if shop_stage else stage)


def percent_complete(row: FabRow) -> str:
    value = row.get("percentage_completion")
    return "-" if value is None else f"{float(value):.2f}%"


def stage_note(*stages: str) -> Callable[[FabRow], str]:
    """The latest note written at one of ``stages`` (notes arrive newest first)."""

    def value(row: FabRow) -> str:
        notes = row.get("fab_notes")
        for note in notes if isinstance(notes, list) else []:
            if isinstance(note, Mapping) and note.get("stage") in stages:
                return note.get("note") or "No notes"
        return "No notes"

    return value


def _field(name: str, formatter: Callable[[Any], str] = _text) -> Callable[[FabRow], str]:
    return lambda row: formatter(row.get(name))


def _date_field(*names: str) -> Callable[[FabRow], str]:
    """The first of ``names`` that has a value, as a date."""

    def value(row: FabRow) -> str:
        for name in names:
            if row.get(name):
                return display_date(row.get(name))
        return ""

    return value


def _yes_no(value: Any) -> str:
    return "Yes" if value else "No"


# Columns that read the same on every FAB list.
FAB_EXPORT_COLUMNS: dict[str, ExportColumn] = {
    "fab_type": ExportColumn("FAB TYPE", lambda row: _text(row.get("fab_type")).upper()),
    "fab_id": ExportColumn("FAB ID", _field("id")),
    "job_no": ExportColumn("JOB NO", lambda row: _text(_job(row).get("job_number"))),
    "job_name": ExportColumn("JOB NAME", lambda row: _text(_job(row).get("name"))),
    "acct_name": ExportColumn("ACCT NAME", _field("account_name")),
    "fab_info": ExportColumn("FAB INFO", fab_info),
    "no_of_pieces": ExportColumn("NO. OF PIECES", _field("no_of_pieces", _number)),
    "total_sq_ft": ExportColumn("TOTAL SQ FT", _field("total_sqft", _number)),
    "sales_person_name": ExportColumn("SALES PERSON", _field("sales_person_name")),
    "templater": ExportColumn("TEMPLATER", _field("technician_name")),
    "template_schedule": ExportColumn("TEMPLATE SCHEDULE", _date_field("templating_schedule_start_date")),
    "revenue": ExportColumn("REVENUE", _field("revenue", _number)),
    "gp": ExportColumn("GP", _field("gp", _number)),
    "percent_complete": ExportColumn("SHOP % COMPLETE", percent_complete),
    "current_stage": ExportColumn("CURRENT STAGE", current_stage),
    "shop_status": ExportColumn("SHOP STATUS", lambda row: stage_label(row.get("shop_current_stage"))),
    "on_hold": ExportColumn("ON HOLD", lambda row: "On Hold" if row.get("status_id") == 0 else "Active"),
    "install_date": ExportColumn("INSTALL DATE", lambda row: display_date(_install(row).get("scheduled_install_date"))),
    "installer": ExportColumn("INSTALLER", lambda row: _text(_install(row).get("installer_name"))),
    "shop_est_completion_date": ExportColumn("SHOP EST. COMPLETION", _date_field("shop_est_completion_date")),
    "templating_notes": ExportColumn("Templating Notes", stage_note("templating")),
    "pre_draft_notes": ExportColumn("Pre-Draft Notes", stage_note("pre_draft_review")),
    "drafting_notes": ExportColumn("Drafting Notes", stage_note("drafting")),
    "draft_notes": ExportColumn("Draft Notes", stage_note("drafting")),
    "sct_notes": ExportColumn("SCT Notes", stage_note("sales_ct")),
    "slabsmith_notes": ExportColumn("SlabSmith Notes", stage_note("slab_smith_request")),
    "draft_revision_notes": ExportColumn("Draft/Revision Notes", stage_note("draft", "revisions")),
    "revision_notes": ExportColumn("Revision Notes", stage_note("revision", "revisions")),
    "final_programming_notes": ExportColumn("Final Programming Notes", stage_note("final_programming")),
    "cutting_notes": ExportColumn("Cutting Notes", stage_note("cut_list")),
    "cnc_notes": ExportColumn("CNC Notes", stage_note("cnc")),
    "install_scheduling_notes": ExportColumn("Install Notes", stage_note("install_scheduling")),
    "install_completion_notes": ExportColumn("Install Completion Notes", stage_note("install_completion")),
    "resurfacing_notes": ExportColumn("Resurfacing Notes", stage_note("resurface_scheduling")),
    "shop_notes": ExportColumn("Shop Notes", stage_note("shop")),
    "shop_status_notes": ExportColumn("Shop Status Notes", stage_note("shop_status")),
}


class FabExportList:
    """One page's table: its file name, default columns, and columns that read differently there."""

    def __init__(
        self,
        filename: str,
        default_columns: Sequence[str],
        overrides: Optional[Mapping[str, ExportColumn]] = None,
    ):
        self.filename = filename
        self.default_columns = tuple(default_columns)
        self.columns: dict[str, ExportColumn] = {**FAB_EXPORT_COLUMNS, **(overrides or {})}


_COMMON_DEFAULTS = ("fab_type", "fab_id", "job_no", "fab_info", "total_sq_ft")

FAB_EXPORT_LISTS: dict[str, FabExportList] = {
    # Used when the caller names no list.
    "fabs": FabExportList("fabs", (*_COMMON_DEFAULTS, "sales_person_name", "current_stage", "on_hold")),
    "view_all_fabs": FabExportList(
        "view-all-fabs",
        (*_COMMON_DEFAULTS, "percent_complete", "sct_completed", "current_stage", "on_hold"),
        {
            "sct_completed": ExportColumn(
                "SCT COMPLETED", lambda row: display_date(row.get("sct_completed_date")) or "-"
            ),
        },
    ),
}


def fab_export_list(list_key: Optional[str]) -> FabExportList:
    """The export set-up for ``list``; ValueError naming the known lists when it is not one."""
    key = (list_key or "fabs").strip().lower()
    if key not in FAB_EXPORT_LISTS:
        raise ValueError(f"Unknown list '{list_key}'. Choose one of: {', '.join(sorted(FAB_EXPORT_LISTS))}")
    return FAB_EXPORT_LISTS[key]
