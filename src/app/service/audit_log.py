"""
Reading the audit log (SOW M4 T2): filters, sorting, the CSV export, and the
"who may see it" rule.

Two kinds of rows live in ``audit_trails``:

* **changes** — written by the write paths (``service/audit.py`` and a few older
  call sites): what changed, with old and new values, who did it, their
  department and role.
* **requests** — written by the platform middleware for every saving request
  ("PATCH /api/v1/fabs/12/hold -> 200"): who called what, with no before/after.
  They are the only rows that carry a response status code.
"""
import csv
import io
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any, AsyncIterator, Iterable, Optional

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from src.app.database.action_menu import ActionMenu
from src.app.database.audit_trail import AuditTrail
from src.app.database.department import Department
from src.app.database.permission import Permission
from src.app.database.role_permission import RolePermission
from src.app.database.user import User
from src.app.database.user_role import UserRole
from src.app.service import audit_names
from src.app.utils.helpers import to_app_tz

# Roles & Permissions entry ("audit.view" in the SOW): Read on this action menu.
AUDIT_LOG_PERMISSION = "audit_log"

ENTRY_CHANGE = "change"
ENTRY_REQUEST = "request"
ENTRY_TYPES = (ENTRY_CHANGE, ENTRY_REQUEST)

SORT_DIRECTIONS = ("asc", "desc")
CSV_BATCH_SIZE = 500

CSV_HEADER = [
    "Date and time", "User", "Department", "Role", "Action", "Area", "Record ID", "FAB ID",
    "Summary", "Changes",
]


class AuditLogQueryError(ValueError):
    """A filter or sort value the caller sent is not one we accept (HTTP 400)."""


@dataclass
class AuditLogFilters:
    user_id: Optional[int] = None
    department: Optional[str] = None
    operation: Optional[str] = None          # contains match (kept for older callers)
    operations: Optional[str] = None         # exact match, comma separated
    resource_type: Optional[str] = None      # contains match
    table: Optional[str] = None              # exact table name
    record_id: Optional[int] = None
    fab_id: Optional[int] = None
    start_date: Optional[datetime] = None
    end_date: Optional[datetime] = None
    search: Optional[str] = None
    entry_type: Optional[str] = None         # "change", "request" or None for both


def entry_type_of(entry: AuditTrail) -> str:
    return ENTRY_REQUEST if entry.response_status_code is not None else ENTRY_CHANGE


def _end_of_day_if_date_only(value: datetime) -> datetime:
    """``2026-12-25`` as an end date means "through the end of that day"."""
    if value.time() == time(0, 0):
        return value + timedelta(days=1) - timedelta(microseconds=1)
    return value


def _users_currently_in_department(name: str):
    member = aliased(User)  # its own alias: the outer query may also join users (sorting by user)
    return (
        select(member.id)
        .join(Department, Department.id == member.department)
        .where(func.lower(Department.name) == name)
    )


def build_conditions(filters: AuditLogFilters) -> list:
    """SQL conditions for the filters that this module owns (the router adds its job/FAB path matching)."""
    conditions = []

    if filters.entry_type:
        if filters.entry_type not in ENTRY_TYPES:
            raise AuditLogQueryError(f"entry_type must be one of: {', '.join(ENTRY_TYPES)}")
        is_request = AuditTrail.response_status_code.isnot(None)
        conditions.append(is_request if filters.entry_type == ENTRY_REQUEST else ~is_request)

    if filters.user_id is not None:
        conditions.append(AuditTrail.user_id == filters.user_id)

    if filters.department and filters.department.strip():
        name = filters.department.strip().lower()
        # Older rows have no department of their own: fall back to where the person works now.
        conditions.append(or_(
            func.lower(AuditTrail.department) == name,
            and_(AuditTrail.department.is_(None), AuditTrail.user_id.in_(_users_currently_in_department(name))),
        ))

    if filters.operation and filters.operation.strip():
        conditions.append(AuditTrail.operation.ilike(f"%{filters.operation.strip()}%"))

    if filters.operations:
        wanted = [value.strip() for value in filters.operations.split(",") if value.strip()]
        if wanted:
            conditions.append(AuditTrail.operation.in_(wanted))

    if filters.resource_type and filters.resource_type.strip():
        conditions.append(AuditTrail.resource_type.ilike(f"%{filters.resource_type.strip()}%"))

    if filters.table and filters.table.strip():
        conditions.append(AuditTrail.activity_table_name == filters.table.strip())

    if filters.record_id is not None:
        conditions.append(AuditTrail.record_id == filters.record_id)

    if filters.start_date is not None:
        conditions.append(AuditTrail.created_at >= to_app_tz(filters.start_date))

    if filters.end_date is not None:
        conditions.append(AuditTrail.created_at <= to_app_tz(_end_of_day_if_date_only(filters.end_date)))

    if filters.search and filters.search.strip():
        term = f"%{filters.search.strip()}%"
        conditions.append(or_(
            AuditTrail.activity_message.ilike(term),
            AuditTrail.request_path.ilike(term),
            AuditTrail.activity_table_name.ilike(term),
        ))

    return conditions


def _sort_columns() -> dict[str, list]:
    return {
        "created_at": [AuditTrail.created_at],
        "user": [User.first_name, User.last_name],
        "department": [AuditTrail.department],
        "role": [AuditTrail.role],
        "operation": [AuditTrail.operation],
        "table": [AuditTrail.activity_table_name],
        "record_id": [AuditTrail.record_id],
        "message": [AuditTrail.activity_message],
    }


SORTABLE_COLUMNS = tuple(_sort_columns())


def apply_sort(query, sort_by: Optional[str], sort_dir: Optional[str]):
    """Order by a whitelisted column; rows that tie keep a stable order (by id)."""
    sort_by = sort_by or "created_at"
    sort_dir = (sort_dir or "desc").lower()
    columns = _sort_columns()
    if sort_by not in columns:
        raise AuditLogQueryError(f"sort_by must be one of: {', '.join(columns)}")
    if sort_dir not in SORT_DIRECTIONS:
        raise AuditLogQueryError("sort_dir must be asc or desc")
    if sort_by == "user":
        query = query.outerjoin(User, User.id == AuditTrail.user_id)
    descending = sort_dir == "desc"
    # Rows without a value (no department recorded, no record id) go last either way.
    order = [(column.desc() if descending else column.asc()).nulls_last() for column in columns[sort_by]]
    order.append(AuditTrail.id.desc() if descending else AuditTrail.id.asc())
    return query.order_by(*order)


# Which row and which FAB: an added or deleted record lists them, but the entry already says so.
_ROW_FIELDS = {"id", "fab_id", "table_id"}
# Ids saved next to the name they stand for, or shown as the entry's linked job.
_HIDDEN_CONTEXT = {"redo_department", "redo_requested_by", "job_id"}


def changes_of(entry: AuditTrail, names: Optional[audit_names.Names] = None) -> list[dict[str, Any]]:
    """The before/after table of an entry: one ``{field, old, new}`` per changed field.

    With ``names``, a value staff know by another name also has it (``old_text``, ``new_text``).
    """
    old_values = entry.old_values if isinstance(entry.old_values, dict) else {}
    new_values = entry.new_values if isinstance(entry.new_values, dict) else {}
    fields = entry.changed_fields if isinstance(entry.changed_fields, list) else []
    if entry.old_values is None or entry.new_values is None:
        fields = [field for field in fields if field not in _ROW_FIELDS]
    changes = []
    for field in fields:
        change = {"field": field, "old": old_values.get(field), "new": new_values.get(field)}
        if names is not None:
            for side in ("old", "new"):
                text = names.text(field, change[side], entry.activity_table_name)
                if text is not None:
                    change[f"{side}_text"] = text
            if change.get("old_text") is not None and change.get("old_text") == change.get("new_text"):
                continue  # two codes for what staff know as the same thing
        changes.append(change)
    return changes


def context_of(entry: AuditTrail) -> dict[str, Any]:
    """What was saved next to the new values without being a changed field (a reason, the stage)."""
    if entry_type_of(entry) == ENTRY_REQUEST or not isinstance(entry.new_values, dict):
        return {}
    fields = set(entry.changed_fields) if isinstance(entry.changed_fields, list) else set()
    if not fields:
        return {}
    return {key: value for key, value in entry.new_values.items() if key not in fields | _HIDDEN_CONTEXT}


async def department_names(db: AsyncSession) -> dict[int, str]:
    rows = (await db.execute(select(Department.id, Department.name))).all()
    return {row[0]: row[1] for row in rows}


def department_of(entry: AuditTrail, actor: Optional[User], departments: dict[int, str]) -> tuple[Optional[str], bool]:
    """``(department name, is_current)``: the one recorded at the time, else where the person works now."""
    if entry.department:
        return entry.department, False
    if actor is not None and actor.department is not None:
        name = departments.get(actor.department)
        return name, name is not None
    return None, False


def user_display_name(user: Optional[User]) -> Optional[str]:
    if user is None:
        return None
    return f"{user.first_name or ''} {user.last_name or ''}".strip() or user.username or None


def extra_fields(entry: AuditTrail, actor: Optional[User], departments: dict[int, str],
                 names: Optional[audit_names.Names] = None) -> dict[str, Any]:
    """Fields added to each audit record for the Audit Log page."""
    department, is_current = department_of(entry, actor, departments)
    names = names or audit_names.Names()
    context = context_of(entry)
    return {
        "entry_type": entry_type_of(entry),
        "user_name": user_display_name(actor) or ("System" if not entry.user_id else None),
        "department": department,
        "department_is_current": is_current,
        "role": entry.role,
        "record_id": entry.record_id,
        "fab_id": entry.fab_id,
        "changes": changes_of(entry, names),
        "context": context,
        "context_text": {key: text for key, value in context.items()
                         if (text := names.text(key, value, entry.activity_table_name)) is not None},
    }


async def can_view_audit_log(db: AsyncSession, user: Optional[User]) -> bool:
    """Super admins, and anyone whose role has Read on Audit Log."""
    if user is None:
        return False
    if getattr(user, "is_super_admin", False):
        return True
    role_ids = set((await db.execute(select(UserRole.role_id).where(UserRole.user_id == user.id))).scalars().all())
    if getattr(user, "role_id", None) is not None:
        role_ids.add(user.role_id)
    if not role_ids:
        return False
    granted = (await db.execute(
        select(Permission.id)
        .join(RolePermission, RolePermission.permission_id == Permission.id)
        .join(ActionMenu, ActionMenu.id == RolePermission.action_menu_id)
        .where(
            RolePermission.role_id.in_(role_ids),
            ActionMenu.code == AUDIT_LOG_PERMISSION,
            Permission.can_read.is_(True),
        )
        .limit(1)
    )).first()
    return granted is not None


async def filter_options(db: AsyncSession) -> dict[str, list]:
    """Values for the Audit Log filter dropdowns."""
    is_change = AuditTrail.response_status_code.is_(None)
    operations = (await db.execute(
        select(AuditTrail.operation).where(is_change, AuditTrail.operation.isnot(None)).distinct()
    )).scalars().all()
    tables = (await db.execute(
        select(AuditTrail.activity_table_name).where(is_change, AuditTrail.activity_table_name.isnot(None)).distinct()
    )).scalars().all()
    recorded = (await db.execute(
        select(AuditTrail.department).where(AuditTrail.department.isnot(None)).distinct()
    )).scalars().all()
    current = (await db.execute(select(Department.name))).scalars().all()
    departments = sorted({name for name in [*recorded, *current] if name}, key=str.lower)
    return {
        "operations": sorted(operations, key=str.lower),
        "tables": sorted(tables, key=str.lower),
        "departments": departments,
        "sortable": list(SORTABLE_COLUMNS),
    }


# ── CSV export ───────────────────────────────────────────────────────────────

def _csv_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    text = str(value)
    # Stop a spreadsheet from running a cell that starts like a formula.
    if text[:1] in ("=", "+", "-", "@") and not _is_number(text):
        return "'" + text
    return text


def _is_number(text: str) -> bool:
    try:
        float(text)
        return True
    except ValueError:
        return False


def _csv_line(values: Iterable[Any]) -> str:
    buffer = io.StringIO()
    csv.writer(buffer).writerow([_csv_cell(value) for value in values])
    return buffer.getvalue()


def _change_text(value: Any) -> str:
    if value is None or value == "":
        return "(empty)"
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, list):
        return ", ".join(_change_text(item) for item in value)
    return str(value)


def changes_text(entry: AuditTrail, names: Optional[audit_names.Names] = None) -> str:
    """"total_sqft: 40.0 -> 55.5; notes: (empty) -> Rush" for the Changes column."""
    return "; ".join(
        f"{change['field']}: {_change_text(change.get('old_text', change['old']))}"
        f" -> {_change_text(change.get('new_text', change['new']))}"
        for change in changes_of(entry, names)
    )


def csv_line_for(entry: AuditTrail, actor: Optional[User], departments: dict[int, str],
                 names: Optional[audit_names.Names] = None) -> str:
    """One CSV line per audit entry, in the column order of ``CSV_HEADER``."""
    department, _ = department_of(entry, actor, departments)
    created = to_app_tz(entry.created_at)
    return _csv_line([
        created.strftime("%Y-%m-%d %H:%M:%S") if created else "",
        user_display_name(actor) or ("System" if not entry.user_id else f"User {entry.user_id}"),
        department,
        entry.role,
        entry.operation,
        entry.activity_table_name or entry.resource_type,
        entry.record_id,
        entry.fab_id,
        entry.activity_message,
        changes_text(entry, names),
    ])


async def stream_csv(db: AsyncSession, query, batch_size: int = CSV_BATCH_SIZE) -> AsyncIterator[str]:
    """Every row of *query* (already filtered and sorted) as CSV text, read in batches."""
    yield "\ufeff" + _csv_line(CSV_HEADER)  # BOM so Excel reads accents correctly
    departments = await department_names(db)
    # Rows written while the export runs would shift the pages; stop at what exists now.
    newest_id = (await db.execute(select(func.max(AuditTrail.id)))).scalar()
    if newest_id is None:
        return
    query = query.where(AuditTrail.id <= newest_id)
    offset = 0
    while True:
        entries = (await db.execute(query.offset(offset).limit(batch_size))).scalars().all()
        if not entries:
            return
        actor_ids = {entry.user_id for entry in entries if entry.user_id}
        actors: dict[int, User] = {}
        if actor_ids:
            users = (await db.execute(select(User).where(User.id.in_(actor_ids)))).scalars().all()
            actors = {user.id: user for user in users}
        names = await audit_names.load(db, entries)
        yield "".join(csv_line_for(entry, actors.get(entry.user_id), departments, names) for entry in entries)
        if len(entries) < batch_size:
            return
        offset += batch_size
