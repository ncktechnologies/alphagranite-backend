"""add the Time in Stage report to Roles & Permissions

New report (M2 Reporting v2): time each FAB spent on the Job side and the Shop side.
It gets its own action menu ('time_in_stage'). Every role that can see the Turnaround
Times report gets the same access to it, since it shows the same stage days per FAB.

Revision ID: 20261226_120000
Revises: 20261222_100000
"""
from alembic import op


revision = "20261226_120000"
down_revision = "20261222_100000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        INSERT INTO action_menus (name, code, created_at, updated_at)
        SELECT 'Time in Stage', 'time_in_stage', NOW(), NOW()
        WHERE NOT EXISTS (SELECT 1 FROM action_menus WHERE code = 'time_in_stage')
        """
    )
    op.execute(
        """
        INSERT INTO role_permissions (permission_id, role_id, action_menu_id, created_at, updated_at)
        SELECT rp.permission_id, rp.role_id, new_menu.id, NOW(), NOW()
        FROM role_permissions rp
        JOIN action_menus old_menu ON old_menu.id = rp.action_menu_id
            AND (old_menu.code = 'turnaround_times' OR LOWER(old_menu.name) = 'turnaround times')
        CROSS JOIN (SELECT id FROM action_menus WHERE code = 'time_in_stage' ORDER BY id LIMIT 1) AS new_menu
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
        WHERE action_menu_id IN (SELECT id FROM action_menus WHERE code = 'time_in_stage')
        """
    )
    op.execute("DELETE FROM action_menus WHERE code = 'time_in_stage'")
