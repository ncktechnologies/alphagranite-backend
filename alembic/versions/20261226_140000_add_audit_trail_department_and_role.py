"""add audit_trails.department and audit_trails.role

Each audit entry now keeps the department and role of the person who made the
change, as they were at that moment (SOW M4 T1, R06: "which department turned
ON HOLD on"). Both are nullable: older rows and system rows have none.

Revision ID: 20261226_140000
Revises: 20261226_120100
"""
import sqlalchemy as sa
from alembic import op


revision = "20261226_140000"
down_revision = "20261226_120100"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("audit_trails", sa.Column("department", sa.String(length=255), nullable=True))
    op.add_column("audit_trails", sa.Column("role", sa.String(length=255), nullable=True))


def downgrade() -> None:
    op.drop_column("audit_trails", "role")
    op.drop_column("audit_trails", "department")
