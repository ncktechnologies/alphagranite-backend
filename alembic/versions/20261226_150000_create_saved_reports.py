"""create saved_reports and add Custom Reports to Roles & Permissions

Customizable reports (SOW M7). Adds one new table and one new action menu
('custom_reports'); nothing that exists is changed. No role gets access: an administrator
grants it. Safe to leave in place when the feature is switched off or its code is removed.

Revision ID: 20261226_150000
Revises: 20261226_140200
"""
import sqlalchemy as sa
from alembic import op


revision = "20261226_150000"
down_revision = "20261226_140200"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "saved_reports",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("description", sa.String(length=500), nullable=True),
        sa.Column("definition", sa.JSON(), nullable=False),
        sa.Column("shared_role_ids", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_saved_reports_owner_id", "saved_reports", ["owner_id"])
    op.execute(
        """
        INSERT INTO action_menus (name, code, created_at, updated_at)
        SELECT 'Custom Reports', 'custom_reports', NOW(), NOW()
        WHERE NOT EXISTS (SELECT 1 FROM action_menus WHERE code = 'custom_reports')
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DELETE FROM role_permissions
        WHERE action_menu_id IN (SELECT id FROM action_menus WHERE code = 'custom_reports')
        """
    )
    op.execute("DELETE FROM action_menus WHERE code = 'custom_reports'")
    op.drop_index("ix_saved_reports_owner_id", table_name="saved_reports")
    op.drop_table("saved_reports")
