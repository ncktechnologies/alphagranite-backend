from datetime import datetime
from typing import List, Optional
from sqlalchemy.future import select
from sqlalchemy.ext.asyncio import AsyncSession
from fastapi import APIRouter, Depends, HTTPException, status, Form
from src.app.database import get_db
from src.app.database.work_station import WorkStation
from src.app.database.user import User
from src.app.database.status import Status
from src.app.interface.response_wrappers import SuccessResponse
from src.app.utils.helpers import success_response, error_response, app_now
from src.app.middleware.jwt_auth import get_current_user
from sqlalchemy import func
from pydantic import BaseModel
from src.app.interface.generated_schemas import PlanningSection
from src.app.service.workstation_activity import group_workstations_by_activity

router = APIRouter(
    prefix="/workstation",
    tags=["Workstation"]
)

class WorkstationCreate(BaseModel):
    name: str
    is_active: bool = True
    attendance_required: bool = False
    status_id: int
    planning_section_id: Optional[int] = None
    operator_ids: Optional[List[int]] = None

class WorkstationUpdate(BaseModel):
    name: Optional[str] = None
    is_active: Optional[bool] = None
    attendance_required: Optional[bool] = None
    status_id: Optional[int] = None
    planning_section_id: Optional[int] = None
    operator_ids: Optional[List[int]] = None

@router.post("", response_model=SuccessResponse[dict])
async def create_workstation(
    payload: WorkstationCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Create a new workstation"""
    
    # Check if workstation name is unique
    result = await db.execute(select(WorkStation).where(WorkStation.name == payload.name))
    existing = result.scalar_one_or_none()
    
    if existing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Workstation name must be unique"
        )
    
    # Verify status exists
    status_result = await db.execute(select(Status).where(Status.value_id == payload.status_id))
    status_obj = status_result.scalar_one_or_none()
    
    if not status_obj:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid status ID"
        )
    
    # Validate planning_section_id if provided
    if payload.planning_section_id is not None:
        ps_result = await db.execute(select(PlanningSection).where(PlanningSection.id == payload.planning_section_id))
        if not ps_result.scalar_one_or_none():
            raise HTTPException(status_code=400, detail="Invalid planning_section_id")

    # Validate operator_ids if provided
    if payload.operator_ids:
        user_rows = (await db.execute(select(User.id).where(User.id.in_(payload.operator_ids)))).all()
        valid_ids = {r[0] for r in user_rows}
        invalid = sorted(set(payload.operator_ids) - valid_ids)
        if invalid:
            raise HTTPException(status_code=400, detail=f"Invalid operator_ids: {invalid}")

    ws = WorkStation(
        name=payload.name,
        is_active=payload.is_active,
        attendance_required=payload.attendance_required,
        status_id=payload.status_id,
        planning_section_id=payload.planning_section_id,
        operator_ids=payload.operator_ids or [],
        created_by=current_user.id,
        created_at=app_now()
    )
    
    db.add(ws)
    await db.commit()
    await db.refresh(ws)
    
    # Batch load operators for enriched response
    operators_by_id: dict = {}
    if ws.operator_ids:
        ops_result = await db.execute(select(User).where(User.id.in_(ws.operator_ids)))
        for u in ops_result.scalars().all():
            operators_by_id[u.id] = u

    # Load planning section for enriched response
    sections_by_id: dict = {}
    if ws.planning_section_id:
        ps_result = await db.execute(select(PlanningSection).where(PlanningSection.id == ws.planning_section_id))
        ps = ps_result.scalar_one_or_none()
        if ps:
            sections_by_id[ps.id] = ps
    
    return success_response(_serialize_workstation(ws, operators_by_id, sections_by_id), "Workstation created successfully")


@router.put("/{ws_id}", response_model=SuccessResponse[dict])
async def update_workstation(
    ws_id: int,
    payload: WorkstationUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Update a workstation"""

    result = await db.execute(select(WorkStation).where(WorkStation.id == ws_id))
    ws = result.scalar_one_or_none()

    if not ws:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Workstation not found"
        )

    if payload.name is not None and payload.name != ws.name:
        existing = await db.execute(select(WorkStation).where(WorkStation.name == payload.name))
        if existing.scalar_one_or_none():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Workstation name must be unique"
            )
        ws.name = payload.name

    if payload.is_active is not None:
        ws.is_active = payload.is_active

    if payload.attendance_required is not None:
        ws.attendance_required = payload.attendance_required

    if payload.status_id is not None:
        status_result = await db.execute(select(Status).where(Status.value_id == payload.status_id))
        if not status_result.scalar_one_or_none():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid status ID"
            )
        ws.status_id = payload.status_id

    if payload.planning_section_id is not None:
        ps_result = await db.execute(select(PlanningSection).where(PlanningSection.id == payload.planning_section_id))
        if not ps_result.scalar_one_or_none():
            raise HTTPException(status_code=400, detail="Invalid planning_section_id")
        ws.planning_section_id = payload.planning_section_id

    if payload.operator_ids is not None:
        if payload.operator_ids:
            user_rows = (await db.execute(select(User.id).where(User.id.in_(payload.operator_ids)))).all()
            valid_ids = {r[0] for r in user_rows}
            invalid = sorted(set(payload.operator_ids) - valid_ids)
            if invalid:
                raise HTTPException(status_code=400, detail=f"Invalid operator_ids: {invalid}")
        ws.operator_ids = payload.operator_ids

    ws.updated_at = app_now()
    ws.updated_by = current_user.id

    await db.commit()
    await db.refresh(ws)

    # Batch load operators for enriched response
    operators_by_id: dict = {}
    if ws.operator_ids:
        ops_result = await db.execute(select(User).where(User.id.in_(ws.operator_ids)))
        for u in ops_result.scalars().all():
            operators_by_id[u.id] = u

    # Load planning section for enriched response
    sections_by_id: dict = {}
    if ws.planning_section_id:
        ps_result = await db.execute(select(PlanningSection).where(PlanningSection.id == ws.planning_section_id))
        ps = ps_result.scalar_one_or_none()
        if ps:
            sections_by_id[ps.id] = ps

    return success_response(_serialize_workstation(ws, operators_by_id, sections_by_id), "Workstation updated successfully")


@router.delete("/{ws_id}", response_model=SuccessResponse[dict])
async def delete_workstation(
    ws_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Deactivate a workstation (soft delete)"""
    
    result = await db.execute(select(WorkStation).where(WorkStation.id == ws_id))
    ws = result.scalar_one_or_none()
    
    if not ws:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Workstation not found"
        )
    
    ws.status_id = 2
    ws.is_active = False
    ws.updated_at = app_now()
    ws.updated_by = current_user.id
    
    await db.commit()
    await db.refresh(ws)
    
    return success_response(
        _serialize_workstation(ws),
        "Workstation deactivated successfully"
    )


@router.get("/by-name/{workstation_name}", response_model=SuccessResponse[dict])
async def get_workstation_by_name(
    workstation_name: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get workstation by name"""
    
    result = await db.execute(select(WorkStation).where(WorkStation.name == workstation_name))
    ws = result.scalar_one_or_none()
    
    if not ws:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Workstation not found"
        )
    
    # Batch load operators for enriched response
    operators_by_id: dict = {}
    if ws.operator_ids:
        ops_result = await db.execute(select(User).where(User.id.in_(ws.operator_ids)))
        for u in ops_result.scalars().all():
            operators_by_id[u.id] = u

    # Load planning section for enriched response
    sections_by_id: dict = {}
    if ws.planning_section_id:
        ps_result = await db.execute(select(PlanningSection).where(PlanningSection.id == ws.planning_section_id))
        ps = ps_result.scalar_one_or_none()
        if ps:
            sections_by_id[ps.id] = ps
    
    return success_response(_serialize_workstation(ws, operators_by_id, sections_by_id), "Workstation retrieved successfully")


@router.get("", response_model=SuccessResponse[dict])
async def get_all_workstations(
    operator_id: Optional[int] = None,
    status_id: Optional[int] = None,
    search: Optional[str] = None,
    skip: int = 0,
    limit: int = 100,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get all workstations with optional filters"""
    
    query = select(WorkStation)

    if operator_id is not None:
        query = query.where(WorkStation.operator_ids.contains([operator_id]))

    if status_id is not None:
        query = query.where(WorkStation.status_id == status_id)

    if search:
        query = query.where(WorkStation.name.ilike(f"%{search}%"))

    # Get total count
    count_query = select(func.count(WorkStation.id))
    if operator_id is not None:
        count_query = count_query.where(WorkStation.operator_ids.contains([operator_id]))
    if status_id is not None:
        count_query = count_query.where(WorkStation.status_id == status_id)
    if search:
        count_query = count_query.where(WorkStation.name.ilike(f"%{search}%"))

    count_result = await db.execute(count_query)
    total = count_result.scalar()

    # Apply pagination
    query = query.offset(skip).limit(limit).order_by(WorkStation.name)

    result = await db.execute(query)
    workstations = result.scalars().all()

    # Batch load operators
    all_operator_ids = list({uid for ws in workstations for uid in (ws.operator_ids or [])})
    operators_by_id: dict = {}
    if all_operator_ids:
        ops_result = await db.execute(select(User).where(User.id.in_(all_operator_ids)))
        for u in ops_result.scalars().all():
            operators_by_id[u.id] = u

    # Batch load planning sections
    all_ps_ids = list({ws.planning_section_id for ws in workstations if ws.planning_section_id is not None})
    sections_by_id: dict = {}
    if all_ps_ids:
        ps_result = await db.execute(select(PlanningSection).where(PlanningSection.id.in_(all_ps_ids)))
        for ps in ps_result.scalars().all():
            sections_by_id[ps.id] = ps

    return success_response({
        "total": total,
        "page": (skip // limit) + 1 if limit > 0 else 1,
        "per_page": limit,
        "data": [_serialize_workstation(ws, operators_by_id, sections_by_id) for ws in workstations]
    }, "Workstations retrieved successfully")


@router.get("/by-activity", response_model=SuccessResponse[dict])
async def get_workstations_by_activity(
    include_inactive: bool = False,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Workstations grouped under their shop activity (planning section), in AG's shop activity order.

    Used by the Shop Plan calendar's workstation filter. Workstations with no shop activity come last
    under "Other"; switched-off workstations are left out unless include_inactive is true.
    """

    query = select(WorkStation)
    if not include_inactive:
        query = query.where(WorkStation.is_active.is_(True))
    workstations = (await db.execute(query)).scalars().all()

    section_ids = {ws.planning_section_id for ws in workstations if ws.planning_section_id is not None}
    sections_by_id: dict = {}
    if section_ids:
        ps_result = await db.execute(select(PlanningSection).where(PlanningSection.id.in_(section_ids)))
        sections_by_id = {ps.id: ps for ps in ps_result.scalars().all()}

    return success_response({
        "total": len(workstations),
        "groups": group_workstations_by_activity(workstations, sections_by_id),
    }, "Workstations grouped by shop activity")


@router.get("/{ws_id}", response_model=SuccessResponse[dict])
async def get_workstation(
    ws_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get a specific workstation by ID"""
    
    result = await db.execute(select(WorkStation).where(WorkStation.id == ws_id))
    ws = result.scalar_one_or_none()
    
    if not ws:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Workstation not found"
        )
    
    # Batch load operators for enriched response
    operators_by_id: dict = {}
    if ws.operator_ids:
        ops_result = await db.execute(select(User).where(User.id.in_(ws.operator_ids)))
        for u in ops_result.scalars().all():
            operators_by_id[u.id] = u

    # Load planning section for enriched response
    sections_by_id: dict = {}
    if ws.planning_section_id:
        ps_result = await db.execute(select(PlanningSection).where(PlanningSection.id == ws.planning_section_id))
        ps = ps_result.scalar_one_or_none()
        if ps:
            sections_by_id[ps.id] = ps
    
    return success_response(_serialize_workstation(ws, operators_by_id, sections_by_id), "Workstation retrieved successfully")

def _serialize_workstation(ws: WorkStation, operators_by_id: dict = None, sections_by_id: dict = None) -> dict:
    operators_by_id = operators_by_id or {}
    sections_by_id = sections_by_id or {}

    operators = [
        {
            "id": uid,
            "name": f"{operators_by_id[uid].first_name} {operators_by_id[uid].last_name}".strip()
            if uid in operators_by_id else None
        }
        for uid in (ws.operator_ids or [])
    ]
    operators = sorted(
        operators,
        key=lambda item: (item.get("name") or "").strip().lower(),
    )

    ps = sections_by_id.get(ws.planning_section_id) if ws.planning_section_id else None

    return {
        "id": ws.id,
        "name": ws.name,
        "is_active": ws.is_active,
        "attendance_required": ws.attendance_required,
        "status_id": ws.status_id,
        "planning_section_id": ws.planning_section_id,
        "planning_section_name": ps.plan_name if ps else None,
        "operators": operators,
        "created_at": ws.created_at.isoformat() if ws.created_at else None,
        "created_by": ws.created_by,
        "updated_at": ws.updated_at.isoformat() if ws.updated_at else None,
        "updated_by": ws.updated_by,
    }
