"""add fabs.shop_est_completion_cleared_at

Shop Planning can now clear a FAB's est. completion date (PMVP P1-08). While this
is set, the date is not derived from the shop plans' scheduled end, so a cleared
date stays empty instead of falling back to old plan dates.

Revision ID: 20261222_100000
Revises: 20261119_110000
"""
import sqlalchemy as sa
from alembic import op


revision = "20261222_100000"
down_revision = "20261119_110000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("fabs", sa.Column("shop_est_completion_cleared_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    op.drop_column("fabs", "shop_est_completion_cleared_at")
