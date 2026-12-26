"""Data sets that show one table each: every stage of the work, time, notes, files and lists.

Never add here: passwords, reset codes, tokens, payroll per person, or the bodies the audit
trail and the request log keep.
"""
from typing import Any

from sqlalchemy import BigInteger, Float, Integer, cast, func, literal, null, select, union_all

from src.app.custom_reports.catalog import (
    CHOICE, COST, DATE, FAB_KEPT, MONEY, NUMBER, TEXT, YES_NO, DataSet, ReportColumn, _index, fab_details,
    fab_kept_or_none, person_name, with_fab_columns,
)
from src.app.database.account import Account
from src.app.database.audit_trail import AuditTrail
from src.app.database.department import Department
from src.app.database.fab import Fab
from src.app.database.fab_notes import FabNotes
from src.app.database.file import File
from src.app.database.installer_job_timer_session import InstallerJobTimerSession
from src.app.database.installer_rate_history import InstallerRateHistory
from src.app.database.job_note import JobNote
from src.app.database.operator_job_timer_session import OperatorJobTimerSession
from src.app.database.performance_data import PerformanceStaticData, SubcontractorWeeklyLabor
from src.app.database.role import Role
from src.app.database.service_level_setting import ServiceLevelSetting
from src.app.database.shop_cut_plan import ShopCutPlan
from src.app.database.shop_cut_plan_timer_session import ShopCutPlanTimerSession
from src.app.database.shop_notes import ShopNotes
from src.app.database.status import Status
from src.app.database.stone_color import StoneColor
from src.app.database.stone_type import StoneType
from src.app.database.templater_job_timer_session import TemplaterJobTimerSession
from src.app.database.user import User
from src.app.database.user_role import UserRole
from src.app.database.work_station import WorkStation
from src.app.interface.generated_schemas import (
    CNCDrafting, CNCDraftingSession, CostOfStone, CutList, Drafting, DraftingSession, FinalProgramming,
    FinalProgrammingSession, InstallCompletion, PlanningSection, PreDraftReview, ResurfaceScheduling, Revision,
    SalesCT, ShopRevision, SlabSmith, SlabSmithSession, Templating, WJProgramming, WJScheduling,
)
from src.app.service.fab_list_export import stage_label

OFFICE = "Office work"
SHOP = "Shop"
INSTALL = "Install"
TIME = "Time and people"
LISTS = "Lists and settings"

LABOR_ACCESS = ("shop_labor_costs_weekly:read", "installer_labor_costs_weekly:read")
TIME_ACCESS = ("installation_template:read", "performance:read", "install_performance:read")


def amount(column) -> Any:
    """A figure the database keeps as text, as a number. Text that isn't one counts as blank."""
    digits = func.nullif(func.regexp_replace(func.trim(column), r"[^0-9.]", "", "g"), "")
    return cast(digits, Float)


def _fab_table(key: str, label: str, description: str, model, own: list[ReportColumn], default: tuple[str, ...],
               group: str = OFFICE, access: tuple[str, ...] = ()) -> DataSet:
    """One row for each row of a table that belongs to a FAB, with every FAB column."""
    return DataSet(
        key=key, label=label, description=description, group=group, access=access,
        source=lambda statement: fab_details(statement.select_from(model).join(Fab, Fab.id == model.fab_id)),
        row_id=model.id, fab_id=Fab.id, job_id=Fab.job_id, conditions=(FAB_KEPT,),
        columns=with_fab_columns(*own), default_columns=default,
    )


def _created(model, group) -> ReportColumn:
    return ReportColumn("created_at", "Added", DATE, model.created_at, group)


def _planned(model, group) -> list[ReportColumn]:
    return [
        ReportColumn("scheduled_start", "Scheduled start", DATE, model.scheduled_start_date, group),
        ReportColumn("scheduled_end", "Scheduled end", DATE, model.scheduled_end_date, group),
    ]


def _drafted(model, group) -> list[ReportColumn]:
    """The columns the drafting-like tables share."""
    return [
        *_planned(model, group),
        ReportColumn("started_at", "Started", DATE, model.drafter_start_date, group),
        ReportColumn("finished_at", "Finished", DATE, model.drafter_end_date, group),
    ]


_JOB_FAB = ("fab_id", "job_number", "job_name", "account")

FAB_TABLES = [
    _fab_table("templating", "Templating", "One row for each templating visit.", Templating, [
        ReportColumn("completed", "Completed", YES_NO, Templating.is_completed, "Templating"),
        ReportColumn("technician", "Templater", CHOICE, person_name(Templating.technician_id), "Templating"),
        ReportColumn("scheduled_start", "Scheduled start", DATE, Templating.schedule_start_date, "Templating"),
        ReportColumn("scheduled_end", "Scheduled end", DATE, Templating.schedule_due_date, "Templating"),
        ReportColumn("actual_start", "Actual start", DATE, Templating.actual_start_date, "Templating"),
        ReportColumn("actual_end", "Actual end", DATE, Templating.actual_end_date, "Templating"),
        ReportColumn("activity_date", "Activity date", DATE,
                     func.coalesce(Templating.actual_end_date, Templating.actual_start_date, Templating.created_at), "Templating"),
        ReportColumn("templated_sqft", "Templating sq ft", NUMBER, amount(Templating.total_sqft), "Templating"),
        ReportColumn("rescheduled", "Rescheduled", YES_NO, Templating.rescheduled, "Templating"),
        ReportColumn("reschedule_count", "Times rescheduled", NUMBER, Templating.reschedule_count, "Templating"),
        _created(Templating, "Templating"),
    ], ("scheduled_start", "technician", *_JOB_FAB, "templated_sqft", "completed")),
    _fab_table("predraft", "Pre-draft review", "One row for each pre-draft review.", PreDraftReview, [
        ReportColumn("completed", "Completed", YES_NO, PreDraftReview.is_completed, "Pre-draft review"),
        ReportColumn("review_notes", "Review notes", TEXT, PreDraftReview.draft_notes, "Pre-draft review"),
        ReportColumn("updated_by", "Last changed by", CHOICE, person_name(PreDraftReview.updated_by), "Pre-draft review"),
        _created(PreDraftReview, "Pre-draft review"),
    ], (*_JOB_FAB, "completed", "review_notes", "created_at")),
    _fab_table("drafting", "Drafting", "One row for each drafting assignment.", Drafting, [
        ReportColumn("completed", "Completed", YES_NO, Drafting.is_completed, "Drafting"),
        ReportColumn("assigned_drafter", "Assigned drafter", CHOICE, person_name(Drafting.drafter_id), "Drafting"),
        *_drafted(Drafting, "Drafting"),
        ReportColumn("drafted_sqft", "Sq ft drafted", NUMBER, Drafting.total_sqft_drafted, "Drafting"),
        ReportColumn("drafted_pieces", "Pieces drafted", NUMBER, Drafting.no_of_piece_drafted, "Drafting"),
        ReportColumn("drafted_hours", "Hours drafted", NUMBER, Drafting.total_hours_drafted, "Drafting"),
        ReportColumn("redrafting", "Redrafting", YES_NO, Drafting.is_redrafting, "Drafting"),
        ReportColumn("draft_note", "Draft note", TEXT, Drafting.draft_note, "Drafting"),
        _created(Drafting, "Drafting"),
    ], ("assigned_drafter", *_JOB_FAB, "started_at", "finished_at", "drafted_sqft", "completed")),
    _fab_table("sct", "SCT", "One row for each Sales Check Technician record.", SalesCT, [
        ReportColumn("completed", "Completed", YES_NO, SalesCT.is_completed, "SCT"),
        ReportColumn("revision_needed", "Revision needed", YES_NO, SalesCT.is_revision_needed, "SCT"),
        ReportColumn("revision_done", "SCT revision done", YES_NO, SalesCT.is_revision_completed, "SCT"),
        ReportColumn("revision_type", "Revision type", CHOICE, SalesCT.revision_type, "SCT"),
        ReportColumn("revision_reason", "Revision reason", TEXT, SalesCT.revision_reason, "SCT"),
        ReportColumn("updated_by", "Last changed by", CHOICE, person_name(SalesCT.updated_by), "SCT"),
        _created(SalesCT, "SCT"),
    ], (*_JOB_FAB, "completed", "revision_needed", "created_at")),
    _fab_table("revision_requests", "Revision requests", "One row for each revision asked for from SCT.", Revision, [
        ReportColumn("revision_type", "Revision type", CHOICE, Revision.revision_type, "Revision"),
        ReportColumn("completed", "Completed", YES_NO, Revision.is_completed, "Revision"),
        ReportColumn("requested_by", "Requested by", CHOICE, person_name(Revision.requested_by), "Revision"),
        ReportColumn("assigned_to", "Assigned to", CHOICE, person_name(Revision.assigned_to), "Revision"),
        ReportColumn("revision_reason", "Reason", TEXT, Revision.revision_reason, "Revision"),
        ReportColumn("revision_notes", "Notes", TEXT, Revision.revision_notes, "Revision"),
        *_planned(Revision, "Revision"),
        ReportColumn("started_at", "Started", DATE, Revision.actual_start_date, "Revision"),
        ReportColumn("finished_at", "Finished", DATE, Revision.actual_end_date, "Revision"),
        ReportColumn("created_at", "Requested", DATE, Revision.created_at, "Revision"),
    ], ("created_at", "revision_type", *_JOB_FAB, "requested_by", "assigned_to", "completed")),
    _fab_table("slabsmith", "SlabSmith", "One row for each SlabSmith record.", SlabSmith, [
        ReportColumn("completed", "Completed", YES_NO, SlabSmith.is_completed, "SlabSmith"),
        ReportColumn("slabsmith_type", "SlabSmith type", CHOICE, SlabSmith.slab_smith_type, "SlabSmith"),
        ReportColumn("operator", "SlabSmith operator", CHOICE, person_name(SlabSmith.drafter_id), "SlabSmith"),
        ReportColumn("started_at", "Started", DATE, SlabSmith.start_date, "SlabSmith"),
        ReportColumn("finished_at", "Finished", DATE,
                     func.coalesce(SlabSmith.slabsmith_completed_date, SlabSmith.end_date), "SlabSmith"),
        ReportColumn("completed_sqft", "Sq ft completed", NUMBER, amount(SlabSmith.total_sqft_completed), "SlabSmith"),
        _created(SlabSmith, "SlabSmith"),
    ], ("operator", *_JOB_FAB, "slabsmith_type", "finished_at", "completed_sqft", "completed")),
    _fab_table("final_programming", "Final programming", "One row for each final programming record.", FinalProgramming, [
        ReportColumn("completed", "Completed", YES_NO, FinalProgramming.is_completed, "Final programming"),
        ReportColumn("programmer", "Programmer", CHOICE, person_name(FinalProgramming.drafter_id), "Final programming"),
        *_drafted(FinalProgramming, "Final programming"),
        ReportColumn("drafted_sqft", "Sq ft programmed", NUMBER, amount(FinalProgramming.total_sqft_drafted), "Final programming"),
        _created(FinalProgramming, "Final programming"),
    ], ("programmer", *_JOB_FAB, "started_at", "finished_at", "completed")),
    _fab_table("cnc_programming", "CNC programming", "One row for each CNC programming assignment.", CNCDrafting, [
        ReportColumn("completed", "Completed", YES_NO, CNCDrafting.is_completed, "CNC programming"),
        ReportColumn("programmer", "CNC programmer", CHOICE, person_name(CNCDrafting.drafter_id), "CNC programming"),
        *_drafted(CNCDrafting, "CNC programming"),
        ReportColumn("drafted_sqft", "Sq ft programmed", NUMBER, CNCDrafting.total_sqft_drafted, "CNC programming"),
        ReportColumn("drafted_pieces", "Pieces programmed", NUMBER, CNCDrafting.no_of_piece_drafted, "CNC programming"),
        ReportColumn("drafted_hours", "Hours programmed", NUMBER, CNCDrafting.total_hours_drafted, "CNC programming"),
        _created(CNCDrafting, "CNC programming"),
    ], ("programmer", *_JOB_FAB, "started_at", "finished_at", "drafted_sqft", "completed")),
    _fab_table("cost_of_stone", "Cost of stone", "One row for each cost of stone calculation.", CostOfStone, [
        ReportColumn("completed", "Completed", YES_NO, CostOfStone.is_completed, "Cost of stone"),
        ReportColumn("calculated_by", "Calculated by", CHOICE, person_name(CostOfStone.calculated_by), "Cost of stone"),
        ReportColumn("stone_sqft", "Stone sq ft", NUMBER, amount(CostOfStone.total_sqft), "Cost of stone"),
        ReportColumn("stone_cost_per_sqft", "Stone cost per sq ft", MONEY, amount(CostOfStone.cost_per_sqft), "Cost of stone",
                     access=COST, total=False),
        ReportColumn("stone_total_cost", "Total stone cost", MONEY, amount(CostOfStone.total_cost), "Cost of stone", access=COST),
        ReportColumn("waste_percent", "Waste %", NUMBER, amount(CostOfStone.waste_percentage), "Cost of stone", total=False),
        _created(CostOfStone, "Cost of stone"),
    ], (*_JOB_FAB, "stone_sqft", "stone_cost_per_sqft", "stone_total_cost", "completed"), access=("cost_of_stone:read",)),
    _fab_table("cut_list", "Cut list", "One row for each cut list record.", CutList, [
        ReportColumn("completed", "Completed", YES_NO, CutList.is_completed, "Cut list"),
        ReportColumn("cut_list_shop_date", "Cut list shop date", DATE, CutList.shop_schedule_date, "Cut list"),
        ReportColumn("cut_list_install_date", "Cut list install date", DATE, CutList.installation_date, "Cut list"),
        ReportColumn("cut_list_sqft", "Cut list sq ft", NUMBER, amount(CutList.total_sqft), "Cut list"),
        ReportColumn("cut_list_pieces", "Cut list pieces", NUMBER, amount(CutList.no_of_piece), "Cut list"),
        _created(CutList, "Cut list"),
    ], (*_JOB_FAB, "cut_list_shop_date", "cut_list_sqft", "cut_list_pieces", "completed"), group=SHOP),
    _fab_table("wj_programming", "WJ programming", "One row for each water jet programming record.", WJProgramming, [
        ReportColumn("completed", "Completed", YES_NO, WJProgramming.is_completed, "WJ programming"),
        ReportColumn("programmer", "Programmer", CHOICE, person_name(WJProgramming.drafter_id), "WJ programming"),
        *_drafted(WJProgramming, "WJ programming"),
        ReportColumn("programmed_lnft", "Ln ft programmed", NUMBER, amount(WJProgramming.total_ln_ft), "WJ programming"),
        _created(WJProgramming, "WJ programming"),
    ], ("programmer", *_JOB_FAB, "finished_at", "programmed_lnft", "completed"), group=SHOP),
    _fab_table("wj_scheduling", "WJ schedule", "One row for each water jet schedule.", WJScheduling, [
        ReportColumn("completed", "Completed", YES_NO, WJScheduling.is_completed, "WJ schedule"),
        ReportColumn("operator", "Operator", CHOICE, person_name(WJScheduling.technician_id), "WJ schedule"),
        *_planned(WJScheduling, "WJ schedule"),
        ReportColumn("actual_start", "Actual start", DATE, WJScheduling.actual_start_date, "WJ schedule"),
        ReportColumn("actual_end", "Actual end", DATE, WJScheduling.actual_end_date, "WJ schedule"),
        ReportColumn("planned_lnft", "Planned ln ft", NUMBER, amount(WJScheduling.total_ln_ft), "WJ schedule"),
        ReportColumn("completed_lnft", "Completed ln ft", NUMBER, amount(WJScheduling.completed_ln_ft), "WJ schedule"),
        _created(WJScheduling, "WJ schedule"),
    ], ("scheduled_start", "operator", *_JOB_FAB, "completed_lnft", "completed"), group=SHOP),
    _fab_table("resurfacing", "Resurfacing", "One row for each resurfacing schedule.", ResurfaceScheduling, [
        ReportColumn("completed", "Completed", YES_NO, ResurfaceScheduling.is_completed, "Resurfacing"),
        ReportColumn("technician", "Technician", CHOICE, person_name(ResurfaceScheduling.technician_id), "Resurfacing"),
        *_planned(ResurfaceScheduling, "Resurfacing"),
        ReportColumn("actual_start", "Actual start", DATE, ResurfaceScheduling.actual_start_date, "Resurfacing"),
        ReportColumn("actual_end", "Actual end", DATE, ResurfaceScheduling.actual_end_date, "Resurfacing"),
        ReportColumn("planned_sqft", "Planned sq ft", NUMBER, amount(ResurfaceScheduling.total_sqft), "Resurfacing"),
        ReportColumn("completed_sqft", "Completed sq ft", NUMBER, amount(ResurfaceScheduling.completed_sqft), "Resurfacing"),
        _created(ResurfaceScheduling, "Resurfacing"),
    ], ("scheduled_start", "technician", *_JOB_FAB, "completed_sqft", "completed"), group=SHOP),
    _fab_table("shop_revisions", "Shop revisions", "One row for each revision asked for by the shop.", ShopRevision, [
        ReportColumn("revision_type", "Revision type", CHOICE, ShopRevision.shop_revision_type, "Shop revision"),
        ReportColumn("completed", "Completed", YES_NO, ShopRevision.revision_completed, "Shop revision"),
        ReportColumn("requested_by", "Requested by", CHOICE, person_name(ShopRevision.requested_by), "Shop revision"),
        ReportColumn("assigned_to", "Assigned to", CHOICE, person_name(ShopRevision.assigned_to), "Shop revision"),
        ReportColumn("revision_note", "Note", TEXT, ShopRevision.revision_note, "Shop revision"),
        ReportColumn("revision_feedback", "Feedback", TEXT, ShopRevision.revision_feedback, "Shop revision"),
        ReportColumn("created_at", "Requested", DATE, ShopRevision.created_at, "Shop revision"),
        ReportColumn("finished_at", "Finished", DATE, ShopRevision.completed_at, "Shop revision"),
    ], ("created_at", "revision_type", *_JOB_FAB, "requested_by", "assigned_to", "completed"), group=SHOP),
    _fab_table("install_completions", "Install completions", "One row for each install completion record, finished or not.",
               InstallCompletion, [
        ReportColumn("completed", "Completed", YES_NO, InstallCompletion.is_completed, "Install completion"),
        ReportColumn("confirmed", "Install confirmed", YES_NO, InstallCompletion.is_confirmed, "Install completion"),
        ReportColumn("installer", "Installer", CHOICE, person_name(InstallCompletion.installer_id), "Install completion"),
        ReportColumn("install_date", "Install date", DATE, InstallCompletion.install_date, "Install completion"),
        ReportColumn("completion_date", "Completion date", DATE, InstallCompletion.completion_date, "Install completion"),
        ReportColumn("installed_sqft", "Sq ft installed", NUMBER, amount(InstallCompletion.total_sqft_installed), "Install completion"),
        ReportColumn("completion_notes", "Completion notes", TEXT, InstallCompletion.completion_notes, "Install completion"),
        _created(InstallCompletion, "Install completion"),
    ], ("completion_date", "installer", *_JOB_FAB, "installed_sqft", "completed"), group=INSTALL),
]


# ---------------------------------------------------------------- rows that may not have a FAB

def _numbered(number: int, row_id) -> Any:
    """An id that stays unique when several tables are put together."""
    return cast(row_id, BigInteger) + literal(number, BigInteger) * 10_000_000_000


def _sessions(number, work, model, person, started, stopped, seconds, paused, done=null(), not_done=null(), job=null(), fab=None):
    return select(
        _numbered(number, model.id).label("id"), literal(work).label("work"),
        (model.fab_id if fab is None else fab).label("fab_id"), cast(job, Integer).label("job_id"),
        person.label("person_id"), started.label("started_at"), stopped.label("stopped_at"), model.status.label("status"),
        cast(seconds, Float).label("work_seconds"), cast(paused, Float).label("pause_seconds"),
        cast(done, Float).label("sqft_done"), cast(not_done, Float).label("sqft_not_done"),
    )


def _drawing_sessions(number, work, model, person, done=null()):
    return _sessions(number, work, model, person, model.session_start_time, model.session_end_time,
                     model.total_time_spent, model.total_pause_duration, done)


def _job_sessions(number, work, model, person, done=null(), not_done=null()):
    return _sessions(number, work, model, person, model.session_start_at, model.stopped_at,
                     model.total_work_seconds, model.total_pause_seconds, done, not_done, model.job_id)


_shop_sessions = _sessions(
    7, "Shop", ShopCutPlanTimerSession, ShopCutPlanTimerSession.operator_id, ShopCutPlanTimerSession.session_start_at,
    ShopCutPlanTimerSession.stopped_at, ShopCutPlanTimerSession.total_work_seconds,
    ShopCutPlanTimerSession.total_pause_seconds, fab=ShopCutPlan.fab_id,
).select_from(ShopCutPlanTimerSession).join(ShopCutPlan, ShopCutPlan.id == ShopCutPlanTimerSession.shop_cut_plan_id)

_time = union_all(
    _job_sessions(1, "Templating", TemplaterJobTimerSession, TemplaterJobTimerSession.templater_id,
                  TemplaterJobTimerSession.sqft_templated, TemplaterJobTimerSession.sqft_not_templated),
    _drawing_sessions(2, "Drafting", DraftingSession, DraftingSession.drafter_id, amount(DraftingSession.cumulative_sqft_drafted)),
    _drawing_sessions(3, "SlabSmith", SlabSmithSession, SlabSmithSession.user_id),
    _drawing_sessions(4, "Final programming", FinalProgrammingSession, FinalProgrammingSession.user_id),
    _drawing_sessions(5, "CNC programming", CNCDraftingSession, CNCDraftingSession.drafter_id,
                      amount(CNCDraftingSession.cumulative_sqft_drafted)),
    _job_sessions(6, "Shop (by job)", OperatorJobTimerSession, OperatorJobTimerSession.operator_id),
    _shop_sessions,
    _job_sessions(8, "Installing", InstallerJobTimerSession, InstallerJobTimerSession.installer_id,
                  InstallerJobTimerSession.sqft_installed, InstallerJobTimerSession.sqft_not_installed),
).subquery("time_entries")

_notes = union_all(
    select(_numbered(1, FabNotes.id).label("id"), literal("FAB note").label("kind"), FabNotes.fab_id.label("fab_id"),
           cast(null(), Integer).label("job_id"), FabNotes.stage.label("stage"), FabNotes.note.label("note"),
           FabNotes.created_by.label("person_id"), FabNotes.created_at.label("created_at")),
    select(_numbered(2, ShopNotes.id), literal("Shop note"), ShopNotes.fab_id, cast(null(), Integer), literal("shop"),
           ShopNotes.note, ShopNotes.created_by, ShopNotes.created_at),
    select(_numbered(3, JobNote.id), literal("Job note"), cast(null(), Integer), JobNote.job_id, null(),
           JobNote.note, JobNote.created_by, JobNote.created_at),
).subquery("all_notes")


def _union(table, key, label, description, group, own, default, access=()) -> DataSet:
    job_id = func.coalesce(Fab.job_id, table.c.job_id)
    return DataSet(
        key=key, label=label, description=description, group=group, access=access,
        source=lambda statement: fab_details(
            statement.select_from(table).join(Fab, Fab.id == table.c.fab_id, isouter=True), job_id
        ),
        row_id=table.c.id, fab_id=Fab.id, job_id=job_id, conditions=(fab_kept_or_none(table.c.fab_id),),
        columns=with_fab_columns(*own), default_columns=default,
    )


TIME_ENTRIES = _union(
    _time, "time_entries", "Time worked", "One row for each timer: templating, drafting, SlabSmith, programming, shop and installing.",
    TIME, [
        ReportColumn("work", "Work", CHOICE, _time.c.work, "Time"),
        ReportColumn("person", "Person", CHOICE, person_name(_time.c.person_id), "Time"),
        ReportColumn("started_at", "Started", DATE, _time.c.started_at, "Time"),
        ReportColumn("stopped_at", "Stopped", DATE, _time.c.stopped_at, "Time"),
        ReportColumn("timer_status", "Timer status", CHOICE, _time.c.status, "Time"),
        ReportColumn("work_hours", "Work hours", NUMBER, _time.c.work_seconds / 3600.0, "Time"),
        ReportColumn("pause_hours", "Paused hours", NUMBER, _time.c.pause_seconds / 3600.0, "Time"),
        ReportColumn("sqft_done", "Sq ft done", NUMBER, _time.c.sqft_done, "Time"),
        ReportColumn("sqft_not_done", "Sq ft not done", NUMBER, _time.c.sqft_not_done, "Time"),
    ], ("started_at", "work", "person", "fab_id", "job_number", "job_name", "work_hours", "pause_hours", "sqft_done"),
    access=TIME_ACCESS,
)

NOTES = _union(
    _notes, "notes", "Notes", "One row for each FAB, shop or job note.", LISTS, [
        ReportColumn("kind", "Kind of note", CHOICE, _notes.c.kind, "Note"),
        ReportColumn("note_stage", "Written in stage", CHOICE, _notes.c.stage, "Note", display=stage_label),
        ReportColumn("note", "Note", TEXT, _notes.c.note, "Note"),
        ReportColumn("written_by", "Written by", CHOICE, person_name(_notes.c.person_id), "Note"),
        ReportColumn("created_at", "Written", DATE, _notes.c.created_at, "Note"),
    ], ("created_at", "kind", "written_by", "note", "fab_id", "job_number", "job_name"),
)


def _files_source(statement):
    return fab_details(
        statement.select_from(File).join(Fab, Fab.id == File.fab_id, isouter=True), func.coalesce(Fab.job_id, File.job_id)
    )


FILES = DataSet(
    key="files", label="Files", description="One row for each uploaded file: its name, stage and who added it.", group=LISTS,
    source=_files_source, row_id=File.id, fab_id=Fab.id, job_id=func.coalesce(Fab.job_id, File.job_id),
    conditions=(fab_kept_or_none(File.fab_id),),
    columns=with_fab_columns(
        ReportColumn("file_name", "File name", TEXT, File.name, "File"),
        ReportColumn("file_type", "File type", CHOICE, File.file_type, "File"),
        ReportColumn("file_stage", "File stage", CHOICE, func.coalesce(File.stage_name, File.stage), "File", display=stage_label),
        ReportColumn("file_design", "Kind of file", CHOICE, File.file_design, "File"),
        ReportColumn("uploaded_by", "Uploaded by", CHOICE, person_name(File.uploaded_by), "File"),
        ReportColumn("created_at", "Uploaded", DATE, File.created_at, "File"),
    ),
    default_columns=("created_at", "file_name", "file_stage", "uploaded_by", "fab_id", "job_number", "job_name"),
)


def _audit_source(statement):
    return fab_details(statement.select_from(AuditTrail).join(Fab, Fab.id == AuditTrail.fab_id, isouter=True))


AUDIT = DataSet(
    key="audit_log", label="Audit log", description="One row for each recorded change: who did what, and when.", group=TIME,
    access=("audit_log:read",), source=_audit_source, row_id=AuditTrail.id, fab_id=Fab.id, job_id=Fab.job_id,
    conditions=(fab_kept_or_none(AuditTrail.fab_id),),
    columns=with_fab_columns(
        ReportColumn("created_at", "When", DATE, AuditTrail.created_at, "Change"),
        ReportColumn("person", "Person", CHOICE, person_name(AuditTrail.user_id), "Change"),
        ReportColumn("person_department", "Department", CHOICE, AuditTrail.department, "Change"),
        ReportColumn("person_role", "Role", CHOICE, AuditTrail.role, "Change"),
        ReportColumn("operation", "Action", CHOICE, AuditTrail.operation, "Change"),
        ReportColumn("resource_type", "Changed", CHOICE, AuditTrail.resource_type, "Change"),
        ReportColumn("activity", "What happened", TEXT, AuditTrail.activity_message, "Change"),
    ),
    default_columns=("created_at", "person", "operation", "resource_type", "activity", "fab_id"),
)


# ---------------------------------------------------------------- lists and settings

def _table(key, label, description, model, columns, default, group=LISTS, access=(), source=None, job_id=None) -> DataSet:
    return DataSet(
        key=key, label=label, description=description, group=group, access=access,
        source=source or (lambda statement: statement.select_from(model)),
        row_id=model.id, fab_id=None, job_id=job_id, columns=_index(*columns), default_columns=default,
    )


def _status(model) -> Any:
    return select(Status.name).where(Status.value_id == model.status_id).limit(1).scalar_subquery()


_role_name = (
    select(func.min(Role.name)).join(UserRole, UserRole.role_id == Role.id).where(UserRole.user_id == User.id)
    .correlate(User).scalar_subquery()
)

LIST_TABLES = [
    _table("accounts", "Accounts", "One row for each account.", Account, [
        ReportColumn("account", "Account", TEXT, Account.name, "Account"),
        ReportColumn("account_number", "Account number", TEXT, Account.account_number, "Account"),
        ReportColumn("contact_person", "Contact person", TEXT, Account.contact_person, "Account"),
        ReportColumn("email", "Email", TEXT, Account.email, "Account"),
        ReportColumn("phone", "Phone", TEXT, Account.phone, "Account"),
        ReportColumn("address", "Address", TEXT, Account.address, "Account"),
        ReportColumn("active", "Active", YES_NO, Account.is_active, "Account"),
        ReportColumn("created_at", "Added", DATE, Account.created_at, "Account"),
    ], ("account", "account_number", "contact_person", "phone", "active"), access=("accounts:read",)),
    _table("employees", "Employees", "One row for each employee.", User, [
        ReportColumn("employee", "Employee", TEXT, func.trim(func.coalesce(User.first_name, "") + " " + func.coalesce(User.last_name, "")), "Employee"),
        ReportColumn("department", "Department", CHOICE,
                     select(Department.name).where(Department.id == User.department).scalar_subquery(), "Employee"),
        ReportColumn("role", "Role", CHOICE, _role_name, "Employee"),
        ReportColumn("email", "Email", TEXT, User.email, "Employee"),
        ReportColumn("phone", "Phone", TEXT, User.phone, "Employee"),
        ReportColumn("created_at", "Added", DATE, User.created_at, "Employee"),
    ], ("employee", "department", "role", "email"), group=TIME, access=("employees:read",)),
    _table("workstations", "Workstations", "One row for each workstation in the shop.", WorkStation, [
        ReportColumn("workstation", "Workstation", TEXT, WorkStation.name, "Workstation"),
        ReportColumn("activity", "Shop activity", CHOICE,
                     select(PlanningSection.plan_name).where(PlanningSection.id == WorkStation.planning_section_id).scalar_subquery(),
                     "Workstation"),
        ReportColumn("active", "Active", YES_NO, WorkStation.is_active, "Workstation"),
    ], ("workstation", "activity", "active")),
    _table("stone_colors", "Stone colors", "One row for each stone color.", StoneColor, [
        ReportColumn("stone_color", "Stone color", TEXT, StoneColor.name, "Stone"),
        ReportColumn("stone_type", "Stone type", CHOICE,
                     select(StoneType.name).where(StoneType.id == StoneColor.stone_type_id).scalar_subquery(), "Stone"),
        ReportColumn("status", "Status", CHOICE, _status(StoneColor), "Stone"),
    ], ("stone_color", "stone_type", "status")),
    _table("sla_targets", "SLA targets", "The target days for each FAB type and stage.", ServiceLevelSetting, [
        ReportColumn("sla_fab_type", "FAB type", CHOICE, ServiceLevelSetting.fab_type, "SLA"),
        ReportColumn("sla_stage", "Stage", CHOICE, ServiceLevelSetting.stage_name, "SLA"),
        ReportColumn("target_days", "Target days", NUMBER, ServiceLevelSetting.target_days, "SLA", total=False),
        ReportColumn("at_risk_days", "At-risk days", NUMBER, ServiceLevelSetting.at_risk_days, "SLA", total=False),
        ReportColumn("applies", "Applies", YES_NO, ServiceLevelSetting.is_applicable, "SLA"),
    ], ("sla_fab_type", "sla_stage", "target_days", "at_risk_days", "applies"),
           access=("service_level:read", "sla_settings:read", "sla_delays:read")),
    _table("installer_rates", "Installer rates", "One row for each hourly rate an installer has had.", InstallerRateHistory, [
        ReportColumn("installer", "Installer", CHOICE, person_name(InstallerRateHistory.installer_id), "Rate"),
        ReportColumn("hourly_rate", "Hourly rate", MONEY, InstallerRateHistory.hourly_rate, "Rate", total=False),
        ReportColumn("effective_from", "From", DATE, InstallerRateHistory.effective_from, "Rate"),
        ReportColumn("effective_to", "Until", DATE, InstallerRateHistory.effective_to, "Rate"),
        ReportColumn("active", "Current", YES_NO, InstallerRateHistory.is_active, "Rate"),
    ], ("installer", "hourly_rate", "effective_from", "effective_to", "active"), group=TIME,
           access=("installer_labor_costs_weekly:read",)),
    _table("subcontractor_labor", "Subcontractor labor", "The weekly subcontractor labor that was entered.", SubcontractorWeeklyLabor, [
        ReportColumn("week_ending", "Week ending", DATE, SubcontractorWeeklyLabor.week_ending, "Subcontractors", plain_date=True),
        ReportColumn("labor_cost", "Labor cost", MONEY, SubcontractorWeeklyLabor.total_labor_cost, "Subcontractors"),
        ReportColumn("head_count", "Head count", NUMBER, SubcontractorWeeklyLabor.head_count, "Subcontractors"),
    ], ("week_ending", "labor_cost", "head_count"), group=TIME, access=("installer_labor_costs_weekly:read",)),
    _table("yearly_figures", "Yearly figures", "The expenses, wages and breakeven entered for each year.", PerformanceStaticData, [
        ReportColumn("year", "Year", NUMBER, PerformanceStaticData.year, "Year", total=False),
        ReportColumn("total_expenses", "Total expenses", MONEY, PerformanceStaticData.total_expenses, "Year"),
        ReportColumn("total_wages", "Total wages", MONEY, PerformanceStaticData.total_wages, "Year"),
        ReportColumn("breakeven_revenue", "Breakeven gross revenue", MONEY, PerformanceStaticData.breakeven_gross_revenue, "Year"),
    ], ("year", "total_expenses", "total_wages", "breakeven_revenue"), access=LABOR_ACCESS),
]

RECORDS: list[DataSet] = [*FAB_TABLES, TIME_ENTRIES, NOTES, FILES, AUDIT, *LIST_TABLES]
