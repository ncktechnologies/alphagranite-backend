"""add Audit Log to Roles & Permissions

The Audit Log page and its API (GET /audit-trails) were open to super admins
only in the menu and to any signed-in user in the API. They now need Read on a
new action menu, 'audit_log' (the SOW's "audit.view" permission).

No role is given it here: super admins always have access, exactly as before,
and they can tick Audit Log -> Read for any other role in Roles & Permissions.

Revision ID: 20261226_140200
Revises: 20261226_140100
"""
from alembic import op


revision = "20261226_140200"
down_revision = "20261226_140100"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        INSERT INTO action_menus (name, code, created_at, updated_at)
        SELECT 'Audit Log', 'audit_log', NOW(), NOW()
        WHERE NOT EXISTS (SELECT 1 FROM action_menus WHERE code = 'audit_log')
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DELETE FROM role_permissions
        WHERE action_menu_id IN (SELECT id FROM action_menus WHERE code = 'audit_log')
        """
    )
    op.execute("DELETE FROM action_menus WHERE code = 'audit_log'")
