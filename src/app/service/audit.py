"""
One way to write an audit entry for a change (SOW M4 T1).

``record_change`` compares a "before" and an "after" picture of a record, works
out which fields changed, and adds one ``AuditTrail`` row holding the changed
fields with their old and new values, who did it, and that person's department
and role at the time. The caller commits, so the entry and the change it
describes are saved (or rolled back) together.

Typical use in a write path::

    before = audit.snapshot(templating)
    ... change templating ...
    await audit.record_change(
        db, current_user, Templating.__tablename__, templating.id,
        before, templating, "templating_update",
        f"Templating schedule changed for FAB {templating.fab_id}",
        fab_id=templating.fab_id,
    )
    await db.commit()

Pass ``old=None`` for a newly created record and ``new=None`` for a deleted one.

Nothing here raises into the caller: if an entry can't be written the failure
is logged and the change still goes through. ``ChangeLog`` (below) does the
same for several records in one request.
"""
import logging
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Callable, Iterable, Mapping, Optional, Union
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.database.audit_trail import AuditTrail
from src.app.database.business_job import BusinessJob
from src.app.database.department import Department
from src.app.database.file import File
from src.app.database.role import Role
from src.app.database.user import User
from src.app.database.user_role import UserRole
from src.app.utils.helpers import app_now, to_app_tz

logger = logging.getLogger(__name__)

# Bookkeeping columns that change on every save and say nothing about what the user did.
IGNORED_FIELDS = frozenset({"updated_at", "updated_by", "update_at"})
# On a new record these are implied by the audit row itself (who, when).
_CREATE_IGNORED_FIELDS = IGNORED_FIELDS | {"created_at", "created_by"}

SUPER_ADMIN_ROLE = "Super Admin"


@dataclass(frozen=True)
class Actor:
    """Who made a change, with the department and role they had at that moment."""

    user_id: int
    name: Optional[str] = None
    department: Optional[str] = None
    role: Optional[str] = None


def _display_name(user: User) -> Optional[str]:
    full_name = f"{user.first_name or ''} {user.last_name or ''}".strip()
    return full_name or user.username or None


async def actor_for(db: AsyncSession, user: Union[User, Actor, int, None]) -> Actor:
    """Look up the department and role names of *user* (a ``User`` or a user id; an ``Actor`` is already done)."""
    if isinstance(user, Actor):
        return user
    if user is None:
        return Actor(user_id=0)
    if not isinstance(user, User):
        user_id = int(getattr(user, "id", user))
        user = await db.get(User, user_id)
        if user is None:
            return Actor(user_id=user_id)

    department = None
    if user.department is not None:
        department = (
            await db.execute(select(Department.name).where(Department.id == user.department))
        ).scalar_one_or_none()

    role_names = list(
        (
            await db.execute(
                select(Role.name)
                .join(UserRole, UserRole.role_id == Role.id)
                .where(UserRole.user_id == user.id)
                .order_by(Role.name)
            )
        ).scalars().all()
    )
    if user.role_id is not None:
        direct = (await db.execute(select(Role.name).where(Role.id == user.role_id))).scalar_one_or_none()
        if direct and direct not in role_names:
            role_names.append(direct)
    if not role_names and user.is_super_admin:
        role_names = [SUPER_ADMIN_ROLE]

    return Actor(
        user_id=user.id,
        name=_display_name(user),
        department=department,
        role=", ".join(role_names)[:255] or None,
    )


def _can_audit(db: Any) -> bool:
    """Audit entries need a real database session; stand-in sessions (unit tests) write nothing."""
    return isinstance(db, AsyncSession)


async def actor_or_unknown(db: AsyncSession, user: Union[User, int, None]) -> Actor:
    """``actor_for`` that never fails the caller: without the lookup the entry just has no department."""
    user_id = getattr(user, "id", user) or 0
    if not _can_audit(db):
        return Actor(user_id=int(user_id))
    try:
        async with db.begin_nested():
            return await actor_for(db, user)
    except Exception:
        logger.exception("Could not look up department and role for user %s", user_id)
        return Actor(user_id=int(user_id))


def snapshot(record: Any, fields: Optional[Iterable[str]] = None) -> dict[str, Any]:
    """The column values of a model instance right now (or a copy of a dict).

    Take it before changing the record; ``record_change`` accepts the record
    itself as the "after" picture. Columns that aren't loaded are left out
    rather than fetched.
    """
    if record is None:
        return {}
    if isinstance(record, Mapping):
        values = dict(record)
    else:
        state = sa.inspect(record)
        values = {
            attr.key: getattr(record, attr.key)
            for attr in state.mapper.column_attrs
            if attr.key not in state.unloaded
        }
    if fields is not None:
        wanted = set(fields)
        values = {key: value for key, value in values.items() if key in wanted}
    return values


def _comparable(value: Any) -> Any:
    """Normalise a value so the same thing read back from the database compares equal."""
    if isinstance(value, Enum):
        value = value.value
    if isinstance(value, datetime):
        return to_app_tz(value).replace(tzinfo=None)
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Mapping):
        return {str(k): _comparable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_comparable(v) for v in value]
    return value


def _same(old: Any, new: Any) -> bool:
    """Whether two values mean the same: "" is empty like None, and "42" is the number 42.0."""
    old, new = _comparable(old), _comparable(new)
    if old == new:
        return True
    if old in (None, "") and new in (None, ""):
        return True
    if isinstance(old, str) != isinstance(new, str) and not isinstance(old, bool) and not isinstance(new, bool):
        try:
            return float(old) == float(new)
        except (TypeError, ValueError):
            return False
    return False


def json_safe(value: Any) -> Any:
    """Turn a value into something that can be stored in a JSON column."""
    value = _comparable(value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: json_safe(item) for key, item in value.items()}
    if isinstance(value, list):
        return [json_safe(item) for item in value]
    return str(value)


def diff(
    old: Optional[Mapping[str, Any]],
    new: Optional[Mapping[str, Any]],
    ignore: Iterable[str] = IGNORED_FIELDS,
) -> tuple[list[str], Optional[dict[str, Any]], Optional[dict[str, Any]]]:
    """``(changed_fields, old_values, new_values)`` holding only the fields that differ.

    A new record (``old`` empty) lists every field that has a value; a deleted
    one (``new`` empty) keeps what it held.
    """
    ignored = set(ignore)
    if not old and not new:
        return [], None, None
    if not old:
        created = {
            key: json_safe(value)
            for key, value in new.items()
            if value is not None and key not in ignored | _CREATE_IGNORED_FIELDS
        }
        return list(created), None, created
    if not new:
        removed = {key: json_safe(value) for key, value in old.items() if value is not None and key not in ignored}
        return list(removed), removed, None

    changed = [
        key
        for key in new
        if key not in ignored and key in old and not _same(old[key], new[key])
    ]
    return (
        changed,
        {key: json_safe(old[key]) for key in changed},
        {key: json_safe(new[key]) for key in changed},
    )


def _default_message(operation: str, table: str, record_id: Optional[int], changed: list[str]) -> str:
    target = f"{table} {record_id}" if record_id is not None else table
    if not changed:
        return f"{operation}: {target}"
    return f"{operation}: {target} ({', '.join(changed)})"


async def record_change(
    db: AsyncSession,
    user: Union[User, Actor, int, None],
    table: str,
    record_id: Optional[int],
    old: Any,
    new: Any,
    operation: str,
    message: Optional[str] = None,
    *,
    fab_id: Optional[int] = None,
    resource_type: Optional[str] = None,
    extra: Optional[Mapping[str, Any]] = None,
    always: bool = False,
    ignore: Iterable[str] = IGNORED_FIELDS,
    request_path: Optional[str] = None,
    request_method: Optional[str] = None,
    at: Optional[datetime] = None,
) -> Optional[AuditTrail]:
    """Add one audit entry describing how a record changed. The caller commits.

    The entry is written inside the caller's transaction, so it is saved or
    rolled back together with the change. If writing the entry itself fails, the
    failure is logged and the change still goes through (``None`` is returned):
    the audit log must never stop someone from doing their work.

    ``old`` and ``new`` are dicts or model instances (``None`` for "did not
    exist" / "no longer exists"); only the fields present in both are compared.
    Nothing is written when no field changed, unless ``always`` is set (for a
    real event that changes no compared column).

    ``extra`` is context saved next to the new values (a reason, the stage the
    FAB was in) without being reported as a changed field. ``fab_id`` links the
    entry to a FAB so it shows in that FAB's activity timeline.
    """
    if not _can_audit(db):
        return None
    # Save the change itself first, so its own errors surface exactly as they would at commit.
    await db.flush()
    try:
        old_values_in = snapshot(old) if old is not None else None
        new_values_in = snapshot(new) if new is not None else None
        changed, old_values, new_values = diff(old_values_in, new_values_in, ignore)
        if not changed and not always:
            return None
        if extra:
            new_values = {**(new_values or {}), **{key: json_safe(value) for key, value in extra.items()}}

        # A savepoint keeps a failed audit write from undoing (or blocking) the change it describes.
        async with db.begin_nested():
            actor = await actor_for(db, user)
            entry = AuditTrail(
                activity_message=(message or _default_message(operation, table, record_id, changed)),
                operation=(operation or "unknown")[:50],
                user_id=actor.user_id,
                resource_type=(resource_type or table)[:100],
                activity_table_name=table[:255],
                record_id=record_id,
                changed_fields=changed or None,
                old_values=old_values,
                new_values=new_values,
                request_path=request_path[:500] if request_path else None,
                request_method=request_method[:10] if request_method else None,
                department=actor.department,
                role=actor.role,
                fab_id=fab_id,
                created_at=at or app_now(),
            )
            db.add(entry)
        return entry
    except Exception:
        logger.exception("Audit entry not written: %s on %s %s", operation, table, record_id)
        return None


# ── Tracking several records through one write path ──────────────────────────

FAB_TABLE = "fabs"
FAB_STAGE_CHANGE = "fab_stage_change"
FAB_UPDATE = "fab_update"

_STAGE_LABELS = {
    "templating": "Templating",
    "templatings": "Templating",
    "draftings": "Drafting",
    "slab_smiths": "SlabSmith",
    "final_programmings": "Final Programming",
    "cnc_draftings": "CNC Programming",
    "resurface_schedulings": "Resurfacing",
    "pre_draft_review": "Pre-Draft Review",
    "drafting": "Drafting",
    "sales_ct": "SCT",
    "sales_check": "SCT",
    "slab_smith_request": "SlabSmith",
    "slabsmith": "SlabSmith",
    "final_programming": "Final Programming",
    "wj_programming": "WJ Programming",
    "wj_programmings": "WJ Programming",
    "wj_scheduling": "WJ Scheduling",
    "wj_schedulings": "WJ Scheduling",
    "cut_list": "Cut List",
    "cnc": "CNC Programming",
    "shop": "Shop",
    "revision": "Revision",
    "resurface_scheduling": "Resurfacing",
    "cost_of_stone": "Cost of Stone",
    "cost_of_stones": "Cost of Stone",
    "install_scheduling": "Install To Schedule",
    "install_completion": "Install Scheduled",
}


def stage_label(stage: Optional[str]) -> str:
    """The stage name staff see ("pre_draft_review" -> "Pre-Draft Review")."""
    if not stage:
        return "no stage"
    return _STAGE_LABELS.get(stage, stage.replace("_", " ").title())


# The columns of a timer session worth reading back. The rest is clock bookkeeping
# (pause starts, running totals) that the timer itself shows.
TIMER_FIELDS = (
    "drafter_id", "user_id", "operator_id", "installer_id", "templater_id", "workstation_id", "status",
    "cumulative_sqft_drafted", "work_percentage_done", "total_time_spent", "total_work_seconds",
)
_TIMER_ACTIONS = {
    "start": ("timer_start", "started"),
    "pause": ("timer_pause", "paused"),
    "on_hold": ("timer_pause", "paused"),
    "resume": ("timer_resume", "resumed"),
    "end": ("timer_stop", "stopped"),
    "stop": ("timer_stop", "stopped"),
}
_ROW_FIELDS = frozenset({"id", "fab_id"})  # which row it is, not something the user entered
_FAB_STAGE_FIELDS = ("current_stage", "next_stage")


class ChangeLog:
    """Collects the records one request changes and writes their audit entries together.

    ::

        changes = audit.ChangeLog(db, current_user, fab_id=fab.id)
        changes.watch(fab)                                   # picture taken now
        changes.watch(templating, "templating_update", f"Templating changed for FAB {fab.id}")
        ... change fab and templating ...
        changes.created(note_row, "something_create", "...")  # a new record
        await changes.save()                                  # before db.commit()

    A watched FAB needs no operation: a stage move is logged as ``fab_stage_change``
    ("FAB 12 moved from Templating to Pre-Draft Review"), anything else as
    ``fab_update``. Records that did not change write nothing.

    ``save`` writes one entry per record. ``save_action`` writes one entry per FAB
    holding everything the action changed: the drafting that was submitted and the
    stage its FAB moved to read as one thing the person did.
    """

    def __init__(self, db: AsyncSession, user: Union[User, int, None], fab_id: Optional[int] = None):
        self.db = db
        self.user = user
        self.fab_id = fab_id
        self._items: list[dict[str, Any]] = []

    def _add(self, kind: str, record: Any, before: Optional[dict[str, Any]], operation: Optional[str],
             message: Optional[str], table: Optional[str], fab_id: Optional[int],
             extra: Optional[Mapping[str, Any]] = None, fields: Optional[Iterable[str]] = None) -> None:
        self._items.append({
            "kind": kind, "record": record, "before": before, "operation": operation, "message": message,
            "table": table or record.__tablename__, "fab_id": fab_id, "extra": extra,
            "fields": tuple(fields) if fields is not None else None,
        })

    def watch(
        self,
        record: Any,
        operation: Optional[str] = None,
        message: Optional[str] = None,
        *,
        table: Optional[str] = None,
        fab_id: Optional[int] = None,
        extra: Optional[Mapping[str, Any]] = None,
        fields: Optional[Iterable[str]] = None,
    ) -> "ChangeLog":
        """Take the "before" picture of *record*; ``fields`` limits it to those columns."""
        if record is None or not _can_audit(self.db):
            return self
        try:
            self._add("watched", record, snapshot(record, fields), operation, message, table, fab_id, extra, fields)
        except Exception:
            logger.exception("Could not take the audit picture of %r", record)
        return self

    def _item(self, record: Any) -> Optional[dict[str, Any]]:
        return next((item for item in self._items if item["kind"] == "watched" and item["record"] is record), None)

    def before(self, record: Any) -> dict[str, Any]:
        """The picture taken of *record* when it was watched."""
        item = self._item(record)
        return dict(item["before"]) if item else {}

    def forget(self, record: Any, *fields: str) -> "ChangeLog":
        """Leave *fields* of a watched record out of its entry (another entry already covers them)."""
        item = self._item(record)
        if item:
            for field in fields:
                item["before"].pop(field, None)
        return self

    def created(
        self,
        record: Any,
        operation: Optional[str] = None,
        message: Optional[str] = None,
        *,
        table: Optional[str] = None,
        fab_id: Optional[int] = None,
        fields: Optional[Iterable[str]] = None,
        replaces: Any = None,
        lead: bool = False,
    ) -> "ChangeLog":
        """A new record. ``replaces`` is the record it takes over from (a reassignment adds a
        new row), so the entry shows what the values were before. ``lead`` puts it ahead of the
        records collected so far, so ``save_action`` names the entry's area after it."""
        if not _can_audit(self.db):
            return self
        try:
            before = snapshot(replaces, fields) if replaces is not None else None
            self._add("created", record, before, operation, message, table, fab_id, fields=fields)
            if lead:
                self._items.insert(0, self._items.pop())
        except Exception:
            logger.exception("Could not take the audit picture of %r", record)
        return self

    def deleted(
        self,
        record: Any,
        operation: Optional[str] = None,
        message: Optional[str] = None,
        *,
        table: Optional[str] = None,
        fab_id: Optional[int] = None,
    ) -> "ChangeLog":
        """Call before ``db.delete(record)`` while its values can still be read."""
        if not _can_audit(self.db):
            return self
        try:
            self._add("deleted", record, snapshot(record), operation, message, table, fab_id)
        except Exception:
            logger.exception("Could not take the audit picture of %r", record)
        return self

    def _fab_id_for(self, item: dict[str, Any]) -> Optional[int]:
        if item["fab_id"] is not None:
            return item["fab_id"]
        if item["table"] == FAB_TABLE and item["kind"] != "deleted":
            return getattr(item["record"], "id", None)
        return self.fab_id

    async def _take(self) -> list[dict[str, Any]]:
        """The collected records with their "after" pictures; the log starts empty again."""
        items, self._items = self._items, []
        if not _can_audit(self.db):
            return []
        if any(item["kind"] == "created" for item in items):
            await self.db.flush()  # new records need their ids
        taken = []
        for item in items:
            try:
                item["after"] = None if item["kind"] == "deleted" else snapshot(item["record"], item["fields"])
                item["record_id"] = item["before"].get("id") if item["kind"] == "deleted" else getattr(item["record"], "id", None)
            except Exception:
                logger.exception("Could not take the audit picture of %r", item["record"])
                continue
            taken.append(item)
        return taken

    async def save(self) -> list[AuditTrail]:
        """Write one audit entry per record that changed. Call right before the commit."""
        entries: list[Optional[AuditTrail]] = []
        items = await self._take()
        for item in sorted(items, key=lambda item: ("watched", "created", "deleted").index(item["kind"])):
            operation, message, record_id = item["operation"], item["message"], item["record_id"]
            if item["table"] == FAB_TABLE and item["kind"] == "watched":
                old_stage, new_stage = item["before"].get("current_stage"), item["after"].get("current_stage")
                if old_stage != new_stage:
                    operation = operation or FAB_STAGE_CHANGE
                    message = message or (
                        f"FAB {record_id} moved from {stage_label(old_stage)} to {stage_label(new_stage)}"
                    )
                else:
                    operation = operation or FAB_UPDATE
                    message = message or f"FAB {record_id} updated"
            entries.append(await record_change(
                self.db, self.user, item["table"], record_id, item["before"], item["after"],
                operation or f"{item['table']}_update", message,
                fab_id=self._fab_id_for(item), extra=item["extra"],
                resource_type="fab" if item["table"] == FAB_TABLE else None,
            ))
        return [entry for entry in entries if entry is not None]

    async def save_action(
        self,
        operation: str,
        message: Union[str, Callable[[Optional[int]], str]],
        *,
        extra: Optional[Mapping[str, Any]] = None,
        always: bool = False,
    ) -> list[AuditTrail]:
        """Write one entry per FAB for the whole action. Call right before the commit.

        The first collected record that changed names the entry's area; the changes of the
        others are added to it (a FAB column also found on that record is shown as ``fab_...``).
        For an action on several FABs, ``message`` can be a function of the FAB id.
        """
        groups: dict[Optional[int], list[dict[str, Any]]] = {}
        for item in await self._take():
            groups.setdefault(self._fab_id_for(item), []).append(item)

        entries: list[Optional[AuditTrail]] = []
        user = self.user
        if len(groups) > 1:
            user = await actor_or_unknown(self.db, user)
        for fab_id, items in groups.items():
            try:
                lead, old, new = _merge(items)
            except Exception:
                logger.exception("Audit entry not written: %s for FAB %s", operation, fab_id)
                continue
            entries.append(await record_change(
                self.db, user, lead["table"], lead["record_id"], old, new, operation,
                message(fab_id) if callable(message) else message,
                fab_id=fab_id, extra=extra, always=always, ignore=(),
                resource_type="fab" if lead["table"] == FAB_TABLE else None,
            ))
        return [entry for entry in entries if entry is not None]

    async def save_timer(
        self,
        label: str,
        action: str,
        *,
        person_id: Optional[int] = None,
        job_id: Optional[int] = None,
        extra: Optional[Mapping[str, Any]] = None,
    ) -> list[AuditTrail]:
        """One entry for someone pressing start, pause, resume or stop on a timer.

        ``person_id`` is whose timer it is: kept when it is not the person who pressed the button.
        ``job_id`` names the job of a timer that runs on a whole job instead of one FAB.
        """
        operation, verb = _TIMER_ACTIONS.get(action, (f"timer_{action}", action))
        context = {key: value for key, value in (extra or {}).items() if value not in (None, "")}
        if person_id is not None and person_id != getattr(self.user, "id", self.user):
            context["timer_person_id"] = person_id
        where = f"FAB {self.fab_id}"
        if self.fab_id is None:
            context["job_id"] = job_id
            where = await _job_text(self.db, job_id)
        return await self.save_action(operation, f"{label} timer {verb} for {where}", extra=context, always=True)


def _changes_in(item: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The changed fields of one collected record, always with a before and an after value."""
    before = item["before"]
    if item["kind"] == "created" and before is not None:
        before = {key: value for key, value in before.items() if key not in _CREATE_IGNORED_FIELDS | _ROW_FIELDS}
    changed, old, new = diff(before, item["after"])
    if item["kind"] != "watched":
        changed = [key for key in changed if key not in _ROW_FIELDS | _CREATE_IGNORED_FIELDS]
    return {key: (old or {}).get(key) for key in changed}, {key: (new or {}).get(key) for key in changed}


def _merge(items: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """``(lead record, old values, new values)`` of everything one action changed on a FAB."""
    changes = [(item, *_changes_in(item)) for item in items]
    lead, old, new = next((change for change in changes if change[2]), changes[0])
    old, new = dict(old), dict(new)
    lead_columns = set(lead["before"] or {}) | set(lead["after"] or {})
    if lead["table"] != FAB_TABLE and any(item["table"] == FAB_TABLE for item in items):
        for field in _FAB_STAGE_FIELDS:  # the stage a FAB is in is read from the FAB
            old.pop(field, None)
            new.pop(field, None)
    for item, item_old, item_new in changes:
        if item is lead:
            continue
        prefix = "fab_" if item["table"] == FAB_TABLE else f"{item['table']}_"
        for field, value in item_new.items():
            taken = field in lead_columns and not (item["table"] == FAB_TABLE and field in _FAB_STAGE_FIELDS)
            name = f"{prefix}{field}" if taken or field in new else field
            old[name], new[name] = item_old[field], value
    return lead, old, new


async def _job_text(db: AsyncSession, job_id: Optional[int]) -> str:
    """"job 15234": the number staff know, or the id when it can't be read."""
    number = None
    if _can_audit(db):
        try:
            async with db.begin_nested():
                number = (await db.execute(select(BusinessJob.job_number).where(BusinessJob.id == job_id))).scalar_one_or_none()
        except Exception:
            logger.exception("Could not read the number of job %s", job_id)
    return f"job {number or job_id}"


async def latest_by_fab(db: AsyncSession, model: Any, fab_ids: Iterable[int]) -> dict[int, Any]:
    """The newest *model* row of each FAB: what a new assignment takes over from."""
    if not _can_audit(db):
        return {}
    try:
        async with db.begin_nested():
            rows = (await db.execute(
                select(model).where(model.fab_id.in_(list(fab_ids))).order_by(model.id)
            )).scalars().all()
        return {row.fab_id: row for row in rows}
    except Exception:
        logger.exception("Could not read the earlier %s rows", model.__tablename__)
        return {}


FILE_ADD = "file_add"
FILE_REMOVE = "file_remove"
FILE_TABLE = "files"
JOB_TABLE = "business_jobs"


async def record_files(
    db: AsyncSession,
    user: Union[User, int, None],
    operation: str,
    files: Iterable[Union[int, str]],
    *,
    place: Optional[str] = None,
    fab_id: Optional[int] = None,
    job_id: Optional[int] = None,
) -> Optional[AuditTrail]:
    """One entry for files added to (or removed from) a FAB or a job: their names, never what is in them.

    ``files`` holds file ids or names. A file that no longer exists writes nothing:
    its removal was recorded when it was deleted.
    """
    if not _can_audit(db) or (fab_id is None and job_id is None):
        return None
    await db.flush()
    try:
        ids = [file for file in files if isinstance(file, int)]
        names = [file for file in files if isinstance(file, str)]
        async with db.begin_nested():
            if ids:
                rows = (await db.execute(select(File.id, File.name).where(File.id.in_(ids)).order_by(File.id))).all()
                names += [name for _, name in rows]
    except Exception:
        logger.exception("Audit entry not written: %s on %s", operation, files)
        return None
    if not names:
        return None
    added = operation == FILE_ADD
    target = f"FAB {fab_id}" if fab_id is not None else await _job_text(db, job_id)
    what = f'File "{names[0]}"' if len(names) == 1 else f"{len(names)} files"
    where = f"{'to' if added else 'from'} {place} for {target}" if place else f"{'to' if added else 'from'} {target}"
    return await record_change(
        db, user,
        FILE_TABLE if fab_id is not None else JOB_TABLE,
        (ids[0] if len(ids) == 1 else None) if fab_id is not None else job_id,
        {"files": None if added else names}, {"files": names if added else None},
        operation, f"{what} {'added' if added else 'removed'} {where}", fab_id=fab_id,
    )
