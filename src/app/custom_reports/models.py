from datetime import datetime
from typing import Any, Optional

from sqlalchemy import JSON, Column, ForeignKey, Integer
from sqlmodel import Field, SQLModel

from src.app.utils.helpers import app_now


class SavedReport(SQLModel, table=True):
    """A report a user built and saved.

    ``definition`` is the data set, columns, filters and sort, checked against the catalogue
    on save and again on every run. ``shared_role_ids`` are the roles that can open it.
    """

    __tablename__ = "saved_reports"

    id: Optional[int] = Field(default=None, primary_key=True)
    # Deleting a user removes their saved reports, so this table never blocks it.
    owner_id: int = Field(
        sa_column=Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    )
    name: str = Field(max_length=120)
    description: Optional[str] = Field(default=None, max_length=500)
    definition: Any = Field(sa_column=Column(JSON, nullable=False))
    shared_role_ids: Any = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    created_at: datetime = Field(default_factory=app_now)
    updated_at: datetime = Field(default_factory=app_now)
