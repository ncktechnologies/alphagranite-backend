from datetime import datetime, date, timezone
from typing import Optional, List
from sqlalchemy.future import select
from sqlalchemy.ext.asyncio import AsyncSession
from fastapi import APIRouter, Depends, HTTPException, status, Body

from src.app.service.stage_guard import assert_no_running_timers_for_stage_move
from src.app.database import get_db
from src.app.database.user import User
from src.app.database.fab import Fab
from src.app.database.templating import Templating
from src.app.database.status import Status
from src.app.database.department import Department
from src.app.interface.business_schemas import (
    TemplatingScheduleCreate,
    TemplatingScheduleUpdate,
    TemplatingReviewChecklistUpdate,
    TemplatingCompleteRequest,
    TemplatingResponse,
    TemplatingReviewUpdate,
    TemplateReviewCompleteUpdate,
    TemplatingTechnicianUpdate,
)
from src.app.middleware.jwt_auth import get_current_user
from src.app.interface.response_wrappers import SuccessResponse
from src.app.utils.helpers import error_response, success_response, app_now, to_app_tz
from src.app.database.fab_notes import FabNotes
from src.app.service import audit

router = APIRouter()

def _to_date(dt: Optional[datetime]) -> Optional[date]:
    if isinstance(dt, datetime):
        return dt.date()
    if isinstance(dt, date):
        return dt
    return None

def _to_app_tz(dt: Optional[datetime]) -> Optional[datetime]:
    """Normalize to aware America/Chicago for DB writes; naive input is assumed Chicago time."""
    if not isinstance(dt, datetime):
        return dt
    return to_app_tz(dt)


def _mark_templating_incomplete(templating, user_id: int) -> None:
    """Undo a completion on the templating record (status back to scheduled, completed date cleared)."""
    templating.is_completed = False
    if templating.status_id == 2:
        templating.status_id = 1
    templating.actual_end_date = None
    templating.updated_at = app_now()
    templating.updated_by = user_id


def _templating_completion_stage(fab: Optional[Fab]) -> Optional[str]:
    """The stage completing templating moves *fab* to, or None if it stays put."""
    if not fab or fab.current_stage != "templating":
        return None
    from src.app.routers.fabs import get_next_stage

    return get_next_stage(
        fab.current_stage,
        drafting_needed=fab.drafting_needed,
        slab_smith_ag_needed=fab.slab_smith_ag_needed,
        slab_smith_cust_needed=fab.slab_smith_cust_needed,
    )


def _mark_templating_complete(templating, fab: Optional[Fab], user_id: int) -> None:
    timestamp = app_now()
    templating.is_completed = True
    templating.status_id = 2
    templating.actual_end_date = templating.actual_end_date or timestamp
    templating.updated_at = timestamp
    templating.updated_by = user_id

    if not fab:
        return

    fab.template_review_complete = True
    fab.template_completed_date = fab.template_completed_date or timestamp

    if fab.current_stage == "templating":
        from src.app.routers.fabs import get_next_stage

        next_stage = _templating_completion_stage(fab)
        if next_stage:
            fab.current_stage = next_stage
            fab.next_stage = get_next_stage(
                next_stage,
                drafting_needed=fab.drafting_needed,
                slab_smith_ag_needed=fab.slab_smith_ag_needed,
                slab_smith_cust_needed=fab.slab_smith_cust_needed,
            )

    fab.updated_at = timestamp
    fab.updated_by = user_id


# helper to keep Fab.total_sqft in sync with Templating
async def _sync_fab_total_sqft(db: AsyncSession, fab_id: int, total_sqft, user_id: int):
    if total_sqft is None:
        return
    fab_result = await db.execute(select(Fab).where(Fab.id == fab_id))
    fab = fab_result.scalar_one_or_none()
    if fab:
        # Convert to float if it's a string
        if isinstance(total_sqft, str):
            total_sqft = float(total_sqft) if total_sqft else None
        fab.total_sqft = total_sqft
        fab.updated_at = app_now()
        fab.updated_by = user_id


@router.post("/templating/schedule", response_model=SuccessResponse[TemplatingResponse], status_code=201)
async def schedule_templating(
    templating_data: TemplatingScheduleCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Schedule templating for a fab.
    Flow: Select Technician, Add scheduled date, Add Total sqft for draft, Add any drafting notes, Add due date
    """
    
    # Check if fab exists
    fab_result = await db.execute(select(Fab).where(Fab.id == templating_data.fab_id))
    fab = fab_result.scalar_one_or_none()
    if not fab:
        raise error_response("Fab not found", 404)
    
    # Check if technician exists
    tech_result = await db.execute(select(User).where(User.id == templating_data.technician_id))
    if not tech_result.scalar_one_or_none():
        raise error_response("Technician not found", 404)
    
    # Check if templating already exists for this fab
    existing_result = await db.execute(
        select(Templating).where(Templating.fab_id == templating_data.fab_id)
    )
    existing_templating = existing_result.scalar_one_or_none()

    # If templating exists and is already scheduled, return error
    if existing_templating and existing_templating.is_templating_schedule:
        raise error_response("Templating already scheduled for this fab", 400)
    changes = audit.ChangeLog(db, current_user, fab_id=fab.id).watch(fab).watch(
        existing_templating, "templating_reschedule", f"Templating scheduled again for FAB {fab.id}"
    )

    # Strip timezone info from datetime fields
    schedule_start = _to_date(templating_data.schedule_start_date)
    schedule_due = _to_app_tz(templating_data.schedule_due_date) if templating_data.schedule_due_date else None

    # If templating exists but was unscheduled, update it instead of creating new
    if existing_templating:
        # Re-schedule the existing templating
        existing_templating.is_templating_schedule = True
        existing_templating.technician_id = templating_data.technician_id  # NEW: Update technician
        existing_templating.schedule_start_date = schedule_start
        existing_templating.schedule_due_date = schedule_due
        existing_templating.total_sqft = templating_data.total_sqft
        existing_templating.notes = templating_data.notes
        existing_templating.review_checklist = templating_data.review_checklist
        existing_templating.rescheduled = True  # NEW: Mark as rescheduled
        existing_templating.reschedule_count = (existing_templating.reschedule_count or 0) + 1
        existing_templating.updated_at = app_now()
        existing_templating.updated_by = current_user.id
        templating = existing_templating
    else:
        # Create new templating schedule
        templating = Templating(
            fab_id=templating_data.fab_id,
            technician_id=templating_data.technician_id,
            schedule_start_date=schedule_start,
            schedule_due_date=schedule_due,
            total_sqft=templating_data.total_sqft,
            notes=templating_data.notes,
            review_checklist=templating_data.review_checklist,
            is_templating_schedule=True,
            rescheduled=False,  # NEW: First schedule is not a reschedule
            reschedule_count=0,
            status_id=1,
            created_at=app_now(),
            updated_at=None,
            updated_by=None
        )
        db.add(templating)
        changes.created(templating, "templating_schedule", f"Templating scheduled for FAB {fab.id}")
    
    # Update fab: move to templating stage and set next stage to pre_draft_review
    await assert_no_running_timers_for_stage_move(db, fab, "templating")
    fab.current_stage = "templating"
    fab.next_stage = "pre_draft_review"
    fab.updated_at = app_now()
    fab.updated_by = current_user.id
    
    # Update revenue if provided
    if templating_data.revenue is not None:
        fab.revenue = templating_data.revenue
    
    # After creating/updating templating, keep Fab in sync
    await _sync_fab_total_sqft(db, templating.fab_id, templating_data.total_sqft, current_user.id)
    await changes.save()
    await db.commit()
    await db.refresh(templating)
    
    # Fetch technician and status details for enriched response
    technician = await db.get(User, templating.technician_id)
    status = await db.get(Status, templating.status_id)
    
    # Build enriched response
    response_data = TemplatingResponse(
        id=templating.id,
        fab_id=templating.fab_id,
        technician_id=templating.technician_id,
        technician_name=f"{technician.first_name} {technician.last_name}" if technician else None,
        schedule_start_date=templating.schedule_start_date.date() if templating.schedule_start_date else None,
        schedule_due_date=templating.schedule_due_date.date() if templating.schedule_due_date else None,
        total_sqft=templating.total_sqft,
        actual_start_date=templating.actual_start_date,
        duration=templating.duration,
        notes=templating.notes,
        review_checklist=templating.review_checklist,
        is_templating_schedule=templating.is_templating_schedule,
        is_completed=templating.is_completed,
        rescheduled=templating.rescheduled,
        reschedule_count=templating.reschedule_count or 0,  # NEW
        status_id=templating.status_id,
        status_name=status.name if status else None,
        created_at=templating.created_at,
        updated_at=templating.updated_at,
        updated_by=templating.updated_by
    )
    
    return success_response(response_data, "Templating scheduled successfully")


@router.put("/templating/{templating_id}/unschedule", response_model=SuccessResponse[None])
async def unschedule_templating(
    templating_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Unschedule/cancel templating"""
    
    result = await db.execute(select(Templating).where(Templating.id == templating_id))
    templating = result.scalar_one_or_none()
    
    if not templating:
        raise error_response("Templating not found", 404)
    changes = audit.ChangeLog(db, current_user, fab_id=templating.fab_id).watch(
        templating, "templating_unschedule", f"Templating unscheduled for FAB {templating.fab_id}"
    )
    
    # Update templating to unscheduled
    templating.is_templating_schedule = False
    templating.updated_at = app_now()
    templating.updated_by = current_user.id
    
    # Reset fab stage - keep it at templating with next_stage as pre_draft_review
    fab_result = await db.execute(select(Fab).where(Fab.id == templating.fab_id))
    fab = fab_result.scalar_one_or_none()
    changes.watch(fab)
    if fab and fab.current_stage == "templating":
        fab.next_stage = "pre_draft_review"
        fab.updated_at = app_now()
        fab.updated_by = current_user.id
    
    await changes.save()
    await db.commit()
    
    return success_response(None, "Templating unscheduled successfully")


@router.put("/templating/{templating_id}", response_model=SuccessResponse[TemplatingResponse])
async def update_templating(
    templating_id: int,
    update_data: TemplatingScheduleUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Update templating schedule details"""

    result = await db.execute(select(Templating).where(Templating.id == templating_id))
    templating = result.scalar_one_or_none()

    if not templating:
        raise error_response("Templating not found", 404)
    changes = audit.ChangeLog(db, current_user, fab_id=templating.fab_id).watch(
        templating, "templating_update", f"Templating changed for FAB {templating.fab_id}"
    )

    # IMPORTANT: ignore keys explicitly sent as null
    update_dict = update_data.model_dump(exclude_unset=True, exclude_none=True)
    for field, value in update_dict.items():
        if hasattr(templating, field):
            if isinstance(value, datetime):
                value = _to_app_tz(value)

            if field == "schedule_start_date":
                value = _to_date(value)

            if field == "total_sqft" and value is not None:
                value = str(value)

            if field == "duration" and value is not None:
                value = int(value)

            setattr(templating, field, value)

    fab_result = await db.execute(select(Fab).where(Fab.id == templating.fab_id))
    fab = fab_result.scalar_one_or_none()
    changes.watch(fab)
    if update_dict.get("is_completed") is True:
        await assert_no_running_timers_for_stage_move(db, fab, _templating_completion_stage(fab))
        _mark_templating_complete(templating, fab, current_user.id)
    elif update_dict.get("is_completed") is False:
        _mark_templating_incomplete(templating, current_user.id)
    else:
        templating.updated_at = app_now()
        templating.updated_by = current_user.id

    if update_dict.get("reschedule") and update_dict.get("is_completed") is not True:
        # No limit: every reschedule counts.
        templating.rescheduled = True
        templating.reschedule_count = (templating.reschedule_count or 0) + 1

    await _sync_fab_total_sqft(db, templating.fab_id, update_data.total_sqft, current_user.id)

    await changes.save()
    await db.commit()
    await db.refresh(templating)

    technician = await db.get(User, templating.technician_id) if templating.technician_id else None
    status = await db.get(Status, templating.status_id)

    response_data = TemplatingResponse(
        id=templating.id,
        fab_id=templating.fab_id,
        technician_id=templating.technician_id,
        technician_name=f"{technician.first_name} {technician.last_name}" if technician else None,
        schedule_start_date=_to_date(templating.schedule_start_date),
        schedule_due_date=_to_date(templating.schedule_due_date),
        total_sqft=templating.total_sqft,
        actual_start_date=templating.actual_start_date,
        actual_end_date=templating.actual_end_date,
        duration=templating.duration,
        notes=templating.notes,
        is_templating_schedule=templating.is_templating_schedule,
        is_completed=templating.is_completed,
        rescheduled=templating.rescheduled,
        reschedule_count=templating.reschedule_count or 0,
        status_id=templating.status_id,
        status_name=status.name if status else None,
        current_stage=fab.current_stage if fab else None,
        next_stage=fab.next_stage if fab else None,
        created_at=templating.created_at,
        updated_at=templating.updated_at,
        updated_by=templating.updated_by
    )

    return success_response(response_data, "Templating updated successfully")


@router.patch("/templating/{templating_id}/review-checklist", response_model=SuccessResponse[TemplatingResponse])
async def update_templating_review_checklist(
    templating_id: int,
    checklist_data: TemplatingReviewChecklistUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Update templating review checklist only."""

    result = await db.execute(select(Templating).where(Templating.id == templating_id))
    templating = result.scalar_one_or_none()

    if not templating:
        raise error_response("Templating not found", 404)

    changes = audit.ChangeLog(db, current_user, fab_id=templating.fab_id).watch(
        templating, "templating_review_checklist", f"Templating review checklist changed for FAB {templating.fab_id}"
    )
    templating.review_checklist = checklist_data.review_checklist
    templating.updated_at = app_now()
    templating.updated_by = current_user.id

    await changes.save()
    await db.commit()
    await db.refresh(templating)

    technician = await db.get(User, templating.technician_id) if templating.technician_id else None
    status = await db.get(Status, templating.status_id)

    fab_result = await db.execute(select(Fab).where(Fab.id == templating.fab_id))
    fab = fab_result.scalar_one_or_none()

    response_data = TemplatingResponse(
        id=templating.id,
        fab_id=templating.fab_id,
        technician_id=templating.technician_id,
        technician_name=f"{technician.first_name} {technician.last_name}" if technician else None,
        schedule_start_date=_to_date(templating.schedule_start_date),
        schedule_due_date=_to_date(templating.schedule_due_date),
        total_sqft=templating.total_sqft,
        actual_start_date=templating.actual_start_date,
        actual_end_date=templating.actual_end_date,
        duration=templating.duration,
        notes=templating.notes,
        review_checklist=templating.review_checklist,
        is_templating_schedule=templating.is_templating_schedule,
        is_completed=templating.is_completed,
        rescheduled=templating.rescheduled,
        reschedule_count=templating.reschedule_count or 0,
        status_id=templating.status_id,
        status_name=status.name if status else None,
        current_stage=fab.current_stage if fab else None,
        next_stage=fab.next_stage if fab else None,
        created_at=templating.created_at,
        updated_at=templating.updated_at,
        updated_by=templating.updated_by
    )

    return success_response(response_data, "Templating review checklist updated successfully")



@router.post("/templating/{templating_id}/complete", response_model=SuccessResponse[TemplatingResponse])
async def complete_templating(
    templating_id: int,
    request_data: TemplatingCompleteRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Technician marks templating as complete.
    Updates: actual square footage, notes (appends new notes to existing), status to completed.
    Also updates FAB stage to next stage in workflow.
    """
    
    # Get templating record
    result = await db.execute(select(Templating).where(Templating.id == templating_id))
    templating = result.scalar_one_or_none()
    if not templating:
        raise error_response("Templating not found", 404)
    
    # Get associated FAB
    fab_result = await db.execute(select(Fab).where(Fab.id == templating.fab_id))
    fab = fab_result.scalar_one_or_none()
    if not fab:
        raise error_response("Associated FAB not found", 404)
    changes = audit.ChangeLog(db, current_user, fab_id=fab.id).watch(fab).watch(
        templating, "templating_complete", f"Templating completed for FAB {fab.id}"
    )
    
    # Update templating record
    if request_data.actual_sqft:
        templating.total_sqft = request_data.actual_sqft
    if request_data.actual_start_date:
        templating.actual_start_date = _to_app_tz(request_data.actual_start_date)
    if request_data.duration is not None:
        templating.duration = request_data.duration
    if request_data.notes:
        # Append new notes to existing notes array
        existing_notes = templating.notes or []
        templating.notes = existing_notes + request_data.notes

    await assert_no_running_timers_for_stage_move(db, fab, _templating_completion_stage(fab))
    _mark_templating_complete(templating, fab, current_user.id)

    await changes.save()
    await db.commit()
    await db.refresh(templating)
    await db.refresh(fab)
    
    # Fetch technician and status details for enriched response
    technician = await db.get(User, templating.technician_id) if templating.technician_id else None
    status = await db.get(Status, templating.status_id)
    
    # Build enriched response
    response_data = TemplatingResponse(
        id=templating.id,
        fab_id=templating.fab_id,
        technician_id=templating.technician_id,
        technician_name=f"{technician.first_name} {technician.last_name}" if technician else None,
        schedule_start_date=_to_date(templating.schedule_start_date),
        schedule_due_date=_to_date(templating.schedule_due_date),
        total_sqft=templating.total_sqft,
        actual_start_date=templating.actual_start_date,
        actual_end_date=templating.actual_end_date,
        duration=templating.duration,
        notes=templating.notes,
        is_templating_schedule=templating.is_templating_schedule,
        is_completed=templating.is_completed,
        rescheduled=templating.rescheduled,
        reschedule_count=templating.reschedule_count or 0,  # NEW
        status_id=templating.status_id,
        status_name=status.name if status else None,
        current_stage=fab.current_stage,
        next_stage=fab.next_stage,
        created_at=templating.created_at,
        updated_at=templating.updated_at,
        updated_by=templating.updated_by
    )
    
    return success_response(response_data, "Templating marked as complete")


@router.post("/templating/{templating_id}/mark-received", response_model=SuccessResponse[None])
async def mark_templating_received(
    templating_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Mark templating as received, which automatically moves the fab to predraft review state
    and sets template_received to True
    """
    
    result = await db.execute(select(Templating).where(Templating.id == templating_id))
    templating = result.scalar_one_or_none()
    
    if not templating:
        raise error_response("Templating not found", 404)
    
    # Get the fab
    fab_result = await db.execute(select(Fab).where(Fab.id == templating.fab_id))
    fab = fab_result.scalar_one_or_none()
    
    if not fab:
        raise error_response("Associated fab not found", 404)
    changes = audit.ChangeLog(db, current_user, fab_id=fab.id).watch(fab).watch(
        templating, "templating_received", f"Template received for FAB {fab.id}"
    )
    
    # Update templating status to received
    templating.status_id = 2
    templating.updated_at = app_now()
    templating.updated_by = current_user.id
    
    # ✅ Set template_received to True
    fab.template_received = True
    
    # Move fab to predraft review stage; next stage respects drafting_needed flag.
    from src.app.routers.fabs import get_next_stage
    await assert_no_running_timers_for_stage_move(db, fab, "pre_draft_review")
    fab.current_stage = "pre_draft_review"
    fab.next_stage = get_next_stage(
        "pre_draft_review",
        drafting_needed=fab.drafting_needed,
        slab_smith_ag_needed=fab.slab_smith_ag_needed,
        slab_smith_cust_needed=fab.slab_smith_cust_needed,
    )
    fab.updated_at = app_now()
    fab.updated_by = current_user.id
    
    await changes.save()
    await db.commit()
    
    return success_response(None, "Templating marked as received and moved to pre-draft review")


@router.get("/templating/{templating_id}", response_model=SuccessResponse[TemplatingResponse])
async def get_templating(
    templating_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get templating details by ID"""
    
    result = await db.execute(select(Templating).where(Templating.id == templating_id))
    templating = result.scalar_one_or_none()
    
    if not templating:
        raise error_response("Templating not found", 404)
    
    fab_result = await db.execute(select(Fab).where(Fab.id == templating.fab_id))
    fab = fab_result.scalar_one_or_none()

    # Fetch technician and status details
    technician = await db.get(User, templating.technician_id) if templating.technician_id else None
    status = await db.get(Status, templating.status_id)
    
    # Build enriched response
    response_data = TemplatingResponse(
        id=templating.id,
        fab_id=templating.fab_id,
        technician_id=templating.technician_id,
        technician_name=f"{technician.first_name} {technician.last_name}" if technician else None,
        schedule_start_date=_to_date(templating.schedule_start_date),
        schedule_due_date=_to_date(templating.schedule_due_date),
        total_sqft=templating.total_sqft,
        actual_start_date=_to_date(templating.actual_start_date),
        actual_end_date=_to_date(templating.actual_end_date),
        duration=templating.duration,
        notes=templating.notes,
        is_templating_schedule=templating.is_templating_schedule,
        is_completed=templating.is_completed,
        rescheduled=templating.rescheduled,
        reschedule_count=templating.reschedule_count or 0,  # NEW
        status_id=templating.status_id,
        status_name=status.name if status else None,
        current_stage=fab.current_stage,
        next_stage=fab.next_stage,
        created_at=templating.created_at,
        updated_at=templating.updated_at,
        updated_by=templating.updated_by
    )
    
    return success_response(response_data, "Templating fetched successfully")


@router.get("/templating/fab/{fab_id}", response_model=SuccessResponse[TemplatingResponse])
async def get_templating_by_fab(
    fab_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get templating details by fab ID"""
    
    result = await db.execute(select(Templating).where(Templating.fab_id == fab_id))
    templating = result.scalar_one_or_none()
    
    if not templating:
        raise error_response("Templating not found for this fab", 404)
    
    # Fetch technician and status details
    technician = await db.get(User, templating.technician_id) if templating.technician_id else None
    status = await db.get(Status, templating.status_id)
    
    # Build enriched response
    response_data = TemplatingResponse(
        id=templating.id,
        fab_id=templating.fab_id,
        technician_id=templating.technician_id,
        technician_name=f"{technician.first_name} {technician.last_name}" if technician else None,
        schedule_start_date=_to_date(templating.schedule_start_date),
        schedule_due_date=_to_date(templating.schedule_due_date),
        total_sqft=templating.total_sqft,
        actual_start_date=_to_date(templating.actual_start_date),
        actual_end_date=_to_date(templating.actual_end_date),
        duration=templating.duration,
        notes=templating.notes,
        is_templating_schedule=templating.is_templating_schedule,
        is_completed=templating.is_completed,
        rescheduled=templating.rescheduled,
        reschedule_count=templating.reschedule_count or 0,  # NEW
        status_id=templating.status_id,
        status_name=status.name if status else None,
        created_at=templating.created_at,
        updated_at=templating.updated_at,
        updated_by=templating.updated_by
    )
    
    return success_response(response_data, "Templating fetched successfully")


# Templating Coordinator Endpoints
@router.patch("/templating/coordinator/review/{fab_id}")
async def update_template_review(
    fab_id: int,
    review_data: TemplatingReviewUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Templating Coordinator: Update template received status and square footage
    """
    fab = await db.get(Fab, fab_id)
    if not fab:
        return error_response("FAB not found", 404)
    
    changes = audit.ChangeLog(db, current_user).watch(
        fab, "templating_review", f"Template review updated for FAB {fab.id}"
    )
    # Update FAB template received status
    fab.template_received = review_data.template_received
    if review_data.total_sqft is not None:
        fab.total_sqft = review_data.total_sqft
    fab.updated_at = app_now()
    fab.updated_by = current_user.id
    
    # Add note if provided
    if review_data.notes:
        fab_note = FabNotes(
            fab_id=fab_id,
            stage=fab.current_stage or "templating",
            note=review_data.notes,
            created_by=current_user.id,
            created_at=app_now()
        )
        db.add(fab_note)
    
    await changes.save()
    await db.commit()
    await db.refresh(fab)
    
    return success_response(
        {
            "fab_id": fab.id,
            "template_received": fab.template_received,
            "total_sqft": fab.total_sqft
        },
        "Template review updated successfully"
    )


@router.patch("/templating/coordinator/review-complete/{fab_id}")
async def mark_template_review_complete(
    fab_id: int,
    review_data: TemplateReviewCompleteUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Templating Coordinator: Mark template review as complete
    """
    fab = await db.get(Fab, fab_id)
    if not fab:
        return error_response("FAB not found", 404)
    
    changes = audit.ChangeLog(db, current_user).watch(
        fab, "templating_review_complete", f"Template review completion changed for FAB {fab.id}"
    )
    # Update template review complete status
    fab.template_review_complete = review_data.template_review_complete
    if review_data.total_sqft is not None:
        fab.total_sqft = review_data.total_sqft
    fab.updated_at = app_now()
    fab.updated_by = current_user.id
    
    await changes.save()
    await db.commit()
    await db.refresh(fab)
    
    return success_response(
        {
            "fab_id": fab.id,
            "template_review_complete": fab.template_review_complete,
            "total_sqft": fab.total_sqft
        },
        "Template review marked as complete" if review_data.template_review_complete else "Template review marked as incomplete"
    )


# Templating Technician Endpoints
@router.patch("/templating/technician/update/{fab_id}")
async def update_templating_work(
    fab_id: int,
    work_data: TemplatingTechnicianUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Templating Technician: Update templating work status, start time, duration, sqft, notes
    """
    # Get the templating record for this FAB
    result = await db.execute(
        select(Templating).where(Templating.fab_id == fab_id)
    )
    templating = result.scalar_one_or_none()
    
    if not templating:
        return error_response("Templating not found for this FAB", 404)
    
    # Verify the technician is assigned to this templating
    if templating.technician_id != current_user.id:
        return error_response("You are not assigned to this templating task", 403)
    
    changes = audit.ChangeLog(db, current_user, fab_id=templating.fab_id).watch(
        templating, "templating_work_update", f"Templating work updated for FAB {templating.fab_id}"
    )
    # Update templating fields
    templating.is_completed = work_data.is_completed
    if work_data.actual_start_date is not None:
        templating.actual_start_date = _to_app_tz(work_data.actual_start_date)
    if work_data.duration is not None:
        templating.duration = work_data.duration
    if work_data.total_sqft is not None:
        templating.total_sqft = work_data.total_sqft
    if work_data.notes is not None:
        # Append notes to existing notes
        existing_notes = templating.notes or []
        templating.notes = existing_notes + work_data.notes
    
    templating.updated_at = app_now()
    templating.updated_by = current_user.id
    
    await changes.save()
    await db.commit()
    await db.refresh(templating)
    
    return success_response(
        {
            "templating_id": templating.id,
            "fab_id": templating.fab_id,
            "is_completed": templating.is_completed,
            "actual_start_date": templating.actual_start_date,
            "duration": templating.duration,
            "total_sqft": templating.total_sqft
        },
        "Templating work updated successfully"
    )


@router.get("/templaters", response_model=SuccessResponse[List[dict]])
async def get_templaters(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get list of all templaters (users in TEMPLATE department)"""
    
    # Get the TEMPLATE department
    dept_result = await db.execute(
        select(Department).where(Department.name.ilike("TEMPLATE"))
    )
    department = dept_result.scalar_one_or_none()
    
    if not department:
        return success_response([], "No TEMPLATE department found")
    
    # Get all users in TEMPLATE department
    users_result = await db.execute(
        select(User)
        .where(User.department == department.id)
        .order_by(User.first_name, User.last_name)
    )
    users = users_result.scalars().all()
    
    # Format response
    templaters = [
        {
            "id": user.id,
            "first_name": user.first_name,
            "last_name": user.last_name,
            "name": f"{user.first_name} {user.last_name}",
            "email": user.email,
            "department_id": user.department
        }
        for user in users
    ]
    
    return success_response(templaters, "Templaters retrieved successfully")
