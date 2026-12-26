"""Endpoints of the customizable reports (SOW M7). See the package docstring for the switch.

Read on "Custom Reports" opens and exports the reports shared with the user's roles.
Write also builds, saves, shares and deletes the user's own reports.
"""
from typing import Iterable, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.custom_reports import custom_reports_enabled
from src.app.custom_reports import service
from src.app.custom_reports.catalog import CHOICE
from src.app.custom_reports.data_sets import DATA_SETS
from src.app.custom_reports.models import SavedReport
from src.app.custom_reports.service import ReportDefinition, ReportSort
from src.app.custom_reports.templates import TEMPLATES
from src.app.database import get_db
from src.app.database.role import Role
from src.app.database.user import User
from src.app.database.user_role import UserRole
from src.app.middleware.jwt_auth import get_current_user
from src.app.utils.csv_export import csv_response, ensure_within_export_limit, stream_csv
from src.app.utils.helpers import app_now, error_response, success_response
from src.app.utils.permissions import PermissionChecker

PERMISSION = "custom_reports"
MAX_REPORTS_PER_USER = 100


def _when_enabled() -> None:
    if not custom_reports_enabled():
        raise error_response("Not Found", 404)


router = APIRouter(prefix="/custom-reports", tags=["Custom Reports"])
#: Everything but the status endpoint: answers 404 while the feature is off, before any
#: permission check or query.
feature = APIRouter(dependencies=[Depends(_when_enabled)])

can_read = PermissionChecker(PERMISSION, "read")
can_write = PermissionChecker(PERMISSION, "create")


async def _allowed(db: AsyncSession, user: User, resource: str, action: str) -> bool:
    try:
        await PermissionChecker(resource, action)(db=db, current_user=user)
    except HTTPException as refused:
        if refused.status_code == 403:
            return False
        raise
    return True


async def _access(db: AsyncSession, user: User, rules: Iterable[str]) -> set[str]:
    """The money columns the user may see, and which of ``rules`` ("menu:action") they hold."""
    held: dict[str, bool] = {}

    async def holds(rule: str) -> bool:
        if rule not in held:
            held[rule] = await _allowed(db, user, *rule.split(":"))
        return held[rule]

    access = set()
    for name, money_rules in service.MONEY_ACCESS.items():
        for resource, action in money_rules:
            if await holds(f"{resource}:{action}"):
                access.add(name)
                break
    for rule in rules:
        await holds(rule)
    return access | {rule for rule, allowed in held.items() if allowed}


async def _access_to(db: AsyncSession, user: User, definition: ReportDefinition) -> set[str]:
    return await _access(db, user, service.data_set_for(definition.dataset).access)


async def _role_ids(db: AsyncSession, user: User) -> set[int]:
    ids = set((await db.execute(select(UserRole.role_id).where(UserRole.user_id == user.id))).scalars())
    if getattr(user, "role_id", None) is not None:
        ids.add(user.role_id)
    return ids


def _is_owner(report: SavedReport, user: User) -> bool:
    return report.owner_id == user.id


async def _visible_report(db: AsyncSession, user: User, report_id: int) -> SavedReport:
    """The report, when the user owns it, shares a role with it or is a super admin. Otherwise a
    404, so an id says nothing about reports that are not theirs."""
    report = await db.get(SavedReport, report_id)
    if report is not None and (
        _is_owner(report, user)
        or user.is_super_admin
        or set(report.shared_role_ids or []) & await _role_ids(db, user)
    ):
        return report
    raise error_response("Report not found", 404)


async def _editable_report(db: AsyncSession, user: User, report_id: int) -> SavedReport:
    report = await _visible_report(db, user, report_id)
    if not (_is_owner(report, user) or user.is_super_admin):
        raise error_response("Only the person who made this report can change it. Save a copy instead.", 403)
    return report


def _stored_definition(report: SavedReport) -> ReportDefinition:
    try:
        return ReportDefinition.model_validate(report.definition)
    except ValidationError:
        raise error_response("This report can't be read any more. Build it again.", 422)


def _value_labels(definition: dict) -> dict[str, dict[str, str]]:
    """The text people know for the values its filters use ("sales_ct" -> "SCT"), by column."""
    data_set = DATA_SETS.get((definition or {}).get("dataset"))
    labels: dict[str, dict[str, str]] = {}
    filters = [
        *((definition or {}).get("filters") or []),
        *(item["where"] for item in (definition or {}).get("measures") or [] if item.get("where")),
    ]
    for item in filters:
        column = data_set.columns.get(item.get("column")) if data_set else None
        if column is not None and column.display and isinstance(item.get("value"), list):
            labels.setdefault(column.key, {}).update({value: column.display(value) for value in item["value"]})
    return labels


def _whole(definition: dict) -> dict:
    """The definition with every part it can have; reports saved earlier lack the newer ones."""
    try:
        return ReportDefinition.model_validate(definition).model_dump(mode="json")
    except ValidationError:
        return definition


def _report_dict(report: SavedReport, user: User, owner_name: Optional[str]) -> dict:
    mine = _is_owner(report, user)
    return {
        "id": report.id,
        "name": report.name,
        "description": report.description,
        "definition": _whole(report.definition),
        "value_labels": _value_labels(report.definition),
        "dataset_label": getattr(DATA_SETS.get((report.definition or {}).get("dataset")), "label", None),
        "shared_role_ids": report.shared_role_ids or [],
        "owner_name": owner_name,
        "is_mine": mine,
        "can_edit": mine or bool(user.is_super_admin),
        "updated_at": report.updated_at.isoformat() if report.updated_at else None,
    }


async def _owner_name(db: AsyncSession, owner_id: int) -> Optional[str]:
    owner = (await db.execute(select(User.first_name, User.last_name).where(User.id == owner_id))).first()
    return f"{owner[0] or ''} {owner[1] or ''}".strip() if owner else None


class ReportBody(BaseModel):
    name: str = Field(max_length=120)
    description: Optional[str] = Field(default=None, max_length=500)
    definition: ReportDefinition
    shared_role_ids: list[int] = Field(default_factory=list, max_length=100)

    @field_validator("name")
    @classmethod
    def _named(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Give the report a name")
        return value


class RunBody(BaseModel):
    """Either a saved report or, for someone building one, a definition that isn't saved."""

    report_id: Optional[int] = None
    definition: Optional[ReportDefinition] = None
    sort: Optional[ReportSort] = None

    @model_validator(mode="after")
    def _one_of_them(self):
        if (self.report_id is None) == (self.definition is None):
            raise ValueError("Send either report_id or definition")
        return self


async def _query_for(db: AsyncSession, user: User, body: RunBody) -> tuple[service.ReportQuery, str]:
    if body.report_id is not None:
        report = await _visible_report(db, user, body.report_id)
        definition, name = _stored_definition(report), report.name
        query = service.build_query(definition, await _access_to(db, user, definition), body.sort)
    else:
        if not await _allowed(db, user, PERMISSION, "create"):
            raise error_response("You can open shared reports but not build new ones", 403)
        access, name = await _access_to(db, user, body.definition), "custom-report"
        service.check_definition(body.definition, access)
        query = service.build_query(body.definition, access, body.sort)
    await service.prepare(db, query, user)
    return query, name


def _totals_line(query: service.ReportQuery, totals: dict) -> dict:
    """The totals as a last row, with "Total" in the first column that has no figure."""
    line = {column.key: totals.get(column.key) for column in query.columns}
    first = query.columns[0]
    if line[first.key] is None:
        line[first.key] = "Total"
        # The word is not a date, whatever the column holds.
        first.by = None
    return line


async def _check_roles(db: AsyncSession, role_ids: list[int]) -> list[int]:
    wanted = sorted(set(role_ids))
    if wanted:
        known = set((await db.execute(select(Role.id).where(Role.id.in_(wanted)))).scalars())
        if known != set(wanted):
            raise error_response("One of the chosen roles no longer exists", 400)
    return wanted


@router.get("/status")
async def get_status(_: User = Depends(get_current_user)):
    """Whether customizable reports are switched on. The web app hides them when they are not."""
    return success_response({"enabled": custom_reports_enabled()})


@feature.get("/catalog")
async def get_catalog(db: AsyncSession = Depends(get_db), user: User = Depends(can_read)):
    """The data sets, the columns this user may use and the roles a report can be shared with."""
    rules = [*(rule for item in DATA_SETS.values() for rule in item.access), *(rule for item in TEMPLATES for rule in item.access)]
    access = await _access(db, user, rules)
    writer = await _allowed(db, user, PERMISSION, "create")
    roles = (await db.execute(select(Role.id, Role.name).order_by(Role.name))).all() if writer else []
    return success_response({
        "can_build": writer,
        "operators": service.OPERATORS,
        "roles": [{"id": role_id, "name": name} for role_id, name in roles],
        "datasets": [
            {
                "key": data_set.key,
                "label": data_set.label,
                "description": data_set.description,
                "group": data_set.group,
                "default_filters": list(data_set.default_filters),
                "period_column": data_set.period,
                "default_columns": list(data_set.default_columns),
                "columns": [
                    {"key": column.key, "label": column.label, "type": column.type, "group": column.group, "link": column.link,
                     "adds_up": column.adds_up}
                    for column in data_set.columns.values()
                    if service.can_see(column, access)
                ],
            }
            for data_set in DATA_SETS.values()
            if service.can_open(data_set, access)
        ],
        "templates": [
            {
                "key": item.key, "report": item.report, "name": item.name, "description": item.description, "path": item.path,
                "definition": item.definition.model_dump(mode="json"),
            }
            for item in TEMPLATES
            if writer and item.usable(access)
        ],
    })


@feature.get("/datasets/{dataset}/columns/{column_key}/choices")
async def get_choices(
    dataset: str, column_key: str, db: AsyncSession = Depends(get_db), user: User = Depends(can_write)
):
    data_set = service.data_set_for(dataset)
    if not service.can_open(data_set, await _access(db, user, data_set.access)):
        raise error_response(f"You don't have access to {data_set.label}", 403)
    column = service.column_for(data_set, column_key)
    if column.type != CHOICE:
        raise error_response(f"{column.label} has no list of values", 400)
    return success_response(await service.column_choices(db, data_set, column, user))


@feature.post("/run")
async def run_report(
    body: RunBody,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(can_read),
):
    """One page of a report's rows."""
    query, _ = await _query_for(db, user, body)
    total = await service.count_rows(db, query)
    rows = await service.fetch_rows(db, query, (page - 1) * page_size, page_size) if total else []
    return success_response({
        "columns": [
            {"key": column.key, "label": column.label, "type": column.type, "link": column.link, "by": column.by}
            for column in query.columns
        ],
        "totals": await service.fetch_totals(db, query) if total else None,
        "hidden_columns": query.hidden,
        "rows": rows,
        "total": total,
        "page": page,
        "page_size": page_size,
    })


@feature.post("/export")
async def export_report(body: RunBody, db: AsyncSession = Depends(get_db), user: User = Depends(can_read)):
    """Every row of a report as CSV, in the order shown."""
    query, name = await _query_for(db, user, body)
    total = await service.count_rows(db, query)
    ensure_within_export_limit(total)
    columns = [(column.label, lambda row, column=column: service.export_value(column, row[column.key])) for column in query.columns]
    totals = await service.fetch_totals(db, query) if total else None

    async def batches():
        async for rows in service.row_batches(db, query, total):
            yield rows
        if totals:
            yield [_totals_line(query, totals)]

    lines = stream_csv(columns, batches())
    headers = dict(csv_response(name, lines, row_count=total).headers)
    # Sent whole, not streamed: the request logger replays a POST's body, and a streamed
    # answer stops after its first part when that happens.
    return Response("".join([part async for part in lines]), headers=headers)


@feature.get("/reports")
async def list_reports(db: AsyncSession = Depends(get_db), user: User = Depends(can_read)):
    """The user's own reports and the ones shared with their roles."""
    roles = await _role_ids(db, user)
    records = (
        await db.execute(
            select(SavedReport, User.first_name, User.last_name)
            .join(User, User.id == SavedReport.owner_id, isouter=True)
            .order_by(SavedReport.name, SavedReport.id)
        )
    ).all()
    return success_response([
        _report_dict(report, user, f"{first or ''} {last or ''}".strip() or None)
        for report, first, last in records
        if _is_owner(report, user) or set(report.shared_role_ids or []) & roles
        or (user.is_super_admin and report.shared_role_ids)
    ])


@feature.get("/reports/{report_id}")
async def get_report(report_id: int, db: AsyncSession = Depends(get_db), user: User = Depends(can_read)):
    report = await _visible_report(db, user, report_id)
    return success_response(_report_dict(report, user, await _owner_name(db, report.owner_id)))


@feature.post("/reports", status_code=201)
async def create_report(body: ReportBody, db: AsyncSession = Depends(get_db), user: User = Depends(can_write)):
    service.check_definition(body.definition, await _access_to(db, user, body.definition))
    role_ids = await _check_roles(db, body.shared_role_ids)
    owned = (await db.execute(select(SavedReport.id).where(SavedReport.owner_id == user.id))).scalars().all()
    if len(owned) >= MAX_REPORTS_PER_USER:
        raise error_response(f"You have {MAX_REPORTS_PER_USER} saved reports. Delete one to save another.", 400)
    report = SavedReport(
        owner_id=user.id,
        name=body.name,
        description=(body.description or "").strip() or None,
        definition=body.definition.model_dump(mode="json"),
        shared_role_ids=role_ids,
    )
    db.add(report)
    await db.commit()
    await db.refresh(report)
    return success_response(_report_dict(report, user, await _owner_name(db, report.owner_id)), "Report saved")


@feature.put("/reports/{report_id}")
async def update_report(
    report_id: int, body: ReportBody, db: AsyncSession = Depends(get_db), user: User = Depends(can_write)
):
    report = await _editable_report(db, user, report_id)
    service.check_definition(body.definition, await _access_to(db, user, body.definition))
    report.shared_role_ids = await _check_roles(db, body.shared_role_ids)
    report.name = body.name
    report.description = (body.description or "").strip() or None
    report.definition = body.definition.model_dump(mode="json")
    report.updated_at = app_now()
    await db.commit()
    await db.refresh(report)
    return success_response(_report_dict(report, user, await _owner_name(db, report.owner_id)), "Report saved")


@feature.delete("/reports/{report_id}")
async def delete_report(report_id: int, db: AsyncSession = Depends(get_db), user: User = Depends(can_write)):
    report = await _editable_report(db, user, report_id)
    await db.delete(report)
    await db.commit()
    return success_response({"id": report_id}, "Report deleted")


router.include_router(feature)
