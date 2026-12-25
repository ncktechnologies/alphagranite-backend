"""
Who put a FAB ON HOLD, from which department, when and why (R06).

This is the FAB-level ON HOLD switch (``fabs.status_id`` = the on-hold status),
not the "on hold" pause inside a CAD timer session.

Storage: every hold and release is one ``AuditTrail`` row written through
``audit.record_change`` (operation ``fab_hold`` / ``fab_release``, table
``fabs``, ``fab_id`` set, the optional reason in ``new_values["reason"]``, and
the user's department and role at that moment). There is no separate hold
table, so the same rows feed the Audit Log and the FAB activity timeline.

``get_hold_info`` builds the ``hold_info`` block of the FAB details response::

    {on_hold, set_by_user, set_by_user_id, department, role, set_at, reason, source}

FABs put on hold before this was recorded have no ``fab_hold`` row. For those
the request log is used when it can name the person: the audit middleware has
logged every ``PATCH /fabs/{id}/hold`` call with the user and the ``on_hold``
value. The department shown is then the person's current one, and ``source``
says ``request_log``. When neither exists the names stay empty.
"""
from typing import Optional, Union

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.database.audit_trail import AuditTrail
from src.app.database.fab import Fab
from src.app.database.status import Status
from src.app.database.user import User
from src.app.service import audit

HOLD_OPERATION = "fab_hold"
RELEASE_OPERATION = "fab_release"
HOLD_OPERATIONS = (HOLD_OPERATION, RELEASE_OPERATION)

HOLD_STATUS_SLUGS = ("on_hold", "on-hold", "hold")
# The hold switch stores status value 0 (see PATCH /fabs/{id}/hold).
HOLD_STATUS_VALUE = 0
MAX_REASON_LENGTH = 1000

_TRUE_WORDS = {"true", "1", "yes", "on"}


def clean_reason(reason: Optional[str]) -> Optional[str]:
    """Trimmed reason, or ``None`` when nothing was typed."""
    reason = (reason or "").strip()
    return reason or None


async def hold_status_value(db: AsyncSession) -> Optional[int]:
    """The status value that means ON HOLD: looked up by slug, else the value the switch stores."""
    rows = (
        await db.execute(
            select(Status.value_id, Status.slug).where(
                or_(Status.slug.in_(HOLD_STATUS_SLUGS), Status.value_id == HOLD_STATUS_VALUE)
            )
        )
    ).all()
    if not rows:
        return None
    by_slug = [value for value, slug in rows if (slug or "").strip().lower() in HOLD_STATUS_SLUGS]
    return by_slug[0] if by_slug else HOLD_STATUS_VALUE


async def record_hold_change(
    db: AsyncSession,
    fab: Fab,
    user: Union[User, int],
    previous_status_id: Optional[int],
    hold_status_id: Optional[int],
    reason: Optional[str] = None,
    request_path: Optional[str] = None,
) -> Optional[AuditTrail]:
    """Write the hold or release entry if the FAB just went on or came off hold.

    Call after ``fab.status_id`` has been changed and before the commit. Does
    nothing when the status didn't cross the on-hold line (e.g. hold requested
    for a FAB that is already on hold).
    """
    if hold_status_id is None or previous_status_id == fab.status_id:
        return None
    went_on_hold = fab.status_id == hold_status_id
    came_off_hold = previous_status_id == hold_status_id
    if not went_on_hold and not came_off_hold:
        return None

    reason = clean_reason(reason)
    message = f"FAB {fab.id} put on hold" if went_on_hold else f"FAB {fab.id} released from hold"
    if reason:
        message = f"{message}: {reason}"
    return await audit.record_change(
        db,
        user,
        Fab.__tablename__,
        fab.id,
        {"status_id": previous_status_id},
        {"status_id": fab.status_id},
        HOLD_OPERATION if went_on_hold else RELEASE_OPERATION,
        message,
        fab_id=fab.id,
        resource_type="fab",
        extra={"reason": reason, "current_stage": fab.current_stage},
        request_path=request_path,
        request_method="PATCH" if request_path else None,
    )


def _empty_hold_info(on_hold: bool) -> dict:
    return {
        "on_hold": on_hold,
        "set_by_user": None,
        "set_by_user_id": None,
        "department": None,
        "role": None,
        "set_at": None,
        "reason": None,
        "source": None,
    }


async def _latest_hold_event(db: AsyncSession, fab_id: int) -> Optional[AuditTrail]:
    return (
        await db.execute(
            select(AuditTrail)
            .where(
                AuditTrail.operation.in_(HOLD_OPERATIONS),
                or_(
                    AuditTrail.fab_id == fab_id,
                    and_(AuditTrail.activity_table_name == Fab.__tablename__, AuditTrail.record_id == fab_id),
                ),
            )
            .order_by(AuditTrail.created_at.desc(), AuditTrail.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


def hold_request_paths(fab_id: int) -> tuple[str, str]:
    """How the hold switch for *fab_id* appears in the request log."""
    return f"/api/v1/fabs/{fab_id}/hold", f"/fabs/{fab_id}/hold"


async def _latest_logged_hold_request(db: AsyncSession, fab_id: int) -> Optional[AuditTrail]:
    """The last successful call to the hold switch, as logged by the audit middleware."""
    return (
        await db.execute(
            select(AuditTrail)
            .where(
                AuditTrail.request_path.in_(hold_request_paths(fab_id)),
                AuditTrail.request_method == "PATCH",
                AuditTrail.response_status_code == 200,
            )
            .order_by(AuditTrail.created_at.desc(), AuditTrail.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


def _logged_request_was_hold(entry: AuditTrail) -> bool:
    query = (entry.new_values or {}).get("query") if isinstance(entry.new_values, dict) else None
    value = query.get("on_hold") if isinstance(query, dict) else None
    return str(value).strip().lower() in _TRUE_WORDS


async def get_hold_info(db: AsyncSession, fab_id: int, status_id: Optional[int]) -> dict:
    """The ``hold_info`` block for the FAB details response."""
    hold_value = await hold_status_value(db)
    on_hold = hold_value is not None and status_id == hold_value
    info = _empty_hold_info(on_hold)
    if not on_hold:
        return info

    event = await _latest_hold_event(db, fab_id)
    if event is not None:
        if event.operation != HOLD_OPERATION:
            # The last thing recorded is a release, so this hold came from somewhere unrecorded.
            return info
        actor = await audit.actor_for(db, event.user_id)
        info.update(
            set_by_user=actor.name,
            set_by_user_id=event.user_id,
            department=event.department or actor.department,
            role=event.role or actor.role,
            set_at=event.created_at.isoformat() if event.created_at else None,
            reason=(event.new_values or {}).get("reason"),
            source="hold_event",
        )
        return info

    logged = await _latest_logged_hold_request(db, fab_id)
    if logged is not None and logged.user_id and _logged_request_was_hold(logged):
        actor = await audit.actor_for(db, logged.user_id)
        if actor.name:
            info.update(
                set_by_user=actor.name,
                set_by_user_id=logged.user_id,
                department=actor.department,
                role=actor.role,
                set_at=logged.created_at.isoformat() if logged.created_at else None,
                source="request_log",
            )
    return info
