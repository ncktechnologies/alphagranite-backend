from datetime import datetime
from typing import Optional
from sqlalchemy.future import select
from sqlalchemy.ext.asyncio import AsyncSession
from fastapi import APIRouter, Depends, HTTPException

from src.app.service import audit
from src.app.service.stage_guard import assert_no_running_timers_for_stage_move
from src.app.database import get_db
from src.app.database.user import User
from src.app.database.fab import Fab
from src.app.interface.generated_schemas import Revision
from src.app.database.status import Status
from src.app.interface.business_schemas import (
    RevisionCreate,
    RevisionUpdate,
    RevisionResponse,
)
from src.app.middleware.jwt_auth import get_current_user
from src.app.interface.response_wrappers import SuccessResponse
from src.app.utils.helpers import error_response, success_response, app_now
from src.app.service.notifications import notify_fab_event
from src.app.utils.timer_guards import assert_no_running_timer_for_reassignment

router = APIRouter()


@router.post("/revisions", response_model=SuccessResponse[RevisionResponse], status_code=201)
async def create_revision(
    revision_data: RevisionCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Create a revision for a fab"""

    try:
        # Check if fab exists
        fab_result = await db.execute(select(Fab).where(Fab.id == revision_data.fab_id))
        fab = fab_result.scalar_one_or_none()
        if not fab:
            raise error_response("Fab not found", 404)

        # Check if requesting user exists
        requester_result = await db.execute(select(User).where(User.id == revision_data.requested_by))
        if not requester_result.scalar_one_or_none():
            raise error_response("Requesting user not found", 404)

        # What the requester asks for is the revision's reason; revision_notes is the revisor's
        # reply. The Sales CT screen used to send its note as revision_notes and no reason.
        reason, notes = revision_data.revision_reason, revision_data.revision_notes
        if "revision_reason" not in revision_data.model_fields_set and (notes or "").strip():
            reason, notes = notes, None

        # Create revision
        revision = Revision(
            fab_id=revision_data.fab_id,
            revision_type=revision_data.revision_type,
            revision_reason=reason,
            requested_by=revision_data.requested_by,
            assigned_to=revision_data.assigned_to,
            scheduled_start_date=revision_data.scheduled_start_date,
            scheduled_end_date=revision_data.scheduled_end_date,
            revision_notes=notes,
            status_id=1,
            created_at=app_now()
        )

        changes = audit.ChangeLog(db, current_user, fab_id=fab.id).watch(fab)
        # Update fab stage
        await assert_no_running_timers_for_stage_move(db, fab, "revision")
        fab.current_stage = "revision"
        fab.updated_at = app_now()
        fab.updated_by = current_user.id

        db.add(revision)
        changes.created(revision, "revision_create", f"Revision requested for FAB {fab.id}")
        await changes.save()
        await db.commit()
        await db.refresh(revision)

        return success_response(
            RevisionResponse(
                id=revision.id,
                fab_id=revision.fab_id,
                revision_type=revision.revision_type,
                revision_reason=revision.revision_reason,
                requested_by=revision.requested_by,
                assigned_to=revision.assigned_to,
                scheduled_start_date=revision.scheduled_start_date,
                scheduled_end_date=revision.scheduled_end_date,
                actual_start_date=revision.actual_start_date,
                actual_end_date=revision.actual_end_date,
                revision_notes=revision.revision_notes,
                is_completed=revision.is_completed,
                status_id=revision.status_id,
                created_at=revision.created_at,
                updated_at=revision.updated_at,
                updated_by=revision.updated_by
            ),
            "Revision created successfully"
        )
    except HTTPException:
        await db.rollback()
        raise


@router.put("/revisions/{revision_id}", response_model=SuccessResponse[RevisionResponse])
async def update_revision(
    revision_id: int,
    update_data: RevisionUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Update a revision"""
    
    result = await db.execute(select(Revision).where(Revision.id == revision_id))
    revision = result.scalar_one_or_none()
    
    if not revision:
        raise error_response("Revision not found", 404)
    changes = audit.ChangeLog(db, current_user, fab_id=revision.fab_id).watch(
        revision,
        "revision_complete" if update_data.is_completed else "revision_update",
        f"Revision completed for FAB {revision.fab_id}" if update_data.is_completed
        else f"Revision changed for FAB {revision.fab_id}",
    )
    
    # Update fields
    update_dict = update_data.model_dump(exclude_unset=True)
    # The type is chosen by whoever requested the revision; the revisor saving their
    # work must not change it (the old client sent another revision's type here).
    if (getattr(revision, "revision_type", None) or "").strip():
        update_dict.pop("revision_type", None)

    # Revision work is timed with drafting sessions.
    if update_dict.get("assigned_to") is not None and update_dict["assigned_to"] != revision.assigned_to:
        await assert_no_running_timer_for_reassignment(
            db, [revision.fab_id], ["drafting"], new_assignee_id=update_dict["assigned_to"],
            labels={"drafting": "Revision"},
        )

    for key, value in update_dict.items():
        setattr(revision, key, value)
    if update_data.is_completed and revision.actual_end_date is None:
        # When CAD submitted the revision; SCT dates and orders returning FABs by this.
        revision.actual_end_date = app_now()
    
    revision.updated_at = app_now()
    revision.updated_by = current_user.id
    
    # If revision is completed, update fab stage to sales_ct
    if update_data.is_completed:
        fab_result = await db.execute(select(Fab).where(Fab.id == revision.fab_id))
        fab = fab_result.scalar_one_or_none()
        changes.watch(fab)
        
        if fab:
            await assert_no_running_timers_for_stage_move(db, fab, "sales_ct")
            fab.current_stage = "sales_ct"
            fab.next_stage = "cut_list"
            fab.updated_at = app_now()
            fab.updated_by = current_user.id
    
    await changes.save()
    await db.commit()
    await db.refresh(revision)

    if update_data.is_completed:
        await notify_fab_event(revision.fab_id, "sales_revision_completed", current_user.id)
    
    return success_response(
        RevisionResponse(
            id=revision.id,
            fab_id=revision.fab_id,
            revision_type=revision.revision_type,
            revision_reason=revision.revision_reason,
            requested_by=revision.requested_by,
            assigned_to=revision.assigned_to,
            scheduled_start_date=revision.scheduled_start_date,
            scheduled_end_date=revision.scheduled_end_date,
            actual_start_date=revision.actual_start_date,
            actual_end_date=revision.actual_end_date,
            revision_notes=revision.revision_notes,
            is_completed=revision.is_completed,
            status_id=revision.status_id,
            created_at=revision.created_at,
            updated_at=revision.updated_at,
            updated_by=revision.updated_by
        ),
        "Revision updated successfully"
    )


@router.get("/revisions/fab/{fab_id}", response_model=SuccessResponse[list[RevisionResponse]])
async def get_revisions_by_fab(
    fab_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get all revisions for a fab"""
    
    result = await db.execute(
        select(Revision)
        .where(Revision.fab_id == fab_id)
        .order_by(Revision.created_at.desc(), Revision.id.desc())  # newest first
    )
    revisions = result.scalars().all()
    
    if not revisions:
        return success_response([], "No revisions found for this fab")
    
    response_data = [
        RevisionResponse(
            id=revision.id,
            fab_id=revision.fab_id,
            revision_type=revision.revision_type,
            revision_reason=revision.revision_reason,
            requested_by=revision.requested_by,
            assigned_to=revision.assigned_to,
            scheduled_start_date=revision.scheduled_start_date,
            scheduled_end_date=revision.scheduled_end_date,
            actual_start_date=revision.actual_start_date,
            actual_end_date=revision.actual_end_date,
            revision_notes=revision.revision_notes,
            is_completed=revision.is_completed,
            status_id=revision.status_id,
            created_at=revision.created_at,
            updated_at=revision.updated_at,
            updated_by=revision.updated_by
        )
        for revision in revisions
    ]
    
    return success_response(response_data, "Revisions retrieved successfully")
