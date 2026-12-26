"""add audit_trails.fab_id

Links an audit entry to the FAB it belongs to, including entries on other
tables (templating and install schedules, shop plans, revisions). The FAB
activity timeline and the Audit Log's FAB filter read it through the index
instead of matching request paths.

Revision ID: 20261226_140100
Revises: 20261226_140000
"""
import sqlalchemy as sa
from alembic import op


revision = "20261226_140100"
down_revision = "20261226_140000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("audit_trails", sa.Column("fab_id", sa.Integer(), nullable=True))
    op.create_index("ix_audit_trails_fab_id", "audit_trails", ["fab_id"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_audit_trails_fab_id", table_name="audit_trails")
    op.drop_column("audit_trails", "fab_id")
