"""
One FAB's activity timeline (SOW M4 T2): everything that happened to a FAB, from
every place it is recorded, merged into one list ordered by time.

Sources:

* audit entries linked to the FAB (field changes, stage moves, holds, schedules,
  shop plans, revisions, cost of stone, delete/archive/restore);
* holds from before holds were recorded, read from the request log (the same
  fallback the "On hold by" banner uses);
* stage completion dates stored on the FAB itself (they cover the stage steps from
  before those wrote audit entries);
* timer sessions (drafting, CNC, final programming, SlabSmith, shop, install,
  templating and shop plan timers);
* notes (FAB notes per stage and shop notes).

Each event is ``{at, user, department, type, summary, details}``. Old and new
values are only included for people who may see the Audit Log.
"""
from datetime import datetime
from typing import Any, Iterable, Optional

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.database.audit_trail import AuditTrail
from src.app.database.cnc import CNCDraftingSession
from src.app.database.drafting import DraftingSession
from src.app.database.fab import Fab
from src.app.database.fab_notes import FabNotes
from src.app.database.final_programming import FinalProgrammingSession
from src.app.database.installer_job_timer_session import InstallerJobTimerSession
from src.app.database.operator_job_timer_session import OperatorJobTimerSession
from src.app.database.shop_cut_plan import ShopCutPlan
from src.app.database.shop_cut_plan_timer_session import ShopCutPlanTimerSession
from src.app.database.shop_notes import ShopNotes
from src.app.database.slab_smith import SlabSmithSession
from src.app.database.templater_job_timer_session import TemplaterJobTimerSession
from src.app.database.user import User
from src.app.service import audit, audit_log, audit_names, fab_hold
from src.app.service.audit_names import duration_text
from src.app.utils.helpers import to_app_tz

# Event types, in the order the filter chips show them.
TYPE_HOLD = "hold"
TYPE_STAGE = "stage"
TYPE_CHANGE = "change"
TYPE_SCHEDULE = "schedule"
TYPE_SHOP_PLAN = "shop_plan"
TYPE_REVISION = "revision"
TYPE_COST = "cost"
TYPE_REMOVAL = "removal"
TYPE_TIMER = "timer"
TYPE_NOTE = "note"
TYPE_FILE = "file"
TYPE_CREATED = "created"
EVENT_TYPES = (
    TYPE_HOLD, TYPE_STAGE, TYPE_CHANGE, TYPE_SCHEDULE, TYPE_SHOP_PLAN, TYPE_REVISION, TYPE_COST,
    TYPE_REMOVAL, TYPE_TIMER, TYPE_NOTE, TYPE_FILE, TYPE_CREATED,
)

_REMOVAL_OPERATIONS = {"fab_delete", "fab_archive", "fab_restore"}
# The timeline reads these from the timer sessions and the notes themselves.
_SHOWN_FROM_SOURCE = ("timer_", "fab_note_create")
_OPERATION_PREFIX_TYPES = (
    ("shop_plan", TYPE_SHOP_PLAN),
    ("shop_revision", TYPE_REVISION),
    ("revision", TYPE_REVISION),
    ("cost_of_stone", TYPE_COST),
    ("fab_cost_of_stone", TYPE_COST),
    ("templating", TYPE_SCHEDULE),
    ("install", TYPE_SCHEDULE),
    ("shop_date", TYPE_SCHEDULE),
    ("shop_est_completion", TYPE_SCHEDULE),
    ("cut_list", TYPE_SCHEDULE),
    ("final_programming", TYPE_SCHEDULE),
    ("drafting_assign", TYPE_SCHEDULE),
    ("cnc_assign", TYPE_SCHEDULE),
    ("slabsmith_assign", TYPE_SCHEDULE),
    ("wj_", TYPE_SCHEDULE),
    ("resurface_scheduling", TYPE_SCHEDULE),
    ("sct_revision", TYPE_REVISION),
    ("work_log", TYPE_TIMER),
    ("fab_note", TYPE_NOTE),
    ("file_", TYPE_FILE),
)

# Stage completion dates kept on the FAB row: (column, what it means).
_FAB_MILESTONES = (
    ("template_completed_date", "Templating completed"),
    ("predraft_completed_date", "Pre-Draft Review completed"),
    ("draft_completed_date", "Drafting completed"),
    ("slabsmith_completed_date", "SlabSmith completed"),
    ("sct_completed_date", "SCT completed"),
    ("sales_ct_completed_date", "SCT completed"),
    ("revision_completed_date", "Revision completed"),
    ("final_programming_completed_date", "Final Programming completed"),
    ("confirmed_date", "Shop date confirmed"),
)

# (label, model, person column, start column, end column, worked-seconds column)
_FAB_TIMERS = (
    ("Drafting", DraftingSession, "drafter_id", "session_start_time", "session_end_time", "total_time_spent"),
    ("CNC Programming", CNCDraftingSession, "drafter_id", "session_start_time", "session_end_time", "total_time_spent"),
    ("Final Programming", FinalProgrammingSession, "user_id", "session_start_time", "session_end_time", "total_time_spent"),
    ("SlabSmith", SlabSmithSession, "user_id", "session_start_time", "session_end_time", "total_time_spent"),
    ("Shop", OperatorJobTimerSession, "operator_id", "session_start_at", "stopped_at", "total_work_seconds"),
    ("Install", InstallerJobTimerSession, "installer_id", "session_start_at", "stopped_at", "total_work_seconds"),
    ("Templating", TemplaterJobTimerSession, "templater_id", "session_start_at", "stopped_at", "total_work_seconds"),
)
_SHOP_PLAN_TIMER_LABEL = "Shop plan"

# A CAD session that is "on hold" is a paused timer; it is not the FAB's ON HOLD switch.
_TIMER_STATUS_TEXT = {
    "drafting": "running", "active": "running", "running": "running",
    "paused": "paused", "on_hold": "paused (session on hold)",
    "completed": "ended", "stopped": "ended", "ended": "ended",
}


def _type_of_audit_entry(entry: AuditTrail) -> str:
    operation = (entry.operation or "").lower()
    if operation in fab_hold.HOLD_OPERATIONS:
        return TYPE_HOLD
    if operation in _REMOVAL_OPERATIONS:
        return TYPE_REMOVAL
    if operation == "fab_create":
        return TYPE_CREATED
    changed = entry.changed_fields if isinstance(entry.changed_fields, list) else []
    if operation == audit.FAB_STAGE_CHANGE or "current_stage" in changed:
        return TYPE_STAGE
    for prefix, event_type in _OPERATION_PREFIX_TYPES:
        if operation.startswith(prefix):
            return event_type
    return TYPE_CHANGE


def _event(at: Optional[datetime], user_id: Optional[int], event_type: str, summary: str,
           details: Optional[dict[str, Any]] = None, *, department: Optional[str] = None,
           key: str = "") -> Optional[dict[str, Any]]:
    if at is None:
        return None
    return {
        "id": key,
        "_at": to_app_tz(at),
        "user_id": user_id or None,
        "type": event_type,
        "summary": summary,
        "details": details or {},
        "_department": department,
    }


def _audit_events(entries: Iterable[AuditTrail], show_values: bool,
                  names: Optional[audit_names.Names] = None) -> list[dict[str, Any]]:
    events = []
    for entry in entries:
        if (entry.operation or "").startswith(_SHOWN_FROM_SOURCE):
            continue
        event_type = _type_of_audit_entry(entry)
        changes = audit_log.changes_of(entry, names)
        context = audit_log.context_of(entry)
        details: dict[str, Any] = {
            "source": "audit",
            "audit_id": entry.id,
            "operation": entry.operation,
            "table": entry.activity_table_name,
            "record_id": entry.record_id,
            "role": entry.role,
            "fields": [change["field"] for change in changes],
        }
        if show_values:
            details["changes"] = changes
        summary = entry.activity_message
        if event_type == TYPE_HOLD:
            on_hold = entry.operation == fab_hold.HOLD_OPERATION
            summary = "Put on hold" if on_hold else "Released from hold"
            details["on_hold"] = on_hold
            details["reason"] = context.get("reason")
            details["stage"] = context.get("current_stage")
            details["stage_label"] = audit.stage_label(context.get("current_stage")) if context.get("current_stage") else None
        elif event_type == TYPE_STAGE:
            old_values = entry.old_values if isinstance(entry.old_values, dict) else {}
            new_values = entry.new_values if isinstance(entry.new_values, dict) else {}
            # Which stage a FAB is in is not a sensitive value: everyone who sees the FAB sees it.
            details["from_stage"] = old_values.get("current_stage")
            details["to_stage"] = new_values.get("current_stage")
            details["from_stage_label"] = audit.stage_label(old_values.get("current_stage"))
            details["to_stage_label"] = audit.stage_label(new_values.get("current_stage"))
            moved = details["from_stage_label"] != details["to_stage_label"]
            if entry.operation != audit.FAB_STAGE_CHANGE and "current_stage" in new_values and moved:
                summary = f"{summary} (moved from {details['from_stage_label']} to {details['to_stage_label']})"
        elif event_type == TYPE_REMOVAL and isinstance(entry.new_values, dict):
            details["reason"] = entry.new_values.get("reason")
        events.append(_event(
            entry.created_at, entry.user_id, event_type, summary, details,
            department=entry.department, key=f"audit-{entry.id}",
        ))
    return events


def _legacy_hold_events(requests: Iterable[AuditTrail], first_recorded: Optional[datetime]) -> list[dict[str, Any]]:
    """Holds from before hold events were recorded: only the request log knows who flipped the switch."""
    events = []
    cutoff = to_app_tz(first_recorded) if first_recorded else None
    for entry in requests:
        at = to_app_tz(entry.created_at)
        if cutoff is not None and at is not None and at >= cutoff:
            continue  # from then on every switch has its own recorded event
        query = entry.new_values.get("query") if isinstance(entry.new_values, dict) else None
        raw = str((query or {}).get("on_hold", "")).strip().lower()
        if raw not in ("true", "1", "false", "0"):
            continue
        on_hold = raw in ("true", "1")
        events.append(_event(
            entry.created_at, entry.user_id, TYPE_HOLD, "Put on hold" if on_hold else "Released from hold",
            {"source": "request_log", "audit_id": entry.id, "on_hold": on_hold, "reason": None},
            key=f"request-{entry.id}",
        ))
    return events


def _milestone_events(fab: Fab, entries: Iterable[AuditTrail]) -> list[dict[str, Any]]:
    # A date set by a recorded change is already on the timeline, with who did it.
    recorded = {
        (column, entry.new_values.get(key))
        for entry in entries if isinstance(entry.new_values, dict)
        for column, _ in _FAB_MILESTONES
        for key in (column, f"fab_{column}")
    }
    events, seen = [], set()
    for column, label in _FAB_MILESTONES:
        at = getattr(fab, column, None)
        if at is None or (label, at) in seen or (column, audit.json_safe(at)) in recorded:
            continue
        seen.add((label, at))
        events.append(_event(at, None, TYPE_STAGE, label, {"source": "fab_dates", "field": column},
                             key=f"milestone-{column}"))
    return events


def _timer_event(label: str, session: Any, person: str, start: str, end: str, seconds: str, key: str,
                 extra: Optional[dict[str, Any]] = None) -> Optional[dict[str, Any]]:
    started = getattr(session, start, None) or getattr(session, "created_at", None)
    ended = getattr(session, end, None)
    status = (getattr(session, "status", None) or "").lower()
    status_text = _TIMER_STATUS_TEXT.get(status, status.replace("_", " ") or "unknown")
    worked = getattr(session, seconds, None)
    worked_text = duration_text(worked)
    if status_text == "ended" and worked_text:
        summary = f"{label} timer: {worked_text} worked"
    elif status_text == "ended":
        summary = f"{label} timer ended"
    else:
        summary = f"{label} timer started ({status_text})"
    started_at, ended_at = to_app_tz(started), to_app_tz(ended)
    details = {
        "source": "timer",
        "timer": label,
        "session_id": session.id,
        "status": status,
        "status_text": status_text,
        "started_at": started_at.isoformat() if started_at else None,
        "ended_at": ended_at.isoformat() if ended_at else None,
        "worked_seconds": worked,
        "worked_text": worked_text,
        **(extra or {}),
    }
    return _event(started, getattr(session, person, None), TYPE_TIMER, summary, details, key=key)


async def _timer_events(db: AsyncSession, fab_id: int) -> list[dict[str, Any]]:
    events = []
    for label, model, person, start, end, seconds in _FAB_TIMERS:
        sessions = (await db.execute(select(model).where(model.fab_id == fab_id))).scalars().all()
        events += [
            _timer_event(label, session, person, start, end, seconds, f"timer-{model.__tablename__}-{session.id}")
            for session in sessions
        ]
    plan_sessions = (await db.execute(
        select(ShopCutPlanTimerSession)
        .join(ShopCutPlan, ShopCutPlan.id == ShopCutPlanTimerSession.shop_cut_plan_id)
        .where(ShopCutPlan.fab_id == fab_id)
    )).scalars().all()
    events += [
        _timer_event(
            _SHOP_PLAN_TIMER_LABEL, session, "operator_id", "session_start_at", "stopped_at", "total_work_seconds",
            f"timer-shop_cut_plan_timer_sessions-{session.id}", {"shop_cut_plan_id": session.shop_cut_plan_id},
        )
        for session in plan_sessions
    ]
    return events


async def _note_events(db: AsyncSession, fab_id: int) -> list[dict[str, Any]]:
    events = []
    for note in (await db.execute(select(FabNotes).where(FabNotes.fab_id == fab_id))).scalars().all():
        events.append(_event(
            note.created_at, note.created_by, TYPE_NOTE, note.note or "",
            {"source": "fab_notes", "note_id": note.id, "stage": note.stage,
             "stage_label": audit.stage_label(note.stage) if note.stage else None},
            key=f"fab-note-{note.id}",
        ))
    for note in (await db.execute(select(ShopNotes).where(ShopNotes.fab_id == fab_id))).scalars().all():
        events.append(_event(
            note.created_at, note.created_by, TYPE_NOTE, note.note or "",
            {"source": "shop_notes", "note_id": note.id, "stage": "shop", "stage_label": "Shop"},
            key=f"shop-note-{note.id}",
        ))
    return events


def parse_types(raw: Optional[str]) -> Optional[set[str]]:
    """``"hold,stage"`` -> {"hold", "stage"}; ``ValueError`` for a type that does not exist."""
    if raw is None or not raw.strip():
        return None
    wanted = {value.strip().lower() for value in raw.split(",") if value.strip()}
    unknown = wanted - set(EVENT_TYPES)
    if unknown:
        raise ValueError(f"types must be chosen from: {', '.join(EVENT_TYPES)}")
    return wanted


async def fab_timeline(
    db: AsyncSession,
    fab: Fab,
    *,
    show_values: bool,
    types: Optional[set[str]] = None,
    newest_first: bool = True,
    offset: int = 0,
    limit: Optional[int] = None,
) -> dict[str, Any]:
    """The merged timeline of *fab*: ``{total, counts, events}`` with events ordered by time."""
    fab_id = fab.id
    is_request = AuditTrail.response_status_code.isnot(None)
    entries = (await db.execute(
        select(AuditTrail).where(
            ~is_request,
            or_(
                AuditTrail.fab_id == fab_id,
                and_(AuditTrail.activity_table_name == audit.FAB_TABLE, AuditTrail.record_id == fab_id),
            ),
        )
    )).scalars().all()

    hold_requests = (await db.execute(
        select(AuditTrail).where(
            is_request,
            AuditTrail.request_path.in_(fab_hold.hold_request_paths(fab_id)),
            AuditTrail.request_method == "PATCH",
            AuditTrail.response_status_code == 200,
        )
    )).scalars().all()
    recorded_holds = [entry.created_at for entry in entries if (entry.operation or "") in fab_hold.HOLD_OPERATIONS]

    names = await audit_names.load(db, entries) if show_values else None
    events = _audit_events(entries, show_values, names)
    events += _legacy_hold_events(hold_requests, min(recorded_holds) if recorded_holds else None)
    events += _milestone_events(fab, entries)
    events += await _timer_events(db, fab_id)
    events += await _note_events(db, fab_id)
    if not any(event and event["type"] == TYPE_CREATED for event in events):
        events.append(_event(fab.created_at, fab.created_by, TYPE_CREATED, "FAB created",
                             {"source": "fab", "stage": None}, key="fab-created"))
    events = [event for event in events if event is not None]

    counts: dict[str, int] = {}
    for event in events:
        counts[event["type"]] = counts.get(event["type"], 0) + 1
    if types:
        events = [event for event in events if event["type"] in types]

    # Same moment: keep a steady order so pages never shuffle.
    events.sort(key=lambda event: (event["_at"], event["id"]), reverse=newest_first)
    total = len(events)
    page = events[offset:offset + limit] if limit is not None else events[offset:]

    user_ids = {event["user_id"] for event in page if event["user_id"]}
    users: dict[int, User] = {}
    if user_ids:
        users = {
            user.id: user
            for user in (await db.execute(select(User).where(User.id.in_(user_ids)))).scalars().all()
        }
    departments = await audit_log.department_names(db)

    out = []
    for event in page:
        user = users.get(event["user_id"])
        department, is_current = event["_department"], False
        if not department and user is not None and user.department is not None:
            department = departments.get(user.department)
            is_current = department is not None
        out.append({
            "id": event["id"],
            "at": event["_at"].isoformat(),
            "user": audit_log.user_display_name(user),
            "user_id": event["user_id"],
            "department": department,
            "department_is_current": is_current,
            "type": event["type"],
            "summary": event["summary"],
            "details": event["details"],
        })
    return {"total": total, "counts": counts, "events": out}
