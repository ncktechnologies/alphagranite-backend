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
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, AsyncIterator, Callable, Mapping, Optional, Sequence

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


def display_date(value: Any, date_format: str = "%b %d, %Y") -> str:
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
        return value.strftime(date_format)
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
    """The FAB's latest install schedule; the list attaches it as a response model, not a dict."""
    details = row.get("install_details")
    if details is None:
        return {}
    if isinstance(details, Mapping):
        return details
    return details.model_dump() if hasattr(details, "model_dump") else vars(details)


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
    "no_of_pieces": ExportColumn("NO. OF PIECES", lambda row: _number(row.get("no_of_pieces") or None) or "-"),
    "total_sq_ft": ExportColumn("TOTAL SQ FT", _field("total_sqft", _number)),
    "sales_person_name": ExportColumn("SALES PERSON", _field("sales_person_name")),
    "templater": ExportColumn("TEMPLATER", _field("technician_name")),
    "template_schedule": ExportColumn("TEMPLATE SCHEDULE", _date_field("templating_schedule_start_date")),
    "revenue": ExportColumn("REVENUE", _field("revenue", _number)),
    "gp": ExportColumn("GP", _field("gp", _number)),
    "percent_complete": ExportColumn("SHOP % COMPLETE", percent_complete),
    "current_stage": ExportColumn("CURRENT STAGE", current_stage),
    "shop_status": ExportColumn("SHOP STATUS", lambda row: row.get("shop_current_stage") or "-"),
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


#: Set on the lines that stand for one of the FAB's shop plans.
PLAN = "_plan"


class FabExportList:
    """One page's table: its file name, default columns, and columns that read differently there."""

    def __init__(
        self,
        filename: str,
        default_columns: Sequence[str],
        overrides: Optional[Mapping[str, ExportColumn]] = None,
        lists_plans: bool = False,
    ):
        """``lists_plans``: the table shows a FAB's shop plans under it, so the file does too."""
        self.lists_plans = lists_plans
        self.filename = filename
        self.default_columns = tuple(default_columns)
        self.columns: dict[str, ExportColumn] = {**FAB_EXPORT_COLUMNS, **(overrides or {})}

    def lines_of(self, fabs: Sequence[FabRow]) -> list[FabRow]:
        """The lines of the file for these FABs: each FAB, followed by its plans when the table lists them."""
        if not self.lists_plans:
            return list(fabs)
        return [line for fab in fabs for line in (fab, *({**fab, PLAN: plan} for plan in fab.get("plans") or []))]

    async def lines(self, batches: AsyncIterator[Sequence[FabRow]]) -> AsyncIterator[list[FabRow]]:
        async for batch in batches:
            yield self.lines_of(batch)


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


# ---- Job Status (web: pages/jobs/roles/report/JobStatus.tsx) ----

_NO_VALUE = "\u2014"  # the dash Job Status shows for "nothing"


def _short_date(value: Any) -> str:
    return display_date(value, "%m/%d/%Y") or _NO_VALUE


def _money(value: Any) -> str:
    return _NO_VALUE if value in (None, "") else f"{float(value):.2f}"


def _stage_cell(date_field: str, needed: Callable[[FabRow], bool]) -> Callable[[FabRow], str]:
    """A stage column: "Not Needed", the date the stage was completed, or a dash while it is open."""

    def value(row: FabRow) -> str:
        if not needed(row):
            return "Not Needed"
        return _short_date(row.get(date_field))

    return value


def _unless_false(name: str) -> Callable[[FabRow], bool]:
    return lambda row: row.get(name) is not False


def _job_status_fab_info(row: FabRow) -> str:
    job = [row.get("account_name"), _job(row).get("name"), row.get("input_area")]
    stone = [row.get("stone_type_name"), row.get("stone_color_name"), row.get("stone_thickness_value"), row.get("edge_name")]
    lines = [" - ".join(str(part) for part in parts if part) for parts in (job, stone)]
    return " | ".join(line for line in lines if line)


def _slabsmith_needed(row: FabRow) -> bool:
    return any(row.get(name) is True for name in ("slab_smith_used", "slab_smith_ag_needed", "slab_smith_cust_needed"))


JOB_STATUS_COLUMNS: dict[str, ExportColumn] = {
    "fab_type": ExportColumn("FAB TYPE", lambda row: (row.get("fab_type") or "N/A").upper()),
    "job_no": ExportColumn("JOB #", lambda row: _job(row).get("job_number") or "N/A"),
    "fab_info": ExportColumn("FAB INFO", _job_status_fab_info),
    "sales_person_name": ExportColumn("SALES PERSON", lambda row: row.get("sales_person_name") or _NO_VALUE),
    "pieces": ExportColumn("# OF PIECES", lambda row: _number(row.get("no_of_pieces") or None) or _NO_VALUE),
    "total_sq_ft": ExportColumn("TOTAL SQ FT", lambda row: f"{float(row.get('total_sqft') or 0):.2f}"),
    "revenue": ExportColumn("REVENUE", lambda row: _money(row.get("revenue"))),
    "cost_of_stone": ExportColumn("COST OF STONE", lambda row: _money(row.get("cost_of_stone"))),
    "template": ExportColumn("TEMPLATE", _stage_cell("template_completed_date", _unless_false("template_needed"))),
    "pre_draft_review": ExportColumn(
        "PRE-DRAFT REVIEW", _stage_cell("predraft_completed_date", _unless_false("drafting_needed"))
    ),
    "draft": ExportColumn("DRAFT", _stage_cell("draft_completed_date", _unless_false("drafting_needed"))),
    "sct": ExportColumn("SCT", _stage_cell("sct_completed_date", _unless_false("sct_needed"))),
    "been_revised": ExportColumn("BEEN REVISED", lambda row: _yes_no(row.get("revised") is True)),
    "slabsmith": ExportColumn("SLABSMITH COMPLETED", _stage_cell("slabsmith_completed_date", _slabsmith_needed)),
    "final_programming": ExportColumn(
        "FINAL PROGRAMMING",
        _stage_cell("final_programming_completed_date", _unless_false("final_programming_needed")),
    ),
    "shop_date": ExportColumn("SHOP DATE", lambda row: _short_date(row.get("shop_date_schedule"))),
    "est_completion_date": ExportColumn(
        "EST. COMPLETION DATE",
        lambda row: _short_date(row.get("estimated_completion_date") or row.get("shop_date_schedule")),
    ),
    "percent_complete": ExportColumn(
        "% COMPLETE", lambda row: f"{float(row.get('percentage_completion') or 0):.2f}%"
    ),
    "shop_completion_date": ExportColumn(
        "SHOP COMPLETION DATE", lambda row: _short_date(row.get("shop_est_completion_date"))
    ),
    "install_date": ExportColumn("INSTALL DATE", lambda row: _short_date(_install(row).get("scheduled_end_date"))),
    "install_confirmed": ExportColumn("INSTALL CONFIRMED", lambda row: _yes_no(row.get("install_confirm") is True)),
    "installed": ExportColumn("INSTALLED", lambda row: _yes_no(_install(row).get("is_completed") is True)),
}

FAB_EXPORT_LISTS["job_status"] = FabExportList(
    "job-status",
    ("fab_type", "fab_id", "job_no", "fab_info", "sales_person_name", "pieces", "total_sq_ft", "revenue",
     "cost_of_stone", "template", "pre_draft_review", "draft", "sct", "been_revised", "slabsmith",
     "final_programming", "shop_date", "est_completion_date", "percent_complete", "shop_completion_date",
     "install_date", "install_confirmed", "installed"),
    JOB_STATUS_COLUMNS,
)


# ---- Pre-draft widget (web: pages/jobs/roles/predraft/PredraftPage.tsx) ----

FAB_EXPORT_LISTS["pre_draft"] = FabExportList(
    "pre-draft",
    ("on_hold", "template_needed", "template_received", "fab_type", "fab_id", "job_no", "fab_info",
     "total_sq_ft", "pre_draft_notes", "review_completed"),
    {
        # The column is headed "Template not needed", so it reads the other way round.
        "template_needed": ExportColumn("Template not needed", lambda row: "No" if row.get("template_needed") else "Yes"),
        "template_received": ExportColumn("TEMPLATE RECEIVED", lambda row: _yes_no(row.get("template_received"))),
        "total_sq_ft": ExportColumn("TOTAL SQ FT", lambda row: _number(row.get("total_sqft") or None) or "-"),
        "review_completed": ExportColumn(
            "REVIEW COMPLETED", lambda row: _yes_no(row.get("current_stage") == "completed")
        ),
    },
)


# ---- Resurfacing widget (web: pages/jobs/roles/resurfacing/ResurfacingPage.tsx) ----

FAB_EXPORT_LISTS["resurfacing"] = FabExportList(
    "resurfacing",
    ("on_hold", "fab_type", "fab_id", "job_no", "fab_info", "total_sq_ft", "resurfacing_notes"),
)


# ---- The other stage widgets on GET /fabs (web: pages/jobs/roles/*) ----

def _nested(row: FabRow, key: str, field: str) -> Any:
    """row[key][field] where row[key] may be missing, a dict, or a response model."""
    data = row.get(key)
    if data is None:
        return None
    if isinstance(data, Mapping):
        return data.get(field)
    return getattr(data, field, None)


def _number_or_dash(value: Any) -> str:
    """The number, or "-" when there is none (zero included, as the widgets show it)."""
    return _number(value or None) or "-"


_TOTAL_SQ_FT_OR_DASH = ExportColumn("TOTAL SQ FT", lambda row: _number_or_dash(row.get("total_sqft")))
_FAB_REVENUE_OR_DASH = ExportColumn("REVENUE", lambda row: _number_or_dash(row.get("revenue")))

_TIMER_RUNNING = {"drafting", "active", "running"}
_TIMER_PAUSED = {"paused", "on_hold"}


def timer_status(session_field: str) -> Callable[[FabRow], str]:
    """The stage timer column: Running / Paused / Not Started, with who is on it when known."""

    def value(row: FabRow) -> str:
        status = str(_nested(row, session_field, "status") or "").strip().lower()
        if status in _TIMER_RUNNING:
            label = "Running"
        elif status in _TIMER_PAUSED:
            label = "Paused"
        else:
            return "Not Started"
        user = _nested(row, session_field, "user_name")
        return f"{label} ({user})" if user else label

    return value


def _draft_status(row: FabRow) -> str:
    status = _nested(row, "drafting_session", "status")
    return {"drafting": "Drafting", "paused": "Paused"}.get(status, "Not Started")


def slabsmith_status(row: FabRow) -> str:
    """SCT's SlabSmith Status: who needs it (customer, AG or both) and whether it is done."""
    customer, ag = row.get("slab_smith_cust_needed"), row.get("slab_smith_ag_needed")
    if customer is False and ag is False:
        return "Not Needed"
    needed = " & ".join(name for name, wanted in (("Cust", customer), ("AG", ag)) if wanted is True)
    if not needed:
        return "-"
    return f"Completed ({needed})" if row.get("slabsmith_completed_date") else f"{needed} - Not Completed"


def _templating_fab_info(row: FabRow) -> str:
    """FAB INFO on Templating: a FAB whose job has no name shows as "Job <id>"."""
    job = _job(row)
    return fab_info({**row, "job_details": {**job, "name": job.get("name") or f"Job {row.get('job_id')}"}})


def _extra_crew(row: FabRow) -> str:
    names = [_nested(row, "install_details", f"extra_crew_{number}_name") for number in (1, 2, 3)]
    return ", ".join(str(name) for name in names if name and name != "0") or "-"


def _yes_no_or_dash(value: Any) -> str:
    return "Yes" if value is True else "No" if value is False else "-"


def _install_gp(row: FabRow) -> str:
    value = row.get("gp")
    return "-" if value is None else (_number(value) if value else "")


def _install_percent(row: FabRow) -> str:
    value = row.get("percentage_completion")
    return "-" if value is None else f"{_number(value)}%"


FAB_EXPORT_LISTS["drafting"] = FabExportList(
    "drafting",
    ("on_hold", "fab_type", "fab_id", "job_no", "fab_info", "total_sq_ft", "revenue", "drafting_notes",
     "draft_completed", "drafter"),
    {
        "total_sq_ft": _TOTAL_SQ_FT_OR_DASH,
        # Drafting shows the job's project value under REVENUE.
        "revenue": ExportColumn("REVENUE", lambda row: _number_or_dash(_job(row).get("project_value"))),
        "draft_completed": ExportColumn("DRAFT Status", _draft_status),
        "drafter": ExportColumn("DRAFTER", lambda row: _nested(row, "draft_data", "drafter_name") or "-"),
    },
)

FAB_EXPORT_LISTS["revisions"] = FabExportList(
    "revisions",
    ("on_hold", "fab_type", "fab_id", "job_no", "fab_info", "revision_reason", "total_sq_ft", "draft_notes",
     "sales_person_name", "revisor", "revision_type", "revision_notes", "timer_status"),
    {
        "total_sq_ft": _TOTAL_SQ_FT_OR_DASH,
        "revision_reason": ExportColumn(
            "REVISION REASON",
            lambda row: _nested(row, "sales_ct_data", "revision_reason")
            or _nested(row, "sales_ct_data", "draft_note") or "N/A",
        ),
        "revisor": ExportColumn("REVISOR", lambda row: _nested(row, "draft_data", "drafter_name") or _NO_VALUE),
        "revision_type": ExportColumn(
            "REVISION TYPE", lambda row: _nested(row, "sales_ct_data", "revision_type") or "-"
        ),
        "timer_status": ExportColumn("REVISION Status", timer_status("drafting_session")),
    },
)

FAB_EXPORT_LISTS["sct"] = FabExportList(
    "sct",
    ("on_hold", "fab_type", "fab_id", "job_no", "fab_info", "total_sq_ft", "slabsmith_status", "sct_notes",
     "revenue", "sales_person_name", "draft_revision_notes", "revised"),
    {
        "total_sq_ft": _TOTAL_SQ_FT_OR_DASH,
        "revenue": _FAB_REVENUE_OR_DASH,
        "slabsmith_status": ExportColumn("SLABSMITH STATUS", slabsmith_status),
        "revised": ExportColumn(
            "REVISED?", lambda row: _yes_no(_nested(row, "sales_ct_data", "is_revision_needed"))
        ),
    },
)

FAB_EXPORT_LISTS["templating"] = FabExportList(
    "templating",
    ("on_hold", "fab_type", "fab_id", "job_no", "fab_info", "total_sq_ft", "templating_notes", "templater"),
    {
        "total_sq_ft": _TOTAL_SQ_FT_OR_DASH,
        "job_no": ExportColumn("JOB NO", lambda row: _text(_job(row).get("job_number") or row.get("job_id"))),
        "fab_info": ExportColumn("FAB INFO", _templating_fab_info),
        "templater": ExportColumn("TEMPLATER", lambda row: row.get("technician_name") or "-"),
    },
)

FAB_EXPORT_LISTS["install_scheduled"] = FabExportList(
    "install-scheduled",
    ("on_hold", "fab_type", "fab_id", "job_no", "fab_info", "total_sq_ft", "revenue", "gp", "percent_complete",
     "install_scheduling_notes", "install_completion_notes", "installer", "extra_crew", "install_date",
     "install_confirmed", "install_completed", "shop_status"),
    {
        "total_sq_ft": _TOTAL_SQ_FT_OR_DASH,
        "revenue": _FAB_REVENUE_OR_DASH,
        "gp": ExportColumn("GP", _install_gp),
        "percent_complete": ExportColumn("% COMPLETE", _install_percent),
        "installer": ExportColumn(
            "INSTALLER", lambda row: _nested(row, "install_details", "installer_name") or row.get("installer") or "-"
        ),
        "extra_crew": ExportColumn("EXTRA CREW", _extra_crew),
        "install_date": ExportColumn(
            "INSTALL DATE", lambda row: display_date(_nested(row, "install_details", "scheduled_install_date")) or "-"
        ),
        "install_confirmed": ExportColumn("INSTALL CONFIRMED", lambda row: _yes_no_or_dash(row.get("install_confirm"))),
        "install_completed": ExportColumn(
            "INSTALL COMPLETED", lambda row: _yes_no_or_dash(_nested(row, "install_details", "is_completed"))
        ),
    },
)


# ---- Widgets with their own endpoint: the column set is fixed by the endpoint, not by ?list= ----

# CNC Programming (GET /fabs/cnc-widget; web: pages/jobs/roles/cnc/CNCPage.tsx)
FAB_EXPORT_LISTS["cnc"] = FabExportList(
    "cnc-programming",
    ("on_hold", "fab_type", "fab_id", "job_no", "fab_info", "cnc_notes", "cnc_operator", "timer_status", "cnc_ln_ft"),
    {
        "cnc_operator": ExportColumn("CNC Programmer", lambda row: _nested(row, "cnc_data", "drafter_name") or "-"),
        "timer_status": ExportColumn("CNC Status", timer_status("cnc_session")),
        "cnc_ln_ft": ExportColumn("CNC LIN FT", lambda row: _number_or_dash(row.get("cnc_linft"))),
    },
)


# SlabSmith (GET /stages/slabsmith/pending; web: pages/jobs/roles/slab-smith/SlabSmithPage.tsx)
FAB_EXPORT_LISTS["slabsmith"] = FabExportList(
    "slabsmith",
    ("on_hold", "fab_type", "fab_id", "job_no", "fab_info", "slabsmith_operator", "total_sq_ft", "timer_status",
     "slabsmith_notes"),
    {
        "total_sq_ft": _TOTAL_SQ_FT_OR_DASH,
        "slabsmith_operator": ExportColumn(
            "SlabSmith Drafter", lambda row: _nested(row, "slabsmith_data", "drafter_name") or "-"
        ),
        "timer_status": ExportColumn("SlabSmith Status", timer_status("slabsmith_session")),
    },
)


def _number_or_zero(field: str) -> Callable[[FabRow], str]:
    return lambda row: _number(row.get(field) if row.get(field) is not None else 0)


# Cost of Stone (GET /fabs/cost-of-stone; web: pages/jobs/roles/cost_of_stone.tsx/CostOfStonePage.tsx).
# Its rows are flat (fab_id, job_number, job_name, ...) and carry no hold status: the table
# shows every FAB as Active, so the file does too.
FAB_EXPORT_LISTS["cost_of_stone"] = FabExportList(
    "cost-of-stone",
    ("on_hold", "fab_type", "fab_id", "job_no", "fab_info", "stone_cost", "total_sq_ft", "revenue"),
    {
        "on_hold": ExportColumn("ON HOLD", lambda row: "Active"),
        "fab_id": ExportColumn("FAB ID", _field("fab_id")),
        "job_no": ExportColumn("JOB NO", _field("job_number")),
        "fab_info": ExportColumn(
            "FAB INFO", lambda row: fab_info({**row, "job_details": {"name": row.get("job_name")}})
        ),
        "stone_cost": ExportColumn(
            "Cost Of Stone", lambda row: "-" if row.get("cost_of_stone") is None else _fixed2(row.get("cost_of_stone"))
        ),
        "total_sq_ft": ExportColumn("TOTAL SQ FT", _number_or_zero("total_sqft")),
        "revenue": ExportColumn("REVENUE", _number_or_zero("revenue")),
    },
)


def _est_shop_date(row: FabRow) -> str:
    """Install to Schedule's Est Shop Date: the shop's date, else the date the plans end."""
    return _date_field("shop_est_completion_date", "estimated_completion_date")(row) or "-"


# Install to Schedule (GET /fabs/shop-est-completion; web: pages/jobs/roles/install-scheduling/InstallSchedulingPage.tsx)
FAB_EXPORT_LISTS["install_to_schedule"] = FabExportList(
    "install-to-schedule",
    ("on_hold", "shop_est_completion_date", "fab_type", "fab_id", "job_no", "fab_info", "total_sq_ft", "revenue", "gp",
     "install_scheduling_notes", "percent_complete", "shop_status"),
    {
        "shop_est_completion_date": ExportColumn("Est Shop Date", _est_shop_date),
        "total_sq_ft": _TOTAL_SQ_FT_OR_DASH,
        "revenue": _FAB_REVENUE_OR_DASH,
        "gp": ExportColumn("GP", _install_gp),
        "percent_complete": ExportColumn("% COMPLETE", _install_percent),
    },
)


# ---- Cut List (web: pages/jobs/roles/production-coordinator/CutListTableWithCalculations.tsx) ----

def _grouped(value: Any, decimals: int = 2, most: Optional[int] = None) -> str:
    """"1,234.50": thousands separators and ``decimals`` places (up to ``most`` when the value has more)."""
    # Half rounds up, as the browser's number formatting does (0.125 -> "0.13").
    places = Decimal(1).scaleb(-(most or decimals))
    text = f"{Decimal(str(value or 0)).quantize(places, rounding=ROUND_HALF_UP):,}"
    while most and "." in text and len(text.split(".")[1]) > decimals and text.endswith("0"):
        text = text[:-1]
    return text


def _dollars(value: Any) -> str:
    return f"${_grouped(value, 2, 3)}"


def _measure(field: str, decimals: int = 2) -> Callable[[FabRow], str]:
    return lambda row: _grouped(row.get(field), decimals)


def _cut_list_fab_info(row: FabRow) -> str:
    account = row.get("account_name") or _job(row).get("account_id")
    return fab_info({**row, "account_name": account})


def _cut_list_note(row: FabRow) -> str:
    notes = row.get("fab_notes")
    for note in notes if isinstance(notes, list) else []:
        if isinstance(note, Mapping) and note.get("stage") == "cut_list":
            return f"{note.get('note')} (by {note.get('created_by_name') or 'Unknown'})"
    return "No notes"


FAB_EXPORT_LISTS["cut_list"] = FabExportList(
    "cut-list",
    ("on_hold", "fab_type", "fab_id", "job_name", "job_no", "fab_info", "fp_completed", "shop_ready", "no_of_pcs",
     "total_sq_ft", "wl_ln_ft", "wj_miter_lnft", "edging_ln_ft", "cnc_ln_ft", "milter_ln_ft", "saw_cut_lnft",
     "saw_miter_lnft", "cost_of_stone", "revenue", "gp", "sales_person", "fab_notes"),
    {
        "fab_info": ExportColumn("FAB INFO", _cut_list_fab_info),
        "fp_completed": ExportColumn(
            "FP COMPLETED DATE",
            lambda row: display_date(row.get("final_programming_completed_date")) or "Not Completed",
        ),
        "shop_ready": ExportColumn("SHOP READY", lambda row: "Yes" if row.get("cutlist_complete") else "-"),
        "no_of_pcs": ExportColumn("NO OF PCS", _measure("no_of_pieces", 0)),
        "total_sq_ft": ExportColumn("TOTAL SQ FT", _measure("total_sqft")),
        "wl_ln_ft": ExportColumn("CUT WJ:LIN FT", _measure("wj_linft")),
        "wj_miter_lnft": ExportColumn("WJ MITER:LIN FT", _measure("wj_miter_lnft")),
        "edging_ln_ft": ExportColumn("EDGING: LIN FT", _measure("edging_linft")),
        "cnc_ln_ft": ExportColumn("CNC: LIN FT", _measure("cnc_linft")),
        "milter_ln_ft": ExportColumn("MITER:LIN FT", _measure("miter_linft")),
        "saw_cut_lnft": ExportColumn("CUT SAW:LIN FT", _measure("saw_cut_lnft")),
        "saw_miter_lnft": ExportColumn("SAW MITER:LIN FT", _measure("saw_miter_lnft")),
        "cost_of_stone": ExportColumn("COST OF STONE", lambda row: _dollars(row.get("cost_of_stone"))),
        "revenue": ExportColumn("REVENUE", lambda row: _dollars(row.get("revenue"))),
        # A FAB with no gross profit (none, or zero) leaves the cell empty.
        "gp": ExportColumn("GP", lambda row: f"${_grouped(row.get('gp'))}" if row.get("gp") else ""),
        "sales_person": ExportColumn("SALES PERSON", lambda row: row.get("sales_person_name") or "N/A"),
        "fab_notes": ExportColumn("Cut List Notes", _cut_list_note),
    },
)


# ---- Shop Planning (web: pages/shop/components/table.tsx; rows in src/lib/shop-planning-rows.ts) ----
# tests/test_shop_planning_export_postgres.py runs the web's own row code against this export.

# The two cut activities, CUT - SAW and CUT - WJ: the same planning section ids the web
# uses to pick a FAB's first cut plan (CUT_PLAN_SECTION_IDS in firstCutPlan.ts).
SHOP_CUT_SECTION_IDS = (7, 8)


def first_cut_plan(plans: Any) -> Optional[Mapping[str, Any]]:
    """The FAB's first cut plan: lowest sequence, then earliest scheduled start, then plan id."""
    cut_plans = [
        plan for plan in (plans if isinstance(plans, list) else [])
        if isinstance(plan, Mapping) and plan.get("planning_section_id") in SHOP_CUT_SECTION_IDS
    ]
    if not cut_plans:
        return None
    return min(cut_plans, key=lambda plan: (
        plan.get("sequence") if plan.get("sequence") is not None else float("inf"),
        _text(plan.get("scheduled_start_date")) or "\uffff",
        plan.get("id") or 0,
    ))


def _fixed(value: Any, decimals: int) -> str:
    """A number to ``decimals`` places, half rounding away from zero on its exact value (JavaScript's toFixed)."""
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        number = 0.0
    return f"{Decimal(number).quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP):f}"


def _fixed2(value: Any) -> str:
    return _fixed(value, 2)


def _us_date(value: Any) -> str:
    return display_date(value, "%m/%d/%Y")


def _shop_cut_date(row: FabRow) -> str:
    plan = first_cut_plan(row.get("plans")) or {}
    return _us_date(plan.get("scheduled_start_date") or plan.get("scheduled_start")) or "-"


def _shop_planning_fab_info(row: FabRow) -> str:
    parts = [
        row.get("account_name") or row.get("acct_name"),
        _job(row).get("name") or "N/A",
        row.get("input_area"),
        row.get("stone_type_name"),
        row.get("stone_color_name"),
        row.get("stone_thickness_value"),
        row.get("edge_name"),
    ]
    return " - ".join(str(part) for part in parts if part)


def _shop_note(row: FabRow) -> str:
    notes = row.get("fab_notes") if isinstance(row.get("fab_notes"), list) else row.get("notes")
    for note in notes if isinstance(notes, list) else []:
        if isinstance(note, Mapping) and note.get("stage") == "shop":
            return f"{note.get('note')} (by {note.get('created_by_name') or 'Unknown'})"
    return "No notes"


def _fixed2_field(field: str) -> Callable[[FabRow], str]:
    return lambda row: _fixed2(row.get(field))


FAB_EXPORT_LISTS["shop_planning"] = FabExportList(
    "shop-cut-planning",
    ("shop_est_completion_date", "shop_cut_date_scheduled", "shop_office_date_scheduled", "fab_id", "job_no",
     "fab_info", "total_sq_ft", "wl_ln_ft", "wj_miter_lnft", "sl_ln_ft", "saw_miter_lnft", "edging_ln_ft",
     "cnc_ln_ft", "milter_ln_ft", "total_cut_ln_ft", "percent_complete", "fab_type", "pieces", "shop_fab_notes"),
    {
        "shop_est_completion_date": ExportColumn(
            "Shop EST Completion Date",
            lambda row: _us_date(row.get("shop_est_completion_date"))
            or ("Date needed" if row.get("needs_shop_est_date") else "-"),
        ),
        "shop_cut_date_scheduled": ExportColumn("SHOP CUT DATE SCHEDULED", _shop_cut_date),
        "shop_office_date_scheduled": ExportColumn(
            "OFFICE CUT DATE SCHEDULED", lambda row: _us_date(row.get("shop_date_schedule")) or "-"
        ),
        "job_no": ExportColumn("JOB NO", lambda row: _job(row).get("job_number") or "N/A"),
        "fab_info": ExportColumn("FAB INFO", _shop_planning_fab_info),
        "total_sq_ft": ExportColumn("TOTAL SQ FT", _fixed2_field("total_sqft")),
        "wl_ln_ft": ExportColumn("CUT WJ:LN FT", _fixed2_field("wj_linft")),
        "wj_miter_lnft": ExportColumn("WJ MITER:LN FT", _fixed2_field("wj_miter_lnft")),
        "sl_ln_ft": ExportColumn("CUT SAW:LN FT", _fixed2_field("saw_cut_lnft")),
        "saw_miter_lnft": ExportColumn("SAW MITER:LN FT", _fixed2_field("saw_miter_lnft")),
        "edging_ln_ft": ExportColumn("EDGING:LN FT", _fixed2_field("edging_linft")),
        "cnc_ln_ft": ExportColumn("CNC:LN FT", _fixed2_field("cnc_linft")),
        "milter_ln_ft": ExportColumn("MILTER:LN FT", _fixed2_field("miter_linft")),
        "total_cut_ln_ft": ExportColumn("TOTAL CUT LN FT", _fixed2_field("total_cut_lnft")),
        "percent_complete": ExportColumn("% COMPLETE", lambda row: _fixed2(row.get("percentage_completion")) + "%"),
        "fab_type": ExportColumn("FAB TYPE", lambda row: (row.get("fab_type") or "N/A").upper()),
        "pieces": ExportColumn("NO. OF PIECES", lambda row: _number(row.get("no_of_pieces") or 0)),
        "shop_fab_notes": ExportColumn("SHOP NOTES", _shop_note),
    },
)


# ---- Shop Status (web: pages/shop/components/statustable.tsx) ----
# Each FAB is followed by one line per shop plan, as when its plans are opened on screen.

_STAGE_NAMES = {7: "CUT", 8: "WJ", 9: "EDGING", 2: "MITER", 1: "CNC", 6: "HANDWORK"}


def _fab_or_plan(fab_cell: Callable[[FabRow], str], plan_cell: Callable[[Mapping[str, Any]], str] = lambda plan: ""):
    """A column with its own text on the FAB's line and on the lines of its plans."""
    return lambda row: plan_cell(row[PLAN]) if row.get(PLAN) else fab_cell(row)


def _plan_title(plan: Mapping[str, Any]) -> str:
    name = plan.get("plan_name") or _STAGE_NAMES.get(plan.get("planning_section_id")) or "PLAN"
    return f"{name} \u00b7 {plan.get('workstation_name') or '-'} \u00b7 {plan.get('operator_name') or '-'}"


def _shop_est_date(row: FabRow) -> str:
    return _us_date(row.get("shop_est_completion_date")) or ("Date needed" if row.get("needs_shop_est_date") else "")


def _stage_progress(section_id: int, measure: str, unit: str, decimals: int) -> Callable[[FabRow], str]:
    """A stage column: the FAB's amount for the stage and how far its plan is ("12.50 LF (40.00%)")."""

    def value(row: FabRow) -> str:
        plan = row.get(PLAN)
        if plan is None:
            plan = next((p for p in row.get("plans") or [] if p.get("planning_section_id") == section_id), {})
        elif plan.get("planning_section_id") != section_id:
            return ""
        return f"{_fixed(row.get(measure), decimals)} {unit} ({_fixed(plan.get('work_percentage'), decimals)}%)"

    return value


FAB_EXPORT_LISTS["shop_status"] = FabExportList(
    "shop-status",
    ("fab_id", "job_no", "estimated_completion_date", "cut_date_scheduled", "install_date", "fab_info",
     "total_sq_ft", "cut", "wj", "edging", "miter", "cnc", "handwork", "percent_complete", "fab_type", "pieces"),
    {
        # On screen the day is the heading above the FAB; the file has no headings, so each FAB carries it.
        "estimated_completion_date": ExportColumn("EST. COMPLETION DATE", _fab_or_plan(_shop_est_date, _plan_title)),
        "cut_date_scheduled": ExportColumn("CUT DATE SCHEDULED", _fab_or_plan(
            lambda row: _us_date(row.get("shop_date_schedule")) or "-",
            lambda plan: _us_date(plan.get("scheduled_start_date")) or "-",
        )),
        "install_date": ExportColumn("INSTALL DATE", _fab_or_plan(
            lambda row: _us_date(_install(row).get("scheduled_install_date")) or "-"
        )),
        "fab_id": ExportColumn("FAB ID", _fab_or_plan(_field("id"))),
        "job_no": ExportColumn("JOB NO", _fab_or_plan(lambda row: _job(row).get("job_number") or "N/A")),
        "fab_info": ExportColumn("FAB INFO", _fab_or_plan(
            _shop_planning_fab_info, lambda plan: f"Estimated hrs: {_number(plan.get('estimated_hours') or 0)}h"
        )),
        "total_sq_ft": ExportColumn("TOTAL SQ FT", _fab_or_plan(_fixed2_field("total_sqft"))),
        "cut": ExportColumn("CUT SAW", _stage_progress(7, "total_sqft", "SF", 2)),
        "wj": ExportColumn("CUT WJ", _stage_progress(8, "wj_linft", "LF", 2)),
        "edging": ExportColumn("EDGING", _stage_progress(9, "edging_linft", "LF", 1)),
        "miter": ExportColumn("MITER", _stage_progress(2, "miter_linft", "LF", 1)),
        "cnc": ExportColumn("CNC", _stage_progress(1, "cnc_linft", "LF", 1)),
        "handwork": ExportColumn("HANDWORK", _stage_progress(6, "total_sqft", "SF", 1)),
        "percent_complete": ExportColumn("% COMPLETE", _fab_or_plan(
            lambda row: _fixed2(row.get("percentage_completion")) + "%",
            lambda plan: _fixed(plan.get("work_percentage"), 1) + "%",
        )),
        "fab_type": ExportColumn("FAB TYPE", _fab_or_plan(lambda row: row.get("fab_type") or "N/A")),
        "pieces": ExportColumn("NO. OF PIECES", _fab_or_plan(lambda row: _number(row.get("no_of_pieces") or 0))),
    },
    lists_plans=True,
)


# ---- Resurfacing Status in the shop (GET /resurface-schedule; web: pages/shop/components/resurface_table.tsx) ----

RESURFACING_SECTION_ID = 5


def resurfacing_status_lines(
    fabs: Sequence[FabRow], start: Optional[date] = None, end: Optional[date] = None,
) -> list[FabRow]:
    """The table's rows: one per resurfacing plan (those within the dates, when given), or the
    FAB once when it has none. The web builds the same rows in src/lib/resurfacing-rows.ts."""

    def in_range(plan: Mapping[str, Any]) -> bool:
        if not (start or end):
            return True
        if not plan.get("scheduled_start_date"):
            return False
        day = display_date(plan["scheduled_start_date"], "%Y-%m-%d")
        return (not start or day >= start.isoformat()) and (not end or day <= end.isoformat())

    lines: list[FabRow] = []
    for fab in fabs:
        plans = [plan for plan in fab.get("plans") or [] if plan.get("planning_section_id") == RESURFACING_SECTION_ID]
        lines += [{**fab, PLAN: plan} for plan in plans if in_range(plan)] if plans else [fab]
    return lines


def _stage_note_with_author(stage: str) -> Callable[[FabRow], str]:
    def value(row: FabRow) -> str:
        for note in row.get("fab_notes") or []:
            if note.get("stage") == stage and (note.get("note") or "").strip():
                return f"{note['note']} (by {note.get('created_by_name') or 'Unknown'})"
        return "No notes"

    return value


FAB_EXPORT_LISTS["resurfacing_status"] = FabExportList(
    "shop-resurfacing",
    ("shop_est_completion_date", "shop_cut_date_scheduled", "shop_office_date_scheduled", "fab_type", "fab_id",
     "job_no", "fab_info", "pieces", "total_sq_ft", "resurfacing_notes", "shop_fab_notes"),
    {
        "shop_est_completion_date": ExportColumn(
            "SHOP EST COMPLETION DATE", lambda row: _us_date(row.get("shop_est_completion_date")) or "-"
        ),
        "shop_cut_date_scheduled": ExportColumn(
            "SHOP CUT DATE SCHEDULED",
            lambda row: _us_date((row.get(PLAN) or {}).get("scheduled_start_date")) or "-",
        ),
        "shop_office_date_scheduled": ExportColumn(
            "OFFICE CUT DATE SCHEDULED", lambda row: _us_date(row.get("shop_date_schedule")) or "-"
        ),
        "fab_type": ExportColumn("FAB TYPE", lambda row: row.get("fab_type") or "N/A"),
        "job_no": ExportColumn("JOB NO", lambda row: row.get("job_number") or "N/A"),
        "fab_info": ExportColumn(
            "FAB INFO", lambda row: _shop_planning_fab_info({**row, "job_details": {"name": row.get("job_name")}})
        ),
        "pieces": ExportColumn("NO. OF PIECES", lambda row: _number(row.get("no_of_pieces") or 0)),
        "total_sq_ft": ExportColumn("TOTAL SQ FT", _fixed2_field("total_sqft")),
        "resurfacing_notes": ExportColumn("NOTES", _stage_note_with_author("resurfacing")),
        "shop_fab_notes": ExportColumn("SHOP NOTES", _stage_note_with_author("shop")),
    },
)


def fab_export_list(list_key: Optional[str]) -> FabExportList:
    """The export set-up for ``list``; ValueError naming the known lists when it is not one."""
    key = (list_key or "fabs").strip().lower()
    if key not in FAB_EXPORT_LISTS:
        raise ValueError(f"Unknown list '{list_key}'. Choose one of: {', '.join(sorted(FAB_EXPORT_LISTS))}")
    return FAB_EXPORT_LISTS[key]
