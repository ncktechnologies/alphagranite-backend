"""
Delete, archive and restore a FAB when its scope of work changes.

Both delete and archive keep every row (a soft removal) so history and timer
totals are never lost. ``database/fab_visibility.py`` then hides the FAB from
every widget, list, calendar and report. What this module does is close the
open work that would otherwise be left behind in later stages:

* running or paused timers (operator, templater, installer, shop cut plan) are
  stopped, with their elapsed time added to the totals as a normal stop would;
* open CAD sessions (drafting, SlabSmith, final programming, CNC programming)
  are ended;
* unfinished shop cut plans lose their schedule, so they stop holding
  workstation capacity in the shop calendar and auto-scheduling.

Archive can be undone with ``restore_fab``; delete cannot (through the API).
Each action writes an ``AuditTrail`` row holding the reason, the stage the FAB
was in and the status it had, which restore reads back.
"""
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.database.audit_trail import AuditTrail
from src.app.database.fab import Fab
from src.app.database.fab_visibility import INCLUDE_REMOVED_FABS
from src.app.database.installer_job_timer_event import InstallerJobTimerEvent
from src.app.database.installer_job_timer_session import InstallerJobTimerSession
from src.app.database.operator_job_timer_event import OperatorJobTimerEvent
from src.app.database.operator_job_timer_session import OperatorJobTimerSession
from src.app.database.shop_cut_plan import ShopCutPlan
from src.app.database.shop_cut_plan_timer_event import ShopCutPlanTimerEvent
from src.app.database.shop_cut_plan_timer_session import ShopCutPlanTimerSession
from src.app.database.status import Status
from src.app.database.templater_job_timer_event import TemplaterJobTimerEvent
from src.app.database.templater_job_timer_session import TemplaterJobTimerSession
from src.app.interface.generated_schemas import (
    CNCDraftingSession,
    CNCDraftingSessionNote,
    DraftingSession,
    DraftingSessionNote,
    FinalProgrammingSession,
    FinalProgrammingSessionNote,
    SlabSmithSession,
    SlabSmithSessionNote,
)
from src.app.service import audit
from src.app.utils.helpers import app_now

RemovalAction = Literal["delete", "archive"]

STATUS_SLUG_FOR_ACTION = {"delete": "deleted", "archive": "archived"}
AUDIT_OPERATION_FOR_ACTION = {"delete": "fab_delete", "archive": "fab_archive"}
RESTORE_OPERATION = "fab_restore"

_RUN_PAUSE_TIMERS = (
    # (session model, event model, columns copied from the session onto the stop event)
    (OperatorJobTimerSession, OperatorJobTimerEvent, ("job_id", "fab_id", "operator_id", "workstation_id")),
    (TemplaterJobTimerSession, TemplaterJobTimerEvent, ("job_id", "fab_id", "templater_id")),
    (InstallerJobTimerSession, InstallerJobTimerEvent, ("job_id", "fab_id", "installer_id")),
)

_CAD_SESSIONS = (
    # (label, session model, note model, open statuses)
    ("drafting", DraftingSession, DraftingSessionNote, ("drafting", "paused", "on_hold")),
    ("slabsmith", SlabSmithSession, SlabSmithSessionNote, ("active", "paused")),
    ("final_programming", FinalProgrammingSession, FinalProgrammingSessionNote, ("active", "paused")),
    ("cnc_programming", CNCDraftingSession, CNCDraftingSessionNote, ("drafting", "paused", "on_hold")),
)


class FabRemovalError(Exception):
    """A removal or restore that isn't allowed; ``status_code`` maps to HTTP."""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


@dataclass
class RemovalSummary:
    fab_id: int
    action: str
    stage: Optional[str]
    previous_status_id: int
    status_id: int
    timers_stopped: dict = field(default_factory=dict)
    cad_sessions_ended: dict = field(default_factory=dict)
    shop_plans_unscheduled: int = 0

    def as_dict(self) -> dict:
        return {
            "fab_id": self.fab_id,
            "action": self.action,
            "stage": self.stage,
            "previous_status_id": self.previous_status_id,
            "status_id": self.status_id,
            "timers_stopped": self.timers_stopped,
            "cad_sessions_ended": self.cad_sessions_ended,
            "shop_plans_unscheduled": self.shop_plans_unscheduled,
        }


def _naive(value: Optional[datetime]) -> Optional[datetime]:
    return value.replace(tzinfo=None) if value is not None and value.tzinfo else value


def _seconds_between(start: Optional[datetime], end: datetime) -> int:
    start = _naive(start)
    return max(0, int((end - start).total_seconds())) if start else 0


async def status_value_for_slug(db: AsyncSession, slug: str) -> int:
    value = (await db.execute(select(Status.value_id).where(Status.slug == slug))).scalar_one_or_none()
    if value is None:
        raise FabRemovalError(f"Status '{slug}' is not configured", status_code=500)
    return value


async def get_fab_including_removed(db: AsyncSession, fab_id: int) -> Optional[Fab]:
    result = await db.execute(
        select(Fab).where(Fab.id == fab_id).execution_options(**{INCLUDE_REMOVED_FABS: True})
    )
    return result.scalar_one_or_none()


def _stop_run_pause_session(session, now: datetime) -> None:
    """Close a run/pause timer exactly as its own 'stop' action does."""
    if session.status == "running":
        session.total_work_seconds = int(session.total_work_seconds or 0) + _seconds_between(session.current_run_start_at, now)
    elif session.status == "paused":
        session.total_pause_seconds = int(session.total_pause_seconds or 0) + _seconds_between(session.current_pause_start_at, now)
    session.status = "stopped"
    session.current_run_start_at = None
    session.current_pause_start_at = None
    session.stopped_at = now
    session.updated_at = now


async def _stop_timers(db: AsyncSession, fab_id: int, user_id: int, note: str, now: datetime) -> dict:
    stopped = {}
    for session_model, event_model, copied in _RUN_PAUSE_TIMERS:
        sessions = (await db.execute(
            select(session_model).where(session_model.fab_id == fab_id, session_model.stopped_at.is_(None))
        )).scalars().all()
        for session in sessions:
            _stop_run_pause_session(session, now)
            session.updated_by = user_id
            db.add(event_model(
                session_id=session.id, action="stop", event_at=now, note=note,
                **{name: getattr(session, name) for name in copied},
            ))
        if sessions:
            stopped[session_model.__tablename__] = len(sessions)

    plan_sessions = (await db.execute(
        select(ShopCutPlanTimerSession)
        .join(ShopCutPlan, ShopCutPlan.id == ShopCutPlanTimerSession.shop_cut_plan_id)
        .where(ShopCutPlan.fab_id == fab_id, ShopCutPlanTimerSession.stopped_at.is_(None))
    )).scalars().all()
    for session in plan_sessions:
        _stop_run_pause_session(session, now)
        session.updated_by = user_id
        db.add(ShopCutPlanTimerEvent(
            session_id=session.id, shop_cut_plan_id=session.shop_cut_plan_id,
            operator_id=session.operator_id, action="stop", event_at=now, note=note,
        ))
    if plan_sessions:
        stopped[ShopCutPlanTimerSession.__tablename__] = len(plan_sessions)
    return stopped


async def _end_cad_sessions(db: AsyncSession, fab_id: int, user_id: int, note: str, now: datetime) -> dict:
    """End open CAD sessions the way each module's own 'end' action does."""
    ended = {}
    for label, session_model, note_model, open_statuses in _CAD_SESSIONS:
        sessions = (await db.execute(
            select(session_model).where(session_model.fab_id == fab_id, session_model.status.in_(open_statuses))
        )).scalars().all()
        for session in sessions:
            if session.current_pause_start_time:
                session.total_pause_duration = int(session.total_pause_duration or 0) + _seconds_between(session.current_pause_start_time, now)
                session.current_pause_start_time = None
            elapsed = _seconds_between(session.session_start_time, now)
            session.total_time_spent = max(0, elapsed - int(session.total_pause_duration or 0))
            session.status = "completed"
            session.session_end_time = now
            session.updated_at = now
            note_fields = {"session_id": session.id, "fab_id": fab_id, "action": "end", "timestamp": now,
                           "note": note, "created_at": now}
            if "user_id" in note_model.__table__.columns:  # SlabSmith / final programming notes record who acted
                note_fields["user_id"] = user_id
            db.add(note_model(**note_fields))
        if sessions:
            ended[label] = len(sessions)
    return ended


async def _unschedule_open_shop_plans(db: AsyncSession, fab_id: int, user_id: int, now: datetime) -> list[dict]:
    plans = (await db.execute(
        select(ShopCutPlan).where(
            ShopCutPlan.fab_id == fab_id,
            ShopCutPlan.work_percentage < 100,
            ShopCutPlan.scheduled_start_date.is_not(None),
        )
    )).scalars().all()
    cleared = []
    for plan in plans:
        cleared.append({
            "shop_cut_plan_id": plan.id,
            "scheduled_start_date": plan.scheduled_start_date.isoformat() if plan.scheduled_start_date else None,
            "scheduled_end_date": plan.scheduled_end_date.isoformat() if plan.scheduled_end_date else None,
        })
        plan.scheduled_start_date = None
        plan.scheduled_end_date = None
        plan.updated_at = now
        plan.updated_by = user_id
    return cleared


async def remove_fab(
    db: AsyncSession,
    fab_id: int,
    action: RemovalAction,
    reason: str,
    user_id: int,
    request_path: Optional[str] = None,
) -> RemovalSummary:
    """Delete or archive a FAB and close its open work. The caller commits."""
    if action not in STATUS_SLUG_FOR_ACTION:
        raise FabRemovalError(f"Unknown action '{action}'")
    reason = (reason or "").strip()
    if not reason:
        raise FabRemovalError("A reason is required", status_code=422)

    fab = await get_fab_including_removed(db, fab_id)
    if fab is None:
        raise FabRemovalError("Fab not found", status_code=404)

    deleted_status = await status_value_for_slug(db, "deleted")
    archived_status = await status_value_for_slug(db, "archived")
    if fab.status_id == deleted_status:
        raise FabRemovalError("FAB is already deleted", status_code=409)
    if fab.status_id == archived_status and action == "archive":
        raise FabRemovalError("FAB is already archived", status_code=409)

    now = _naive(app_now())
    note = f"FAB {'deleted' if action == 'delete' else 'archived'}: {reason}"
    previous_status_id = fab.status_id
    new_status_id = deleted_status if action == "delete" else archived_status

    timers_stopped = await _stop_timers(db, fab.id, user_id, note, now)
    cad_sessions_ended = await _end_cad_sessions(db, fab.id, user_id, note, now)
    unscheduled = await _unschedule_open_shop_plans(db, fab.id, user_id, now)

    fab.status_id = new_status_id
    fab.updated_at = now
    fab.updated_by = user_id

    summary = RemovalSummary(
        fab_id=fab.id,
        action=action,
        stage=fab.current_stage,
        previous_status_id=previous_status_id,
        status_id=new_status_id,
        timers_stopped=timers_stopped,
        cad_sessions_ended=cad_sessions_ended,
        shop_plans_unscheduled=len(unscheduled),
    )
    actor = await audit.actor_or_unknown(db, user_id)
    db.add(AuditTrail(
        activity_message=f"FAB {fab.id} {'deleted' if action == 'delete' else 'archived'} in stage "
                         f"'{fab.current_stage}': {reason}",
        operation=AUDIT_OPERATION_FOR_ACTION[action],
        user_id=user_id,
        resource_type="fab",
        activity_table_name=Fab.__tablename__,
        record_id=fab.id,
        changed_fields=["status_id"],
        old_values={"status_id": previous_status_id, "current_stage": fab.current_stage,
                    "shop_plan_schedules": unscheduled},
        new_values={"status_id": new_status_id, "reason": reason, **{
            k: v for k, v in summary.as_dict().items() if k in ("timers_stopped", "cad_sessions_ended")
        }},
        request_path=request_path,
        request_method="POST" if action == "archive" else "DELETE",
        department=actor.department,
        role=actor.role,
        fab_id=fab.id,
        created_at=now,
    ))
    return summary


async def latest_removal_info(db: AsyncSession, fab_id: int) -> Optional[dict]:
    """Who deleted/archived the FAB, when and why, for the FAB details page."""
    from src.app.database.user import User

    row = (await db.execute(
        select(AuditTrail, User)
        .join(User, User.id == AuditTrail.user_id, isouter=True)
        .where(
            AuditTrail.activity_table_name == Fab.__tablename__,
            AuditTrail.record_id == fab_id,
            AuditTrail.operation.in_(tuple(AUDIT_OPERATION_FOR_ACTION.values())),
        )
        .order_by(AuditTrail.created_at.desc(), AuditTrail.id.desc())
        .limit(1)
    )).first()
    if row is None:
        return None
    audit, user = row
    return {
        "action": "delete" if audit.operation == AUDIT_OPERATION_FOR_ACTION["delete"] else "archive",
        "reason": (audit.new_values or {}).get("reason"),
        "stage": (audit.old_values or {}).get("current_stage"),
        "by_user_id": audit.user_id,
        "by_name": f"{user.first_name or ''} {user.last_name or ''}".strip() or user.username if user else None,
        "at": audit.created_at.isoformat() if audit.created_at else None,
    }


async def restore_fab(db: AsyncSession, fab_id: int, user_id: int, request_path: Optional[str] = None) -> Fab:
    """Bring an archived FAB back with the status it had before. The caller commits."""
    fab = await get_fab_including_removed(db, fab_id)
    if fab is None:
        raise FabRemovalError("Fab not found", status_code=404)

    archived_status = await status_value_for_slug(db, "archived")
    if fab.status_id != archived_status:
        deleted_status = await status_value_for_slug(db, "deleted")
        if fab.status_id == deleted_status:
            raise FabRemovalError("Deleted FABs can't be restored; only archived ones", status_code=409)
        raise FabRemovalError("FAB is not archived", status_code=409)

    archive_audit = (await db.execute(
        select(AuditTrail)
        .where(
            AuditTrail.activity_table_name == Fab.__tablename__,
            AuditTrail.record_id == fab.id,
            AuditTrail.operation == AUDIT_OPERATION_FOR_ACTION["archive"],
        )
        .order_by(AuditTrail.created_at.desc(), AuditTrail.id.desc())
        .limit(1)
    )).scalar_one_or_none()
    previous = (archive_audit.old_values or {}).get("status_id") if archive_audit else None
    restored_status = previous if previous is not None else await status_value_for_slug(db, "active")

    now = _naive(app_now())
    fab.status_id = restored_status
    fab.updated_at = now
    fab.updated_by = user_id
    actor = await audit.actor_or_unknown(db, user_id)
    db.add(AuditTrail(
        activity_message=f"FAB {fab.id} restored from archive to stage '{fab.current_stage}'",
        operation=RESTORE_OPERATION,
        user_id=user_id,
        resource_type="fab",
        activity_table_name=Fab.__tablename__,
        record_id=fab.id,
        changed_fields=["status_id"],
        old_values={"status_id": archived_status},
        new_values={"status_id": restored_status},
        request_path=request_path,
        request_method="POST",
        department=actor.department,
        role=actor.role,
        fab_id=fab.id,
        created_at=now,
    ))
    return fab
