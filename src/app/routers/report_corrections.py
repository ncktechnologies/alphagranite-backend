"""Correct a revision's type or reason straight from the Revision Analysis report.

A revision request records who caused it (its type: CAD, Client, Sales or Template for a
Sales CT revision; Final Programming, CNC Programming or Material Issue for a shop revision)
and why (its reason). When either was entered wrongly the report is wrong too, so people
with Write access to the report can fix the record here. Every correction is written to the
audit trail with the old and new values and who made it.

The permission and audit helpers are shared with the AG Redo report's edit endpoint.
"""
from __future__ import annotations

import re
from typing import Any, Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.database import get_db
from src.app.database.action_menu import ActionMenu
from src.app.database.audit_trail import AuditTrail
from src.app.database.permission import Permission
from src.app.database.role_permission import RolePermission
from src.app.database.user import User
from src.app.database.user_role import UserRole
from src.app.interface.generated_schemas import Revision, SalesCT, ShopRevision
from src.app.interface.response_wrappers import SuccessResponse, success_response
from src.app.middleware.jwt_auth import get_current_user
from src.app.service import audit
from src.app.utils.helpers import app_now, error_response

router = APIRouter()

# Menu keys of the two reports, as the role editor and the web's permission lookup know them.
REDOS_REPORT_MENU = "redos"
REVISION_REPORT_MENU = "revision_analysis"

# The choices offered where a revision is first requested (stored value -> label).
SALES_CT_REVISION_TYPES: dict[str, str] = {
    "cad": "CAD",
    "client": "Client",
    "sales": "Sales",
    "template": "Template",
}
SHOP_REVISION_TYPES: tuple[str, ...] = ("Final Programming", "CNC Programming", "Material Issue")

MAX_REASON_LENGTH = 2000
REPORT_CORRECTION_OPERATION = "report_correction"


def _menu_key(value: Optional[str]) -> str:
    """'Revision Analysis' and 'revision_analysis' are the same menu."""
    return re.sub(r"[^a-z0-9]+", "_", (value or "").strip().lower()).strip("_")


async def user_can_write_report(db: AsyncSession, user: Any, menu_key: str) -> bool:
    """True when one of the user's roles has Write on the report's menu (super admins always do).

    The menu is matched by code or by name, the same way the web decides whether to show
    the Edit action. Write is stored as can_create; can_update counts as well.
    """
    if getattr(user, "is_super_admin", False):
        return True

    role_ids = {row[0] for row in (await db.execute(select(UserRole.role_id).where(UserRole.user_id == user.id))).all()}
    direct_role_id = getattr(user, "role_id", None)
    if direct_role_id is not None:
        role_ids.add(direct_role_id)
    if not role_ids:
        return False

    wanted = _menu_key(menu_key)
    menus = (await db.execute(select(ActionMenu.id, ActionMenu.code, ActionMenu.name))).all()
    menu_ids = [row[0] for row in menus if wanted in {_menu_key(row[1]), _menu_key(row[2])}]
    if not menu_ids:
        return False

    grants = (
        await db.execute(
            select(Permission.can_create, Permission.can_update)
            .join(RolePermission, RolePermission.permission_id == Permission.id)
            .where(RolePermission.role_id.in_(role_ids), RolePermission.action_menu_id.in_(menu_ids))
        )
    ).all()
    return any(can_create or can_update for can_create, can_update in grants)


def require_report_write(menu_key: str, report_name: str):
    """Dependency: 403 unless the signed-in user has Write access to the report."""

    async def dependency(
        db: AsyncSession = Depends(get_db),
        current_user: User = Depends(get_current_user),
    ) -> User:
        if not await user_can_write_report(db, current_user, menu_key):
            raise error_response(
                f"You don't have permission to edit the {report_name} report. "
                "Ask an administrator for Write access to it.",
                403,
            )
        return current_user

    return dependency


async def record_report_correction(
    db: AsyncSession,
    *,
    user: User,
    resource_type: str,
    table_name: str,
    record_id: int,
    message: str,
    old_values: dict[str, Any],
    new_values: dict[str, Any],
    changed_fields: list[str],
    fab_id: Optional[int] = None,
) -> None:
    """Queue an audit row for a correction made from a report; the caller commits."""
    actor = await audit.actor_or_unknown(db, user)
    db.add(AuditTrail(
        activity_message=message,
        operation=REPORT_CORRECTION_OPERATION,
        user_id=actor.user_id,
        department=actor.department,
        role=actor.role,
        fab_id=fab_id,
        resource_type=resource_type,
        activity_table_name=table_name,
        record_id=record_id,
        changed_fields=changed_fields,
        old_values=old_values,
        new_values=new_values,
        created_at=app_now(),
    ))


def _clean(value: Optional[str]) -> str:
    return (value or "").strip()


def _reason_or_422(value: str, what: str) -> str:
    reason = value.strip()
    if not reason:
        raise error_response(f"Enter the {what}.", 422)
    if len(reason) > MAX_REASON_LENGTH:
        raise error_response(f"The {what} can be at most {MAX_REASON_LENGTH} characters.", 422)
    return reason


class RevisionCorrectionRequest(BaseModel):
    revision_type: Optional[str] = None
    revision_reason: Optional[str] = None


class ShopRevisionCorrectionRequest(BaseModel):
    shop_revision_type: Optional[str] = None
    revision_note: Optional[str] = None


@router.patch("/reports/owner/revision-report/revisions/{revision_id}", response_model=SuccessResponse[dict])
async def correct_revision(
    revision_id: int,
    patch: RevisionCorrectionRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_report_write(REVISION_REPORT_MENU, "Revision Analysis")),
):
    """Correct the type (who caused it) and/or the reason of a Sales CT revision."""
    if patch.revision_type is None and patch.revision_reason is None:
        raise error_response("Choose a revision type or enter a reason to correct.", 422)

    new_type: Optional[str] = None
    if patch.revision_type is not None:
        new_type = patch.revision_type.strip().lower()
        if new_type not in SALES_CT_REVISION_TYPES:
            raise error_response(
                f"Choose one of these revision types: {', '.join(SALES_CT_REVISION_TYPES.values())}.", 422
            )
    new_reason = _reason_or_422(patch.revision_reason, "reason") if patch.revision_reason is not None else None

    revision = (await db.execute(select(Revision).where(Revision.id == revision_id))).scalar_one_or_none()
    if revision is None:
        raise error_response("Revision not found", 404)

    old_values: dict[str, Any] = {}
    new_values: dict[str, Any] = {}

    old_type = revision.revision_type
    if new_type is not None and new_type != _clean(old_type).lower():
        old_values["revision_type"] = old_type
        new_values["revision_type"] = new_type
        revision.revision_type = new_type
        await _sync_revision_queue_type(db, revision, old_type, new_type)

    if new_reason is not None:
        # A request made on the old Sales CT screen keeps its text in the notes until the
        # revisor replies, and the report shows that text as the reason. Correct it there.
        reason_is_in_notes = (
            not _clean(revision.revision_reason) and bool(_clean(revision.revision_notes)) and not revision.is_completed
        )
        shown_reason = revision.revision_notes if reason_is_in_notes else revision.revision_reason
        if new_reason != _clean(shown_reason):
            old_values["revision_reason"] = shown_reason
            new_values["revision_reason"] = new_reason
            revision.revision_reason = new_reason
            if reason_is_in_notes:
                revision.revision_notes = None

    changed_fields = list(new_values)
    if changed_fields:
        revision.updated_at = app_now()
        revision.updated_by = current_user.id
        db.add(revision)
        await record_report_correction(
            db,
            user=current_user,
            fab_id=revision.fab_id,
            resource_type="revision",
            table_name=Revision.__tablename__,
            record_id=revision.id,
            message=(
                f"Revision {revision.id} on FAB {revision.fab_id} corrected from the Revision Analysis report "
                f"({_describe_changes(old_values, new_values)})"
            ),
            old_values=old_values,
            new_values=new_values,
            changed_fields=changed_fields,
        )
        await db.commit()

    current_type = _clean(revision.revision_type).lower()
    return success_response(
        {
            "revision_id": revision.id,
            "fab_id": revision.fab_id,
            "revision_type": current_type or None,
            "revision_type_label": SALES_CT_REVISION_TYPES.get(current_type, _clean(revision.revision_type) or "Unknown"),
            "revision_reason": revision.revision_reason,
            "revision_notes": revision.revision_notes,
            "changed_fields": changed_fields,
        },
        "Revision corrected" if changed_fields else "Nothing to change",
    )


async def _sync_revision_queue_type(db: AsyncSession, revision: Revision, old_type: Optional[str], new_type: str) -> None:
    """The revision queue shows the type of the FAB's latest request; keep it in step."""
    latest_id = (
        await db.execute(
            select(Revision.id)
            .where(Revision.fab_id == revision.fab_id)
            .order_by(Revision.created_at.desc(), Revision.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if latest_id != revision.id:
        return
    sales_ct = (await db.execute(select(SalesCT).where(SalesCT.fab_id == revision.fab_id))).scalar_one_or_none()
    if sales_ct is None or _clean(sales_ct.revision_type).lower() != _clean(old_type).lower():
        return
    sales_ct.revision_type = new_type
    db.add(sales_ct)


@router.patch("/reports/owner/revision-report/shop-revisions/{shop_revision_id}", response_model=SuccessResponse[dict])
async def correct_shop_revision(
    shop_revision_id: int,
    patch: ShopRevisionCorrectionRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_report_write(REVISION_REPORT_MENU, "Revision Analysis")),
):
    """Correct the type (which area caused it) and/or the note of a shop revision."""
    if patch.shop_revision_type is None and patch.revision_note is None:
        raise error_response("Choose a revision type or enter a reason to correct.", 422)

    new_type: Optional[str] = None
    if patch.shop_revision_type is not None:
        wanted = patch.shop_revision_type.strip().lower()
        new_type = next((option for option in SHOP_REVISION_TYPES if option.lower() == wanted), None)
        if new_type is None:
            raise error_response(f"Choose one of these revision types: {', '.join(SHOP_REVISION_TYPES)}.", 422)
    new_note = _reason_or_422(patch.revision_note, "reason") if patch.revision_note is not None else None

    shop_revision = (
        await db.execute(select(ShopRevision).where(ShopRevision.id == shop_revision_id))
    ).scalar_one_or_none()
    if shop_revision is None:
        raise error_response("Shop revision not found", 404)

    old_values: dict[str, Any] = {}
    new_values: dict[str, Any] = {}

    if new_type is not None and new_type != _clean(shop_revision.shop_revision_type):
        old_values["shop_revision_type"] = shop_revision.shop_revision_type
        new_values["shop_revision_type"] = new_type
        shop_revision.shop_revision_type = new_type

    if new_note is not None and new_note != _clean(shop_revision.revision_note):
        old_values["revision_note"] = shop_revision.revision_note
        new_values["revision_note"] = new_note
        shop_revision.revision_note = new_note

    changed_fields = list(new_values)
    if changed_fields:
        shop_revision.updated_at = app_now()
        shop_revision.updated_by = current_user.id
        db.add(shop_revision)
        await record_report_correction(
            db,
            user=current_user,
            fab_id=shop_revision.fab_id,
            resource_type="shop_revision",
            table_name=ShopRevision.__tablename__,
            record_id=shop_revision.id,
            message=(
                f"Shop revision {shop_revision.id} on FAB {shop_revision.fab_id} corrected from the "
                f"Revision Analysis report ({_describe_changes(old_values, new_values)})"
            ),
            old_values=old_values,
            new_values=new_values,
            changed_fields=changed_fields,
        )
        await db.commit()

    return success_response(
        {
            "shop_revision_id": shop_revision.id,
            "fab_id": shop_revision.fab_id,
            "shop_revision_type": shop_revision.shop_revision_type,
            "revision_note": shop_revision.revision_note,
            "revision_feedback": shop_revision.revision_feedback,
            "changed_fields": changed_fields,
        },
        "Shop revision corrected" if changed_fields else "Nothing to change",
    )


def _describe_changes(old_values: dict[str, Any], new_values: dict[str, Any]) -> str:
    """'revision_type: cad -> client; revision_reason: A -> B' for the audit message."""
    return "; ".join(
        f"{field}: {old_values.get(field) if old_values.get(field) not in (None, '') else 'not set'} -> "
        f"{new_values[field] if new_values[field] not in (None, '') else 'not set'}"
        for field in new_values
    )
