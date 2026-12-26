"""Readable text for the values saved in audit entries.

Entries keep what the database holds (``drafter_id: 12``, ``status_id: 3``,
``total_work_seconds: 4800``). ``load`` reads the names behind a page of entries in a
few queries, and ``Names.text`` turns one value into what staff know it as: "Cara Cad",
"Completed", "1 h 20 min". It returns ``None`` for values that already read well.
"""
from collections import defaultdict
from typing import Any, Iterable, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.database.account import Account
from src.app.database.audit_trail import AuditTrail
from src.app.database.business_job import BusinessJob
from src.app.database.department import Department
from src.app.database.edge import Edge
from src.app.database.file import File
from src.app.database.stone_color import StoneColor
from src.app.database.stone_thickness import StoneThickness
from src.app.database.stone_type import StoneType
from src.app.database.user import User
from src.app.database.work_station import WorkStation
from src.app.interface.generated_schemas import PlanningSection
from src.app.service import audit

_PERSON = "person"
_FILE = "file"
_LOOKUPS = {
    "account": Account.name,
    "job": BusinessJob.job_number,
    "department": Department.name,
    "stone_type": StoneType.name,
    "stone_color": StoneColor.name,
    "stone_thickness": StoneThickness.thickness,
    "edge": Edge.name,
    "workstation": WorkStation.name,
    "planning_section": PlanningSection.plan_name,
    _FILE: File.name,
}
_KIND_OF_FIELD = {
    **dict.fromkeys((
        "user_id", "drafter_id", "technician_id", "installer_id", "templater_id", "operator_id", "operator_ids",
        "sales_person_id", "timer_person_id", "assigned_to", "mentions",
        "extra_crew_1_id", "extra_crew_2_id", "extra_crew_3_id",
    ), _PERSON),
    "account_id": "account",
    "job_id": "job",
    "redo_department": "department",
    "stone_type_id": "stone_type",
    "stone_color_id": "stone_color",
    "stone_thickness_id": "stone_thickness",
    "edge_id": "edge",
    "workstation_id": "workstation",
    "planning_section_id": "planning_section",
    "file_ids": _FILE,
}
_NOT_FOUND = {_PERSON: "User {}", _FILE: "(deleted file)"}

# A FAB's or job's status is the shared status list; a work record's is open or completed.
_FAB_STATUS = {0: "On hold", 1: "Active", 2: "Inactive", 3: "Deleted", 4: "Pending", 5: "Suspended", 6: "Archived"}
_WORK_STATUS = {0: "On hold", 1: "Open", 2: "Completed", 3: "Completed"}
_TIMER_STATUS = {
    "drafting": "Running", "active": "Running", "running": "Running", "paused": "Paused", "on_hold": "Paused",
    "completed": "Stopped", "stopped": "Stopped",
}
_CODES = {
    "revision_type": {"cad": "CAD", "client": "Client", "sales": "Sales", "template": "Template"},
    "slab_smith_type": {"ag": "AG", "cust": "Customer", "slab_smith": "SlabSmith", "standard": "Standard"},
}
_STAGE_FIELDS = {"current_stage", "next_stage", "stage", "table_name"}
_SECONDS_FIELDS = {"total_work_seconds", "total_time_spent"}
_MINUTES_FIELDS = {"slabsmith_time_minutes", "wj_time_minutes"}
_YES_NO_FIELDS = {"is_redrafting_needed"}  # saved as 0 or 1


def duration_text(seconds: Optional[int]) -> Optional[str]:
    """``4800`` -> "1 h 20 min"."""
    if seconds is None or seconds < 0:
        return None
    minutes = int(round(seconds / 60))
    if minutes < 1:
        return "under a minute"
    hours, minutes = divmod(minutes, 60)
    if hours and minutes:
        return f"{hours} h {minutes} min"
    return f"{hours} h" if hours else f"{minutes} min"


def _own_field(field: str, table: Optional[str]) -> tuple[str, Optional[str]]:
    """``fab_status_id`` on a drafting entry is the ``status_id`` of its FAB."""
    if table != audit.FAB_TABLE and field.startswith("fab_") and field != "fab_id":
        return field[len("fab_"):], audit.FAB_TABLE
    return field, table


def _kind_of(field: str) -> Optional[str]:
    return _KIND_OF_FIELD.get(field) or (_PERSON if field.endswith("_by") else None)


def _ids_in(value: Any) -> list[int]:
    """The ids in a saved value: ``12``, ``[12, 13]`` or "12,13"."""
    if isinstance(value, bool) or value in (None, ""):
        return []
    parts = value if isinstance(value, list) else str(value).split(",")
    return [int(part) for part in (str(part).strip() for part in parts) if part.isdigit()]


class Names:
    def __init__(self, names: Optional[dict[str, dict[int, str]]] = None):
        self._names = names or {}

    def text(self, field: str, value: Any, table: Optional[str] = None) -> Optional[str]:
        if isinstance(value, bool) or value in (None, "", []):
            return None
        field, table = _own_field(field, table)
        kind = _kind_of(field)
        if kind:
            ids = _ids_in(value)
            known, missing = self._names.get(kind, {}), _NOT_FOUND.get(kind)
            texts = [known.get(id_) or (missing.format(id_) if missing else None) for id_ in ids]
            return ", ".join(texts) if texts and all(texts) else None
        if field == "fab_id":
            return f"FAB {value}"
        if field in _STAGE_FIELDS:
            return audit.stage_label(str(value))
        if field == "status_id" and isinstance(value, int):
            return (_FAB_STATUS if table in (audit.FAB_TABLE, audit.JOB_TABLE) else _WORK_STATUS).get(value)
        if field == "status":
            return _TIMER_STATUS.get(str(value))
        if field in _CODES:
            return _CODES[field].get(str(value).lower())
        if field in _SECONDS_FIELDS and isinstance(value, (int, float)):
            return duration_text(value) if value else "0 min"
        if field in _MINUTES_FIELDS and isinstance(value, (int, float)):
            return duration_text(value * 60) if value else "0 min"
        if field in _YES_NO_FIELDS:
            return "Yes" if value else "No"
        return None


def _values_in(entry: AuditTrail) -> Iterable[tuple[str, Any]]:
    for values in (entry.old_values, entry.new_values):
        if isinstance(values, dict):
            yield from values.items()


async def load(db: AsyncSession, entries: Iterable[AuditTrail]) -> Names:
    """The names behind the ids in *entries*: one query for each kind of id that occurs."""
    wanted: dict[str, set[int]] = defaultdict(set)
    for entry in entries:
        if entry.response_status_code is not None:
            continue  # the request log holds no changed values
        for field, value in _values_in(entry):
            kind = _kind_of(_own_field(field, entry.activity_table_name)[0])
            if kind:
                wanted[kind].update(_ids_in(value))

    names: dict[str, dict[int, str]] = {}
    for kind, ids in wanted.items():
        if not ids:
            continue
        if kind == _PERSON:
            rows = (await db.execute(
                select(User.id, User.first_name, User.last_name, User.username).where(User.id.in_(ids))
            )).all()
            names[kind] = {id_: f"{first or ''} {last or ''}".strip() or username for id_, first, last, username in rows}
        else:
            column = _LOOKUPS[kind]
            rows = (await db.execute(select(column.class_.id, column).where(column.class_.id.in_(ids)))).all()
            names[kind] = {id_: name for id_, name in rows if name}
    return Names(names)
