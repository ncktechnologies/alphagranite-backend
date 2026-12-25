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
"""
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Iterable, Mapping, Optional, Union
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.database.audit_trail import AuditTrail
from src.app.database.department import Department
from src.app.database.role import Role
from src.app.database.user import User
from src.app.database.user_role import UserRole
from src.app.utils.helpers import app_now, to_app_tz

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


async def actor_for(db: AsyncSession, user: Union[User, int, None]) -> Actor:
    """Look up the department and role names of *user* (a ``User`` or a user id)."""
    if user is None:
        return Actor(user_id=0)
    if not isinstance(user, User):
        user_id = int(user)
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
        if key not in ignored and key in old and _comparable(old[key]) != _comparable(new[key])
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
    user: Union[User, int, None],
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

    ``old`` and ``new`` are dicts or model instances (``None`` for "did not
    exist" / "no longer exists"); only the fields present in both are compared.
    Nothing is written when no field changed, unless ``always`` is set (for a
    real event that changes no compared column).

    ``extra`` is context saved next to the new values (a reason, the stage the
    FAB was in) without being reported as a changed field. ``fab_id`` links the
    entry to a FAB so it shows in that FAB's activity timeline.
    """
    old_values_in = snapshot(old) if old is not None else None
    new_values_in = snapshot(new) if new is not None else None
    changed, old_values, new_values = diff(old_values_in, new_values_in, ignore)
    if not changed and not always:
        return None

    if extra:
        new_values = {**(new_values or {}), **{key: json_safe(value) for key, value in extra.items()}}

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
