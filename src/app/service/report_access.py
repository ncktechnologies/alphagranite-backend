"""Which permission opens each report endpoint.

The web's Reports and Performance pages only list a report to people whose role can read it.
These are the same permission codes, checked where the figures are served, so a report can't
be opened by typing its address either. A new report endpoint must be added here:
tests/test_report_access.py fails for one that is missing.
"""
import re

from fastapi import Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.database import get_db
from src.app.database.action_menu import ActionMenu
from src.app.database.user import User
from src.app.middleware.jwt_auth import get_current_user
from src.app.utils.permissions import PermissionChecker

_INSTALLER_COST = "installer_labor_costs_weekly"

# Report name in /reports/owner/<name> -> permission code.
REPORT_PERMISSIONS = {
    "weekly-fabrication-labor-cost": "shop_labor_costs_weekly",
    "weekly-installer-labor-cost": _INSTALLER_COST,
    "weekly-installer-labor-cost-subs": _INSTALLER_COST,
    "weekly-installer-labor-cost-combined": _INSTALLER_COST,
    "installer-rates": _INSTALLER_COST,
    "overview": "stage_status",
    "stalled-install-jobs": "stage_status",
    "largest-jobs": "stage_status",
    "management-packet": "stage_status",
    "end-of-month-status": "stage_status",
    "redo-analysis": "redo_analysis",
    "shop-status": "shop_status",
    "revision-report": "revision_analysis",
    "shop-production-summary": "shop_production_summary",
    "install-performance": "install_performance",
    "weekly-trends": "install_template_trends",
    "installation-template": "installation_template",
    "installation-template-dashboard": "installation_template",
    "daily-completion": "completion_report",
    "daily-shop-completion": "completion_report",
    "daily-install-completion": "install_completion",
    "monthly-install-completion": "install_completion_monthly",
    "monthly-cut-completion": "shop_cut_completion_monthly",
    "turnaround-times": "turnaround_times",
    "service-level": "service_level",
    "service-level-settings": "sla_settings",
    "redos": "redos",
    "completed-work": "completed_work_report",
    "static-data": "sla_settings",
    "subcontractor-labor": "sla_settings",
}


def permission_for(path: str, path_params: dict) -> str | None:
    """Permission code for a report path such as /reports/owner/redo-analysis or /redos/{redo_id}."""
    parts = [part for part in path.split("/") if part and part not in {"api", "v1", "reports", "owner", "performance"}]
    if not parts:
        return None
    # The export endpoint gives out the report named in its address.
    name = str(path_params.get("report_key", "")).strip().lower() if parts[0] == "export" else parts[0]
    return REPORT_PERMISSIONS.get(name)


def _as_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


async def check_report_permission(key: str, db: AsyncSession, user: User) -> None:
    """Raise 403 unless one of the user's roles can read the report.

    Codes are typed in by hand when a permission is created ("Redos" has the code reportredo), so
    like the web this accepts a permission whose code or whose name matches.
    """
    if user.is_super_admin:
        return
    menus = (await db.execute(select(ActionMenu.code, ActionMenu.name))).all()
    codes = [menu.code for menu in menus if key in (menu.code, _as_key(menu.name))] or [key]
    for code in codes[:-1]:
        try:
            await PermissionChecker(code, "read")(db=db, current_user=user)
            return
        except HTTPException:
            continue
    await PermissionChecker(codes[-1], "read")(db=db, current_user=user)


async def require_report_access(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> None:
    code = permission_for(request.scope["route"].path, request.path_params)
    # An unknown export name is left to the endpoint, which answers that there is no such report.
    if code is not None:
        await check_report_permission(code, db, current_user)
