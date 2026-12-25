"""Names for the "All FAB information" view of a FAB's details.

A FAB stores who created it, who last changed it, and (for an AG REDO) which
department and employee the redo is charged to, as ids only. The details
response gains the matching names so the read-only view can show them:

    created_by_name, updated_by_name, redo_requested_by_name, redo_department_name

The ids stay in the response unchanged; a name is ``None`` when the id is empty
or no longer exists. A failed lookup never breaks the FAB details.
"""
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.database.department import Department
from src.app.database.user import User

logger = logging.getLogger(__name__)

# name field -> the id field of the FAB it is looked up from
USER_NAME_FIELDS = {
    "created_by_name": "created_by",
    "updated_by_name": "updated_by",
    "redo_requested_by_name": "redo_requested_by",
}
DEPARTMENT_NAME_FIELDS = {"redo_department_name": "redo_department"}
NAME_FIELDS = (*USER_NAME_FIELDS, *DEPARTMENT_NAME_FIELDS)


def _as_id(value: Any) -> int | None:
    try:
        return int(value) if value is not None and value != "" else None
    except (TypeError, ValueError):
        return None


def _person_name(first_name: str | None, last_name: str | None, username: str | None) -> str | None:
    return f"{first_name or ''} {last_name or ''}".strip() or username or None


async def add_display_names(db: AsyncSession, fab_dict: dict[str, Any]) -> None:
    """Add the name fields to *fab_dict* (the FAB details payload) in place."""
    for field in NAME_FIELDS:
        fab_dict.setdefault(field, None)
    if not isinstance(db, AsyncSession):
        return

    user_ids = {uid for uid in (_as_id(fab_dict.get(source)) for source in USER_NAME_FIELDS.values()) if uid}
    department_ids = {
        did for did in (_as_id(fab_dict.get(source)) for source in DEPARTMENT_NAME_FIELDS.values()) if did
    }
    try:
        async with db.begin_nested():
            users: dict[int, str | None] = {}
            if user_ids:
                rows = await db.execute(
                    select(User.id, User.first_name, User.last_name, User.username).where(User.id.in_(user_ids))
                )
                users = {row[0]: _person_name(row[1], row[2], row[3]) for row in rows.all()}
            departments: dict[int, str] = {}
            if department_ids:
                rows = await db.execute(select(Department.id, Department.name).where(Department.id.in_(department_ids)))
                departments = {row[0]: row[1] for row in rows.all()}
    except Exception:  # noqa: BLE001 - names are a nicety; the FAB details must still load
        logger.exception("Could not look up the names for FAB %s", fab_dict.get("id"))
        return

    for field, source in USER_NAME_FIELDS.items():
        fab_dict[field] = users.get(_as_id(fab_dict.get(source)))
    for field, source in DEPARTMENT_NAME_FIELDS.items():
        fab_dict[field] = departments.get(_as_id(fab_dict.get(source)))
