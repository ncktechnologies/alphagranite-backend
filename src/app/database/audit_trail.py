from typing import Optional, List, Any
from datetime import datetime
from sqlalchemy import JSON, Column
from sqlmodel import SQLModel, Field
from src.app.utils.helpers import app_now

class AuditTrail(SQLModel, table=True):
    __tablename__ = "audit_trails"

    id: Optional[int] = Field(default=None, primary_key=True)
    activity_message: str
    operation: Optional[str] = Field(default=None, max_length=50)
    user_id: int = Field(foreign_key="users.id")
    resource_type: Optional[str] = Field(default=None, max_length=100)
    activity_table_name: Optional[str] = Field(default=None, max_length=255)
    record_id: Optional[int] = Field(default=None)
    changed_fields: Optional[List[str]] = Field(default=None, sa_column=Column(JSON, nullable=True))
    old_values: Optional[dict[str, Any]] = Field(default=None, sa_column=Column(JSON, nullable=True))
    new_values: Optional[dict[str, Any]] = Field(default=None, sa_column=Column(JSON, nullable=True))
    request_path: Optional[str] = Field(default=None, max_length=500)
    request_method: Optional[str] = Field(default=None, max_length=10)
    response_status_code: Optional[int] = Field(default=None)
    device_id: Optional[str] = Field(default=None, max_length=255)
    ip_address: Optional[str] = Field(default=None, max_length=45)
    browser: Optional[str] = Field(default=None, max_length=255)
    # Who did it, as it was at the time (a user can change department or role later).
    department: Optional[str] = Field(default=None, max_length=255)
    role: Optional[str] = Field(default=None, max_length=255)
    # The FAB this change belongs to, also for rows on other tables (schedules, plans, revisions),
    # so one FAB's activity timeline is a single indexed lookup.
    fab_id: Optional[int] = Field(default=None, index=True)
    created_at: datetime = Field(default_factory=app_now)
