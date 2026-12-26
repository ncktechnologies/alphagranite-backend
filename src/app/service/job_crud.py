"""
Job CRUD service layer containing business logic for job operations.
This separates business logic from API endpoints for better testability.
"""
from datetime import datetime
from typing import List, Optional
from sqlalchemy.future import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import bindparam, func
from fastapi import HTTPException

from src.app.database.business_job import BusinessJob
from src.app.utils.list_query import SortColumn, order_by_for
from src.app.database.account import Account
from src.app.database.user import User
from src.app.interface.business_schemas import JobCreate, JobUpdate
from src.app.utils.helpers import app_now
from src.app.service.background import save_audit_event
from src.app.service import audit

async def create_job(
    db: AsyncSession,
    job_data: JobCreate,
    user_id: int,
    actor: Optional["audit.Actor"] = None,
) -> dict:
    """
    Create a new job.
    
    Args:
        db: Database session
        job_data: Job creation data (name, job_number, account_id, project_value)
        user_id: ID of user creating the job
        
    Returns:
        Job dict with account details
        
    Raises:
        HTTPException: If job number already exists or account not found
    """
    # Check if account exists
    account_result = await db.execute(
        select(Account).where(Account.id == job_data.account_id)
    )
    account = account_result.scalar_one_or_none()
    if not account:
        raise HTTPException(status_code=404, detail="Account not found")
    
    # Check if job number already exists
    job_check = await db.execute(
        select(BusinessJob).where(BusinessJob.job_number == job_data.job_number)
    )
    if job_check.scalar_one_or_none():
        raise HTTPException(status_code=409, detail="Job number already exists")
    
    
    # Create job - use model_dump and only set fields that exist in JobCreate
    job_dict = job_data.model_dump(exclude_unset=True)
    
    job = BusinessJob(
        name=job_dict.get("name"),
        job_number=job_dict.get("job_number"),
        account_id=job_dict.get("account_id"),
        description=job_dict.get("description"),
        priority=job_dict.get("priority", "Medium"),
        start_date=job_dict.get("start_date"),
        due_date=job_dict.get("due_date"),
        project_value=job_dict.get("project_value"),
        sales_person_id=job_dict.get("sales_person_id"),
        need_to_invoice=job_dict.get("need_to_invoice", False),
        sq_ft=job_dict.get("sq_ft"),
        invoice_note=job_dict.get("invoice_note"),
        status_id=job_dict.get("status_id", 1),
        created_by=user_id,
        created_at=app_now()
    )
    
    db.add(job)
    await db.flush()

    await save_audit_event(
        db=db,
        operation="CREATE",
        resource_type="job",
        user_id=user_id,
        message=f"Created job {job.name} (ID: {job.id})",
        record_id=job.id,
        new_values={
            "name": job.name,
            "job_number": job.job_number,
            "account_id": job.account_id,
            "status_id": job.status_id,
        },
        activity_table_name="business_jobs",
        auto_commit=False,
        department=actor.department if actor else None,
        role=actor.role if actor else None,
    )

    await db.commit()
    await db.refresh(job)
    
    # Get sales person details
    sales_person = None
    if job.sales_person_id:
        sales_person_result = await db.execute(
            select(User).where(User.id == job.sales_person_id)
        )
        sales_person = sales_person_result.scalar_one_or_none()
    
    # Return job with account and sales person details
    return {
        "id": job.id,
        "name": job.name,
        "job_number": job.job_number,
        "account_id": job.account_id,
        "account_name": account.name,
        "account_number": account.account_number,
        "account_contact_person": account.contact_person,
        "account_email": account.email,
        "account_phone": account.phone,
        "description": job.description,
        "priority": job.priority,
        "start_date": job.start_date,
        "due_date": job.due_date,
        "project_value": job.project_value,
        "status_id": job.status_id,
        "sales_person_id": job.sales_person_id,
        "sq_ft": job.sq_ft,
        "sales_person_name": f"{sales_person.first_name} {sales_person.last_name}" if sales_person else None,
        "created_at": job.created_at,
        "created_by": job.created_by,
        "updated_at": job.updated_at,
        "updated_by": job.updated_by,
        "need_to_invoice": job.need_to_invoice,
        "invoice_note": job.invoice_note,
        "invoiced_at": job.invoiced_at.isoformat() if job.invoiced_at else None
    }

def job_number_search_condition(search: str):
    """How Manage Jobs matches a job number: anywhere in it, any case, so "21076" also finds
    21076-A and 21076-B. FAB lists use the same rule when searching by job number (P1-10)."""
    return BusinessJob.job_number.ilike(f"%{search}%")


def _job_filter_conditions(
    account_id: Optional[int] = None,
    status_id: Optional[int] = None,
    priority: Optional[str] = None,
    need_to_invoice: Optional[bool] = None,
    search: Optional[str] = None,
    is_invoiced: Optional[bool] = None,
    account_name: Optional[str] = None,
    sales_person_id: Optional[int] = None,
    job_ids: Optional[List[int]] = None,
) -> list:
    """The Manage Jobs filters, shared by the job list and its totals."""
    conditions = []
    if job_ids is not None:
        # Written into the statement: there can be more jobs than Postgres allows parameters.
        conditions.append(BusinessJob.id.in_(bindparam("drill_job_ids", value=job_ids, expanding=True, literal_execute=True)))
    if sales_person_id is not None:
        conditions.append(BusinessJob.sales_person_id == sales_person_id)
    if account_id is not None:
        conditions.append(BusinessJob.account_id == account_id)
    if status_id is not None:
        conditions.append(BusinessJob.status_id == status_id)
    if priority:
        conditions.append(BusinessJob.priority == priority)
    if need_to_invoice is not None:
        conditions.append(BusinessJob.need_to_invoice == need_to_invoice)

    if is_invoiced is not None:
        if is_invoiced:
            conditions.append(BusinessJob.invoiced_at.is_not(None))
        else:
            conditions.append(BusinessJob.invoiced_at.is_(None))

    if search:
        search_term = f"%{search}%"
        conditions.append(
            (BusinessJob.name.ilike(search_term)) |
            job_number_search_condition(search)
        )

    if account_name:
        conditions.append(Account.name.ilike(f"%{account_name}%"))
    return conditions


async def quick_search_jobs(db: AsyncSession, query: str, limit: int = 8) -> List[dict]:
    """Jobs for the header search (PMVP P3-05): job number (same rule as Manage Jobs, so
    21076 also finds 21076-A), job name or account. An exact job number comes first, then
    numbers starting with the search, then the newest job numbers."""
    term = (query or "").strip()
    if not term:
        return []
    like = f"%{term}%"
    rows = await db.execute(
        select(BusinessJob.id, BusinessJob.job_number, BusinessJob.name, Account.name)
        .outerjoin(Account, BusinessJob.account_id == Account.id)
        .where(job_number_search_condition(term) | BusinessJob.name.ilike(like) | Account.name.ilike(like))
        .order_by(
            (func.lower(BusinessJob.job_number) == term.lower()).desc(),
            BusinessJob.job_number.ilike(f"{term}%").desc(),  # 21076-A before 121076
            func.length(BusinessJob.job_number).desc(),
            BusinessJob.job_number.desc(),
            BusinessJob.id.desc(),
        )
        .limit(limit)
    )
    return [
        {"id": job_id, "job_number": job_number, "name": name, "account_name": account_name}
        for job_id, job_number, name, account_name in rows.all()
    ]


async def get_job_sales_persons(db: AsyncSession) -> List[dict]:
    """Everyone who is the sales person on at least one job, by name (PMVP P2-07).
    Feeds the Manage Jobs "Sales Person" filter, so it lists only people the filter can match."""
    query = (
        select(User.id, User.first_name, User.last_name)
        .join(BusinessJob, BusinessJob.sales_person_id == User.id)
        .distinct()
        .order_by(User.first_name, User.last_name)
    )
    rows = (await db.execute(query)).all()
    return [{"id": r.id, "name": f"{r.first_name} {r.last_name}".strip()} for r in rows]


async def get_jobs_project_value_total(
    db: AsyncSession,
    account_id: Optional[int] = None,
    status_id: Optional[int] = None,
    priority: Optional[str] = None,
    need_to_invoice: Optional[bool] = None,
    search: Optional[str] = None,
    is_invoiced: Optional[bool] = None,
    job_ids: Optional[List[int]] = None,
    account_name: Optional[str] = None,
    sales_person_id: Optional[int] = None,
) -> float:
    """Sum of Project Value across every job matching the filters (all pages), PMVP P1-09.
    Jobs without a project value add nothing."""
    query = select(func.coalesce(func.sum(BusinessJob.project_value), 0)).select_from(BusinessJob).outerjoin(
        Account, BusinessJob.account_id == Account.id
    )
    conditions = _job_filter_conditions(
        account_id, status_id, priority, need_to_invoice, search, is_invoiced, account_name,
        job_ids=job_ids, sales_person_id=sales_person_id,
    )
    if conditions:
        query = query.where(*conditions)
    return float((await db.execute(query)).scalar() or 0)


async def get_jobs(
    db: AsyncSession,
    skip: int = 0,
    limit: int = 100,
    account_id: Optional[int] = None,
    status_id: Optional[int] = None,
    priority: Optional[str] = None,
    need_to_invoice: Optional[bool] = None,
    search: Optional[str] = None,
    is_invoiced: Optional[bool] = None,
    job_ids: Optional[List[int]] = None,
    account_name: Optional[str] = None,
    sales_person_id: Optional[int] = None,
    sort_by: Optional[str] = None,
    sort_dir: Optional[str] = None,
) -> tuple[List[dict], int]:
    """
    Get list of jobs with optional filtering and pagination.

    ``sort_by`` (one of JOB_SORT_COLUMNS) with ``sort_dir`` sorts every matching job,
    not just the page; without it the newest job comes first as before.
    
    Args:
        db: Database session
        skip: Number of records to skip
        limit: Maximum number of records to return
        account_id: Filter by account ID
        status_id: Filter by status ID
        priority: Filter by priority
        need_to_invoice: Filter by invoice flag (true/false)
        search: Search term for job name or job number
        is_invoiced: Filter by invoiced status (true/false)
        account_name: Search term for account name
        sales_person_id: Filter by the job's sales person (user ID)
        
    Returns:
        Tuple of (jobs list with account details, total count)
    """
    # Refuse an unknown sort before running anything.
    ordering = _job_list_order_by(sort_by, sort_dir, is_invoiced)

    query = _job_list_select()

    conditions = _job_filter_conditions(
        account_id, status_id, priority, need_to_invoice, search, is_invoiced, account_name,
        job_ids=job_ids, sales_person_id=sales_person_id,
    )

    if conditions:
        query = query.where(*conditions)

    count_query = select(func.count()).select_from(BusinessJob).outerjoin(
        Account, BusinessJob.account_id == Account.id
    )
    if conditions:
        count_query = count_query.where(*conditions)

    total_result = await db.execute(count_query)
    total = total_result.scalar() or 0

    # Apply ordering and pagination
    query = query.order_by(*ordering).offset(skip).limit(limit)

    result = await db.execute(query)
    return [_job_list_row_to_dict(row) for row in result.all()], total


# Columns Manage Jobs can be sorted by (sort_by=<key>&sort_dir=asc|desc), keyed by the
# table's column ids. The sort covers every job matching the filters.
JOB_SORT_COLUMNS = {
    "account_name": SortColumn(func.lower(Account.name)),
    "name": SortColumn(func.lower(BusinessJob.name)),
    # job_number is text; length first keeps numeric job numbers in numeric order.
    "job_number": SortColumn(func.length(BusinessJob.job_number), BusinessJob.job_number),
    "project_value": SortColumn(BusinessJob.project_value),
    "sq_ft": SortColumn(BusinessJob.sq_ft),
    "created_at": SortColumn(BusinessJob.created_at),
    "sales_person_name": SortColumn(func.lower(User.first_name), func.lower(User.last_name)),
    "status": SortColumn(BusinessJob.status_id),
    "need_to_invoice": SortColumn(BusinessJob.need_to_invoice),
    "invoiced_at": SortColumn(BusinessJob.invoiced_at),
    "description": SortColumn(func.lower(BusinessJob.description)),
    "priority": SortColumn(func.lower(BusinessJob.priority)),
    "due_date": SortColumn(BusinessJob.due_date),
}


def _job_list_order_by(sort_by: Optional[str], sort_dir: Optional[str], is_invoiced: Optional[bool]) -> list:
    """ORDER BY for the jobs list: the requested column, else newest first (as before).
    Both end on the job id so paging never repeats or drops a job."""
    requested = order_by_for(JOB_SORT_COLUMNS, sort_by, sort_dir, BusinessJob.id)
    if requested is not None:
        return requested
    if is_invoiced is True:
        return [BusinessJob.invoiced_at.desc(), BusinessJob.created_at.desc(), BusinessJob.id.desc()]
    return [BusinessJob.created_at.desc(), BusinessJob.id.desc()]


def _job_list_select():
    """Jobs with their account and sales person, without filters."""
    return select(
        BusinessJob,
        Account.name.label("account_name"),
        Account.account_number.label("account_number"),
        Account.contact_person.label("account_contact_person"),
        Account.email.label("account_email"),
        Account.phone.label("account_phone"),
        User.first_name.label("sales_first_name"),
        User.last_name.label("sales_last_name")
    ).outerjoin(Account, BusinessJob.account_id == Account.id)\
     .outerjoin(User, BusinessJob.sales_person_id == User.id)


async def get_job_ids(
    db: AsyncSession,
    account_id: Optional[int] = None,
    status_id: Optional[int] = None,
    priority: Optional[str] = None,
    need_to_invoice: Optional[bool] = None,
    search: Optional[str] = None,
    is_invoiced: Optional[bool] = None,
    job_ids: Optional[List[int]] = None,
    account_name: Optional[str] = None,
    sales_person_id: Optional[int] = None,
    sort_by: Optional[str] = None,
    sort_dir: Optional[str] = None,
) -> List[int]:
    """IDs of every job matching the list filters, in list order (used by the CSV export)."""
    query = select(BusinessJob.id).select_from(BusinessJob)\
        .outerjoin(Account, BusinessJob.account_id == Account.id)\
        .outerjoin(User, BusinessJob.sales_person_id == User.id)
    conditions = _job_filter_conditions(
        account_id, status_id, priority, need_to_invoice, search, is_invoiced, account_name,
        job_ids=job_ids, sales_person_id=sales_person_id,
    )
    if conditions:
        query = query.where(*conditions)
    query = query.order_by(*_job_list_order_by(sort_by, sort_dir, is_invoiced))
    return list((await db.execute(query)).scalars().all())


async def get_jobs_by_ids(db: AsyncSession, job_ids: List[int]) -> List[dict]:
    """The list rows for ``job_ids``, in that order."""
    if not job_ids:
        return []
    rows = (await db.execute(_job_list_select().where(BusinessJob.id.in_(job_ids)))).all()
    by_id = {row[0].id: _job_list_row_to_dict(row) for row in rows}
    return [by_id[job_id] for job_id in job_ids if job_id in by_id]


def _job_list_row_to_dict(row) -> dict:
        job = row[0]
        sales_person_name = f"{row[6]} {row[7]}" if row[6] and row[7] else None
        return ({
            "id": job.id,
            "name": job.name,
            "job_number": job.job_number,
            "account_id": job.account_id,
            "account_name": row[1] if job.account_id else None,
            "account_number": row[2] if job.account_id else None,
            "account_contact_person": row[3] if job.account_id else None,
            "account_email": row[4] if job.account_id else None,
            "account_phone": row[5] if job.account_id else None,
            "description": job.description,
            "priority": job.priority,
            "start_date": job.start_date.isoformat() if job.start_date else None,
            "due_date": job.due_date.isoformat() if job.due_date else None,
            "project_value": float(job.project_value) if job.project_value is not None else None,
            "status_id": job.status_id,
            "sq_ft": float(job.sq_ft) if job.sq_ft is not None else None,
            "sales_person_id": job.sales_person_id,
            "sales_person_name": sales_person_name,
            "created_at": job.created_at.isoformat() if job.created_at else None,
            "created_by": job.created_by,
            "updated_at": job.updated_at.isoformat() if job.updated_at else None,
            "updated_by": job.updated_by,
            "need_to_invoice": job.need_to_invoice,
            "invoice_note": job.invoice_note,
            "invoiced_at": job.invoiced_at.isoformat() if job.invoiced_at else None
        })

async def get_job_by_id(
    db: AsyncSession,
    job_id: int
) -> dict:
    """
    Get a specific job by ID with account details.
    
    Args:
        db: Database session
        job_id: ID of the job to retrieve
        
    Returns:
        Job dict with account details
        
    Raises:
        HTTPException: If job not found
    """
    query = select(
        BusinessJob,
        Account.name.label("account_name"),
        Account.account_number.label("account_number"),
        Account.contact_person.label("account_contact_person"),
        Account.email.label("account_email"),
        Account.phone.label("account_phone"),
        User.first_name.label("sales_first_name"),
        User.last_name.label("sales_last_name")
    ).outerjoin(Account, BusinessJob.account_id == Account.id)\
     .outerjoin(User, BusinessJob.sales_person_id == User.id)\
     .where(BusinessJob.id == job_id)
    
    result = await db.execute(query)
    row = result.first()
    
    if not row:
        raise HTTPException(status_code=404, detail="Job not found")
    
    job = row[0]
    sales_person_name = f"{row[6]} {row[7]}" if row[6] and row[7] else None
    return {
        "id": job.id,
        "name": job.name,
        "job_number": job.job_number,
        "account_id": job.account_id,
        "account_name": row[1] if job.account_id else None,
        "account_number": row[2] if job.account_id else None,
        "account_contact_person": row[3] if job.account_id else None,
        "account_email": row[4] if job.account_id else None,
        "account_phone": row[5] if job.account_id else None,
        "description": job.description,
        "priority": job.priority,
        "start_date": job.start_date,
        "due_date": job.due_date,
        "project_value": job.project_value,
        "status_id": job.status_id,
        "sales_person_id": job.sales_person_id,
        "sales_person_name": sales_person_name,
        "sq_ft": job.sq_ft,
        "created_at": job.created_at,
        "created_by": job.created_by,
        "updated_at": job.updated_at,
        "updated_by": job.updated_by,
        "need_to_invoice": job.need_to_invoice,
        "invoice_note": job.invoice_note,
        "invoiced_at": job.invoiced_at.isoformat() if job.invoiced_at else None
    }

async def update_job(
    db: AsyncSession,
    job_id: int,
    job_data: JobUpdate,
    user_id: int,
    actor: Optional["audit.Actor"] = None,
) -> dict:
    """
    Update an existing job.
    
    Args:
        db: Database session
        job_id: ID of job to update
        job_data: Job update data (name, job_number, project_value, status_id)
        user_id: ID of user updating the job
        
    Returns:
        Updated Job dict with account details
        
    Raises:
        HTTPException: If job not found or job number already exists
    """
    # Get existing job
    result = await db.execute(select(BusinessJob).where(BusinessJob.id == job_id))
    job = result.scalar_one_or_none()
    
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    
    # Check job name uniqueness if being updated (NEW)
    if job_data.name and job_data.name != job.name:
        name_check = await db.execute(
            select(BusinessJob).where(BusinessJob.name == job_data.name)
        )
        if name_check.scalar_one_or_none():
            raise HTTPException(status_code=409, detail=f"Job name '{job_data.name}' already exists")
    
    # Check job number uniqueness if being updated
    if job_data.job_number and job_data.job_number != job.job_number:
        job_check = await db.execute(
            select(BusinessJob).where(BusinessJob.job_number == job_data.job_number)
        )
        if job_check.scalar_one_or_none():
            raise HTTPException(status_code=409, detail="Job number already exists")
    
    # Update fields
    update_data = job_data.model_dump(exclude_unset=True)
    old_values = {field: getattr(job, field) for field in update_data.keys()}
    for field, value in update_data.items():
        setattr(job, field, value)
    
    job.updated_at = app_now()
    job.updated_by = user_id

    # Only the fields that really changed are logged, with their before and after values.
    changed_fields, old_values, new_values = audit.diff(
        old_values, {field: getattr(job, field) for field in update_data.keys()}
    )
    if changed_fields:
        await save_audit_event(
            db=db,
            operation="UPDATE",
            resource_type="job",
            user_id=user_id,
            message=f"Updated job {job.name} (ID: {job.id})",
            record_id=job.id,
            changed_fields=changed_fields,
            old_values=old_values,
            new_values=new_values,
            activity_table_name="business_jobs",
            auto_commit=False,
            department=actor.department if actor else None,
            role=actor.role if actor else None,
        )
    
    await db.commit()
    await db.refresh(job)
    
    # Get account details
    account = None
    if job.account_id:
        account_result = await db.execute(
            select(Account).where(Account.id == job.account_id)
        )
        account = account_result.scalar_one_or_none()
    
    # Get sales person details
    sales_person = None
    if job.sales_person_id:
        sales_person_result = await db.execute(
            select(User).where(User.id == job.sales_person_id)
        )
        sales_person = sales_person_result.scalar_one_or_none()
    
    return {
        "id": job.id,
        "name": job.name,
        "job_number": job.job_number,
        "account_id": job.account_id,
        "account_name": account.name if account else None,
        "account_number": account.account_number if account else None,
        "account_contact_person": account.contact_person if account else None,
        "account_email": account.email if account else None,
        "account_phone": account.phone if account else None,
        "description": job.description,
        "priority": job.priority,
        "start_date": job.start_date,
        "due_date": job.due_date,
        "project_value": job.project_value,
        "status_id": job.status_id,
        "sales_person_id": job.sales_person_id,
        "sq_ft": job.sq_ft,
        "sales_person_name": f"{sales_person.first_name} {sales_person.last_name}" if sales_person else None,
        "created_at": job.created_at,
        "created_by": job.created_by,
        "updated_at": job.updated_at.isoformat() if job.updated_at else None,
        "updated_by": job.updated_by,
        "need_to_invoice": job.need_to_invoice,
        "invoice_note": job.invoice_note,
        "invoiced_at": job.invoiced_at.isoformat() if job.invoiced_at else None
    }


async def delete_job(
    db: AsyncSession,
    job_id: int,
    user_id: int,
    actor: Optional["audit.Actor"] = None,
) -> None:
    """
    Delete a job (soft delete by setting status to deleted).
    
    Args:
        db: Database session
        job_id: ID of job to delete
        user_id: ID of user deleting the job
        
    Raises:
        HTTPException: If job not found
    """
    result = await db.execute(select(BusinessJob).where(BusinessJob.id == job_id))
    job = result.scalar_one_or_none()
    
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    
    # Soft delete by setting status to deleted (status_id 3)
    old_values = {
        "status_id": job.status_id,
        "job_number": job.job_number,
        "name": job.name,
    }
    job.status_id = 3  # Deleted status
    job.updated_at = app_now()
    job.updated_by = user_id

    await save_audit_event(
        db=db,
        operation="DELETE",
        resource_type="job",
        user_id=user_id,
        message=f"Soft deleted job {job.name} (ID: {job.id})",
        record_id=job.id,
        changed_fields=["status_id"],
        old_values=old_values,
        new_values={"status_id": job.status_id},
        activity_table_name="business_jobs",
        auto_commit=False,
        department=actor.department if actor else None,
        role=actor.role if actor else None,
    )
    
    await db.commit()


async def get_job_count(
    db: AsyncSession,
    account_id: Optional[int] = None,
    status_id: Optional[int] = None
) -> int:
    """
    Get count of jobs with optional filtering.
    
    Args:
        db: Database session
        account_id: Filter by account ID
        status_id: Filter by status ID
        
    Returns:
        Count of jobs
    """
    from sqlalchemy import func
    
    query = select(func.count(BusinessJob.id))
    
    if account_id is not None:
        query = query.where(BusinessJob.account_id == account_id)
    if status_id is not None:
        query = query.where(BusinessJob.status_id == status_id)
    
    result = await db.execute(query)
    count = result.scalar()
    
    return count or 0


async def get_jobs_by_account(
    db: AsyncSession,
    account_id: int,
    skip: int = 0,
    limit: int = 100
) -> List[BusinessJob]:
    """
    Get all jobs for a specific account.
    
    Args:
        db: Database session
        account_id: ID of account to get jobs for
        skip: Number of records to skip
        limit: Maximum number of records to return
        
    Returns:
        List of Job objects
    """
    query = select(BusinessJob).where(BusinessJob.account_id == account_id)
    query = query.offset(skip).limit(limit).order_by(BusinessJob.created_at.desc())
    
    result = await db.execute(query)
    jobs = result.scalars().all()
    
    return jobs


async def check_job_number_exists(
    db: AsyncSession,
    job_number: str,
    exclude_job_id: Optional[int] = None
) -> bool:
    """
    Check if a job number already exists.
    
    Args:
        db: Database session
        job_number: Job number to check
        exclude_job_id: Optionally exclude a specific job ID from the check
        
    Returns:
        True if job number exists, False otherwise
    """
    query = select(BusinessJob).where(BusinessJob.job_number == job_number)
    
    if exclude_job_id is not None:
        query = query.where(BusinessJob.id != exclude_job_id)
    
    result = await db.execute(query)
    existing_job = result.scalar_one_or_none()
    
    return existing_job is not None

async def _audit_job_invoice_change(
    db: AsyncSession, job: BusinessJob, before: dict, user_id: int, operation: str, message: str,
    actor: Optional["audit.Actor"],
) -> None:
    changed_fields, old_values, new_values = audit.diff(before, audit.snapshot(job, before.keys()))
    if not changed_fields:
        return
    await save_audit_event(
        db=db,
        operation=operation,
        resource_type="job",
        user_id=user_id,
        message=message,
        record_id=job.id,
        changed_fields=changed_fields,
        old_values=old_values,
        new_values=new_values,
        activity_table_name="business_jobs",
        auto_commit=False,
        department=actor.department if actor else None,
        role=actor.role if actor else None,
    )


_INVOICE_FIELDS = ("need_to_invoice", "invoice_note", "invoiced_at")


async def toggle_job_invoice_flag(
    db: AsyncSession,
    job_id: int,
    user_id: int,
    note: Optional[str] = None,
    actor: Optional["audit.Actor"] = None,
):
    """Toggle need_to_invoice flag and optionally update invoice note"""
    result = await db.execute(select(BusinessJob).where(BusinessJob.id == job_id))
    job = result.scalar_one_or_none()
    
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    
    before = audit.snapshot(job, _INVOICE_FIELDS)
    # Toggle the flag
    job.need_to_invoice = not job.need_to_invoice
    job.updated_at = app_now()
    job.updated_by = user_id
    
    # Update invoice note if provided
    if note:
        job.invoice_note = note
    
    await _audit_job_invoice_change(
        db, job, before, user_id, "job_invoice_flag",
        f"Job {job.job_number} {'added to' if job.need_to_invoice else 'removed from'} Need To Invoice", actor,
    )
    await db.commit()
    await db.refresh(job)
    
    return {
        "job_id": job.id,
        "need_to_invoice": job.need_to_invoice,
        "invoice_note": job.invoice_note,
        "updated_at": job.updated_at.isoformat() if job.updated_at else None
    }

async def mark_job_invoiced(
    db: AsyncSession,
    job_id: int,
    user_id: int,
    invoiced_at: Optional[datetime] = None,
    actor: Optional["audit.Actor"] = None,
):
    result = await db.execute(select(BusinessJob).where(BusinessJob.id == job_id))
    job = result.scalar_one_or_none()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    
    before = audit.snapshot(job, _INVOICE_FIELDS)
    job.need_to_invoice = False
    job.invoiced_at = invoiced_at or app_now()
    job.updated_at = app_now()
    job.updated_by = user_id

    await _audit_job_invoice_change(
        db, job, before, user_id, "job_mark_invoiced", f"Job {job.job_number} marked as invoiced", actor
    )
    await db.commit()
    await db.refresh(job)

    return {
        "job_id": job.id,
        "need_to_invoice": job.need_to_invoice,
        "invoiced_at": job.invoiced_at.isoformat() if job.invoiced_at else None,
        "updated_at": job.updated_at.isoformat() if job.updated_at else None
    }
