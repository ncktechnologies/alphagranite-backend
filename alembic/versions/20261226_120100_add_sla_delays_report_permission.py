"""add the SLA Delays report to Roles & Permissions

New report (M2 Reporting v2): which stages went over their SLA target, per FAB, job and
account. It gets its own action menu ('sla_delays'). Every role that can see the
Service Level report gets the same access to it.

Revision ID: 20261226_120100
Revises: 20261226_120000
"""
from alembic import op


revision = "20261226_120100"
down_revision = "20261226_120000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        INSERT INTO action_menus (name, code, created_at, updated_at)
        SELECT 'SLA Delays', 'sla_delays', NOW(), NOW()
        WHERE NOT EXISTS (SELECT 1 FROM action_menus WHERE code = 'sla_delays')
        """
    )
    op.execute(
        """
        INSERT INTO role_permissions (permission_id, role_id, action_menu_id, created_at, updated_at)
        SELECT rp.permission_id, rp.role_id, new_menu.id, NOW(), NOW()
        FROM role_permissions rp
        JOIN action_menus old_menu ON old_menu.id = rp.action_menu_id
            AND (old_menu.code = 'service_level' OR LOWER(old_menu.name) = 'service level')
        CROSS JOIN (SELECT id FROM action_menus WHERE code = 'sla_delays' ORDER BY id LIMIT 1) AS new_menu
        WHERE NOT EXISTS (
            SELECT 1 FROM role_permissions existing
            WHERE existing.role_id = rp.role_id AND existing.action_menu_id = new_menu.id
        )
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DELETE FROM role_permissions
        WHERE action_menu_id IN (SELECT id FROM action_menus WHERE code = 'sla_delays')
        """
    )
    op.execute("DELETE FROM action_menus WHERE code = 'sla_delays'")
