from datetime import datetime, date, timedelta
from dataclasses import dataclass
from typing import List, Literal, Optional
from decimal import Decimal
import logging
import sqlalchemy as sa
from sqlalchemy.future import select
from sqlalchemy import func, or_, and_
from sqlalchemy.ext.asyncio import AsyncSession
from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from src.app.service import report_drill
from src.app.service.stage_guard import assert_no_running_timers_for_stage_move
from src.app.database.shop_cut_plan import ShopCutPlan
from src.app.database.work_station import WorkStation
from src.app.interface.generated_schemas import PlanningSection
from collections import defaultdict
import os

from src.app.database import get_db
from src.app.database.fab import Fab
from src.app.database.fab_notes import FabNotes
from src.app.database.business_job import BusinessJob
from src.app.database.account import Account
from src.app.database.department import Department
from src.app.database.user import User
from src.app.database.edge import Edge
from src.app.database.stone_type import StoneType
from src.app.database.stone_color import StoneColor
from src.app.database.stone_thickness import StoneThickness
from src.app.database.templating import Templating
from src.app.database.sales_ct import SalesCT
from src.app.database.cnc import CNCDrafting, CNCDraftingSession
from src.app.database.final_programming import FinalProgrammingSession
from src.app.database.slab_smith import SlabSmithSession
from src.app.database.status import Status
from src.app.interface.generated_schemas import InstallCompletion, ResurfaceScheduling, InstallScheduling, Revision
from src.app.interface.generated_schemas import ShopRevision

from src.app.interface.business_schemas import (
    FabCreate, FabUpdate, FabResponse, FabStageUpdate, ResurfaceSchedulingResponse, InstallSchedulingResponse,
    FabRemovalRequest, FabHoldRequest,
)
from src.app.interface.response_wrappers import SuccessResponse, error_response, success_response
from src.app.middleware.jwt_auth import get_current_user
from src.app.utils.helpers import app_now, to_app_tz, app_today
from src.app.utils.list_query import SortColumn, order_by_for, sort_direction
from src.app.utils.csv_export import (
    EXPORT_BATCH_SIZE, csv_response, ensure_within_export_limit, export_mode,
    resolve_export_columns, stream_csv,
)
from src.app.service.fab_list_export import (
    RESURFACING_SECTION_ID, SHOP_CUT_SECTION_IDS, fab_export_list, resurfacing_status_lines,
)
from src.app.service.notifications import schedule_est_completion_date_email
from src.app.utils.redo import apply_ag_redo_revenue, is_ag_redo
from src.app.utils.permissions import PermissionChecker
from src.app.database.fab_visibility import INCLUDE_REMOVED_FABS, REMOVED_FAB_STATUS_SLUGS
from src.app.database.audit_trail import AuditTrail
from src.app.service import fab_removal
from src.app.service import audit, fab_hold, fab_information
from src.app.service.job_crud import job_number_search_condition



router = APIRouter()
logger = logging.getLogger("fabs_router")

# Define the fab workflow stages in order (based on client workflow)
FAB_STAGES = [
    "templating",               # Stage 1: Templating
    "pre_draft_review",         # Stage 2: Pre-Draft Review
    "drafting",                 # Stage 3: Drafting
    "sales_ct",                 # Stage 4: SalesCT (SCT)
    "slab_smith_request",       # Stage 5: SlabSmith Request
    "final_programming",        # Stage 6: Final Programming
    "wj_programming",           # Stage 7: WJ Programming
    "cut_list",                 # Stage 8: Cut List
    "wj_scheduling",            # Stage 9: WJ Scheduling
    "resurface_scheduling",     # Stage 10: Resurface Scheduling
    "revision",                # Stage 11: Revisions
    "cost_of_stone",            # Stage 12: Cost of Stone
    "install_scheduling",       # Stage 13: Install Scheduling
    "install_completion",        # Stage 14: Install Completion (final stage)
    "cnc",           # Stage 15: CNC programming if needed
]

BASE_URL = os.getenv("BASE_URL", "https://api.ag.easybusiness.ng")
PUNCHOUT_REDIRECT_FAB_TYPES = (
    "PUNCHOUT-AG",
    "PUNCHOUT_BILLABLE",
    "PUNCHOUT-BILLABLE",
)

# Shop activity -> FAB form measurements that make it required (any > 0; NULL/blank = 0).
# HANDWORK is required whenever any of these measurements is > 0.
SHOP_PLAN_RULES = (
    ("CUT - WJ", ("wj_linft", "wj_miter_lnft")),        # WJ STR / WJ MITER LIN FT
    ("CUT - SAW", ("saw_cut_lnft", "saw_miter_lnft")),  # SAW STR / SAW MITER LIN FT
    ("EDGING", ("edging_linft",)),
    ("CNC", ("cnc_linft",)),
    ("MITER", ("miter_linft",)),
)
HANDWORK_PLAN = "HANDWORK"
# Planning section names that satisfy each activity (legacy "cut"/"wj" until every environment is renamed).
ACCEPTED_PLAN_NAMES = {
    "CUT - WJ": {"CUT - WJ", "WJ"},
    "CUT - SAW": {"CUT - SAW", "CUT"},
}


def _drafter_condition(drafter_id: int):
    """The drafter the Drafting and Final Programming widgets show: the latest drafting record's
    assignee (assigning a drafter doesn't update fabs.drafter_id). 0 = no drafter assigned."""
    return _latest_assignee_condition(_drafting_model(), drafter_id)


def _drafting_model():
    from src.app.database.drafting import Drafting  # local import, as elsewhere in this module
    return Drafting


def _latest_assignee_condition(model, assignee_id: int):
    """FABs whose most recent `model` record (drafting, CNC, SlabSmith) is assigned to
    assignee_id - the person the widget shows. 0 = no one assigned yet."""
    latest = (
        select(model.drafter_id)
        .where(model.fab_id == Fab.id)
        .order_by(model.created_at.desc(), model.id.desc())
        .limit(1)
        .scalar_subquery()
    )
    return latest.is_(None) if assignee_id == 0 else latest == assignee_id


def _normalize_shop_plan_name(plan_name: Optional[str]) -> str:
    return "".join(character for character in (plan_name or "").upper() if character.isalnum())


# Lowercased planning section names for the two cut stages; legacy "cut"/"wj" kept until every environment is renamed.
CUT_SAW_PLAN_NAMES = ("cut - saw", "cut")
CUT_WJ_PLAN_NAMES = ("cut - wj", "wj")
CUT_PLAN_NAMES = [*CUT_SAW_PLAN_NAMES, *CUT_WJ_PLAN_NAMES]


def _cut_plan_key(plan_name: Optional[str]) -> Optional[str]:
    """Map a planning section name to "cut" (saw) or "wj", or None when it isn't a cut stage."""
    normalized = (plan_name or "").strip().lower()
    if normalized in CUT_SAW_PLAN_NAMES:
        return "cut"
    if normalized in CUT_WJ_PLAN_NAMES:
        return "wj"
    return None


def _cut_plan_key_expr():
    """SQL counterpart of _cut_plan_key on PlanningSection.plan_name."""
    normalized = func.lower(func.trim(PlanningSection.plan_name))
    return sa.case(
        (normalized.in_(CUT_SAW_PLAN_NAMES), "cut"),
        (normalized.in_(CUT_WJ_PLAN_NAMES), "wj"),
    )


def _linear_feet(value) -> float:
    """FAB form measurement as a number; NULL, blank or unreadable counts as 0."""
    try:
        return float(value) if value not in (None, "") else 0.0
    except (TypeError, ValueError):
        return 0.0


def _find_missing_shop_plan_data_points(
    fab: Fab,
    update_data: dict,
    existing_plan_names: set[str],
) -> List[dict]:
    """Required shop activities with no plan yet, in shop order, each with the
    FAB form values that require it."""
    planned = {_normalize_shop_plan_name(name) for name in existing_plan_names}

    def measured(field: str) -> float:
        return _linear_feet(update_data.get(field, getattr(fab, field, None)))

    def is_planned(activity: str) -> bool:
        accepted = ACCEPTED_PLAN_NAMES.get(activity, {activity})
        return not planned.isdisjoint(_normalize_shop_plan_name(name) for name in accepted)

    missing = []
    any_measured: dict[str, float] = {}
    for activity, fields in SHOP_PLAN_RULES:
        values = {field: measured(field) for field in fields if measured(field) > 0}
        any_measured.update(values)
        if values and not is_planned(activity):
            missing.append({"required_planning_section": activity, "fields": values})
    if any_measured and not is_planned(HANDWORK_PLAN):
        missing.append({"required_planning_section": HANDWORK_PLAN, "fields": any_measured})
    return missing


async def _validate_shop_plans_for_completion_date(
    db: AsyncSession,
    fab: Fab,
    update_data: dict,
) -> Optional[JSONResponse]:
    result = await db.execute(
        select(PlanningSection.plan_name)
        .join(ShopCutPlan, ShopCutPlan.planning_section_id == PlanningSection.id)
        .where(ShopCutPlan.fab_id == fab.id)
    )
    existing_plan_names = {row[0] for row in result.all() if row[0]}
    missing_data_points = _find_missing_shop_plan_data_points(
        fab,
        update_data,
        existing_plan_names,
    )

    if not missing_data_points:
        return None

    required_sections = [item["required_planning_section"] for item in missing_data_points]
    return error_response(
        f"Missing plans: {', '.join(required_sections)}",
        400,
        errors={
            "note": "Plan these shop activities before setting the shop est. completion date.",
            "missing_data_points": missing_data_points,
            "required_planning_sections": required_sections,
        },
    )


def _install_to_schedule_filter():
    return or_(
        and_(
            Fab.current_stage == "install_scheduling",
            ~Fab.fab_type.in_(PUNCHOUT_REDIRECT_FAB_TYPES),
        ),
        and_(
            Fab.current_stage == "resurface_scheduling",
            Fab.shop_date_schedule.isnot(None),
        ),
    )


def _final_programming_required_filter():
    # Final programming is skipped when the FAB was created with "Final programming
    # not needed" or the cut list marked it not needed.
    return and_(
        Fab.final_programming_needed.isnot(False),
        Fab.fp_not_needed.isnot(True),
    )


def _pending_final_programming_filter():
    return or_(
        Fab.current_stage == "final_programming",
        and_(
            Fab.current_stage == "cut_list",
            Fab.shop_date_schedule.isnot(None),
            Fab.final_programming_complete.is_(False),
            _final_programming_required_filter(),
        ),
    )


def _effective_cut_list_filter():
    cut_or_wj_plan_exists = (
        select(ShopCutPlan.id)
        .join(PlanningSection, PlanningSection.id == ShopCutPlan.planning_section_id)
        .where(
            ShopCutPlan.fab_id == Fab.id,
            func.lower(func.trim(PlanningSection.plan_name)).in_(CUT_PLAN_NAMES),
        )
        .exists()
    )

    incomplete_cut_or_wj_plan_exists = (
        select(ShopCutPlan.id)
        .join(PlanningSection, PlanningSection.id == ShopCutPlan.planning_section_id)
        .where(
            ShopCutPlan.fab_id == Fab.id,
            func.lower(func.trim(PlanningSection.plan_name)).in_(CUT_PLAN_NAMES),
            func.coalesce(ShopCutPlan.work_percentage, 0) < 100,
        )
        .exists()
    )

    needs_cut_list_visibility_by_plan = or_(
        ~cut_or_wj_plan_exists,
        incomplete_cut_or_wj_plan_exists,
    )

    return or_(
        Fab.current_stage == "cut_list",
        and_(
            Fab.current_stage == "shop",
            needs_cut_list_visibility_by_plan,
        ),
    )


def _active_shop_cut_plan_visibility_filter():
    """Visibility for current_stage=shop listing.

    Rules:
        - Keep FAB visible in Shop Planning while any shop cut plan row is incomplete
          (work_percentage < 100), even if shop_est_completion_date is set.
                - Keep FABs whose plans are all 100% visible until shop_est_completion_date is set.
                - Remove fully planned FABs only after shop_est_completion_date is set.
        - Include FABs still in current_stage=cut_list when cutlist_complete=true and
          they either have no shop plans yet or at least one incomplete shop plan row.
        - Include FABs from any stage that still have incomplete shop plan rows.
        - Include FABs from any stage except install_completion whose shop plans are all
          100% but still have no shop_est_completion_date, so the missing date gets set
          (flagged as needs_shop_est_date in the list response).
    """

    has_shop_plan_exists = (
        select(ShopCutPlan.id)
        .where(ShopCutPlan.fab_id == Fab.id)
        .limit(1)
        .exists()
    )

    any_incomplete_shop_plan_exists = (
        select(ShopCutPlan.id)
        .where(
            ShopCutPlan.fab_id == Fab.id,
            func.coalesce(ShopCutPlan.work_percentage, 0) < 100,
        )
        .limit(1)
        .exists()
    )

    has_active_shop_plan_work = or_(
        ~has_shop_plan_exists,
        any_incomplete_shop_plan_exists,
    )

    shop_stage_visibility = and_(
        Fab.current_stage == "shop",
        or_(
            has_active_shop_plan_work,
            Fab.shop_est_completion_date.is_(None),
        ),
    )

    cut_list_ready_for_shop_visibility = and_(
        Fab.current_stage == "cut_list",
        Fab.cutlist_complete.is_(True),
        has_active_shop_plan_work,
    )

    # Include FABs from any stage with incomplete shop plans
    any_stage_with_incomplete_shop_plans = any_incomplete_shop_plan_exists

    completed_plans_missing_est_date = and_(
        has_shop_plan_exists,
        ~any_incomplete_shop_plan_exists,
        Fab.shop_est_completion_date.is_(None),
        Fab.current_stage.is_distinct_from("install_completion"),
    )

    return or_(
        shop_stage_visibility,
        cut_list_ready_for_shop_visibility,
        any_stage_with_incomplete_shop_plans,
        completed_plans_missing_est_date,
    )


def _needs_shop_est_date(fab_dict: dict, plans: List[dict]) -> bool:
    """All shop plans are done but no shop estimate date has been set yet."""
    return (
        bool(plans)
        and all((p.get("work_percentage") or 0) >= 100 for p in plans)
        and not fab_dict.get("shop_est_completion_date")
    )


def _pending_cnc_widget_filter():
    latest_cnc_completed = (
        select(CNCDrafting.is_completed)
        .where(CNCDrafting.fab_id == Fab.id)
        .order_by(CNCDrafting.created_at.desc(), CNCDrafting.id.desc())
        .limit(1)
        .scalar_subquery()
    )

    return and_(
        Fab.current_stage.is_distinct_from("install_completion"),
        Fab.cnc_linft.isnot(None),
        Fab.cnc_linft > 0,
        or_(
            latest_cnc_completed.is_(None),
            latest_cnc_completed.is_(False),
        ),
    )


def _pending_install_scheduling_widget_filter():
    already_scheduled_for_install_exists = (
        select(InstallScheduling.id)
        .where(
            InstallScheduling.fab_id == Fab.id,
            InstallScheduling.installer_id.isnot(None),
            InstallScheduling.scheduled_install_date.isnot(None),
        )
        .exists()
    )
    return and_(
        Fab.current_stage.is_distinct_from("install_completion"),
        or_(
            Fab.shop_est_completion_date.isnot(None),
            Fab.fab_type.in_(PUNCHOUT_REDIRECT_FAB_TYPES),
        ),
        ~already_scheduled_for_install_exists,
    )


def _add_total_cut_lnft(fab_dict: dict) -> None:
    # Uses wj_linft (existing model field), with fallback to wj_lnft if present.
    saw_cut_lnft = float(fab_dict.get("saw_cut_lnft") or 0.0)
    wj_lnft = float(fab_dict.get("wj_linft") or fab_dict.get("wj_lnft") or 0.0)
    fab_dict["total_cut_lnft"] = saw_cut_lnft + wj_lnft


def _add_gp(fab_dict: dict) -> None:
    revenue = fab_dict.get("revenue")
    cost_of_stone = fab_dict.get("cost_of_stone")
    existing_gp = fab_dict.get("gp")

    # If both source values are missing from this payload, preserve any existing gp value.
    if revenue is None and cost_of_stone is None:
        if existing_gp is None:
            fab_dict["gp"] = None
        else:
            try:
                fab_dict["gp"] = round(float(existing_gp), 2)
            except (TypeError, ValueError):
                fab_dict["gp"] = None
        return

    try:
        revenue_value = float(revenue) if revenue is not None else 0.0
    except (TypeError, ValueError):
        revenue_value = 0.0

    try:
        cost_of_stone_value = float(cost_of_stone) if cost_of_stone is not None else 0.0
    except (TypeError, ValueError):
        cost_of_stone_value = 0.0

    fab_dict["gp"] = round(revenue_value - cost_of_stone_value, 2)


def _compute_fab_progress_fields(plans: List[dict]) -> tuple[Optional[str], float]:
    """
    Returns:
    - estimated_completion_date: latest scheduled end across plan stages
    - percentage_completion: average work_percentage across all plan stages
      formula: total % / total stage count
    """
    if not plans:
        return None, 0.0

    total_percent = 0.0
    stage_count = len(plans)
    latest_end_dt: Optional[datetime] = None

    for p in plans:
        # percentage completion per stage (None treated as 0)
        wp = p.get("work_percentage")
        total_percent += float(wp) if wp is not None else 0.0

        # scheduled end = scheduled_end_date if present, else start + estimated_hours
        candidate_end: Optional[datetime] = None
        scheduled_end = p.get("scheduled_end_date")
        if scheduled_end:
            try:
                candidate_end = scheduled_end if isinstance(scheduled_end, datetime) else to_app_tz(datetime.fromisoformat(str(scheduled_end)))
            except Exception:
                candidate_end = None
        if candidate_end is None:
            scheduled_start = p.get("scheduled_start_date")
            estimated_hours = p.get("estimated_hours")
            if scheduled_start:
                try:
                    start_dt = to_app_tz(datetime.fromisoformat(scheduled_start))
                    if estimated_hours is not None:
                        candidate_end = start_dt + timedelta(hours=float(estimated_hours))
                    else:
                        candidate_end = start_dt
                except Exception:
                    candidate_end = None

        # fallback to actual_end_date if needed
        if candidate_end is None and p.get("actual_end_date"):
            try:
                candidate_end = to_app_tz(datetime.fromisoformat(p["actual_end_date"]))
            except Exception:
                candidate_end = None

        if candidate_end and (latest_end_dt is None or candidate_end > latest_end_dt):
            latest_end_dt = candidate_end

    avg_percent = round((total_percent / stage_count), 2) if stage_count > 0 else 0.0
    estimated_completion_date = latest_end_dt.isoformat() if latest_end_dt else None
    return estimated_completion_date, avg_percent


def _coalesce_shop_est_completion_date(
    shop_est_completion_date: Optional[str],
    plans: List[dict],
    cleared_at=None,
) -> Optional[str]:
    """Use stored shop estimate date first; otherwise derive from latest shop plan scheduled end.

    A date someone deliberately cleared (cleared_at set) stays empty: the job went wrong
    and nobody knows when the shop will get to it, so the old plan dates don't count.
    """
    if shop_est_completion_date:
        return shop_est_completion_date
    if cleared_at:
        return None

    latest_plan_end: Optional[datetime] = None
    for p in plans:
        candidate_end: Optional[datetime] = None
        scheduled_end = p.get("scheduled_end_date")
        if scheduled_end:
            try:
                candidate_end = (
                    scheduled_end
                    if isinstance(scheduled_end, datetime)
                    else to_app_tz(datetime.fromisoformat(str(scheduled_end)))
                )
            except Exception:
                candidate_end = None
        if candidate_end is None:
            scheduled_start = p.get("scheduled_start_date")
            if not scheduled_start:
                continue
            try:
                start_dt = (
                    scheduled_start
                    if isinstance(scheduled_start, datetime)
                    else to_app_tz(datetime.fromisoformat(str(scheduled_start)))
                )
            except Exception:
                continue
            estimated_hours = p.get("estimated_hours")
            try:
                candidate_end = (
                    start_dt + timedelta(hours=float(estimated_hours))
                    if estimated_hours is not None
                    else start_dt
                )
            except Exception:
                candidate_end = start_dt
            if not candidate_end:
                continue

        if latest_plan_end is None or candidate_end > latest_plan_end:
            latest_plan_end = candidate_end

    try:
        return latest_plan_end.date().isoformat() if latest_plan_end else None
    except Exception:
        return None


def _get_shop_current_stage(plans: List[dict]) -> Optional[str]:
    """
    Get the current active shop stage (first incomplete plan by sequence).
    Returns the plan_name of the first plan where work_percentage < 100.
    If all plans are completed, returns the last plan's name.
    If no plans exist, returns None.
    """
    if not plans:
        return None

    # Sort plans by sequence to ensure order
    sorted_plans = sorted(plans, key=lambda p: p.get("sequence") or 0)

    # Find first incomplete plan (work_percentage < 100)
    for p in sorted_plans:
        work_pct = p.get("work_percentage")
        if work_pct is None or float(work_pct) < 100:
            plan_name = p.get("plan_name")
            return plan_name if plan_name else None

    # If all plans are completed, return the last plan's name
    if sorted_plans:
        return sorted_plans[-1].get("plan_name")

    return None


async def _transition_completed_cutlist_fabs_to_shop(
    db: AsyncSession,
    updated_by: Optional[int],
) -> None:
    rows = (
        await db.execute(
            select(
                ShopCutPlan.fab_id,
                PlanningSection.plan_name,
                ShopCutPlan.work_percentage,
            )
            .join(Fab, Fab.id == ShopCutPlan.fab_id)
            .join(PlanningSection, PlanningSection.id == ShopCutPlan.planning_section_id)
            .where(
                Fab.current_stage == "cut_list",
                func.lower(func.trim(PlanningSection.plan_name)).in_(CUT_PLAN_NAMES),
            )
        )
    ).all()

    completed_sections_by_fab: dict[int, set[str]] = defaultdict(set)
    for fab_id, plan_name, work_percentage in rows:
        cut_key = _cut_plan_key(plan_name)
        if cut_key and int(work_percentage or 0) >= 100:
            completed_sections_by_fab[fab_id].add(cut_key)

    eligible_fab_ids = [
        fab_id
        for fab_id, completed_sections in completed_sections_by_fab.items()
        if {"cut", "wj"}.issubset(completed_sections)
    ]

    if not eligible_fab_ids:
        return

    fabs_to_update = (
        await db.execute(select(Fab).where(Fab.id.in_(eligible_fab_ids)))
    ).scalars().all()

    cnc_required_fab_ids = [
        fab.id
        for fab in fabs_to_update
        if fab.cnc_linft is not None and fab.cnc_linft > 0
    ]

    latest_cnc_by_fab: dict[int, tuple[bool, Optional[datetime], Optional[datetime]]] = {}
    if cnc_required_fab_ids:
        cnc_rows = (
            await db.execute(
                select(
                    CNCDrafting.fab_id,
                    CNCDrafting.is_completed,
                    CNCDrafting.updated_at,
                    CNCDrafting.created_at,
                )
                .where(CNCDrafting.fab_id.in_(cnc_required_fab_ids))
                .order_by(CNCDrafting.fab_id, CNCDrafting.created_at.desc(), CNCDrafting.id.desc())
            )
        ).all()

        for fab_id, is_completed, updated_at, created_at in cnc_rows:
            # Keep only the latest CNC submission row per FAB.
            if fab_id not in latest_cnc_by_fab:
                latest_cnc_by_fab[fab_id] = (bool(is_completed), updated_at, created_at)

    # Opening the list does this; the entry is on whoever opened it and says it was automatic.
    changes = audit.ChangeLog(db, updated_by)
    updated = False
    for fab in fabs_to_update:
        if fab.current_stage != "cut_list":
            continue

        if not fab.cutlist_complete:
            continue

        cnc_required = fab.cnc_linft is not None and fab.cnc_linft > 0
        if cnc_required:
            cnc_state = latest_cnc_by_fab.get(fab.id)
            if not cnc_state:
                continue

            cnc_completed, _cnc_updated_at, _cnc_created_at = cnc_state
            if not cnc_completed:
                continue

        changes.watch(
            fab, audit.FAB_STAGE_CHANGE, f"FAB {fab.id} moved to Shop automatically: its cut plans are finished"
        )
        fab.current_stage = "shop"
        fab.next_stage = None
        fab.updated_at = app_now()
        fab.updated_by = updated_by
        updated = True

    if updated:
        await changes.save()
        await db.commit()

def _stage_filter_condition(stage_name: str, plan_view: Optional[str] = None):
    """
    Stage visibility rule:
    - install_completion uses exact stage match
    - install_scheduling uses its redirected visibility rule
    - final_programming includes pending cut_list FABs with a shop date
    - cut_list excludes FABs counted as pending final_programming
    - shop shows FABs with incomplete plans or a missing shop estimate, or all shop FABs when plan_view='all'
    - all other stages use exact stage match
    """
    _is_all_plan_view = isinstance(plan_view, str) and plan_view.strip().lower() == "all"
    if stage_name == "shop" and _is_all_plan_view:
        return Fab.current_stage == stage_name
    if stage_name == "install_completion":
        completed_install_schedule_exists = (
            select(InstallScheduling.id)
            .where(
                InstallScheduling.fab_id == Fab.id,
                InstallScheduling.is_completed.is_(True),
            )
            .exists()
        )
        return and_(
            Fab.current_stage == "install_completion",
            ~completed_install_schedule_exists,
        )
    if stage_name == "install_scheduling":
        return and_(
            Fab.current_stage == "install_scheduling",
            ~Fab.fab_type.in_(PUNCHOUT_REDIRECT_FAB_TYPES),
        )
    if stage_name == "final_programming":
        return _pending_final_programming_filter()
    if stage_name == "cut_list":
        return _effective_cut_list_filter()
    if stage_name == "shop":
        return _active_shop_cut_plan_visibility_filter()
    return Fab.current_stage == stage_name


def _normalize_installer_install_completion_date_filter(date_filter: Optional[str]) -> Optional[str]:
    if not isinstance(date_filter, str):
        return None
    normalized_filter = date_filter.strip().lower()
    return normalized_filter or None


def _install_scheduling_installer_match(user_id: int):
    return or_(
        InstallScheduling.installer_id == user_id,
        InstallScheduling.extra_crew_1_id == user_id,
        InstallScheduling.extra_crew_2_id == user_id,
        InstallScheduling.extra_crew_3_id == user_id,
    )


def _installer_assignment_filter(installer_id: int):
    return (
        select(InstallScheduling.id)
        .where(
            InstallScheduling.fab_id == Fab.id,
            _install_scheduling_installer_match(installer_id),
        )
        .exists()
    )


def _installer_install_scheduling_filter(user_id: int, date_filter: Optional[str]):
    conditions = [
        InstallScheduling.fab_id == Fab.id,
        _install_scheduling_installer_match(user_id),
    ]

    scheduled_date = sa.cast(InstallScheduling.scheduled_install_date, sa.Date)
    today = app_today()
    if date_filter == "today":
        conditions.append(scheduled_date == today)
    elif date_filter == "next_day":
        conditions.append(scheduled_date == today + timedelta(days=1))
    elif date_filter == "previous_job":
        conditions.append(scheduled_date < today)

    return select(InstallScheduling.id).where(*conditions).exists()


def _completed_install_status_filter():
    has_shop_plan_exists = (
        select(ShopCutPlan.id)
        .where(ShopCutPlan.fab_id == Fab.id)
        .limit(1)
        .exists()
    )
    incomplete_shop_plan_exists = (
        select(ShopCutPlan.id)
        .where(
            ShopCutPlan.fab_id == Fab.id,
            func.coalesce(ShopCutPlan.work_percentage, 0) < 100,
        )
        .limit(1)
        .exists()
    )
    completed_install_exists = (
        select(InstallCompletion.id)
        .where(
            InstallCompletion.fab_id == Fab.id,
            InstallCompletion.is_completed.is_(True),
        )
        .limit(1)
        .exists()
    )
    completed_install_schedule_exists = (
        select(InstallScheduling.id)
        .where(
            InstallScheduling.fab_id == Fab.id,
            InstallScheduling.is_completed.is_(True),
        )
        .limit(1)
        .exists()
    )

    return and_(
        has_shop_plan_exists,
        ~incomplete_shop_plan_exists,
        completed_install_exists,
        completed_install_schedule_exists,
    )


def _install_status_filter(install_status: str):
    completed_condition = _completed_install_status_filter()
    if install_status == "complete":
        return completed_condition
    return ~completed_condition


def _needs_slabsmith(
    slab_smith_ag_needed: Optional[bool] = None,
    slab_smith_cust_needed: Optional[bool] = None,
) -> bool:
    return bool(slab_smith_ag_needed) or bool(slab_smith_cust_needed)

def get_next_stage(
    current_stage: str,
    drafting_needed: Optional[bool] = None,
    slab_smith_ag_needed: Optional[bool] = None,
    slab_smith_cust_needed: Optional[bool] = None,
) -> Optional[str]:
    if not current_stage:
        return "templating"

    if current_stage == "pre_draft_review":
        # Skip drafting when it is explicitly not needed.
        return "sales_ct" if drafting_needed is False else "drafting"

    if current_stage == "drafting":
        return "sales_ct"

    if current_stage == "sales_ct":
        needs_slabsmith = _needs_slabsmith(slab_smith_ag_needed, slab_smith_cust_needed)
        return "slab_smith_request" if needs_slabsmith else "final_programming"

    try:
        current_index = FAB_STAGES.index(current_stage)
        next_index = current_index + 1
        return FAB_STAGES[next_index] if next_index < len(FAB_STAGES) else None
    except ValueError:
        return "templating"


async def get_plans_map_for_fabs(db: AsyncSession, fab_ids: List[int]) -> dict[int, list[dict]]:
    if not fab_ids:
        return {}

    q = (
        select(
            ShopCutPlan,
            Fab.fab_type.label("fab_type"),
            WorkStation.name.label("workstation_name"),
            PlanningSection.plan_name.label("plan_name"),
            User.first_name.label("operator_first_name"),
            User.last_name.label("operator_last_name"),
        )
        .join(Fab, Fab.id == ShopCutPlan.fab_id)
        .join(WorkStation, WorkStation.id == ShopCutPlan.workstation_id, isouter=True)
        .join(PlanningSection, PlanningSection.id == ShopCutPlan.planning_section_id, isouter=True)
        .join(User, User.id == ShopCutPlan.user_id, isouter=True)
        .where(ShopCutPlan.fab_id.in_(fab_ids))
        .order_by(ShopCutPlan.fab_id, ShopCutPlan.sequence.asc(), ShopCutPlan.id.asc())
    )
    rows = (await db.execute(q)).all()

    from src.app.routers.shop_cut_plan import get_plan_timer_states
    timer_states = await get_plan_timer_states(db, [row[0] for row in rows])

    def _effective_scheduled_end_iso(plan_obj: ShopCutPlan) -> Optional[str]:
            if getattr(plan_obj, "scheduled_end_date", None):
                return plan_obj.scheduled_end_date.isoformat()
            if plan_obj.scheduled_start_date and plan_obj.estimated_hours is not None:
                try:
                    return (plan_obj.scheduled_start_date + timedelta(hours=float(plan_obj.estimated_hours))).isoformat()
                except Exception:
                    return None
            return None

    plans_map: dict[int, list[dict]] = defaultdict(list)
    for row in rows:
        p = row[0]
        plans_map[p.fab_id].append({
            "id": p.id,
            "fab_id": p.fab_id,
            "fab_type": row.fab_type,
            "sequence": p.sequence,
            "workstation_id": p.workstation_id,
            "workstation_name": row.workstation_name,
            "planning_section_id": p.planning_section_id,
            "plan_name": row.plan_name,
            "operator_id": p.user_id,
            "operator_name": (
                f"{row.operator_first_name} {row.operator_last_name}".strip()
                if row.operator_first_name else None
            ),
            "estimated_hours": p.estimated_hours,
            "scheduled_start_date": p.scheduled_start_date.isoformat() if p.scheduled_start_date else None,
            "scheduled_end_date": _effective_scheduled_end_iso(p),
            "actual_start_date": p.actual_start_date.isoformat() if p.actual_start_date else None,
            "actual_end_date": p.actual_end_date.isoformat() if p.actual_end_date else None,
            "work_percentage": p.work_percentage,
            "notes": p.notes,
            "created_at": p.created_at.isoformat() if p.created_at else None,
            "updated_at": p.updated_at.isoformat() if p.updated_at else None,
            "timer": timer_states.get(p.id),
        })

    return plans_map


async def get_stage_completion_data(db: AsyncSession, fab_id: int, current_stage: Optional[str]) -> dict:
    """
    Check if current stage is complete and return stage-specific data.
    
    Stage completion rules:
    - templating: Complete when templating schedule exists with is_completed=True
    - pre_draft_review: Complete when pre-draft review is approved
    - drafting: Complete when drafting is completed
    - sales_ct: Complete when SCT is done
    - slab_smith_request: Complete when SlabSmith request is processed
    - final_programming: Complete when final programming is done
    - wj_programming: Complete when WJ programming is done
    - cut_list: Complete when cut list is generated
    - wj_scheduling: Complete when WJ is scheduled
    - resurface_scheduling: Complete when resurfacing is scheduled
    - revisions: Complete when revisions are done
    - cost_of_stone: Complete when cost is calculated
    - install_scheduling: Complete when installation is scheduled
    - install_completion: Complete when installation is done (final stage)
    """
    stage_info = {
        "is_complete": False,
        "stage_data": None
    }
    
    if not current_stage:
        return stage_info
    
    # Check templating stage completion
    if current_stage == "templating":
        query = select(Templating).where(
            Templating.fab_id == fab_id,
            Templating.is_templating_schedule == True
        ).order_by(Templating.id.desc()).limit(1)
        result = await db.execute(query)
        templating = result.scalar_one_or_none()
        
        if templating:
            technician = await db.get(User, templating.technician_id) if templating.technician_id else None
            status = await db.get(Status, templating.status_id) if templating.status_id else None

            stage_info["is_complete"] = templating.is_completed
            stage_info["stage_data"] = {
                "templating_id": templating.id,
                "technician_id": templating.technician_id,
                "technician_name": f"{technician.first_name} {technician.last_name}" if technician else None,
                "schedule_start_date": templating.schedule_start_date.isoformat() if templating.schedule_start_date else None,
                "schedule_due_date": templating.schedule_due_date.isoformat() if templating.schedule_due_date else None,
                "actual_start_date": templating.actual_start_date.isoformat() if templating.actual_start_date else None,
                "duration": templating.duration,
                "total_sqft": templating.total_sqft,
                "notes": templating.notes,
                "is_templating_schedule": templating.is_templating_schedule,
                "is_completed": templating.is_completed,
                "rescheduled": templating.rescheduled,
                "status_id": templating.status_id,
                "status_name": status.name if status else None,
                "created_at": templating.created_at.isoformat() if templating.created_at else None,
                "updated_at": templating.updated_at.isoformat() if templating.updated_at else None,
                "updated_by": templating.updated_by
            }
    
    # Add more stage completion checks as needed for other stages
    # For now, other stages default to is_complete=False
    
    return stage_info


async def get_fab_notes(db: AsyncSession, fab_id: int) -> List[dict]:
    """Get last 10 fab notes for a given FAB"""
    from sqlalchemy.orm import aliased
    
    CreatorUser = aliased(User)
    UpdaterUser = aliased(User)
    
    query = select(
        FabNotes,
        CreatorUser.first_name.label("creator_first_name"),
        CreatorUser.last_name.label("creator_last_name"),
        CreatorUser.profile_image_id.label("creator_profile_image_id"),
        UpdaterUser.first_name.label("updater_first_name"),
        UpdaterUser.last_name.label("updater_last_name"),
        UpdaterUser.profile_image_id.label("updater_profile_image_id")
    ).where(FabNotes.fab_id == fab_id)
    
    query = query.join(CreatorUser, FabNotes.created_by == CreatorUser.id, isouter=True)
    query = query.join(UpdaterUser, FabNotes.updated_by == UpdaterUser.id, isouter=True)
    query = query.order_by(FabNotes.created_at.desc()).limit(10)
    
    result = await db.execute(query)
    rows = result.all()
    
    notes = []
    for row in rows:
        fab_note = row[0]
        creator_first = row[1]
        creator_last = row[2]
        creator_profile_image_id = row[3]
        updater_first = row[4]
        updater_last = row[5]
        updater_profile_image_id = row[6]
        creator_profile_image_url = (
            f"{BASE_URL}/api/v1/files/{creator_profile_image_id}/view"
            if creator_profile_image_id
            else None
        )
        updater_profile_image_url = (
            f"{BASE_URL}/api/v1/files/{updater_profile_image_id}/view"
            if updater_profile_image_id
            else None
        )
        
        note_dict = {
            "id": fab_note.id,
            "fab_id": fab_note.fab_id,
            "stage": fab_note.stage,
            "note": fab_note.note,
            "created_by": fab_note.created_by,
            "created_by_name": f"{creator_first} {creator_last}" if creator_first else None,
            "created_by_profile_image_id": creator_profile_image_id,
            "created_by_profile_image_url": creator_profile_image_url,
            "created_at": fab_note.created_at.isoformat() if fab_note.created_at else None,
            "updated_at": fab_note.updated_at.isoformat() if fab_note.updated_at else None,
            "updated_by": fab_note.updated_by,
            "updated_by_name": f"{updater_first} {updater_last}" if updater_first else None,
            "updated_by_profile_image_id": updater_profile_image_id,
            "updated_by_profile_image_url": updater_profile_image_url,
        }
        notes.append(note_dict)
    
    return notes


STONE_ACTIVE_STATUS_ID = 1  # status.value_id "Active" for stone types and colors


def _assert_active_stone_option(option, label: str) -> None:
    """Inactive stone types/colors can't be picked for a FAB."""
    if option is not None and option.status_id != STONE_ACTIVE_STATUS_ID:
        # Raised (not returned) so it also stops update_fab; {"message": ...} is what the web toast shows.
        raise HTTPException(
            status_code=400,
            detail={"success": False, "message": f'The {label} "{option.name}" is inactive. Choose an active {label}.'},
        )


@router.post("/fabs", response_model=SuccessResponse[FabResponse], status_code=201)
async def create_fab(
    fab_data: FabCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Create a new fab with validation"""
    
    # Validate all foreign key relationships
    # Job validation
    job = await db.get(BusinessJob, fab_data.job_id)
    if not job:
        return error_response("Job not found", 404)
    # New FAB IDs only go on Active jobs (not Completed or Inactive ones).
    active_job_status = (await db.execute(
        select(Status.value_id).where(Status.slug == "active")
    )).scalar_one_or_none()
    if job.status_id != active_job_status:
        return error_response(
            f"Job {job.job_number} is not Active, so FAB IDs can't be created on it. "
            "Set the job back to Active in Manage Jobs first.",
            400,
        )
    
    # Sales person validation
    sales_person = await db.get(User, fab_data.sales_person_id)
    if not sales_person:
        return error_response("Sales person not found", 404)
    
    if fab_data.redo_department is not None:
        department = await db.get(Department, fab_data.redo_department)
        if not department:
            return error_response("Redo department not found", 404)
    
    if fab_data.redo_requested_by is not None:
        redo_request_user = await db.get(User, fab_data.redo_requested_by)
        if not redo_request_user:
            return error_response("Redo requested by user not found", 404)
    
    # Stone type validation
    stone_type = await db.get(StoneType, fab_data.stone_type_id)
    if not stone_type:
        return error_response("Stone type not found", 404)
    
    # Stone color validation
    stone_color = await db.get(StoneColor, fab_data.stone_color_id)
    if not stone_color:
        return error_response("Stone color not found", 404)
    if stone_color.stone_type_id is not None and stone_color.stone_type_id != fab_data.stone_type_id:
        return error_response("Stone color does not belong to the selected stone type", 400)
    _assert_active_stone_option(stone_type, "stone type")
    _assert_active_stone_option(stone_color, "stone color")
    
    # Stone thickness validation
    stone_thickness = await db.get(StoneThickness, fab_data.stone_thickness_id)
    if not stone_thickness:
        return error_response("Stone thickness not found", 404)
    
    # Edge validation
    edge = await db.get(Edge, fab_data.edge_id)
    if not edge:
        return error_response("Edge not found", 404)
    
    # Cost of stone validation (if provided)
    if fab_data.cost_of_stone_id:
        from src.app.database.cost_of_stone import CostOfStone
        cost_stone = await db.get(CostOfStone, fab_data.cost_of_stone_id)
        if not cost_stone:
            return error_response("Cost of stone record not found", 404)
    
    # Create the fab and start it at templating stage (or resurface_scheduling if fab_type is RESURFACE)
    fab_dict = fab_data.model_dump()
    
    # Set default total_sqft to 1 if not provided (as per client requirement)
    if "total_sqft" not in fab_dict or fab_dict["total_sqft"] is None:
        fab_dict["total_sqft"] = 1.0
    
    # Determine initial stage based on fab_type and workflow flags.
    fab_type = (fab_dict.get("fab_type") or "").strip().upper()
    fab_dict["fab_type"] = fab_type  # persist uppercase globally

    if fab_type in PUNCHOUT_REDIRECT_FAB_TYPES:
        # Punchout FABs should start directly in install scheduling.
        current_stage = "install_scheduling"
        next_stage = get_next_stage("install_scheduling")
    elif fab_type == "RESURFACE":
        current_stage = "resurface_scheduling"
        next_stage = get_next_stage("resurface_scheduling")
    else:
        # If all workflow-required flags are false, skip directly to Cut List.
        if (
            fab_dict.get("template_needed") is False
            and fab_dict.get("drafting_needed") is False
            and fab_dict.get("slab_smith_ag_needed") is False
            and fab_dict.get("slab_smith_cust_needed") is False
            and fab_dict.get("sct_needed") is False
        ):
            current_stage = "cut_list"
            next_stage = get_next_stage(
                "cut_list",
                drafting_needed=fab_dict.get("drafting_needed"),
                slab_smith_ag_needed=fab_dict.get("slab_smith_ag_needed"),
                slab_smith_cust_needed=fab_dict.get("slab_smith_cust_needed"),
            )
        # Skip templating when template is not needed
        elif fab_dict.get("template_needed") is False:
            current_stage = "pre_draft_review"
            next_stage = get_next_stage(
                "pre_draft_review",
                drafting_needed=fab_dict.get("drafting_needed"),
                slab_smith_ag_needed=fab_dict.get("slab_smith_ag_needed"),
                slab_smith_cust_needed=fab_dict.get("slab_smith_cust_needed"),
            )
        else:
            current_stage = "templating"
            next_stage = get_next_stage(
                "templating",
                drafting_needed=fab_dict.get("drafting_needed"),
                slab_smith_ag_needed=fab_dict.get("slab_smith_ag_needed"),
                slab_smith_cust_needed=fab_dict.get("slab_smith_cust_needed"),
            )
    
    fab = Fab(
        **fab_dict,
        current_stage=current_stage,
        next_stage=next_stage,
        status_id=1,
        created_by=current_user.id,
        created_at=app_now()
    )
    
    if is_ag_redo(fab.fab_type):
        apply_ag_redo_revenue(fab)
    db.add(fab)
    await audit.ChangeLog(db, current_user).created(
        fab, "fab_create", f"FAB created on job {job.job_number} in {audit.stage_label(current_stage)}"
    ).save()
    await db.commit()
    await db.refresh(fab)
    
    # Get the created fab with related data
    return await get_fab(fab.id, db, current_user)


@router.get("/fabs")
async def get_fabs(
    skip: int = Query(0, ge=0, description="Number of records to skip"),
    limit: int = Query(100, ge=1, le=1000, description="Number of records to return"),
    job_id: Optional[int] = Query(None, description="Filter by job ID"),
    drill: Optional[str] = Query(None, description="Only the FABs behind a report figure: a drill key from a report's `drills`"),
    fab_type: Optional[str] = Query(None, description="Filter by fab type"),
    sales_person_id: Optional[int] = Query(None, description="Filter by sales person ID"),
    templater_id: Optional[int] = Query(None, description="Filter by templater/technician ID"),
    drafter_id: Optional[int] = Query(None, ge=0, description="Filter by drafter/programmer ID; 0 = no drafter assigned"),
    revisor_id: Optional[int] = Query(None, ge=0, description="Revisions widget: latest drafting assignee; 0 = unassigned"),
    status_id: Optional[int] = Query(None, description="Filter by status ID"),
    status_slug: Optional[str] = Query(None, description="Filter by status slug (e.g. archived); used when status_id is not given"),
    current_stage: Optional[str] = Query(None, description="Filter by current stage"),
    next_stage: Optional[str] = Query(None, description="Filter by next stage"),
    schedule_start_date: Optional[date] = Query(None, description="Filter FABs scheduled on or after this date (YYYY-MM-DD)"),
    schedule_due_date: Optional[date] = Query(None, description="Filter FABs scheduled on or before this date (YYYY-MM-DD)"),
    schedule_status: Optional[str] = Query(None, description="Filter by schedule status: scheduled or unscheduled"),
    date_filter: Optional[str] = Query(None, description="Predefined date filter: today, this_week, last_week, this_month, last_month, next_week, next_month"),
    install_status: Optional[str] = Query(None, description="Filter install completion status: complete or incomplete"),
    installer_id: Optional[int] = Query(None, gt=0, description="Filter by assigned installer or crew user ID"),
    install_date_start: Optional[date] = Query(None, description="Filter FABs whose scheduled install (end date of the latest install schedule) is on or after this date (YYYY-MM-DD)"),
    install_date_end: Optional[date] = Query(None, description="Filter FABs whose scheduled install (end date of the latest install schedule) is on or before this date (YYYY-MM-DD)"),
    shop_date_start: Optional[date] = Query(None, description="Filter by shop_date_schedule on or after this date (YYYY-MM-DD)"),
    shop_date_end: Optional[date] = Query(None, description="Filter by shop_date_schedule on or before this date (YYYY-MM-DD)"),
    shop_est_start: Optional[date] = Query(None, description="Filter FABs whose shop estimated completion date is on or after this date (YYYY-MM-DD)"),
    shop_est_end: Optional[date] = Query(None, description="Filter FABs whose shop estimated completion date is on or before this date (YYYY-MM-DD)"),
    template_completed_start: Optional[date] = Query(None, description="Filter by template_completed_date on or after this date (YYYY-MM-DD)"),
    template_completed_end: Optional[date] = Query(None, description="Filter by template_completed_date on or before this date (YYYY-MM-DD)"),
    predraft_completed_start: Optional[date] = Query(None, description="Filter by predraft_completed_date on or after this date (YYYY-MM-DD)"),
    predraft_completed_end: Optional[date] = Query(None, description="Filter by predraft_completed_date on or before this date (YYYY-MM-DD)"),
    draft_completed_start: Optional[date] = Query(None, description="Filter by draft_completed_date on or after this date (YYYY-MM-DD)"),
    draft_completed_end: Optional[date] = Query(None, description="Filter by draft_completed_date on or before this date (YYYY-MM-DD)"),
    sct_completed_start: Optional[date] = Query(None, description="Filter by sct_completed_date on or after this date (YYYY-MM-DD)"),  # NEW
    sct_completed_end: Optional[date] = Query(None, description="Filter by sct_completed_date on or before this date (YYYY-MM-DD)"),  # NEW
    user_level: Optional[str] = Query(None, description="Requester user level flag; when 'installer', apply install_completion crew/date visibility"),
    search: Optional[str] = Query(None, description="Search value"),
    type: Optional[str] = Query(None, description="Field to apply search to: fab_id, job_number, job_name, account_name"),  # NEW
    plan_view: Optional[str] = Query(None, description="Plan view filter for shop stage: 'all' to return all shop cut plans regardless of active status, 'active' (default) returns only active plans"),
    sort_by: Optional[str] = Query(None, description="Sort the whole filtered list. A column: fab_id, fab_type, job_no, job_name, acct_name, sales_person_name, total_sq_ft, no_of_pieces, revenue, current_stage, on_hold, template_schedule, install_date, created_at, updated_at, template_completed_date, predraft_completed_date, draft_completed_date, sct_completed_date, shop_date_schedule, final_programming_completed_date, shop_est_completion_date, slabsmith_completed_date, cost_of_stone, revised, install_end_date, job_project_value, gp, wj_linft, wj_miter_lnft, edging_linft, cnc_linft, miter_linft, saw_cut_lnft, saw_miter_lnft, total_cut_lnft, shop_cut_date, pieces (with sort_dir). Or a fixed order: 'fab_id_desc' (newest FABs first), 'job_number_desc', 'on_hold_first'/'on_hold_last'. Without it the stage's own order is kept."),
    sort_dir: Optional[str] = Query(None, description="'asc' (default) or 'desc'; used with a sort_by column"),
    group_by: Optional[str] = Query(None, description="Keep FABs of the same day together: 'shop_est_completion_date' orders the list by that day first (FABs without one last), and by sort_by, or the stage's own order, within each day. Sorting by the same date column sets the direction of the days."),
    export_format: Optional[str] = Query(None, alias="format", description="'csv' downloads the list as a CSV file instead of JSON"),
    scope: Optional[str] = Query(None, description="With format=csv: 'all' for every FAB matching the filters (in the sort order), 'page' (default) for the requested page"),
    columns: Optional[str] = Query(None, description="With format=csv: comma-separated column ids, in the order the table shows them"),
    headers: Optional[str] = Query(None, description="With format=csv: JSON array of column headings, one per column"),
    export_list: Optional[str] = Query(None, alias="list", description="With format=csv: which table is exporting (e.g. view_all_fabs), so each column reads as it does on that page"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get list of fabs with optional filtering and pagination"""

    # Latest templating record per FAB (used by the filters, the sort and the detail rows).
    latest_templating = (
        select(Templating)
        .where(Templating.fab_id == Fab.id)
        .order_by(Templating.id.desc())
        .limit(1)
        .lateral("latest_templating")
    )

    # Check the sort and export options before touching the database.
    order_by, sort_joins = _fab_list_order_by(sort_by, sort_dir, latest_templating)
    group_order = _fab_list_group_order(group_by, sort_by, sort_dir)
    export = export_mode(export_format, scope)
    export_columns: list = []
    skipped_columns: list = []
    export_filename = "fabs"
    export_set = None
    if export:
        try:
            export_set = fab_export_list(export_list)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        export_filename = export_set.filename
        export_columns, skipped_columns = resolve_export_columns(
            export_set.columns, export_set.default_columns, columns, headers
        )

    if status_id is None and status_slug:
        status_id = (await db.execute(
            select(Status.value_id).where(Status.slug == status_slug.strip().lower())
        )).scalar_one_or_none()
        if status_id is None:
            raise HTTPException(status_code=400, detail=f"Unknown status '{status_slug}'")

    # Deleted/archived FABs are hidden everywhere unless asked for by their status
    # (e.g. View All Fabs filtered to "Archived", to restore one).
    await _include_removed_fabs_if_requested(db, status_id)

    normalized_install_status = install_status.strip().lower() if isinstance(install_status, str) else None
    if normalized_install_status == "completed":
        normalized_install_status = "complete"
    elif normalized_install_status == "incompleted":
        normalized_install_status = "incomplete"
    if normalized_install_status not in {None, "complete", "incomplete"}:
        raise HTTPException(
            status_code=400,
            detail="install_status must be 'complete' or 'incomplete'",
        )

    installer_assignment_filter = _installer_assignment_filter(installer_id) if installer_id is not None else None
    install_status_condition = _install_status_filter(normalized_install_status) if normalized_install_status else None
    # Filters that read the same on the list, its total and the stage totals.
    date_conditions = [
        *_install_end_date_conditions(install_date_start, install_date_end),
        *_shop_est_date_conditions(shop_est_start, shop_est_end),
    ]

    if current_stage == "cut_list":
        await _transition_completed_cutlist_fabs_to_shop(db, current_user.id)

    if isinstance(drill, str):
        # Joined to the installer condition, which the list, the count and the totals below all apply.
        behind_figure = await report_drill.fabs_behind(db, drill, current_user)
        installer_assignment_filter = (
            behind_figure if installer_assignment_filter is None else and_(behind_figure, installer_assignment_filter)
        )

    # Step 1: Apply templating filters to get FAB IDs
    templating_fab_ids = await _apply_templating_filters(
        db,
        templater_id,
        schedule_start_date,
        schedule_due_date,
        schedule_status,
        date_filter if current_stage == "templating" else None
    )

    if templating_fab_ids is not None and len(templating_fab_ids) == 0:
        if export:
            return csv_response(export_filename, stream_csv(export_columns, _no_export_batches()), skipped_columns, row_count=0)
        return {
            "success": True,
            "message": "FABs retrieved successfully",
            "data": {"total": 0, "page": 1, "per_page": limit, "data": []}
        }

    # Step 3: Build main query
    # Build search filter based on type
    search_filter = None
    if search and type:
        if type == "fab_id":
            search_filter = sa.cast(Fab.id, sa.String) == search
        elif type == "job_number":
            search_filter = job_number_search_condition(search)
        elif type == "job_name":
            search_filter = BusinessJob.name.ilike(f"%{search}%")
        elif type == "account_name":
            search_filter = Account.name.ilike(f"%{search}%")
    else:
        search_filter = None

    query = _build_fab_list_query(
        job_id, fab_type, sales_person_id, status_id, current_stage, next_stage,
        None,  # search is handled below
        templating_fab_ids, latest_templating, shop_date_start, shop_date_end,
        template_completed_start, template_completed_end, predraft_completed_start, predraft_completed_end,
        draft_completed_start, draft_completed_end, sct_completed_start, sct_completed_end,
        date_filter,
        drafter_id,
        plan_view,
    )
    if revisor_id is not None:
        query = query.where(_latest_assignee_condition(_drafting_model(), revisor_id))

    if installer_assignment_filter is not None:
        query = query.where(installer_assignment_filter)
    if install_status_condition is not None:
        query = query.where(install_status_condition)
    if date_conditions:
        query = query.where(*date_conditions)

    # install_completion: restrict installers to their scheduling assignments and requested date
    _installer_scheduling_filter = None
    is_installer_request = isinstance(user_level, str) and user_level.strip().lower() == "installer"
    if current_stage == "install_completion" and is_installer_request:
        normalized_install_completion_filter = _normalize_installer_install_completion_date_filter(date_filter)
        allowed_install_completion_filters = {None, "today", "next_day", "previous_job"}
        if normalized_install_completion_filter not in allowed_install_completion_filters:
            raise HTTPException(
                status_code=400,
                detail="Install completion installers only support date_filter values: today, next_day, previous_job",
            )
        _installer_scheduling_filter = _installer_install_scheduling_filter(
            current_user.id,
            normalized_install_completion_filter,
        )
        query = query.where(_installer_scheduling_filter)
        date_filter = None

    # Apply search filter if present
    if search_filter is not None:
        query = query.where(search_filter)
    elif search:
        search_term = f"%{search}%"
        query = query.where(
            or_(
                sa.cast(Fab.id, sa.String) == search,
                BusinessJob.name.ilike(search_term),
                BusinessJob.job_number == search
            )
        )

    # Step 4: Apply pagination and ordering
    needs_job_search = bool(search and (search_filter is None or type != "fab_id"))
    needs_account_search = bool(search and type == "account_name")

    if export == "all":
        # Every FAB matching the filters, in the list's order: ids first, details a batch at a time.
        ids_query = _fab_list_ids_query(
            query, 0, None, current_stage, latest_templating,
            needs_job_search, needs_account_search,
            sort_by=sort_by, order_by=order_by, sort_joins=sort_joins, group_order=group_order,
        )
        matching = (await db.execute(
            select(func.count()).select_from(ids_query.order_by(None).subquery())
        )).scalar() or 0
        ensure_within_export_limit(matching)
        export_ids = list((await db.execute(ids_query)).scalars().all())
        row_count = len(export_ids)
        if export_set.lists_plans:
            row_count += (await db.execute(
                select(func.count(ShopCutPlan.id)).where(ShopCutPlan.fab_id.in_(ids_query.order_by(None)))
            )).scalar() or 0
        return csv_response(
            export_filename,
            stream_csv(export_columns, export_set.lines(_fab_export_batches(db, export_ids, latest_templating))),
            skipped_columns,
            row_count=row_count,
        )

    query = _paginate_fab_list_query(
        query, skip, limit, current_stage, latest_templating,
        needs_job_search, needs_account_search,
        sort_by=sort_by, order_by=order_by, sort_joins=sort_joins, group_order=group_order,
    )

    result = await db.execute(query)
    rows = result.all()

    # Steps 5-6: Convert rows to dictionaries and batch load their related data
    fabs = await _hydrate_fab_list_rows(db, rows)

    if export == "page":
        page_lines = export_set.lines_of(fabs)
        return csv_response(
            export_filename, stream_csv(export_columns, _one_export_batch(page_lines)), skipped_columns,
            row_count=len(page_lines),
        )

    # Step 7: Get total count with stage-specific date filtering
    count_query = select(func.count(Fab.id)).select_from(Fab)
    if needs_job_search:
        count_query = count_query.join(BusinessJob, Fab.job_id == BusinessJob.id, isouter=True)
    if search and type == "account_name":
        count_query = count_query.join(Account, BusinessJob.account_id == Account.id, isouter=True)

    # Apply all basic filters to count query
    if job_id is not None:
        count_query = count_query.where(Fab.job_id == job_id)
    if fab_type:
        count_query = count_query.where(Fab.fab_type.ilike(f"%{fab_type}%"))
    if sales_person_id is not None:
        count_query = count_query.where(Fab.sales_person_id == sales_person_id)
    if drafter_id is not None:
        count_query = count_query.where(_drafter_condition(drafter_id))
    if revisor_id is not None:
        count_query = count_query.where(_latest_assignee_condition(_drafting_model(), revisor_id))
    if status_id is not None:
        count_query = count_query.where(Fab.status_id == status_id)
    if current_stage:
        count_query = count_query.where(_stage_filter_condition(current_stage, plan_view))
        if current_stage == "install_completion" and _installer_scheduling_filter is not None:
            count_query = count_query.where(_installer_scheduling_filter)
    if next_stage:
        count_query = count_query.where(Fab.next_stage == next_stage)
    if installer_assignment_filter is not None:
        count_query = count_query.where(installer_assignment_filter)
    if install_status_condition is not None:
        count_query = count_query.where(install_status_condition)
    if date_conditions:
        count_query = count_query.where(*date_conditions)

    # Apply stage-specific date filtering to count
    if current_stage:
        if current_stage == "pre_draft_review":
            date_start, date_end = template_completed_start, template_completed_end
        elif current_stage == "templating":
            date_start, date_end = None, None
        elif current_stage == "drafting":
            date_start, date_end = predraft_completed_start, predraft_completed_end
        elif current_stage == "sales_ct":
            date_start, date_end = draft_completed_start, draft_completed_end
        elif current_stage == "revision":
            date_start, date_end = sct_completed_start, sct_completed_end
        elif current_stage == "cut_list":
            date_start, date_end = shop_date_start, shop_date_end
        else:
            date_start, date_end = None, None

        count_query = _apply_stage_specific_date_filter(
            count_query, current_stage, date_filter, date_start, date_end
        )
    else:
        # Apply all date filters when no specific stage
        if shop_date_start:
            count_query = count_query.where(Fab.shop_date_schedule >= shop_date_start)
        if shop_date_end:
            count_query = count_query.where(Fab.shop_date_schedule <= shop_date_end)
        if template_completed_start:
            count_query = count_query.where(Fab.template_completed_date >= template_completed_start)
        if template_completed_end:
            count_query = count_query.where(Fab.template_completed_date <= template_completed_end)
        if predraft_completed_start:
            count_query = count_query.where(Fab.predraft_completed_date >= predraft_completed_start)
        if predraft_completed_end:
            count_query = count_query.where(Fab.predraft_completed_date <= predraft_completed_end)
        if draft_completed_start:
            count_query = count_query.where(Fab.draft_completed_date >= draft_completed_start)
        if draft_completed_end:
            count_query = count_query.where(Fab.draft_completed_date <= draft_completed_end)
        if sct_completed_start:
            count_query = count_query.where(Fab.sct_completed_date >= sct_completed_start)
        if sct_completed_end:
            count_query = count_query.where(Fab.sct_completed_date <= sct_completed_end)

    # Apply search filter to count query
    if search_filter is not None:
        count_query = count_query.where(search_filter)
    elif search:
        search_term = f"%{search}%"
        count_query = count_query.where(
            or_(
                sa.cast(Fab.id, sa.String) == search,
                BusinessJob.name.ilike(search_term),
                BusinessJob.job_number == search
            )
        )

    if templating_fab_ids is not None:
        count_query = count_query.where(Fab.id.in_(templating_fab_ids))
    elif schedule_status == "unscheduled":
        count_query = count_query.where(
            or_(
                ~Fab.id.in_(select(Templating.fab_id)),
                Fab.id.in_(select(Templating.fab_id).where(Templating.schedule_start_date.is_(None)))
            )
        )

    total_result = await db.execute(count_query)
    total = total_result.scalar()

    # Step 8: Calculate stage totals if needed
    stage_totals = None
    if current_stage:
        stage_totals_query = select(
            func.sum(Fab.total_sqft).label("total_sqft"),
            func.sum(Fab.wj_linft).label("wj_linft"),
            func.sum(Fab.edging_linft).label("edging_linft"),
            func.sum(Fab.cnc_linft).label("cnc_linft"),
            func.sum(Fab.miter_linft).label("miter_linft"),
            func.sum(Fab.saw_cut_lnft).label("saw_cut_lnft"),
            func.sum(Fab.no_of_pieces).label("no_of_pieces")
        ).select_from(Fab).where(_stage_filter_condition(current_stage, plan_view))

        if current_stage == "install_completion" and _installer_scheduling_filter is not None:
            stage_totals_query = stage_totals_query.where(_installer_scheduling_filter)

        # Apply same basic filters
        if job_id is not None:
            stage_totals_query = stage_totals_query.where(Fab.job_id == job_id)
        if fab_type:
            stage_totals_query = stage_totals_query.where(Fab.fab_type.ilike(f"%{fab_type}%"))
        if sales_person_id is not None:
            stage_totals_query = stage_totals_query.where(Fab.sales_person_id == sales_person_id)
        if drafter_id is not None:
            stage_totals_query = stage_totals_query.where(_drafter_condition(drafter_id))
        if revisor_id is not None:
            stage_totals_query = stage_totals_query.where(_latest_assignee_condition(_drafting_model(), revisor_id))
        if status_id is not None:
            stage_totals_query = stage_totals_query.where(Fab.status_id == status_id)
        if installer_assignment_filter is not None:
            stage_totals_query = stage_totals_query.where(installer_assignment_filter)
        if install_status_condition is not None:
            stage_totals_query = stage_totals_query.where(install_status_condition)
        if date_conditions:
            stage_totals_query = stage_totals_query.where(*date_conditions)

        # Apply stage-specific date filters (same as count_query)
        if current_stage == "pre_draft_review":
            date_start, date_end = template_completed_start, template_completed_end
        elif current_stage == "templating":
            date_start, date_end = None, None
        elif current_stage == "drafting":
            date_start, date_end = predraft_completed_start, predraft_completed_end
        elif current_stage == "sales_ct":
            date_start, date_end = draft_completed_start, draft_completed_end
        elif current_stage == "revision":
            date_start, date_end = sct_completed_start, sct_completed_end
        elif current_stage == "cut_list":
            date_start, date_end = shop_date_start, shop_date_end
        else:
            date_start, date_end = None, None

        # Apply the same stage-specific date filter
        stage_totals_query = _apply_stage_specific_date_filter(
            stage_totals_query, current_stage, date_filter, date_start, date_end
        )

        # Apply search filter to stage totals query
        if search_filter is not None:
            if type in {"job_number", "job_name", "account_name"}:
                stage_totals_query = stage_totals_query.join(BusinessJob, Fab.job_id == BusinessJob.id, isouter=True)
            if type == "account_name":
                stage_totals_query = stage_totals_query.join(Account, BusinessJob.account_id == Account.id, isouter=True)
            stage_totals_query = stage_totals_query.where(search_filter)
        elif search:
            search_term = f"%{search}%"
            stage_totals_query = stage_totals_query.join(BusinessJob, Fab.job_id == BusinessJob.id, isouter=True)
            stage_totals_query = stage_totals_query.where(
                or_(
                    sa.cast(Fab.id, sa.String) == search,
                    BusinessJob.name.ilike(search_term),
                    BusinessJob.job_number == search
                )
            )

        totals_result = await db.execute(stage_totals_query)
        totals_row = totals_result.first()

        if totals_row:
            stage_totals = {
                "stage": current_stage,
                "total_sqft": float(totals_row[0]) if totals_row[0] else 0.0,
                "wj_linft": float(totals_row[1]) if totals_row[1] else 0.0,
                "edging_linft": float(totals_row[2]) if totals_row[2] else 0.0,
                "cnc_linft": float(totals_row[3]) if totals_row[3] else 0.0,
                "miter_linft": float(totals_row[4]) if totals_row[4] else 0.0,
                "saw_cut_lnft": float(totals_row[5]) if totals_row[5] else 0.0,
                "no_of_pieces": int(totals_row[6]) if totals_row[6] else 0
            }

    # Step 9: Build response
    page = (skip // limit) + 1 if limit > 0 else 1
    response_data = {
        "total": total,
        "page": page,
        "per_page": limit,
        "data": fabs
    }

    if stage_totals:
        response_data["stage_totals"] = stage_totals

    return {
        "success": True,
        "message": "FABs retrieved successfully",
        "data": response_data
    }


# sort_by on the FAB widgets that have their own endpoint.
_WIDGET_SORT_BY_HELP = (
    "Sort the whole filtered list by a column (the same names GET /fabs takes, e.g. fab_id, fab_type, "
    "job_no, total_sq_ft, cnc_linft; with sort_dir) or a fixed order ('on_hold_first', 'on_hold_last', "
    "'fab_id_desc'). Without it the widget's own order is kept."
)


@router.get("/fabs/cnc-widget")
async def get_fabs_for_cnc_widget(
    skip: int = Query(0, ge=0, description="Number of records to skip"),
    limit: int = Query(100, ge=1, le=1000, description="Number of records to return"),
    job_id: Optional[int] = Query(None, description="Filter by job ID"),
    fab_type: Optional[str] = Query(None, description="Filter by fab type"),
    sales_person_id: Optional[int] = Query(None, description="Filter by sales person ID"),
    templater_id: Optional[int] = Query(None, description="Filter by templater/technician ID"),
    drafter_id: Optional[int] = Query(None, ge=0, description="Filter by drafter/programmer ID; 0 = no drafter assigned"),
    cnc_operator_id: Optional[int] = Query(None, ge=0, description="CNC widget: latest CNC programming assignee; 0 = unassigned"),
    status_id: Optional[int] = Query(None, description="Filter by status ID"),
    current_stage: Optional[str] = Query(None, description="Filter by current stage"),
    next_stage: Optional[str] = Query(None, description="Filter by next stage"),
    schedule_start_date: Optional[date] = Query(None, description="Filter FABs scheduled on or after this date (YYYY-MM-DD)"),
    schedule_due_date: Optional[date] = Query(None, description="Filter FABs scheduled on or before this date (YYYY-MM-DD)"),
    schedule_status: Optional[str] = Query(None, description="Filter by schedule status: scheduled or unscheduled"),
    date_filter: Optional[str] = Query(None, description="Predefined date filter: today, this_week, last_week, this_month, last_month, next_week, next_month"),
    shop_date_start: Optional[date] = Query(None, description="Filter by shop_date_schedule on or after this date (YYYY-MM-DD)"),
    shop_date_end: Optional[date] = Query(None, description="Filter by shop_date_schedule on or before this date (YYYY-MM-DD)"),
    template_completed_start: Optional[date] = Query(None, description="Filter by template_completed_date on or after this date (YYYY-MM-DD)"),
    template_completed_end: Optional[date] = Query(None, description="Filter by template_completed_date on or before this date (YYYY-MM-DD)"),
    predraft_completed_start: Optional[date] = Query(None, description="Filter by predraft_completed_date on or after this date (YYYY-MM-DD)"),
    predraft_completed_end: Optional[date] = Query(None, description="Filter by predraft_completed_date on or before this date (YYYY-MM-DD)"),
    draft_completed_start: Optional[date] = Query(None, description="Filter by draft_completed_date on or after this date (YYYY-MM-DD)"),
    draft_completed_end: Optional[date] = Query(None, description="Filter by draft_completed_date on or before this date (YYYY-MM-DD)"),
    sct_completed_start: Optional[date] = Query(None, description="Filter by sct_completed_date on or after this date (YYYY-MM-DD)"),
    sct_completed_end: Optional[date] = Query(None, description="Filter by sct_completed_date on or before this date (YYYY-MM-DD)"),
    search: Optional[str] = Query(None, description="Search value"),
    type: Optional[str] = Query(None, description="Field to apply search to: fab_id, job_number, job_name, account_name"),
    sort_by: Optional[str] = Query(None, description=_WIDGET_SORT_BY_HELP),
    sort_dir: Optional[str] = Query(None, description="'asc' (default) or 'desc'; used with a sort_by column"),
    export_format: Optional[str] = Query(None, alias="format", description="'csv' downloads the list as a CSV file instead of JSON"),
    scope: Optional[str] = Query(None, description="With format=csv: 'all' for every FAB matching the filters (in the sort order), 'page' (default) for the requested page"),
    columns: Optional[str] = Query(None, description="With format=csv: comma-separated column ids, in the order the table shows them"),
    headers: Optional[str] = Query(None, description="With format=csv: JSON array of column headings, one per column"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get FABs for CNC widget: cnc_linft > 0 and latest CNC draft is not completed."""

    # Align with dashboard widgets: by default include active and on-hold FABs.
    # If caller provides status_id, preserve explicit filtering.
    default_visible_status_ids = [0, 1]

    # Step 1: Apply templating filters to get FAB IDs
    templating_fab_ids = await _apply_templating_filters(
        db,
        templater_id,
        None,
        None,
        schedule_status,
        None,
    )

    # Step 2: Build latest templating subquery
    latest_templating = (
        select(Templating)
        .where(Templating.fab_id == Fab.id)
        .order_by(Templating.id.desc())
        .limit(1)
        .lateral("latest_templating")
    )

    # Check the sort and export options before touching the list.
    options = _fab_widget_options("cnc", sort_by, sort_dir, export_format, scope, columns, headers, latest_templating)

    if templating_fab_ids is not None and len(templating_fab_ids) == 0:
        if options.export:
            return _empty_fab_widget_export(options)
        return {
            "success": True,
            "message": "FABs retrieved successfully",
            "data": {"total": 0, "page": 1, "per_page": limit, "data": []}
        }

    # Step 3: Build main query
    search_filter = None
    search_value = search.strip() if isinstance(search, str) else search
    search_type = type.strip().lower() if isinstance(type, str) else None
    if search_value and search_type:
        if search_type == "fab_id":
            search_filter = sa.cast(Fab.id, sa.String) == search_value
        elif search_type == "job_number":
            search_filter = job_number_search_condition(search_value)
        elif search_type == "job_name":
            search_filter = BusinessJob.name.ilike(f"%{search_value}%")
        elif search_type == "account_name":
            search_filter = Account.name.ilike(f"%{search_value}%")

    stage_for_query = None if current_stage == "install_scheduling" else current_stage

    query = _build_fab_list_query(
        job_id, fab_type, sales_person_id, status_id, stage_for_query, next_stage,
        None,
        templating_fab_ids, latest_templating, shop_date_start, shop_date_end,
        template_completed_start, template_completed_end, predraft_completed_start, predraft_completed_end,
        draft_completed_start, draft_completed_end, sct_completed_start, sct_completed_end,
        None,
        drafter_id,
    )
    if cnc_operator_id is not None:
        query = query.where(_latest_assignee_condition(CNCDrafting, cnc_operator_id))

    if current_stage == "install_scheduling":
        query = query.where(
            or_(
                _stage_filter_condition(current_stage),
                Fab.fab_type.in_(PUNCHOUT_REDIRECT_FAB_TYPES),
            )
        )

    cnc_widget_filter = _pending_cnc_widget_filter()
    query = query.where(cnc_widget_filter)
    query = _apply_date_field_filter(
        query,
        Fab.final_programming_completed_date,
        date_filter,
        schedule_start_date,
        schedule_due_date,
    )

    # Apply search filter if present
    if search_filter is not None:
        query = query.where(search_filter)
    elif search_value:
        search_term = f"%{search_value}%"
        query = query.where(
            or_(
                sa.cast(Fab.id, sa.String) == search_value,
                BusinessJob.name.ilike(search_term),
                sa.cast(BusinessJob.job_number, sa.String) == search_value
            )
        )

    # Step 4: Apply pagination and ordering
    def stage_order(ordered_query, page_skip, page_limit):
        return _apply_pagination_and_ordering(ordered_query, page_skip, page_limit, current_stage, latest_templating)

    if options.export == "all":
        return await _export_all_fab_widget(db, query, options, stage_order, latest_templating, _hydrate_shop_widget_rows)

    query = _page_fab_widget(query, options, skip, limit, stage_order)

    result = await db.execute(query)
    rows = result.all()

    # Steps 5-6.1: Convert rows to dictionaries and batch load their related data and plans
    fabs = await _hydrate_shop_widget_rows(db, rows)

    if options.export == "page":
        return _fab_widget_page_export(options, fabs)

    # Step 7: Get total count
    count_query = select(func.count(Fab.id)).select_from(Fab)
    count_query = count_query.join(BusinessJob, Fab.job_id == BusinessJob.id, isouter=True)
    count_query = count_query.join(Account, BusinessJob.account_id == Account.id, isouter=True)
    count_query = count_query.outerjoin(latest_templating, sa.literal(True))
    count_query = count_query.where(cnc_widget_filter)

    # Apply all basic filters to count query
    if job_id is not None:
        count_query = count_query.where(Fab.job_id == job_id)
    if fab_type:
        count_query = count_query.where(Fab.fab_type.ilike(f"%{fab_type}%"))
    if sales_person_id is not None:
        count_query = count_query.where(Fab.sales_person_id == sales_person_id)
    if drafter_id is not None:
        count_query = count_query.where(_drafter_condition(drafter_id))
    if cnc_operator_id is not None:
        count_query = count_query.where(_latest_assignee_condition(CNCDrafting, cnc_operator_id))
    if status_id is not None:
        count_query = count_query.where(Fab.status_id == status_id)
    if current_stage:
        if current_stage == "install_scheduling":
            count_query = count_query.where(
                or_(
                    _stage_filter_condition(current_stage),
                    Fab.fab_type.in_(PUNCHOUT_REDIRECT_FAB_TYPES),
                )
            )
        else:
            count_query = count_query.where(_stage_filter_condition(current_stage))
    if next_stage:
        count_query = count_query.where(Fab.next_stage == next_stage)

    # Apply stage-specific date filtering to count
    if current_stage:
        if current_stage == "pre_draft_review":
            date_start, date_end = template_completed_start, template_completed_end
        elif current_stage == "templating":
            date_start, date_end = None, None
        elif current_stage == "drafting":
            date_start, date_end = predraft_completed_start, predraft_completed_end
        elif current_stage == "sales_ct":
            date_start, date_end = draft_completed_start, draft_completed_end
        elif current_stage == "revision":
            date_start, date_end = sct_completed_start, sct_completed_end
        elif current_stage == "cut_list":
            date_start, date_end = shop_date_start, shop_date_end
        else:
            date_start, date_end = None, None

        count_query = _apply_stage_specific_date_filter(
            count_query, current_stage, None, date_start, date_end
        )
    else:
        if shop_date_start:
            count_query = count_query.where(Fab.shop_date_schedule >= shop_date_start)
        if shop_date_end:
            count_query = count_query.where(Fab.shop_date_schedule <= shop_date_end)
        if template_completed_start:
            count_query = count_query.where(Fab.template_completed_date >= template_completed_start)
        if template_completed_end:
            count_query = count_query.where(Fab.template_completed_date <= template_completed_end)
        if predraft_completed_start:
            count_query = count_query.where(Fab.predraft_completed_date >= predraft_completed_start)
        if predraft_completed_end:
            count_query = count_query.where(Fab.predraft_completed_date <= predraft_completed_end)
        if draft_completed_start:
            count_query = count_query.where(Fab.draft_completed_date >= draft_completed_start)
        if draft_completed_end:
            count_query = count_query.where(Fab.draft_completed_date <= draft_completed_end)
        if sct_completed_start:
            count_query = count_query.where(Fab.sct_completed_date >= sct_completed_start)
        if sct_completed_end:
            count_query = count_query.where(Fab.sct_completed_date <= sct_completed_end)

    count_query = _apply_date_field_filter(
        count_query,
        Fab.final_programming_completed_date,
        date_filter,
        schedule_start_date,
        schedule_due_date,
    )

    if search_filter is not None:
        count_query = count_query.where(search_filter)
    elif search_value:
        search_term = f"%{search_value}%"
        count_query = count_query.where(
            or_(
                sa.cast(Fab.id, sa.String) == search_value,
                BusinessJob.name.ilike(search_term),
                sa.cast(BusinessJob.job_number, sa.String) == search_value
            )
        )

    if templating_fab_ids is not None:
        count_query = count_query.where(Fab.id.in_(templating_fab_ids))
    elif schedule_status == "unscheduled":
        count_query = count_query.where(
            or_(
                ~Fab.id.in_(select(Templating.fab_id)),
                Fab.id.in_(select(Templating.fab_id).where(Templating.schedule_start_date.is_(None)))
            )
        )

    total_result = await db.execute(count_query)
    total = total_result.scalar()

    # Step 8: Calculate stage totals if needed
    stage_totals = None
    if current_stage:
        stage_totals_query = select(
            func.sum(Fab.total_sqft).label("total_sqft"),
            func.sum(Fab.wj_linft).label("wj_linft"),
            func.sum(Fab.edging_linft).label("edging_linft"),
            func.sum(Fab.cnc_linft).label("cnc_linft"),
            func.sum(Fab.miter_linft).label("miter_linft"),
            func.sum(Fab.saw_cut_lnft).label("saw_cut_lnft"),
            func.sum(Fab.no_of_pieces).label("no_of_pieces")
        ).select_from(Fab)

        if current_stage == "install_scheduling":
            stage_totals_query = stage_totals_query.where(
                or_(
                    _stage_filter_condition(current_stage),
                    Fab.fab_type.in_(PUNCHOUT_REDIRECT_FAB_TYPES),
                )
            )
        else:
            stage_totals_query = stage_totals_query.where(_stage_filter_condition(current_stage))

        stage_totals_query = stage_totals_query.where(cnc_widget_filter)

        if job_id is not None:
            stage_totals_query = stage_totals_query.where(Fab.job_id == job_id)
        if fab_type:
            stage_totals_query = stage_totals_query.where(Fab.fab_type.ilike(f"%{fab_type}%"))
        if sales_person_id is not None:
            stage_totals_query = stage_totals_query.where(Fab.sales_person_id == sales_person_id)
        if drafter_id is not None:
            stage_totals_query = stage_totals_query.where(_drafter_condition(drafter_id))
        if cnc_operator_id is not None:
            stage_totals_query = stage_totals_query.where(_latest_assignee_condition(CNCDrafting, cnc_operator_id))
        if status_id is not None:
            stage_totals_query = stage_totals_query.where(Fab.status_id == status_id)

        if current_stage == "pre_draft_review":
            date_start, date_end = template_completed_start, template_completed_end
        elif current_stage == "templating":
            date_start, date_end = None, None
        elif current_stage == "drafting":
            date_start, date_end = predraft_completed_start, predraft_completed_end
        elif current_stage == "sales_ct":
            date_start, date_end = draft_completed_start, draft_completed_end
        elif current_stage == "revision":
            date_start, date_end = sct_completed_start, sct_completed_end
        elif current_stage == "cut_list":
            date_start, date_end = shop_date_start, shop_date_end
        else:
            date_start, date_end = None, None

        stage_totals_query = _apply_stage_specific_date_filter(
            stage_totals_query, current_stage, None, date_start, date_end
        )

        stage_totals_query = _apply_date_field_filter(
            stage_totals_query,
            Fab.final_programming_completed_date,
            date_filter,
            schedule_start_date,
            schedule_due_date,
        )

        if search_filter is not None:
            if search_type in {"job_number", "job_name", "account_name"}:
                stage_totals_query = stage_totals_query.join(BusinessJob, Fab.job_id == BusinessJob.id, isouter=True)
            if search_type == "account_name":
                stage_totals_query = stage_totals_query.join(Account, BusinessJob.account_id == Account.id, isouter=True)
            stage_totals_query = stage_totals_query.where(search_filter)
        elif search_value:
            search_term = f"%{search_value}%"
            stage_totals_query = stage_totals_query.join(BusinessJob, Fab.job_id == BusinessJob.id, isouter=True)
            stage_totals_query = stage_totals_query.where(
                or_(
                    sa.cast(Fab.id, sa.String) == search_value,
                    BusinessJob.name.ilike(search_term),
                    sa.cast(BusinessJob.job_number, sa.String) == search_value
                )
            )

        totals_result = await db.execute(stage_totals_query)
        totals_row = totals_result.first()

        if totals_row:
            stage_totals = {
                "stage": current_stage,
                "total_sqft": float(totals_row[0]) if totals_row[0] else 0.0,
                "wj_linft": float(totals_row[1]) if totals_row[1] else 0.0,
                "edging_linft": float(totals_row[2]) if totals_row[2] else 0.0,
                "cnc_linft": float(totals_row[3]) if totals_row[3] else 0.0,
                "miter_linft": float(totals_row[4]) if totals_row[4] else 0.0,
                "saw_cut_lnft": float(totals_row[5]) if totals_row[5] else 0.0,
                "no_of_pieces": int(totals_row[6]) if totals_row[6] else 0
            }

    # Step 9: Build response
    page = (skip // limit) + 1 if limit > 0 else 1
    response_data = {
        "total": total,
        "page": page,
        "per_page": limit,
        "data": fabs
    }

    if stage_totals:
        response_data["stage_totals"] = stage_totals

    return {
        "success": True,
        "message": "FABs retrieved successfully",
        "data": response_data
    }


@router.get("/fabs/shop-est-completion")
async def get_fabs_with_shop_est_completion(
    skip: int = Query(0, ge=0, description="Number of records to skip"),
    limit: int = Query(100, ge=1, le=1000, description="Number of records to return"),
    job_id: Optional[int] = Query(None, description="Filter by job ID"),
    fab_type: Optional[str] = Query(None, description="Filter by fab type"),
    sales_person_id: Optional[int] = Query(None, description="Filter by sales person ID"),
    templater_id: Optional[int] = Query(None, description="Filter by templater/technician ID"),
    status_id: Optional[int] = Query(None, description="Filter by status ID"),
    current_stage: Optional[str] = Query(None, description="Filter by current stage"),
    next_stage: Optional[str] = Query(None, description="Filter by next stage"),
    schedule_start_date: Optional[date] = Query(None, description="Filter FABs scheduled on or after this date (YYYY-MM-DD)"),
    schedule_due_date: Optional[date] = Query(None, description="Filter FABs scheduled on or before this date (YYYY-MM-DD)"),
    schedule_status: Optional[str] = Query(None, description="Filter by schedule status: scheduled or unscheduled"),
    date_filter: Optional[str] = Query(None, description="Predefined date filter: today, this_week, last_week, this_month, last_month, next_week, next_month"),
    shop_date_start: Optional[date] = Query(None, description="Filter by shop_date_schedule on or after this date (YYYY-MM-DD)"),
    shop_date_end: Optional[date] = Query(None, description="Filter by shop_date_schedule on or before this date (YYYY-MM-DD)"),
    template_completed_start: Optional[date] = Query(None, description="Filter by template_completed_date on or after this date (YYYY-MM-DD)"),
    template_completed_end: Optional[date] = Query(None, description="Filter by template_completed_date on or before this date (YYYY-MM-DD)"),
    predraft_completed_start: Optional[date] = Query(None, description="Filter by predraft_completed_date on or after this date (YYYY-MM-DD)"),
    predraft_completed_end: Optional[date] = Query(None, description="Filter by predraft_completed_date on or before this date (YYYY-MM-DD)"),
    draft_completed_start: Optional[date] = Query(None, description="Filter by draft_completed_date on or after this date (YYYY-MM-DD)"),
    draft_completed_end: Optional[date] = Query(None, description="Filter by draft_completed_date on or before this date (YYYY-MM-DD)"),
    sct_completed_start: Optional[date] = Query(None, description="Filter by sct_completed_date on or after this date (YYYY-MM-DD)"),
    sct_completed_end: Optional[date] = Query(None, description="Filter by sct_completed_date on or before this date (YYYY-MM-DD)"),
    search: Optional[str] = Query(None, description="Search value"),
    type: Optional[str] = Query(None, description="Field to apply search to: fab_id, job_number, job_name, account_name"),
    sort_by: Optional[str] = Query(None, description=_WIDGET_SORT_BY_HELP),
    sort_dir: Optional[str] = Query(None, description="'asc' (default) or 'desc'; used with a sort_by column"),
    export_format: Optional[str] = Query(None, alias="format", description="'csv' downloads the list as a CSV file instead of JSON"),
    scope: Optional[str] = Query(None, description="With format=csv: 'all' for every FAB matching the filters (in the sort order), 'page' (default) for the requested page"),
    columns: Optional[str] = Query(None, description="With format=csv: comma-separated column ids, in the order the table shows them"),
    headers: Optional[str] = Query(None, description="With format=csv: JSON array of column headings, one per column"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get list of FABs that have a shop_est_completion_date set, with full FAB details."""

    # Align with dashboard widgets: include active and on-hold FABs by default.
    # If status_id is provided, keep explicit filtering behavior.
    default_visible_status_ids = [0, 1]

    # Step 1: Apply templating filters to get FAB IDs
    templating_fab_ids = await _apply_templating_filters(
        db,
        templater_id,
        schedule_start_date,
        schedule_due_date,
        schedule_status,
        date_filter if current_stage == "templating" else None
    )

    # Step 2: Build latest templating subquery
    latest_templating = (
        select(Templating)
        .where(Templating.fab_id == Fab.id)
        .order_by(Templating.id.desc())
        .limit(1)
        .lateral("latest_templating")
    )

    # Check the sort and export options before touching the list.
    options = _fab_widget_options(
        "install_to_schedule", sort_by, sort_dir, export_format, scope, columns, headers, latest_templating
    )

    if templating_fab_ids is not None and len(templating_fab_ids) == 0:
        if options.export:
            return _empty_fab_widget_export(options)
        return {
            "success": True,
            "message": "FABs retrieved successfully",
            "data": {"total": 0, "page": 1, "per_page": limit, "data": []}
        }

    # Step 3: Build main query
    search_filter = None
    search_value = search.strip() if isinstance(search, str) else search
    search_type = type.strip().lower() if isinstance(type, str) else None
    if search_value and search_type:
        if search_type == "fab_id":
            search_filter = sa.cast(Fab.id, sa.String) == search_value
        elif search_type == "job_number":
            search_filter = job_number_search_condition(search_value)
        elif search_type == "job_name":
            search_filter = BusinessJob.name.ilike(f"%{search_value}%")
        elif search_type == "account_name":
            search_filter = Account.name.ilike(f"%{search_value}%")

    effective_current_stage = current_stage
    stage_for_query = None if effective_current_stage == "install_scheduling" else effective_current_stage

    query = _build_fab_list_query(
        job_id, fab_type, sales_person_id, status_id, stage_for_query, next_stage,
        None,  # search is handled below
        templating_fab_ids, latest_templating, shop_date_start, shop_date_end,
        template_completed_start, template_completed_end, predraft_completed_start, predraft_completed_end,
        draft_completed_start, draft_completed_end, sct_completed_start, sct_completed_end,
        date_filter
    )

    if status_id is None:
        query = query.where(Fab.status_id.in_(default_visible_status_ids))

    install_shop_est_stage_filter = Fab.current_stage == "install_scheduling"

    shop_est_completion_filter = _pending_install_scheduling_widget_filter()

    if effective_current_stage == "install_scheduling":
        query = query.where(install_shop_est_stage_filter)
    elif current_stage:
        query = query.where(_stage_filter_condition(current_stage))

    query = query.where(shop_est_completion_filter)

    # Apply search filter if present
    if search_filter is not None:
        query = query.where(search_filter)
    elif search_value:
        search_term = f"%{search_value}%"
        query = query.where(
            or_(
                sa.cast(Fab.id, sa.String) == search_value,
                BusinessJob.name.ilike(search_term),
                sa.cast(BusinessJob.job_number, sa.String) == search_value
            )
        )

    # Step 4: Apply pagination and ordering
    # Keep FABs with shop_est_completion_date first (oldest to newest), then undated FABs.
    def dated_first(ordered_query, page_skip, page_limit):
        return ordered_query.offset(page_skip).limit(page_limit).order_by(
            sa.case((Fab.shop_est_completion_date.is_(None), 1), else_=0),
            Fab.shop_est_completion_date.asc().nullslast(),
            Fab.updated_at.asc().nullsfirst(),
            Fab.created_at.asc(),
        )

    if options.export == "all":
        return await _export_all_fab_widget(
            db, query, options, dated_first, latest_templating, _hydrate_install_to_schedule_rows
        )

    query = _page_fab_widget(query, options, skip, limit, dated_first)

    result = await db.execute(query)
    rows = result.all()

    # Steps 5-6.2: Convert rows to dictionaries and batch load their related data, plans and install details
    fabs = await _hydrate_install_to_schedule_rows(db, rows)

    if options.export == "page":
        return _fab_widget_page_export(options, fabs)

    # Step 6.3: Group fabs by month → day using estimated_completion_date
    def _build_completion_date_groups(fab_list: list) -> list:
        """Group fabs by estimated_completion_date: month → day with sqft/revenue subtotals."""
        month_buckets: dict = {}

        for f in fab_list:
            ecd = f.get("estimated_completion_date")
            if ecd:
                try:
                    dt = to_app_tz(datetime.fromisoformat(ecd))
                    month_key = dt.strftime("%Y-%m")
                    month_label = dt.strftime("%B %Y")   # e.g. "April 2026"
                    day_key = f"{dt.month}/{dt.day}/{dt.year}"  # e.g. "4/10/2026"
                except Exception:
                    month_key = "unknown"
                    month_label = "Unknown"
                    day_key = "Unknown"
            else:
                month_key = "unscheduled"
                month_label = "Unscheduled"
                day_key = "Unscheduled"

            if month_key not in month_buckets:
                month_buckets[month_key] = {"month_label": month_label, "days": {}}
            if day_key not in month_buckets[month_key]["days"]:
                month_buckets[month_key]["days"][day_key] = []
            month_buckets[month_key]["days"][day_key].append(f)

        def _revenue(fab) -> float:
            jd = fab.get("job_details") or {}
            pv = jd.get("project_value")
            try:
                return float(pv) if pv is not None else 0.0
            except (TypeError, ValueError):
                return 0.0

        def _sqft(fab) -> float:
            v = fab.get("total_sqft")
            try:
                return float(v) if v is not None else 0.0
            except (TypeError, ValueError):
                return 0.0

        result = []
        for month_key in sorted(month_buckets.keys()):
            bucket = month_buckets[month_key]
            days_list = []
            month_total_sqft = 0.0
            month_total_revenue = 0.0

            day_keys = bucket["days"].keys()
            # Sort real dates first; unknown/unscheduled last
            def _day_sort_key(dk):
                try:
                    return (0, datetime.strptime(dk, "%m/%d/%Y"))
                except Exception:
                    return (1, datetime.min)

            for day_key in sorted(day_keys, key=_day_sort_key):
                day_fabs = bucket["days"][day_key]
                day_total_sqft = sum(_sqft(f) for f in day_fabs)
                day_total_revenue = sum(_revenue(f) for f in day_fabs)
                month_total_sqft += day_total_sqft
                month_total_revenue += day_total_revenue
                days_list.append({
                    "date": day_key,
                    "total_sqft": round(day_total_sqft, 4),
                    "total_revenue": round(day_total_revenue, 2),
                    "fabs": day_fabs,
                })

            result.append({
                "month": bucket["month_label"],
                "total_sqft": round(month_total_sqft, 4),
                "total_revenue": round(month_total_revenue, 2),
                "days": days_list,
            })

        return result

    completion_date_groups = _build_completion_date_groups(fabs)

    # Step 7: Get total count
    count_query = select(func.count(Fab.id)).select_from(Fab)
    count_query = count_query.join(BusinessJob, Fab.job_id == BusinessJob.id, isouter=True)
    count_query = count_query.join(Account, BusinessJob.account_id == Account.id, isouter=True)
    count_query = count_query.outerjoin(latest_templating, sa.literal(True))

    count_query = count_query.where(shop_est_completion_filter)

    # Apply all basic filters to count query
    if job_id is not None:
        count_query = count_query.where(Fab.job_id == job_id)
    if fab_type:
        count_query = count_query.where(Fab.fab_type.ilike(f"%{fab_type}%"))
    if sales_person_id is not None:
        count_query = count_query.where(Fab.sales_person_id == sales_person_id)
    if status_id is None:
        count_query = count_query.where(Fab.status_id.in_(default_visible_status_ids))
    else:
        count_query = count_query.where(Fab.status_id == status_id)
    if effective_current_stage == "install_scheduling":
        count_query = count_query.where(install_shop_est_stage_filter)
    elif current_stage:
        count_query = count_query.where(_stage_filter_condition(current_stage))
    if next_stage:
        count_query = count_query.where(Fab.next_stage == next_stage)

    # Apply stage-specific date filtering to count
    if effective_current_stage:
        if effective_current_stage == "pre_draft_review":
            date_start, date_end = template_completed_start, template_completed_end
        elif effective_current_stage == "templating":
            date_start, date_end = schedule_start_date, schedule_due_date
        elif effective_current_stage == "drafting":
            date_start, date_end = predraft_completed_start, predraft_completed_end
        elif effective_current_stage == "sales_ct":
            date_start, date_end = draft_completed_start, draft_completed_end
        elif effective_current_stage == "revision":
            date_start, date_end = sct_completed_start, sct_completed_end
        elif effective_current_stage == "cut_list":
            date_start, date_end = shop_date_start, shop_date_end
        else:
            date_start, date_end = None, None

        count_query = _apply_stage_specific_date_filter(
            count_query, effective_current_stage, date_filter, date_start, date_end
        )
    else:
        if shop_date_start:
            count_query = count_query.where(Fab.shop_date_schedule >= shop_date_start)
        if shop_date_end:
            count_query = count_query.where(Fab.shop_date_schedule <= shop_date_end)
        if template_completed_start:
            count_query = count_query.where(Fab.template_completed_date >= template_completed_start)
        if template_completed_end:
            count_query = count_query.where(Fab.template_completed_date <= template_completed_end)
        if predraft_completed_start:
            count_query = count_query.where(Fab.predraft_completed_date >= predraft_completed_start)
        if predraft_completed_end:
            count_query = count_query.where(Fab.predraft_completed_date <= predraft_completed_end)
        if draft_completed_start:
            count_query = count_query.where(Fab.draft_completed_date >= draft_completed_start)
        if draft_completed_end:
            count_query = count_query.where(Fab.draft_completed_date <= draft_completed_end)
        if sct_completed_start:
            count_query = count_query.where(Fab.sct_completed_date >= sct_completed_start)
        if sct_completed_end:
            count_query = count_query.where(Fab.sct_completed_date <= sct_completed_end)

    if search_filter is not None:
        count_query = count_query.where(search_filter)
    elif search_value:
        search_term = f"%{search_value}%"
        count_query = count_query.where(
            or_(
                sa.cast(Fab.id, sa.String) == search_value,
                BusinessJob.name.ilike(search_term),
                sa.cast(BusinessJob.job_number, sa.String) == search_value
            )
        )

    if templating_fab_ids is not None:
        count_query = count_query.where(Fab.id.in_(templating_fab_ids))
    elif schedule_status == "unscheduled":
        count_query = count_query.where(
            or_(
                ~Fab.id.in_(select(Templating.fab_id)),
                Fab.id.in_(select(Templating.fab_id).where(Templating.schedule_start_date.is_(None)))
            )
        )

    total_result = await db.execute(count_query)
    total = total_result.scalar()

    # Step 8: Calculate stage totals if needed
    stage_totals = None
    if effective_current_stage:
        stage_totals_query = select(
            func.sum(Fab.total_sqft).label("total_sqft"),
            func.sum(Fab.wj_linft).label("wj_linft"),
            func.sum(Fab.edging_linft).label("edging_linft"),
            func.sum(Fab.cnc_linft).label("cnc_linft"),
            func.sum(Fab.miter_linft).label("miter_linft"),
            func.sum(Fab.saw_cut_lnft).label("saw_cut_lnft"),
            func.sum(Fab.no_of_pieces).label("no_of_pieces")
        ).select_from(Fab)

        if effective_current_stage == "install_scheduling":
            stage_totals_query = stage_totals_query.where(install_shop_est_stage_filter)
        elif current_stage:
            stage_totals_query = stage_totals_query.where(_stage_filter_condition(current_stage))

        stage_totals_query = stage_totals_query.where(shop_est_completion_filter)

        if job_id is not None:
            stage_totals_query = stage_totals_query.where(Fab.job_id == job_id)
        if fab_type:
            stage_totals_query = stage_totals_query.where(Fab.fab_type.ilike(f"%{fab_type}%"))
        if sales_person_id is not None:
            stage_totals_query = stage_totals_query.where(Fab.sales_person_id == sales_person_id)
        if status_id is None:
            stage_totals_query = stage_totals_query.where(Fab.status_id.in_(default_visible_status_ids))
        else:
            stage_totals_query = stage_totals_query.where(Fab.status_id == status_id)

        if effective_current_stage == "pre_draft_review":
            date_start, date_end = template_completed_start, template_completed_end
        elif effective_current_stage == "templating":
            date_start, date_end = schedule_start_date, schedule_due_date
        elif effective_current_stage == "drafting":
            date_start, date_end = predraft_completed_start, predraft_completed_end
        elif effective_current_stage == "sales_ct":
            date_start, date_end = draft_completed_start, draft_completed_end
        elif effective_current_stage == "revision":
            date_start, date_end = sct_completed_start, sct_completed_end
        elif effective_current_stage == "cut_list":
            date_start, date_end = shop_date_start, shop_date_end
        else:
            date_start, date_end = None, None

        stage_totals_query = _apply_stage_specific_date_filter(
            stage_totals_query, effective_current_stage, date_filter, date_start, date_end
        )

        if search_filter is not None:
            if search_type in {"job_number", "job_name", "account_name"}:
                stage_totals_query = stage_totals_query.join(BusinessJob, Fab.job_id == BusinessJob.id, isouter=True)
            if search_type == "account_name":
                stage_totals_query = stage_totals_query.join(Account, BusinessJob.account_id == Account.id, isouter=True)
            stage_totals_query = stage_totals_query.where(search_filter)
        elif search_value:
            search_term = f"%{search_value}%"
            stage_totals_query = stage_totals_query.join(BusinessJob, Fab.job_id == BusinessJob.id, isouter=True)
            stage_totals_query = stage_totals_query.where(
                or_(
                    sa.cast(Fab.id, sa.String) == search_value,
                    BusinessJob.name.ilike(search_term),
                    sa.cast(BusinessJob.job_number, sa.String) == search_value
                )
            )

        totals_result = await db.execute(stage_totals_query)
        totals_row = totals_result.first()

        if totals_row:
            stage_totals = {
                "stage": effective_current_stage,
                "total_sqft": float(totals_row[0]) if totals_row[0] else 0.0,
                "wj_linft": float(totals_row[1]) if totals_row[1] else 0.0,
                "edging_linft": float(totals_row[2]) if totals_row[2] else 0.0,
                "cnc_linft": float(totals_row[3]) if totals_row[3] else 0.0,
                "miter_linft": float(totals_row[4]) if totals_row[4] else 0.0,
                "saw_cut_lnft": float(totals_row[5]) if totals_row[5] else 0.0,
                "no_of_pieces": int(totals_row[6]) if totals_row[6] else 0
            }

    # Step 9: Build response
    page = (skip // limit) + 1 if limit > 0 else 1
    response_data = {
        "total": total,
        "page": page,
        "per_page": limit,
        "data": fabs,
        "grouped_by_estimated_completion": completion_date_groups,
    }

    if stage_totals:
        response_data["stage_totals"] = stage_totals

    return {
        "success": True,
        "message": "FABs retrieved successfully",
        "data": response_data
    }


@router.get("/fabs/{fab_id:int}", response_model=SuccessResponse[FabResponse])
async def get_fab(
    fab_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get a specific fab by ID with related data"""
    # A single FAB stays viewable after delete/archive so its details can show
    # that state (and offer Restore for an archived one).
    db.info[INCLUDE_REMOVED_FABS] = True
    # Use a join query to get all related data in one go
    # Use aliased User for sales_person, technician, drafter, and drafter_assigned_by to avoid conflicts
    from sqlalchemy.orm import aliased
    TechnicianUser = aliased(User)
    DrafterUser = aliased(User)
    DrafterAssignedByUser = aliased(User)
    
    # Subquery to get the latest templating record for this FAB
    latest_templating = (
        select(Templating)
        .where(Templating.fab_id == Fab.id)
        .order_by(Templating.id.desc())
        .limit(1)
        .lateral("latest_templating")
    )
    
    query = select(
        Fab,
        User.first_name.label("sales_person_first_name"),
        User.last_name.label("sales_person_last_name"),
        StoneType.name.label("stone_type_name"),
        StoneColor.name.label("stone_color_name"),
        StoneThickness.thickness.label("stone_thickness_value"),
        Edge.name.label("edge_name"),
        latest_templating.c.schedule_start_date.label("templating_schedule_start_date"),
        latest_templating.c.schedule_due_date.label("templating_schedule_due_date"),
        latest_templating.c.notes.label("templating_notes"),
        latest_templating.c.actual_end_date.label("templating_actual_end_date"),
        TechnicianUser.first_name.label("technician_first_name"),
        TechnicianUser.last_name.label("technician_last_name"),
        BusinessJob,  # Include full BusinessJob object
        Account.name.label("account_name"),
        Account.account_number.label("account_number"),
        Account.contact_person.label("account_contact_person"),
        Account.email.label("account_email"),
        Account.phone.label("account_phone"),
        DrafterUser.first_name.label("drafter_first_name"),
        DrafterUser.last_name.label("drafter_last_name"),
        DrafterAssignedByUser.first_name.label("drafter_assigned_by_first_name"),
        DrafterAssignedByUser.last_name.label("drafter_assigned_by_last_name")
    ).select_from(Fab).where(Fab.id == fab_id)
    
    # Join with related tables
    query = query.join(BusinessJob, Fab.job_id == BusinessJob.id, isouter=True)
    query = query.join(Account, BusinessJob.account_id == Account.id, isouter=True)
    query = query.join(User, Fab.sales_person_id == User.id, isouter=True)
    query = query.join(StoneType, Fab.stone_type_id == StoneType.id, isouter=True)
    query = query.join(StoneColor, Fab.stone_color_id == StoneColor.id, isouter=True)
    query = query.join(StoneThickness, Fab.stone_thickness_id == StoneThickness.id, isouter=True)
    query = query.join(Edge, Fab.edge_id == Edge.id, isouter=True)
    query = query.outerjoin(latest_templating, sa.literal(True))
    query = query.join(TechnicianUser, latest_templating.c.technician_id == TechnicianUser.id, isouter=True)
    query = query.join(DrafterUser, Fab.drafter_id == DrafterUser.id, isouter=True)
    query = query.join(DrafterAssignedByUser, Fab.drafter_assigned_by == DrafterAssignedByUser.id, isouter=True)
    
    result = await db.execute(query)
    row = result.first()
    
    if not row:
        return error_response("Fab not found", 404)

    fab_dict = _convert_fab_row_to_dict(row)

    # Reuse the same enrichment path as get_fabs so single-item and list payloads match.
    await _batch_load_fab_related_data(db, [fab_dict])

    plans_map = await get_plans_map_for_fabs(db, [fab_id])
    plans = plans_map.get(fab_id, [])
    fab_dict["plans"] = plans
    estimated_completion_date, percentage_completion = _compute_fab_progress_fields(plans)
    fab_dict["estimated_completion_date"] = estimated_completion_date
    fab_dict["percentage_completion"] = percentage_completion
    fab_dict["shop_current_stage"] = _get_shop_current_stage(plans)

    resurface_scheduling_map = await _batch_load_resurface_scheduling_responses(db, [fab_id])
    fab_dict["resurface_scheduling"] = resurface_scheduling_map.get(fab_id)

    install_scheduling_map = await _batch_load_install_scheduling_responses(db, [fab_id])
    fab_dict["install_details"] = install_scheduling_map.get(fab_id)
    fab_dict["has_pending_shop_revision"] = (await _batch_load_pending_shop_revision_flags(db, [fab_id])).get(fab_id, False)

    # Attach full shop revision history (with files) to FAB detail payload.
    from src.app.database.file import File
    from sqlalchemy.orm import aliased

    RequesterUser = aliased(User)
    AssigneeUser = aliased(User)
    UploaderUser = aliased(User)

    shop_revision_rows = (
        await db.execute(
            select(
                ShopRevision,
                RequesterUser.first_name.label("requester_first_name"),
                RequesterUser.last_name.label("requester_last_name"),
                AssigneeUser.first_name.label("assignee_first_name"),
                AssigneeUser.last_name.label("assignee_last_name"),
            )
            .where(ShopRevision.fab_id == fab_id)
            .join(RequesterUser, ShopRevision.requested_by == RequesterUser.id, isouter=True)
            .join(AssigneeUser, ShopRevision.assigned_to == AssigneeUser.id, isouter=True)
            .order_by(ShopRevision.created_at.desc(), ShopRevision.id.desc())
        )
    ).all()

    all_file_ids = set()
    for revision_row in shop_revision_rows:
        revision = revision_row[0]
        if revision.file_ids:
            all_file_ids.update(
                int(fid.strip())
                for fid in revision.file_ids.split(",")
                if fid.strip().isdigit()
            )

    files_by_id = {}
    if all_file_ids:
        file_rows = (
            await db.execute(
                select(File, UploaderUser.first_name, UploaderUser.last_name)
                .join(UploaderUser, File.uploaded_by == UploaderUser.id, isouter=True)
                .where(File.id.in_(all_file_ids))
            )
        ).all()
        for file_row in file_rows:
            file = file_row[0]
            uploader_first = file_row[1]
            uploader_last = file_row[2]
            files_by_id[file.id] = {
                "id": file.id,
                "name": file.name,
                "file_url": f"{BASE_URL}/api/v1/files/{file.id}/view",
                "file_type": file.file_type,
                "file_size": file.file_size,
                "stage": file.stage,
                "file_design": file.file_design,
                "stage_name": file.stage_name,
                "uploaded_by": file.uploaded_by,
                "uploaded_by_name": f"{uploader_first} {uploader_last}" if uploader_first else None,
                "created_by": file.uploaded_by,
                "created_by_name": f"{uploader_first} {uploader_last}" if uploader_first else None,
                "created_at": file.created_at.isoformat() if file.created_at else None,
            }

    shop_revisions = []
    for revision_row in shop_revision_rows:
        revision = revision_row[0]
        requester_first = revision_row[1]
        requester_last = revision_row[2]
        assignee_first = revision_row[3]
        assignee_last = revision_row[4]

        revision_files = []
        if revision.file_ids:
            ordered_file_ids = [
                int(fid.strip())
                for fid in revision.file_ids.split(",")
                if fid.strip().isdigit()
            ]
            revision_files = [files_by_id[file_id] for file_id in ordered_file_ids if file_id in files_by_id]

        shop_revisions.append(
            {
                "id": revision.id,
                "fab_id": revision.fab_id,
                "revision_note": revision.revision_note,
                "shop_revision_type": revision.shop_revision_type,
                "revision_feedback": revision.revision_feedback,
                "requested_by": revision.requested_by,
                "requested_by_name": f"{requester_first} {requester_last}".strip() if requester_first else None,
                "assigned_to": revision.assigned_to,
                "assigned_to_name": f"{assignee_first} {assignee_last}".strip() if assignee_first else None,
                "revision_completed": revision.revision_completed,
                "completed_at": revision.completed_at.isoformat() if revision.completed_at else None,
                "created_at": revision.created_at.isoformat() if revision.created_at else None,
                "updated_at": revision.updated_at.isoformat() if revision.updated_at else None,
                "updated_by": revision.updated_by,
                "file_ids": revision.file_ids,
                "files": revision_files,
            }
        )

    fab_dict["shop_revisions"] = shop_revisions
    fab_dict["latest_shop_revision"] = shop_revisions[0] if shop_revisions else None
    
    # Determine success message based on stage
    # Add operator files
    fab_dict["operator_files"] = await _get_operator_files_for_fab(db, fab_id)

    fab_dict["status_slug"] = (await db.execute(
        select(Status.slug).where(Status.value_id == fab_dict.get("status_id"))
    )).scalar_one_or_none()
    fab_dict["removal"] = (
        await fab_removal.latest_removal_info(db, fab_id)
        if fab_dict["status_slug"] in REMOVED_FAB_STATUS_SLUGS else None
    )
    fab_dict["hold_info"] = await fab_hold.get_hold_info(db, fab_id, fab_dict.get("status_id"))
    await fab_information.add_display_names(db, fab_dict)

    message = "Fab fetched successfully"
    if fab_dict.get("current_stage") == "templating" and fab_dict.get("updated_at") is None:
        # Just created (no updates yet)
        message = f"FAB {fab_dict['id']} submitted successfully for review!"
    
    return success_response(jsonable_encoder(fab_dict), message)


@router.put("/fabs/{fab_id}", response_model=SuccessResponse[FabResponse])
async def update_fab(
    fab_id: int,
    fab_data: FabUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Update a fab"""
    from src.app.database.fab_notes import FabNotes
    
    # Get existing fab
    result = await db.execute(select(Fab).where(Fab.id == fab_id))
    fab = result.scalar_one_or_none()
    
    if not fab:
        raise HTTPException(status_code=404, detail="Fab not found")
    changes = audit.ChangeLog(db, current_user).watch(fab)
    
    # Validate foreign key relationships if being updated
    if fab_data.sales_person_id:
        sales_person_result = await db.execute(select(User).where(User.id == fab_data.sales_person_id))
        if not sales_person_result.scalar_one_or_none():
            raise HTTPException(status_code=404, detail="Sales person not found")
    
    if fab_data.redo_department is not None:
        department_result = await db.execute(select(Department).where(Department.id == fab_data.redo_department))
        if not department_result.scalar_one_or_none():
            raise HTTPException(status_code=404, detail="Redo department not found")
    
    if fab_data.redo_requested_by is not None:
        redo_requested_by_result = await db.execute(select(User).where(User.id == fab_data.redo_requested_by))
        if not redo_requested_by_result.scalar_one_or_none():
            raise HTTPException(status_code=404, detail="Redo requested by user not found")
    
    if fab_data.stone_type_id:
        stone_type_result = await db.execute(select(StoneType).where(StoneType.id == fab_data.stone_type_id))
        if not stone_type_result.scalar_one_or_none():
            raise HTTPException(status_code=404, detail="Stone type not found")
    
    if fab_data.stone_color_id:
        stone_color_result = await db.execute(select(StoneColor).where(StoneColor.id == fab_data.stone_color_id))
        stone_color = stone_color_result.scalar_one_or_none()
        if not stone_color:
            raise HTTPException(status_code=404, detail="Stone color not found")

        effective_stone_type_id = fab_data.stone_type_id or fab.stone_type_id
        if stone_color.stone_type_id is not None and stone_color.stone_type_id != effective_stone_type_id:
            raise HTTPException(status_code=400, detail="Stone color does not belong to the selected stone type")

    elif fab_data.stone_type_id and fab.stone_color_id:
        stone_color_result = await db.execute(select(StoneColor).where(StoneColor.id == fab.stone_color_id))
        stone_color = stone_color_result.scalar_one_or_none()
        if stone_color and stone_color.stone_type_id is not None and stone_color.stone_type_id != fab_data.stone_type_id:
            raise HTTPException(status_code=400, detail="Existing stone color does not belong to the selected stone type")
    
    if fab_data.stone_thickness_id:
        thickness_result = await db.execute(select(StoneThickness).where(StoneThickness.id == fab_data.stone_thickness_id))
        if not thickness_result.scalar_one_or_none():
            raise HTTPException(status_code=404, detail="Stone thickness not found")
    
    if fab_data.edge_id:
        edge_result = await db.execute(select(Edge).where(Edge.id == fab_data.edge_id))
        if not edge_result.scalar_one_or_none():
            raise HTTPException(status_code=404, detail="Edge not found")
    
    # Validate drafter if provided
    if fab_data.drafter_id:
        drafter_result = await db.execute(select(User).where(User.id == fab_data.drafter_id))
        if not drafter_result.scalar_one_or_none():
            raise HTTPException(status_code=404, detail="Drafter not found")
    
    # Extract note and stage before updating
    note_text = fab_data.notes
    note_stage = fab_data.stage if fab_data.stage else fab.current_stage
    
    # Update fields (exclude notes and stage as they're for fab_notes)
    update_data = fab_data.model_dump(exclude_unset=True, exclude={"notes", "stage"})

    # Switching to an inactive stone type/color is blocked; an unchanged one can stay.
    if update_data.get("stone_type_id") is not None and update_data["stone_type_id"] != fab.stone_type_id:
        _assert_active_stone_option(await db.get(StoneType, update_data["stone_type_id"]), "stone type")
    if update_data.get("stone_color_id") is not None and update_data["stone_color_id"] != fab.stone_color_id:
        _assert_active_stone_option(await db.get(StoneColor, update_data["stone_color_id"]), "stone color")

    if update_data.get("shop_est_completion_date") is not None:
        validation_error = await _validate_shop_plans_for_completion_date(db, fab, update_data)
        if validation_error is not None:
            return validation_error
    
    # Track if current_stage is being updated
    stage_changed = False
    new_current_stage = None
    
    # Handle drafter assignment
    if fab_data.drafter_id and fab.data.drafter_id != fab.drafter_id:
        # New drafter assigned
        fab.drafter_id = fab_data.drafter_id
        fab.drafter_assigned_by = current_user.id
        fab.drafter_assigned_at = app_now()
        fab.drafting_needed = True  # Set drafting_needed to True when drafter assigned
    
    await assert_no_running_timers_for_stage_move(db, fab, update_data.get("current_stage"))
    previous_est_completion_date = getattr(fab, "shop_est_completion_date", None)
    for field, value in update_data.items():
        if field == "current_stage":
            stage_changed = True
            new_current_stage = value
        setattr(fab, field, value)

    if "shop_est_completion_date" in update_data:
        _record_shop_est_completion_change(db, fab, previous_est_completion_date, current_user.id)
        if fab.shop_est_completion_date is None:
            # Clearing the date has its own audit entry (above); don't log it twice.
            changes.forget(fab, "shop_est_completion_date", "shop_est_completion_cleared_at")

    # AG redo revenue follows its cost per sq ft and redo sq ft (stored negative).
    if is_ag_redo(fab.fab_type) and {"cost_per_sqft", "redo_total_sqft", "total_sqft", "fab_type"} & update_data.keys():
        apply_ag_redo_revenue(fab)
    
    # If current_stage was updated, automatically update next_stage
    if stage_changed and new_current_stage:
        fab.next_stage = get_next_stage(
            new_current_stage,
            drafting_needed=fab.drafting_needed,
            slab_smith_ag_needed=fab.slab_smith_ag_needed,
            slab_smith_cust_needed=getattr(fab, "slab_smith_cust_needed", None),
        )
    
    fab.updated_at = app_now()
    fab.updated_by = current_user.id
    
    # Create FabNotes entry if notes provided
    if note_text:
        fab_note = FabNotes(
            fab_id=fab_id,
            stage=note_stage,
            note=note_text,
            created_by=current_user.id,
            created_at=app_now()
        )
        db.add(fab_note)
    
    if "status_id" in update_data and await fab_hold.record_hold_change(
        db, fab, current_user, changes.before(fab).get("status_id"), await fab_hold.hold_status_value(db),
        request_path=f"/fabs/{fab_id}",
    ):
        changes.forget(fab, "status_id")  # the hold/release entry covers it
    await changes.save()
    await db.commit()
    await db.refresh(fab)

    if "shop_est_completion_date" in update_data:
        # Only a change to an already-established date emails the front office.
        schedule_est_completion_date_email(fab_id, previous_est_completion_date, fab.shop_est_completion_date)
    
    # Return the updated FAB with full context (drafter info, notes, etc.)
    return await get_fab(fab_id, db, current_user)


def _record_shop_est_completion_change(db: AsyncSession, fab: Fab, previous, user_id: int) -> None:
    """Clearing the shop est. completion date marks it as cleared and is audited; setting one unmarks it."""
    if fab.shop_est_completion_date is not None:
        fab.shop_est_completion_cleared_at = None
        return
    now = app_now()
    fab.shop_est_completion_cleared_at = now
    previous_value = previous.date().isoformat() if isinstance(previous, datetime) else previous
    db.add(AuditTrail(
        activity_message=f"FAB {fab.id} shop est. completion date cleared (was {previous_value or 'not set'})",
        operation="shop_est_completion_cleared",
        user_id=user_id,
        resource_type="fab",
        activity_table_name=Fab.__tablename__,
        record_id=fab.id,
        changed_fields=["shop_est_completion_date"],
        old_values={"shop_est_completion_date": previous_value},
        new_values={"shop_est_completion_date": None},
        fab_id=fab.id,
        created_at=now,
    ))


async def _include_removed_fabs_if_requested(db: AsyncSession, status_id: Optional[int]) -> None:
    if status_id is None:
        return
    removed = (await db.execute(
        select(Status.value_id).where(Status.slug.in_(REMOVED_FAB_STATUS_SLUGS))
    )).scalars().all()
    if status_id in removed:
        db.info[INCLUDE_REMOVED_FABS] = True


async def _run_fab_removal(db: AsyncSession, fab_id: int, action: str, reason: Optional[str], user_id: int, path: str) -> dict:
    try:
        summary = await fab_removal.remove_fab(db, fab_id, action, reason or "", user_id, request_path=path)
    except fab_removal.FabRemovalError as exc:
        await db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    await db.commit()
    return summary.as_dict()


@router.delete("/fabs/{fab_id}", response_model=SuccessResponse[dict])
async def delete_fab(
    fab_id: int,
    payload: Optional[FabRemovalRequest] = None,
    reason: Optional[str] = Query(None, description="Why the FAB is deleted (or send it in the body)"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(PermissionChecker("fab", "delete")),
):
    """Delete a FAB after a scope change, from any stage.

    Soft delete: rows are kept, but the FAB disappears from every widget, list,
    calendar and report. Running timers are stopped, open CAD sessions ended and
    unfinished shop plans unscheduled. Can't be undone through the API; use
    archive when the FAB may come back.
    """
    data = await _run_fab_removal(
        db, fab_id, "delete", payload.reason if payload else reason, current_user.id, f"/fabs/{fab_id}"
    )
    return success_response(data, "FAB deleted")


@router.post("/fabs/{fab_id}/archive", response_model=SuccessResponse[dict])
async def archive_fab(
    fab_id: int,
    payload: FabRemovalRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(PermissionChecker("fab", "delete")),
):
    """Archive a FAB: hidden everywhere like a delete, but it can be restored."""
    data = await _run_fab_removal(db, fab_id, "archive", payload.reason, current_user.id, f"/fabs/{fab_id}/archive")
    return success_response(data, "FAB archived")


@router.post("/fabs/{fab_id}/restore", response_model=SuccessResponse[dict])
async def restore_archived_fab(
    fab_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(PermissionChecker("fab", "delete")),
):
    """Restore an archived FAB to the status it had before; it reappears in its stage."""
    try:
        fab = await fab_removal.restore_fab(db, fab_id, current_user.id, request_path=f"/fabs/{fab_id}/restore")
    except fab_removal.FabRemovalError as exc:
        await db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    await db.commit()
    return success_response(
        {"fab_id": fab.id, "status_id": fab.status_id, "current_stage": fab.current_stage},
        "FAB restored",
    )


@router.get("/jobs/{job_id}/fabs", response_model=SuccessResponse[List[FabResponse]])
async def get_fabs_by_job(
    job_id: int,
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=1000),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get all fabs for a specific job"""
    
    # Check if job exists
    job_result = await db.execute(select(BusinessJob).where(BusinessJob.id == job_id))
    if not job_result.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Job not found")
    
    # Use the same query pattern as get_fabs for consistency
    from sqlalchemy.orm import aliased
    TechnicianUser = aliased(User)
    DrafterUser = aliased(User)
    DrafterAssignedByUser = aliased(User)
    
    # Subquery to get the latest templating record for each FAB
    latest_templating = (
        select(Templating)
        .where(Templating.fab_id == Fab.id)
        .order_by(Templating.id.desc())
        .limit(1)
        .lateral("latest_templating")
    )
    
    # Build query with joins to get related data
    query = select(
        Fab,
        User.first_name.label("sales_person_first_name"),
        User.last_name.label("sales_person_last_name"),
        StoneType.name.label("stone_type_name"),
        StoneColor.name.label("stone_color_name"),
        StoneThickness.thickness.label("stone_thickness_value"),
        Edge.name.label("edge_name"),
        latest_templating.c.schedule_start_date.label("templating_schedule_start_date"),
        latest_templating.c.schedule_due_date.label("templating_schedule_due_date"),
        latest_templating.c.notes.label("templating_notes"),
        TechnicianUser.first_name.label("technician_first_name"),
        TechnicianUser.last_name.label("technician_last_name"),
        BusinessJob,
        Account.name.label("account_name"),
        Account.account_number.label("account_number"),
        Account.contact_person.label("account_contact_person"),
        Account.email.label("account_email"),
        Account.phone.label("account_phone"),
        DrafterUser.first_name.label("drafter_first_name"),
        DrafterUser.last_name.label("drafter_last_name"),
        DrafterAssignedByUser.first_name.label("drafter_assigned_by_first_name"),
        DrafterAssignedByUser.last_name.label("drafter_assigned_by_last_name")
    ).select_from(Fab).where(Fab.job_id == job_id)
    
    # Join with related tables
    query = query.join(BusinessJob, Fab.job_id == BusinessJob.id, isouter=True)
    query = query.join(Account, BusinessJob.account_id == Account.id, isouter=True)
    query = query.join(User, Fab.sales_person_id == User.id, isouter=True)
    query = query.join(StoneType, Fab.stone_type_id == StoneType.id, isouter=True)
    query = query.join(StoneColor, Fab.stone_color_id == StoneColor.id, isouter=True)
    query = query.join(StoneThickness, Fab.stone_thickness_id == StoneThickness.id, isouter=True)
    query = query.join(Edge, Fab.edge_id == Edge.id, isouter=True)
    query = query.outerjoin(latest_templating, sa.literal(True))
    query = query.join(TechnicianUser, latest_templating.c.technician_id == TechnicianUser.id, isouter=True)
    query = query.join(DrafterUser, Fab.drafter_id == DrafterUser.id, isouter=True)
    query = query.join(DrafterAssignedByUser, Fab.drafter_assigned_by == DrafterAssignedByUser.id, isouter=True)
    
    # Apply pagination
    query = query.offset(skip).limit(limit).order_by(Fab.created_at.desc())
    
    result = await db.execute(query)
    rows = result.all()
    
    # Process the results
    fabs = []
    for row in rows:
        fab = row[0]
        sales_person_first_name = row[1]
        sales_person_last_name = row[2]
        stone_type_name = row[3]
        stone_color_name = row[4]
        stone_thickness_value = row[5]
        edge_name = row[6]
        templating_schedule_start_date = row[7]
        templating_schedule_due_date = row[8]
        templating_notes = row[9]
        technician_first_name = row[10]
        technician_last_name = row[11]
        business_job = row[12]
        account_name = row[13]
        account_number = row[14]
        account_contact_person = row[15]
        account_email = row[16]
        account_phone = row[17]
        drafter_first_name = row[18]
        drafter_last_name = row[19]
        drafter_assigned_by_first_name = row[20]
        drafter_assigned_by_last_name = row[21]
        
        # Convert to dict and serialize datetime/date/Decimal objects
        fab_dict = {k: v.isoformat() if isinstance(v, (datetime, date)) else (float(v) if isinstance(v, Decimal) else v)
                    for k, v in fab.__dict__.items() if not k.startswith('_')}
        _add_gp(fab_dict)
        fab_dict["sales_person_name"] = f"{sales_person_first_name} {sales_person_last_name}" if sales_person_first_name else None
        fab_dict["stone_type_name"] = stone_type_name
        fab_dict["stone_color_name"] = stone_color_name
        fab_dict["stone_thickness_value"] = stone_thickness_value
        fab_dict["edge_name"] = edge_name
        
        # Add job details
        if business_job:
            job_dict = {k: v.isoformat() if isinstance(v, (datetime, date)) else (float(v) if isinstance(v, Decimal) else v)
                       for k, v in business_job.__dict__.items() if not k.startswith('_')}
            fab_dict["job_details"] = job_dict
            fab_dict["account_id"] = business_job.account_id
        else:
            fab_dict["job_details"] = None
            fab_dict["account_id"] = None

        # Add account data
        fab_dict["account_name"] = account_name
        fab_dict["account_number"] = account_number
        fab_dict["account_contact_person"] = account_contact_person
        fab_dict["account_email"] = account_email
        fab_dict["account_phone"] = account_phone
        
        # Add templating data
        fab_dict["templating_schedule_start_date"] = templating_schedule_start_date.isoformat() if templating_schedule_start_date else None
        fab_dict["templating_schedule_due_date"] = templating_schedule_due_date.isoformat() if templating_schedule_due_date else None
        fab_dict["templating_notes"] = templating_notes
        fab_dict["technician_name"] = f"{technician_first_name} {technician_last_name}" if technician_first_name else None
        
        # Add drafter information
        fab_dict["drafter_name"] = f"{drafter_first_name} {drafter_last_name}" if drafter_first_name else None
        fab_dict["drafter_assigned_by_name"] = f"{drafter_assigned_by_first_name} {drafter_assigned_by_last_name}" if drafter_assigned_by_first_name else None
        
        # ALWAYS add current_stage and next_stage
        fab_dict["next_stage"] = get_next_stage(
            fab_dict.get("current_stage"),
            drafting_needed=fab_dict.get("drafting_needed"),
            slab_smith_ag_needed=fab_dict.get("slab_smith_ag_needed"),
            slab_smith_cust_needed=fab_dict.get("slab_smith_cust_needed"),
        )        
        fabs.append(fab_dict)
    
    # Fetch fab_notes for all FABs
    for fab_dict in fabs:
        fab_notes = await get_fab_notes(db, fab_dict["id"])
        fab_dict["fab_notes"] = fab_notes
        
        # Fetch draft data
        draft_data = await get_draft_data(db, fab_dict["id"])
        fab_dict["draft_data"] = draft_data

        # Fetch CNC data
        cnc_data = await get_cnc_data(db, fab_dict["id"])
        fab_dict["cnc_data"] = cnc_data
        
        # Fetch Sales CT data
        sales_ct_data = await get_sales_ct_data(db, fab_dict["id"])
        fab_dict["sales_ct_data"] = sales_ct_data
    
    return success_response(fabs, f"Found {len(fabs)} FABs for job {job_id}")


@router.get("/stages/{stage_name}/fabs", response_model=SuccessResponse[dict])
async def get_fabs_by_stage(
    stage_name: str,
    skip: int = Query(0, ge=0, description="Number of records to skip"),
    limit: int = Query(100, ge=1, le=1000, description="Number of records to return"),
    job_id: Optional[int] = Query(None, description="Filter by job ID"),
    status_id: Optional[int] = Query(None, description="Filter by status ID"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get paginated list of FABs in a specific stage"""
    
    from sqlalchemy.orm import aliased
    from sqlalchemy import and_, func, or_
    
    # Aliases for different user roles
    TechnicianUser = aliased(User)
    DrafterUser = aliased(User)
    DrafterAssignedByUser = aliased(User)
    
    # Subquery for latest templating
    latest_templating = (
        select(Templating)
        .where(Templating.fab_id == Fab.id)
        .order_by(Templating.id.desc())
        .limit(1)
        .lateral("latest_templating")
    )
    
    # Build base query with all joins
    query = select(
        Fab,
        User.first_name.label("sales_person_first_name"),
        User.last_name.label("sales_person_last_name"),
        StoneType.name.label("stone_type_name"),
        StoneColor.name.label("stone_color_name"),
        StoneThickness.thickness.label("stone_thickness_value"),
        Edge.name.label("edge_name"),
        latest_templating.c.schedule_start_date.label("templating_schedule_start_date"),
        latest_templating.c.schedule_due_date.label("templating_schedule_due_date"),
        latest_templating.c.notes.label("templating_notes"),
        TechnicianUser.first_name.label("technician_first_name"),
        TechnicianUser.last_name.label("technician_last_name"),
        BusinessJob,
        Account.name.label("account_name"),
        Account.account_number.label("account_number"),
        Account.contact_person.label("account_contact_person"),
        Account.email.label("account_email"),
        Account.phone.label("account_phone"),
        DrafterUser.first_name.label("drafter_first_name"),
        DrafterUser.last_name.label("drafter_last_name"),
        DrafterAssignedByUser.first_name.label("drafter_assigned_by_first_name"),
        DrafterAssignedByUser.last_name.label("drafter_assigned_by_last_name")
    ).select_from(Fab)\
        .outerjoin(User, Fab.sales_person_id == User.id)\
        .outerjoin(StoneType, Fab.stone_type_id == StoneType.id)\
        .outerjoin(StoneColor, Fab.stone_color_id == StoneColor.id)\
        .outerjoin(StoneThickness, Fab.stone_thickness_id == StoneThickness.id)\
        .outerjoin(Edge, Fab.edge_id == Edge.id)\
        .outerjoin(latest_templating, sa.literal(True))\
        .outerjoin(TechnicianUser, latest_templating.c.technician_id == TechnicianUser.id)\
        .outerjoin(BusinessJob, Fab.job_id == BusinessJob.id)\
        .outerjoin(Account, BusinessJob.account_id == Account.id)\
        .outerjoin(DrafterUser, Fab.drafter_id == DrafterUser.id)\
        .outerjoin(DrafterAssignedByUser, Fab.drafter_assigned_by == DrafterAssignedByUser.id)
    
    # Filter by stage (required)
    if stage_name == "install_scheduling":
        query = query.where(
            or_(
                and_(
                    Fab.current_stage == "install_scheduling",
                    ~Fab.fab_type.in_(PUNCHOUT_REDIRECT_FAB_TYPES),
                ),
                and_(
                    Fab.current_stage == "resurface_scheduling",
                    Fab.shop_date_schedule.isnot(None),
                ),
            )
        )
    else:
        query = query.where(Fab.current_stage == stage_name)
    
    # Apply optional filters
    if job_id:
        query = query.where(Fab.job_id == job_id)
    if status_id:
        query = query.where(Fab.status_id == status_id)
    
    # Get total count before pagination
    if stage_name == "install_scheduling":
        count_query = select(func.count()).select_from(Fab).where(
            or_(
                and_(
                    Fab.current_stage == "install_scheduling",
                    ~Fab.fab_type.in_(PUNCHOUT_REDIRECT_FAB_TYPES),
                ),
                and_(
                    Fab.current_stage == "resurface_scheduling",
                    Fab.shop_date_schedule.isnot(None),
                ),
            )
        )
    else:
        count_query = select(func.count()).select_from(Fab).where(Fab.current_stage == stage_name)
    if job_id:
        count_query = count_query.where(Fab.job_id == job_id)
    if status_id:
        count_query = count_query.where(Fab.status_id == status_id)
    
    total_result = await db.execute(count_query)
    total = total_result.scalar()
    
    # Apply pagination
    query = query.offset(skip).limit(limit)
    
    result = await db.execute(query)
    rows = result.all()
    
    fabs = []
    for row in rows:
        fab = row[0]
        sales_person_first_name = row[1]
        sales_person_last_name = row[2]
        stone_type_name = row[3]
        stone_color_name = row[4]
        stone_thickness_value = row[5]
        edge_name = row[6]
        templating_schedule_start_date = row[7]
        templating_schedule_due_date = row[8]
        templating_notes = row[9]
        technician_first_name = row[10]
        technician_last_name = row[11]
        business_job = row[12]
        account_name = row[13]
        account_number = row[14]
        account_contact_person = row[15]
        account_email = row[16]
        account_phone = row[17]
        drafter_first_name = row[18]
        drafter_last_name = row[19]
        drafter_assigned_by_first_name = row[20]
        drafter_assigned_by_last_name = row[21]
        
        # Convert to dict and serialize datetime/date/Decimal objects
        fab_dict = {k: v.isoformat() if isinstance(v, (datetime, date)) else (float(v) if isinstance(v, Decimal) else v)
                    for k, v in fab.__dict__.items() if not k.startswith('_')}
        _add_gp(fab_dict)
        fab_dict["sales_person_name"] = f"{sales_person_first_name} {sales_person_last_name}" if sales_person_first_name else None
        fab_dict["stone_type_name"] = stone_type_name
        fab_dict["stone_color_name"] = stone_color_name
        fab_dict["stone_thickness_value"] = stone_thickness_value
        fab_dict["edge_name"] = edge_name
        
        # Add job details
        if business_job:
            job_dict = {k: v.isoformat() if isinstance(v, (datetime, date)) else (float(v) if isinstance(v, Decimal) else v)
                       for k, v in business_job.__dict__.items() if not k.startswith('_')}
            fab_dict["job_details"] = job_dict
            fab_dict["account_id"] = business_job.account_id
        else:
            fab_dict["job_details"] = None
            fab_dict["account_id"] = None

        # Add account data
        fab_dict["account_name"] = account_name
        fab_dict["account_number"] = account_number
        fab_dict["account_contact_person"] = account_contact_person
        fab_dict["account_email"] = account_email
        fab_dict["account_phone"] = account_phone
        
        # Add templating data
        fab_dict["templating_schedule_start_date"] = templating_schedule_start_date.isoformat() if templating_schedule_start_date else None
        fab_dict["templating_schedule_due_date"] = templating_schedule_due_date.isoformat() if templating_schedule_due_date else None
        fab_dict["templating_notes"] = templating_notes
        fab_dict["technician_name"] = f"{technician_first_name} {technician_last_name}" if technician_first_name else None
        
        # Add drafter information
        fab_dict["drafter_name"] = f"{drafter_first_name} {drafter_last_name}" if drafter_first_name else None
        fab_dict["drafter_assigned_by_name"] = f"{drafter_assigned_by_first_name} {drafter_assigned_by_last_name}" if drafter_assigned_by_first_name else None
        
        # Add next_stage
        fab_dict["next_stage"] = get_next_stage(
            fab_dict.get("current_stage"),
            drafting_needed=fab_dict.get("drafting_needed"),
            slab_smith_ag_needed=fab_dict.get("slab_smith_ag_needed"),
            slab_smith_cust_needed=fab_dict.get("slab_smith_cust_needed"),
        )        
        fabs.append(fab_dict)
    
    # Fetch fab_notes for all FABs
    for fab_dict in fabs:
        fab_notes = await get_fab_notes(db, fab_dict["id"])
        fab_dict["fab_notes"] = fab_notes
        
        # Fetch draft data
        draft_data = await get_draft_data(db, fab_dict["id"])
        fab_dict["draft_data"] = draft_data

        # Fetch CNC data
        cnc_data = await get_cnc_data(db, fab_dict["id"])
        fab_dict["cnc_data"] = cnc_data
        
        # Fetch Sales CT data
        sales_ct_data = await get_sales_ct_data(db, fab_dict["id"])
        fab_dict["sales_ct_data"] = sales_ct_data
    
    return success_response(fabs, f"Found {len(fabs)} FABs in stage '{stage_name}'")


@router.get("/stages/final_programming/pending", response_model=SuccessResponse[dict])
async def get_pending_final_programming_fabs(
    skip: int = Query(0, ge=0, description="Number of records to skip"),
    limit: int = Query(100, ge=1, le=1000, description="Number of records to return"),
    job_id: Optional[int] = Query(None, description="Filter by job ID"),
    drafter_id: Optional[int] = Query(None, ge=0, description="Filter by drafter/programmer ID; 0 = no drafter assigned"),
    status_id: Optional[int] = Query(None, description="Filter by status ID"),
    shop_date_start: Optional[date] = Query(None, description="Filter by shop_date_schedule on or after this date (YYYY-MM-DD)"),  # NEW
    shop_date_end: Optional[date] = Query(None, description="Filter by shop_date_schedule on or before this date (YYYY-MM-DD)"),  # NEW
    fab_type: Optional[str] = Query(None, description="Filter by fab type"),  # NEW
    search: Optional[str] = Query(None, description="Search by FAB ID or Job Name"),  # NEW
    type: Optional[str] = Query(None, description="Field to apply search to: fab_id, job_number, job_name, account_name"),  # NEW
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Get FABs that should be in final programming stage.
    
    Criteria:
    - current_stage == "final_programming" OR
    - (current_stage == "cut_list" AND shop_date_schedule IS NOT NULL AND final_programming_complete == False
       AND final programming is needed)
    
    Supports filtering by:
    - shop_date_schedule date range
    - fab_type
    - search (FAB ID or Job Name)
    """
    from sqlalchemy.orm import aliased
    from sqlalchemy import and_, or_, func
    
    # Aliases for different user roles
    TechnicianUser = aliased(User)
    DrafterUser = aliased(User)
    DrafterAssignedByUser = aliased(User)
    
    # Subquery for latest templating
    latest_templating = (
        select(Templating)
        .where(Templating.fab_id == Fab.id)
        .order_by(Templating.id.desc())
        .limit(1)
        .lateral("latest_templating")
    )
    
    # Build base query with all joins
    query = select(
        Fab,
        User.first_name.label("sales_person_first_name"),
        User.last_name.label("sales_person_last_name"),
        StoneType.name.label("stone_type_name"),
        StoneColor.name.label("stone_color_name"),
        StoneThickness.thickness.label("stone_thickness_value"),
        Edge.name.label("edge_name"),
        latest_templating.c.schedule_start_date.label("templating_schedule_start_date"),
        latest_templating.c.schedule_due_date.label("templating_schedule_due_date"),
        latest_templating.c.notes.label("templating_notes"),
        TechnicianUser.first_name.label("technician_first_name"),
        TechnicianUser.last_name.label("technician_last_name"),
        BusinessJob,
        Account.name.label("account_name"),
        Account.account_number.label("account_number"),
        Account.contact_person.label("account_contact_person"),
        Account.email.label("account_email"),
        Account.phone.label("account_phone"),
        DrafterUser.first_name.label("drafter_first_name"),
        DrafterUser.last_name.label("drafter_last_name"),
        DrafterAssignedByUser.first_name.label("drafter_assigned_by_first_name"),
        DrafterAssignedByUser.last_name.label("drafter_assigned_by_last_name")
    ).select_from(Fab)\
        .outerjoin(User, Fab.sales_person_id == User.id)\
        .outerjoin(StoneType, Fab.stone_type_id == StoneType.id)\
        .outerjoin(StoneColor, Fab.stone_color_id == StoneColor.id)\
        .outerjoin(StoneThickness, Fab.stone_thickness_id == StoneThickness.id)\
        .outerjoin(Edge, Fab.edge_id == Edge.id)\
        .outerjoin(latest_templating, sa.literal(True))\
        .outerjoin(TechnicianUser, latest_templating.c.technician_id == TechnicianUser.id)\
        .outerjoin(BusinessJob, Fab.job_id == BusinessJob.id)\
        .outerjoin(Account, BusinessJob.account_id == Account.id)\
        .outerjoin(DrafterUser, Fab.drafter_id == DrafterUser.id)\
        .outerjoin(DrafterAssignedByUser, Fab.drafter_assigned_by == DrafterAssignedByUser.id)
    
    # Apply final programming criteria
    query = query.where(_pending_final_programming_filter())
    
    # Apply optional filters
    if job_id:
        query = query.where(Fab.job_id == job_id)
    if drafter_id is not None:
        query = query.where(_drafter_condition(drafter_id))
    if status_id:
        query = query.where(Fab.status_id == status_id)
    
    # NEW: Apply shop_date_schedule date range filters
    if shop_date_start:
        query = query.where(Fab.shop_date_schedule >= shop_date_start)
    if shop_date_end:
        query = query.where(Fab.shop_date_schedule <= shop_date_end)
    
    # NEW: Apply fab_type filter
    if fab_type:
        query = query.where(Fab.fab_type.ilike(f"%{fab_type}%"))
    
    # NEW: Build search filter based on type
    if search and type:
        if type == "fab_id":
            search_filter = sa.cast(Fab.id, sa.String) == search
        elif type == "job_number":
            search_filter = job_number_search_condition(search)
        elif type == "job_name":
            search_filter = BusinessJob.name.ilike(f"%{search}%")
        elif type == "account_name":
            search_filter = Account.name.ilike(f"%{search}%")
        else:
            search_filter = None
    else:
        search_filter = None

    if search_filter is not None:
        query = query.where(search_filter)
    elif search:
        search_term = f"%{search}%"
        query = query.where(
            or_(
                sa.cast(Fab.id, sa.String) == search,
                BusinessJob.name.ilike(search_term),
                BusinessJob.job_number == search
            )
        )
    
    # Get total count before pagination
    count_query = select(func.count()).select_from(Fab).where(_pending_final_programming_filter())
    if job_id:
        count_query = count_query.where(Fab.job_id == job_id)
    if drafter_id is not None:
        count_query = count_query.where(_drafter_condition(drafter_id))
    if status_id:
        count_query = count_query.where(Fab.status_id == status_id)
    if shop_date_start:
        count_query = count_query.where(Fab.shop_date_schedule >= shop_date_start)
    if shop_date_end:
        count_query = count_query.where(Fab.shop_date_schedule <= shop_date_end)
    if fab_type:
        count_query = count_query.where(Fab.fab_type.ilike(f"%{fab_type}%"))
    if search_filter is not None:
        count_query = count_query.join(BusinessJob, Fab.job_id == BusinessJob.id, isouter=True)
        if type == "account_name":
            count_query = count_query.join(Account, BusinessJob.account_id == Account.id, isouter=True)
        count_query = count_query.where(search_filter)
    elif search:
        search_term = f"%{search}%"
        count_query = count_query.join(BusinessJob, Fab.job_id == BusinessJob.id, isouter=True)
        count_query = count_query.where(
            or_(
                sa.cast(Fab.id, sa.String) == search,
                BusinessJob.name.ilike(search_term),
                BusinessJob.job_number == search
            )
        )
    
    total_result = await db.execute(count_query)
    total = total_result.scalar()
    
    # Apply pagination and ordering
    query = query.offset(skip).limit(limit).order_by(Fab.shop_date_schedule.asc().nullslast(), Fab.id.desc())
    
    result = await db.execute(query)
    rows = result.all()
    
    fabs = []
    for row in rows:
        fab = row[0]
        sales_person_first_name = row[1]
        sales_person_last_name = row[2]
        stone_type_name = row[3]
        stone_color_name = row[4]
        stone_thickness_value = row[5]
        edge_name = row[6]
        templating_schedule_start_date = row[7]
        templating_schedule_due_date = row[8]
        templating_notes = row[9]
        technician_first_name = row[10]
        technician_last_name = row[11]
        business_job = row[12]
        account_name = row[13]
        account_number = row[14]
        account_contact_person = row[15]
        account_email = row[16]
        account_phone = row[17]
        drafter_first_name = row[18]
        drafter_last_name = row[19]
        drafter_assigned_by_first_name = row[20]
        drafter_assigned_by_last_name = row[21]
        
        # Convert to dict and serialize datetime/date/Decimal objects
        fab_dict = {k: v.isoformat() if isinstance(v, (datetime, date)) else (float(v) if isinstance(v, Decimal) else v)
                    for k, v in fab.__dict__.items() if not k.startswith('_')}
        _add_gp(fab_dict)
        
        # Ensure notes is always a list
        if fab_dict.get("notes") and not isinstance(fab_dict["notes"], list):
            fab_dict["notes"] = [fab_dict["notes"]] if fab_dict["notes"] else None
        
        fab_dict["sales_person_name"] = f"{sales_person_first_name} {sales_person_last_name}" if sales_person_first_name else None
        fab_dict["stone_type_name"] = stone_type_name
        fab_dict["stone_color_name"] = stone_color_name
        fab_dict["stone_thickness_value"] = stone_thickness_value
        fab_dict["edge_name"] = edge_name
        
        # Add job details
        if business_job:
            job_dict = {k: v.isoformat() if isinstance(v, (datetime, date)) else (float(v) if isinstance(v, Decimal) else v)
                       for k, v in business_job.__dict__.items() if not k.startswith('_')}
            fab_dict["job_details"] = job_dict
            fab_dict["account_id"] = business_job.account_id
        else:
            fab_dict["job_details"] = None
            fab_dict["account_id"] = None

        # Add account data
        fab_dict["account_name"] = account_name
        fab_dict["account_number"] = account_number
        fab_dict["account_contact_person"] = account_contact_person
        fab_dict["account_email"] = account_email
        fab_dict["account_phone"] = account_phone
        
        # Add templating data
        fab_dict["templating_schedule_start_date"] = templating_schedule_start_date.isoformat() if templating_schedule_start_date else None
        fab_dict["templating_schedule_due_date"] = templating_schedule_due_date.isoformat() if templating_schedule_due_date else None
        fab_dict["templating_notes"] = templating_notes
        fab_dict["technician_name"] = f"{technician_first_name} {technician_last_name}" if technician_first_name else None
        
        # Add drafter information
        fab_dict["drafter_name"] = f"{drafter_first_name} {drafter_last_name}" if drafter_first_name else None
        fab_dict["drafter_assigned_by_name"] = f"{drafter_assigned_by_first_name} {drafter_assigned_by_last_name}" if drafter_assigned_by_first_name else None
        
        # Add effective stage indicator
        fab_dict["effective_stage"] = "final_programming"
        fab_dict["is_from_cut_list"] = fab_dict.get("current_stage") == "cut_list"
        fab_dict["next_stage"] = get_next_stage("final_programming")
        
        fabs.append(fab_dict)
    
    # Fetch fab_notes and stage data for all FABs
    for fab_dict in fabs:
        fab_notes = await get_fab_notes(db, fab_dict["id"])
        fab_dict["fab_notes"] = fab_notes
        
        # Fetch draft data
        draft_data = await get_draft_data(db, fab_dict["id"])
        fab_dict["draft_data"] = draft_data

        # Fetch CNC data
        cnc_data = await get_cnc_data(db, fab_dict["id"])
        fab_dict["cnc_data"] = cnc_data
        
        # Fetch Sales CT data
        sales_ct_data = await get_sales_ct_data(db, fab_dict["id"])
        fab_dict["sales_ct_data"] = sales_ct_data
        
        # Add stage completion status and stage-specific data
        stage_info = await get_stage_completion_data(db, fab_dict["id"], "final_programming")
        fab_dict["is_complete"] = stage_info["is_complete"]
        fab_dict["stage_data"] = stage_info["stage_data"]

    _attach_stage_timer_sessions(fabs, await _batch_load_stage_timer_sessions(db, [f["id"] for f in fabs]))
    
    # Calculate pagination metadata
    page = (skip // limit) + 1 if limit > 0 else 1
    
    response_data = {
        "total": total,
        "page": page,
        "per_page": limit,
        "data": fabs
    }
    
    return success_response(
        response_data,
        f"Found {total} FABs requiring final programming ({len(fabs)} returned)"
    )

@router.get("/stages", response_model=SuccessResponse[List[dict]])
async def get_all_stages(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get all workflow stages with FAB count for each stage"""
    from sqlalchemy import func, and_, or_
    
    # Base stage counts by actual current_stage for non-overridden stages.
    stage_counts_query = (
        select(Fab.current_stage, func.count(Fab.id).label("count"))
        .group_by(Fab.current_stage)
    )

    result = await db.execute(stage_counts_query)
    stage_counts_dict = {row[0]: row[1] for row in result.all()}

    # Keep cut_list/final_programming counts aligned with get_fabs stage filters.
    final_programming_count_result = await db.execute(
        select(func.count(Fab.id)).where(_stage_filter_condition("final_programming"))
    )
    stage_counts_dict["final_programming"] = final_programming_count_result.scalar() or 0

    cut_list_count_result = await db.execute(
        select(func.count(Fab.id)).where(_stage_filter_condition("cut_list"))
    )
    stage_counts_dict["cut_list"] = cut_list_count_result.scalar() or 0

    install_completion_count_result = await db.execute(
        select(func.count(Fab.id)).where(_stage_filter_condition("install_completion"))
    )
    stage_counts_dict["install_completion"] = install_completion_count_result.scalar() or 0
    
    # NEW: slab_smith_request count should mirror /stages/slabsmith/pending
    slabsmith_pending_filters = [
        or_(Fab.current_stage == "sales_ct", Fab.current_stage == "revision"),
        or_(Fab.slab_smith_ag_needed.is_(True), Fab.slab_smith_cust_needed.is_(True)),
        Fab.slabsmith_completed_date.is_(None),
    ]
    slabsmith_count_result = await db.execute(
        select(func.count(Fab.id)).where(*slabsmith_pending_filters)
    )
    slabsmith_pending_count = slabsmith_count_result.scalar() or 0
    
    slabsmith_ids_result = await db.execute(
        select(Fab.id)
        .where(*slabsmith_pending_filters)
        .order_by(Fab.id.desc())
        .limit(10)
    )
    slabsmith_last_10_ids = [row[0] for row in slabsmith_ids_result.all()]

    cnc_widget_filters = [_pending_cnc_widget_filter()]
    cnc_count_result = await db.execute(
        select(func.count(Fab.id)).where(*cnc_widget_filters)
    )
    cnc_widget_count = cnc_count_result.scalar() or 0

    cnc_ids_result = await db.execute(
        select(Fab.id)
        .where(*cnc_widget_filters)
        .order_by(Fab.id.desc())
        .limit(10)
    )
    cnc_last_10_ids = [row[0] for row in cnc_ids_result.all()]

    # Keep cost_of_stone count aligned with /fabs/cost-of-stone queue behavior.
    cost_of_stone_queue_filters = [
        or_(
            Fab.sct_completed.is_(True),
            Fab.sct_needed.is_(False),
        ),
        or_(
            Fab.cost_of_stone.is_(None),
            func.trim(sa.cast(Fab.cost_of_stone, sa.String)) == "",
        ),
        or_(
            Fab.fab_type.is_(None),
            func.upper(sa.func.trim(Fab.fab_type)).notin_(["RESURFACE", "PUNCHOUT-AG", "PUNCHOUT-BILLABLE"]),
        ),
    ]
    cost_of_stone_count_result = await db.execute(
        select(func.count(Fab.id)).where(*cost_of_stone_queue_filters)
    )
    cost_of_stone_queue_count = cost_of_stone_count_result.scalar() or 0

    cost_of_stone_ids_result = await db.execute(
        select(Fab.id)
        .where(*cost_of_stone_queue_filters)
        .order_by(Fab.sct_completed_date.asc().nulls_last(), Fab.id.desc())
        .limit(10)
    )
    cost_of_stone_last_10_ids = [row[0] for row in cost_of_stone_ids_result.all()]

    # Keep install_scheduling count aligned with the install-to-schedule widget
    # list behavior from /fabs/shop-est-completion when scoped to this stage.
    shop_est_or_install_filter = _pending_install_scheduling_widget_filter()

    install_scheduling_count_result = await db.execute(
        select(func.count(Fab.id)).where(
            Fab.status_id.in_([0, 1]),
            shop_est_or_install_filter,
        )
    )
    install_scheduling_count = install_scheduling_count_result.scalar() or 0

    install_scheduling_ids_result = await db.execute(
        select(Fab.id)
        .where(
            Fab.status_id.in_([0, 1]),
            shop_est_or_install_filter,
        )
        .order_by(Fab.id.desc())
        .limit(10)
    )
    install_scheduling_last_10_ids = [row[0] for row in install_scheduling_ids_result.all()]
    
    # Build response with all defined stages
    stages_data = []
    for idx, stage_name in enumerate(FAB_STAGES):
        fab_count = stage_counts_dict.get(stage_name, 0)
        
        # Build query for FAB IDs with same logic
        if stage_name == "final_programming":
            # For final_programming: include both actual final_programming FABs 
            # AND cut_list FABs that meet the criteria
            fab_ids_query = select(Fab.id).where(
                _stage_filter_condition(stage_name)
            ).order_by(Fab.id.desc()).limit(10)
        elif stage_name == "cut_list":
            # For cut_list: EXCLUDE FABs that should be counted as final_programming
            fab_ids_query = select(Fab.id).where(
                _stage_filter_condition(stage_name)
            ).order_by(Fab.id.desc()).limit(10)
        elif stage_name == "install_completion":
            # Keep install_completion IDs aligned with /fabs?current_stage=install_completion.
            fab_ids_query = select(Fab.id).where(
                _stage_filter_condition(stage_name)
            ).order_by(Fab.id.desc()).limit(10)
        elif stage_name == "slab_smith_request":
            fab_count = slabsmith_pending_count
            fab_ids = slabsmith_last_10_ids
            stages_data.append({
                "stage_name": stage_name,
                "stage_order": idx + 1,
                "fab_count": fab_count,
                "last_10_fab_ids": fab_ids,
                "next_stage": get_next_stage(stage_name)
            })
            continue
        elif stage_name == "install_scheduling":
            fab_count = install_scheduling_count
            fab_ids = install_scheduling_last_10_ids
            stages_data.append({
                "stage_name": stage_name,
                "stage_order": idx + 1,
                "fab_count": fab_count,
                "last_10_fab_ids": fab_ids,
                "next_stage": get_next_stage(stage_name)
            })
            continue
        elif stage_name == "cnc":
            fab_count = cnc_widget_count
            fab_ids = cnc_last_10_ids
            stages_data.append({
                "stage_name": stage_name,
                "stage_order": idx + 1,
                "fab_count": fab_count,
                "last_10_fab_ids": fab_ids,
                "next_stage": get_next_stage(stage_name)
            })
            continue
        elif stage_name == "cost_of_stone":
            fab_count = cost_of_stone_queue_count
            fab_ids = cost_of_stone_last_10_ids
            stages_data.append({
                "stage_name": stage_name,
                "stage_order": idx + 1,
                "fab_count": fab_count,
                "last_10_fab_ids": fab_ids,
                "next_stage": get_next_stage(stage_name)
            })
            continue
        else:
            # Normal query for other stages
            fab_ids_query = select(Fab.id).where(Fab.current_stage == stage_name).order_by(Fab.id.desc()).limit(10)
        
        fab_ids_result = await db.execute(fab_ids_query)
        fab_ids = [row[0] for row in fab_ids_result.all()]
        
        stages_data.append({
            "stage_name": stage_name,
            "stage_order": idx + 1,
            "fab_count": fab_count,
            "last_10_fab_ids": fab_ids,
            "next_stage": get_next_stage(stage_name)
        })
    
    # Also check for FABs in stages not in FAB_STAGES list
    all_stages_query = select(
        Fab.current_stage,
        func.count(Fab.id).label('count')
    ).where(
        and_(
            Fab.current_stage.notin_(FAB_STAGES),
            # Exclude cut_list FABs that should be in final_programming
            or_(
                Fab.current_stage != "cut_list",
                and_(
                    Fab.current_stage == "cut_list",
                    or_(
                        Fab.shop_date_schedule.is_(None),
                        Fab.final_programming_complete == True
                    )
                )
            )
        )
    ).group_by(Fab.current_stage)
    
    other_result = await db.execute(all_stages_query)
    other_stages = other_result.all()
    
    for stage_name, count in other_stages:
        if stage_name:  # Skip NULL stages
            # Get last 10 FAB IDs for this stage (most recent)
            fab_ids_query = select(Fab.id).where(Fab.current_stage == stage_name).order_by(Fab.id.desc()).limit(10)
            fab_ids_result = await db.execute(fab_ids_query)
            fab_ids = [row[0] for row in fab_ids_result.all()]
            
            stages_data.append({
                "stage_name": stage_name,
                "stage_order": None,  # Not in predefined list
                "fab_count": count,
                "last_10_fab_ids": fab_ids,
                "next_stage": get_next_stage(stage_name)
            })
    
    total_fabs = sum(stage['fab_count'] for stage in stages_data)
    
    return success_response(
        stages_data,
        f"Found {len(stages_data)} stages with {total_fabs} total FABs"
    )


@router.patch("/fabs/{fab_id}/hold")
async def toggle_fab_hold(
    fab_id: int,
    on_hold: bool = Query(..., description="Set fab on hold (true) or release it (false)"),
    reason: Optional[str] = Query(
        None, max_length=fab_hold.MAX_REASON_LENGTH, description="Why (optional; or send it in the body)"
    ),
    payload: Optional[FabHoldRequest] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Toggle FAB hold status using valid status.value_id values.

    Each hold and release is recorded with the user, their department and role,
    the time and the optional reason (see ``service/fab_hold.py``).
    """
    logger.info(
        "[FAB HOLD] Request received fab_id=%s on_hold=%s user_id=%s",
        fab_id,
        on_hold,
        getattr(current_user, "id", None),
    )

    fab_result = await db.execute(
        select(Fab).where(Fab.id == fab_id)
    )
    fab = fab_result.scalar_one_or_none()
    
    if not fab:
        logger.warning("[FAB HOLD] FAB not found for fab_id=%s", fab_id)
        return error_response("FAB not found", 404)

    logger.info(
        "[FAB HOLD] Current fab state fab_id=%s status_id=%s current_stage=%s next_stage=%s",
        fab.id,
        fab.status_id,
        fab.current_stage,
        fab.next_stage,
    )

    # Resolve status IDs from table and enforce the intended convention:
    # on_hold -> status_id 0, release -> active status id.
    status_result = await db.execute(select(Status.value_id, Status.slug))
    status_rows = status_result.all()

    slug_to_value = {
        (slug or "").strip().lower(): value_id
        for value_id, slug in status_rows
        if value_id is not None
    }
    available_status_ids = [value_id for value_id, _ in status_rows if value_id is not None]

    hold_status_id = 0 if 0 in available_status_ids else None

    # Determine release/active status as a valid status different from hold.
    active_status_id = slug_to_value.get("active")
    if active_status_id == hold_status_id:
        active_status_id = None
    if active_status_id is None:
        active_status_id = next((sid for sid in available_status_ids if sid != hold_status_id), None)

    logger.info(
        "[FAB HOLD] Resolved statuses fab_id=%s status_rows=%s slug_to_value=%s hold_status_id=%s active_status_id=%s",
        fab.id,
        [(value_id, slug) for value_id, slug in status_rows],
        slug_to_value,
        hold_status_id,
        active_status_id,
    )

    if hold_status_id is None:
        logger.error(
            "[FAB HOLD] Hold status missing for fab_id=%s available_status_ids=%s",
            fab.id,
            available_status_ids,
        )
        return error_response("Status value_id=0 (on hold) is not configured. Please seed/update status table.", 500)
    if active_status_id is None:
        logger.error(
            "[FAB HOLD] Active status could not be resolved for fab_id=%s slug_to_value=%s available_status_ids=%s",
            fab.id,
            slug_to_value,
            available_status_ids,
        )
        return error_response("No valid active status is configured for release from hold.", 500)
    
    previous_status_id = fab.status_id
    fab.status_id = hold_status_id if on_hold else active_status_id
    fab.updated_by = current_user.id
    await fab_hold.record_hold_change(
        db, fab, current_user, previous_status_id, hold_status_id,
        reason=(payload.reason if payload else None) or reason, request_path=f"/fabs/{fab_id}/hold",
    )

    logger.info(
        "[FAB HOLD] Updating fab_id=%s from status_id=%s to status_id=%s",
        fab.id,
        previous_status_id,
        fab.status_id,
    )

    try:
        await db.commit()
    except Exception:
        await db.rollback()
        logger.exception(
            "[FAB HOLD] Commit failed fab_id=%s target_status_id=%s on_hold=%s current_user_id=%s",
            fab.id,
            fab.status_id,
            on_hold,
            getattr(current_user, "id", None),
        )
        raise

    logger.info(
        "[FAB HOLD] Update committed fab_id=%s new_status_id=%s on_hold=%s",
        fab.id,
        fab.status_id,
        on_hold,
    )
    
    return success_response(
        {"fab_id": fab_id, "on_hold": on_hold, "status_id": fab.status_id,
         "hold_info": await fab_hold.get_hold_info(db, fab_id, fab.status_id)},
        f"FAB {fab_id} {'placed on hold' if on_hold else 'released from hold'}"
    )



@router.patch("/fabs/{fab_id}/stage", response_model=SuccessResponse[FabResponse])
async def update_fab_stage(
    fab_id: int,
    stage_data: FabStageUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Update fab current_stage (admin-only handled in view)"""
    result = await db.execute(select(Fab).where(Fab.id == fab_id))
    fab = result.scalar_one_or_none()
    if not fab:
        return error_response("Fab not found", 404)
    changes = audit.ChangeLog(db, current_user).watch(fab)
    
    await assert_no_running_timers_for_stage_move(db, fab, stage_data.current_stage)
    fab.current_stage = stage_data.current_stage
    fab.next_stage = get_next_stage(
        stage_data.current_stage,
        drafting_needed=fab.drafting_needed,
        slab_smith_ag_needed=fab.slab_smith_ag_needed,
        slab_smith_cust_needed=getattr(fab, "slab_smith_cust_needed", None),
    )
    fab.updated_at = app_now()
    fab.updated_by = current_user.id
    
    await changes.save()
    await db.commit()
    await db.refresh(fab)
    
    return await get_fab(fab_id, db, current_user)
# ============ HELPER FUNCTIONS FOR FAB QUERIES ============

async def _apply_templating_filters(
    db: AsyncSession,
    templater_id: Optional[int],
    schedule_start_date: Optional[date],
    schedule_due_date: Optional[date],
    schedule_status: Optional[str],
    date_filter: Optional[str]
) -> Optional[List[int]]:
    """
    Apply templating-related filters and return matching FAB IDs.
    Returns None if no templating filters applied, or a list of FAB IDs.
    """
    if not any([schedule_start_date, schedule_due_date, date_filter, schedule_status, templater_id is not None]):
        return None
    
    templating_query = select(Templating.fab_id).distinct()
    
    # Apply templater_id filter
    if templater_id is not None:
        if templater_id == 0:
            templating_result = await db.execute(select(Templating.fab_id).distinct())
            fabs_with_templating = [row[0] for row in templating_result.all()]
            if fabs_with_templating:
                templating_query = select(Fab.id).where(~Fab.id.in_(fabs_with_templating))
            else:
                templating_query = select(Fab.id)
        else:
            templating_query = templating_query.where(Templating.technician_id == templater_id)
    
    # Apply date range filters
    if schedule_start_date is not None:
        templating_query = templating_query.where(sa.cast(Templating.schedule_start_date, sa.Date) >= schedule_start_date)
    if schedule_due_date is not None:
        templating_query = templating_query.where(sa.cast(Templating.schedule_due_date, sa.Date) <= schedule_due_date)
    
    # Apply schedule status filter
    if schedule_status == "scheduled":
        templating_query = templating_query.where(Templating.schedule_start_date.isnot(None))
    
    # Apply predefined date filters
    if date_filter:
        templating_query = _apply_date_filter(templating_query, date_filter)
    
    # Execute query
    if schedule_status != "unscheduled":
        result = await db.execute(templating_query)
        fab_ids = [row[0] for row in result.all()]
        return fab_ids if fab_ids else []
    else:
        # For unscheduled
        unscheduled_query = select(Fab.id).where(
            or_(
                ~Fab.id.in_(select(Templating.fab_id)),
                Fab.id.in_(select(Templating.fab_id).where(Templating.schedule_start_date.is_(None)))
            )
        )
        result = await db.execute(unscheduled_query)
        fab_ids = [row[0] for row in result.all()]
        return fab_ids if fab_ids else []


def _apply_date_filter(query, date_filter: str):
    """Apply predefined date filters to a query (by the calendar day the templating is scheduled)."""
    today = app_today()
    scheduled_day = sa.cast(Templating.schedule_start_date, sa.Date)
    
    if date_filter == "today":
        return query.where(scheduled_day == today)
    elif date_filter == "this_week":
        start = today - timedelta(days=today.weekday())
        end = start + timedelta(days=6)
        return query.where(scheduled_day.between(start, end))
    elif date_filter == "last_week":
        # Start from last Monday
        start = today - timedelta(days=today.weekday() + 7)
        end = start + timedelta(days=6)
        return query.where(scheduled_day.between(start, end))
    elif date_filter == "this_month":
        start = today.replace(day=1)
        end = (start + timedelta(days=32)).replace(day=1) - timedelta(days=1)
        return query.where(scheduled_day.between(start, end))
    elif date_filter == "last_month":
        first = today.replace(day=1)
        last_month_end = first - timedelta(days=1)
        last_month_start = last_month_end.replace(day=1)
        return query.where(scheduled_day.between(last_month_start, last_month_end))
    elif date_filter == "next_week":
        # Next Monday
        start = today + timedelta(days=(7 - today.weekday()))
        end = start + timedelta(days=6)
        return query.where(scheduled_day.between(start, end))
    elif date_filter == "next_month":
        first_next = (today.replace(day=1) + timedelta(days=32)).replace(day=1)
        last_next = (first_next + timedelta(days=32)).replace(day=1) - timedelta(days=1)
        return query.where(scheduled_day.between(first_next, last_next))
    
    return query


def _fab_list_detail_select(latest_templating) -> select:
    """FAB list columns and detail joins, without any filters."""
    from sqlalchemy.orm import aliased
    
    TechnicianUser = aliased(User)
    DrafterUser = aliased(User)
    DrafterAssignedByUser = aliased(User)
    
    query = select(
        Fab,
        User.first_name.label("sales_person_first_name"),
        User.last_name.label("sales_person_last_name"),
        StoneType.name.label("stone_type_name"),
        StoneColor.name.label("stone_color_name"),
        StoneThickness.thickness.label("stone_thickness_value"),
        Edge.name.label("edge_name"),
        latest_templating.c.schedule_start_date.label("templating_schedule_start_date"),
        latest_templating.c.schedule_due_date.label("templating_schedule_due_date"),
        latest_templating.c.notes.label("templating_notes"),
        latest_templating.c.actual_end_date.label("templating_actual_end_date"),
        TechnicianUser.first_name.label("technician_first_name"),
        TechnicianUser.last_name.label("technician_last_name"),
        BusinessJob,
        Account.name.label("account_name"),
        Account.account_number.label("account_number"),
        Account.contact_person.label("account_contact_person"),
        Account.email.label("account_email"),
        Account.phone.label("account_phone"),
        DrafterUser.first_name.label("drafter_first_name"),
        DrafterUser.last_name.label("drafter_last_name"),
        DrafterAssignedByUser.first_name.label("drafter_assigned_by_first_name"),
        DrafterAssignedByUser.last_name.label("drafter_assigned_by_last_name")
    ).select_from(Fab)
    
    # Apply all joins
    query = query.join(BusinessJob, Fab.job_id == BusinessJob.id, isouter=True)
    query = query.join(Account, BusinessJob.account_id == Account.id, isouter=True)
    query = query.join(User, Fab.sales_person_id == User.id, isouter=True)
    query = query.join(StoneType, Fab.stone_type_id == StoneType.id, isouter=True)
    query = query.join(StoneColor, Fab.stone_color_id == StoneColor.id, isouter=True)
    query = query.join(StoneThickness, Fab.stone_thickness_id == StoneThickness.id, isouter=True)
    query = query.join(Edge, Fab.edge_id == Edge.id, isouter=True)
    query = query.outerjoin(latest_templating, sa.literal(True))
    query = query.join(TechnicianUser, latest_templating.c.technician_id == TechnicianUser.id, isouter=True)
    query = query.join(DrafterUser, Fab.drafter_id == DrafterUser.id, isouter=True)
    query = query.join(DrafterAssignedByUser, Fab.drafter_assigned_by == DrafterAssignedByUser.id, isouter=True)

    return query


def _build_fab_list_query(
    job_id: Optional[int],
    fab_type: Optional[str],
    sales_person_id: Optional[int],
    status_id: Optional[int],
    current_stage: Optional[str],
    next_stage: Optional[str],
    search: Optional[str],
    templating_fab_ids: Optional[List[int]],
    latest_templating,
    shop_date_start: Optional[date] = None,
    shop_date_end: Optional[date] = None,
    template_completed_start: Optional[date] = None,
    template_completed_end: Optional[date] = None,
    predraft_completed_start: Optional[date] = None,
    predraft_completed_end: Optional[date] = None,
    draft_completed_start: Optional[date] = None,
    draft_completed_end: Optional[date] = None,
    sct_completed_start: Optional[date] = None,
    sct_completed_end: Optional[date] = None,
    date_filter: Optional[str] = None,
    drafter_id: Optional[int] = None,
    plan_view: Optional[str] = None,
) -> select:
    """Build the main FAB list query with all joins."""
    query = _fab_list_detail_select(latest_templating)
    
    # Apply basic filters
    if job_id is not None:
        query = query.where(Fab.job_id == job_id)
    if fab_type:
        query = query.where(Fab.fab_type.ilike(f"%{fab_type}%"))
    if sales_person_id is not None:
        query = query.where(Fab.sales_person_id == sales_person_id)
    if drafter_id is not None:
        query = query.where(_drafter_condition(drafter_id))
    if status_id is not None:
        query = query.where(Fab.status_id == status_id)
    if current_stage:
        query = query.where(_stage_filter_condition(current_stage, plan_view))
    if next_stage:
        query = query.where(Fab.next_stage == next_stage)
    

    if search:
        search_term = f"%{search}%"
        query = query.where(
            or_(
                sa.cast(Fab.id, sa.String).ilike(search_term),
                BusinessJob.name.ilike(search_term),
                BusinessJob.job_number.ilike(search_term)
            )
        )


    # Apply stage-specific date filtering
    if current_stage:
        if current_stage == "templating":
            # Apply date filter to latest_templating.c.schedule_start_date
            query = _apply_stage_specific_date_filter(
                query, current_stage, date_filter, shop_date_start, shop_date_end, latest_templating
            )
            # Also filter by templating_fab_ids if present
            if templating_fab_ids is not None:
                query = query.where(Fab.id.in_(templating_fab_ids))
            return query
        elif current_stage == "pre_draft_review":
            date_start, date_end = template_completed_start, template_completed_end
        elif current_stage == "drafting":
            date_start, date_end = predraft_completed_start, predraft_completed_end
        elif current_stage == "sales_ct":
            date_start, date_end = draft_completed_start, draft_completed_end
        elif current_stage == "revision":
            date_start, date_end = sct_completed_start, sct_completed_end
        elif current_stage == "cut_list":
            date_start, date_end = shop_date_start, shop_date_end
        else:
            date_start, date_end = None, None
        
        # Apply the stage-specific date filter
        query = _apply_stage_specific_date_filter(
            query, current_stage, date_filter, date_start, date_end, latest_templating
        )
    else:
        # If no stage specified, apply all date filters generically
        if shop_date_start:
            query = query.where(Fab.shop_date_schedule >= shop_date_start)
        if shop_date_end:
            query = query.where(Fab.shop_date_schedule <= shop_date_end)
        if template_completed_start:
            query = query.where(Fab.template_completed_date >= template_completed_start)
        if template_completed_end:
            query = query.where(Fab.template_completed_date <= template_completed_end)
        if predraft_completed_start:
            query = query.where(Fab.predraft_completed_date >= predraft_completed_start)
        if predraft_completed_end:
            query = query.where(Fab.predraft_completed_date <= predraft_completed_end)
        if draft_completed_start:
            query = query.where(Fab.draft_completed_date >= draft_completed_start)
        if draft_completed_end:
            query = query.where(Fab.draft_completed_date <= draft_completed_end)
        if sct_completed_start:
            query = query.where(Fab.sct_completed_date >= sct_completed_start)
        if sct_completed_end:
            query = query.where(Fab.sct_completed_date <= sct_completed_end)
    
    
    if templating_fab_ids is not None:
        query = query.where(Fab.id.in_(templating_fab_ids))
    
    return query


def _apply_stage_specific_date_filter(
    query,
    current_stage: Optional[str],
    date_filter: Optional[str],
    date_start: Optional[date],
    date_end: Optional[date],
    latest_templating=None
) -> select:
    """
    Apply stage-specific date filtering based on the stage's primary date field.
    Supports both predefined filters (today, this_week, etc.) and custom date ranges.
    """
    if not current_stage:
        return query

    # Determine which date field to filter on based on stage
    date_field = None
    use_install_scheduling_date = False

    if current_stage == "templating":
        if latest_templating is not None:
            date_field = latest_templating.c.schedule_start_date
        else:
            return query
    elif current_stage == "pre_draft_review":
        date_field = Fab.template_completed_date
    elif current_stage == "drafting":
        date_field = Fab.predraft_completed_date
    elif current_stage == "sales_ct":
        date_field = Fab.draft_completed_date
    elif current_stage == "revision":
        date_field = Fab.sct_completed_date
    elif current_stage == "cut_list":
        date_field = Fab.shop_date_schedule
    elif current_stage == "install_completion":
        use_install_scheduling_date = True
        date_field = InstallScheduling.scheduled_install_date
    else:
        return query

    date_field_cast = sa.cast(date_field, sa.Date)
    predefined_applied = False

    def _apply_install_completion_date_condition(condition):
        return query.where(
            select(InstallScheduling.id)
            .where(
                InstallScheduling.fab_id == Fab.id,
                InstallScheduling.scheduled_install_date.isnot(None),
                condition,
            )
            .exists()
        )

    # Apply predefined date filter if provided
    if date_filter and date_field is not None:
        normalized_filter = date_filter.strip().lower()
        today = app_today()

        if normalized_filter == "today":
            if use_install_scheduling_date:
                query = _apply_install_completion_date_condition(date_field_cast == today)
            else:
                query = query.where(date_field_cast == today)
            predefined_applied = True
        elif normalized_filter == "next_day":
            next_day = today + timedelta(days=1)
            if use_install_scheduling_date:
                query = _apply_install_completion_date_condition(date_field_cast == next_day)
            else:
                query = query.where(date_field_cast == next_day)
            predefined_applied = True
        elif normalized_filter == "previous_job":
            previous_day = today - timedelta(days=1)
            if use_install_scheduling_date:
                query = _apply_install_completion_date_condition(date_field_cast <= previous_day)
            else:
                query = query.where(date_field_cast <= previous_day)
            predefined_applied = True
        elif normalized_filter == "this_week":
            start = today - timedelta(days=today.weekday())
            end = start + timedelta(days=6)
            if use_install_scheduling_date:
                query = _apply_install_completion_date_condition(date_field_cast.between(start, end))
            else:
                query = query.where(date_field_cast.between(start, end))
            predefined_applied = True
        elif normalized_filter == "last_week":
            start = today - timedelta(days=today.weekday() + 7)
            end = start + timedelta(days=6)
            if use_install_scheduling_date:
                query = _apply_install_completion_date_condition(date_field_cast.between(start, end))
            else:
                query = query.where(date_field_cast.between(start, end))
            predefined_applied = True
        elif normalized_filter == "this_month":
            start = today.replace(day=1)
            end = (start + timedelta(days=32)).replace(day=1) - timedelta(days=1)
            if use_install_scheduling_date:
                query = _apply_install_completion_date_condition(date_field_cast.between(start, end))
            else:
                query = query.where(date_field_cast.between(start, end))
            predefined_applied = True
        elif normalized_filter == "last_month":
            first = today.replace(day=1)
            last_month_end = first - timedelta(days=1)
            last_month_start = last_month_end.replace(day=1)
            if use_install_scheduling_date:
                query = _apply_install_completion_date_condition(
                    date_field_cast.between(last_month_start, last_month_end)
                )
            else:
                query = query.where(date_field_cast.between(last_month_start, last_month_end))
            predefined_applied = True
        elif normalized_filter == "next_week":
            start = today + timedelta(days=(7 - today.weekday()))
            end = start + timedelta(days=6)
            if use_install_scheduling_date:
                query = _apply_install_completion_date_condition(date_field_cast.between(start, end))
            else:
                query = query.where(date_field_cast.between(start, end))
            predefined_applied = True
        elif normalized_filter == "next_month":
            first_next = (today.replace(day=1) + timedelta(days=32)).replace(day=1)
            last_next = (first_next + timedelta(days=32)).replace(day=1) - timedelta(days=1)
            if use_install_scheduling_date:
                query = _apply_install_completion_date_condition(date_field_cast.between(first_next, last_next))
            else:
                query = query.where(date_field_cast.between(first_next, last_next))
            predefined_applied = True

    # Apply custom date range when no predefined filter is applied, including date_filter=custom.
    if date_field is not None and not predefined_applied:
        if date_start:
            if use_install_scheduling_date:
                query = _apply_install_completion_date_condition(date_field_cast >= date_start)
            else:
                query = query.where(date_field_cast >= date_start)
        if date_end:
            if use_install_scheduling_date:
                query = _apply_install_completion_date_condition(date_field_cast <= date_end)
            else:
                query = query.where(date_field_cast <= date_end)

    return query


def _apply_date_field_filter(
    query,
    date_field,
    date_filter: Optional[str],
    date_start: Optional[date],
    date_end: Optional[date],
):
    """Apply predefined date filters or a custom date range to a specific date field."""
    if date_field is None:
        return query

    date_field_cast = sa.cast(date_field, sa.Date)
    predefined_applied = False

    if date_filter:
        normalized_filter = date_filter.strip().lower()
        today = app_today()

        if normalized_filter == "today":
            query = query.where(date_field_cast == today)
            predefined_applied = True
        elif normalized_filter == "this_week":
            start = today - timedelta(days=today.weekday())
            end = start + timedelta(days=6)
            query = query.where(date_field_cast.between(start, end))
            predefined_applied = True
        elif normalized_filter == "last_week":
            start = today - timedelta(days=today.weekday() + 7)
            end = start + timedelta(days=6)
            query = query.where(date_field_cast.between(start, end))
            predefined_applied = True
        elif normalized_filter == "this_month":
            start = today.replace(day=1)
            end = (start + timedelta(days=32)).replace(day=1) - timedelta(days=1)
            query = query.where(date_field_cast.between(start, end))
            predefined_applied = True
        elif normalized_filter == "last_month":
            first = today.replace(day=1)
            last_month_end = first - timedelta(days=1)
            last_month_start = last_month_end.replace(day=1)
            query = query.where(date_field_cast.between(last_month_start, last_month_end))
            predefined_applied = True
        elif normalized_filter == "next_week":
            start = today + timedelta(days=(7 - today.weekday()))
            end = start + timedelta(days=6)
            query = query.where(date_field_cast.between(start, end))
            predefined_applied = True
        elif normalized_filter == "next_month":
            first_next = (today.replace(day=1) + timedelta(days=32)).replace(day=1)
            last_next = (first_next + timedelta(days=32)).replace(day=1) - timedelta(days=1)
            query = query.where(date_field_cast.between(first_next, last_next))
            predefined_applied = True

    if not predefined_applied:
        if date_start:
            query = query.where(date_field_cast >= date_start)
        if date_end:
            query = query.where(date_field_cast <= date_end)

    return query


def _latest_install_scheduled_date_expr():
    """Return latest install scheduled date per FAB for consistent ordering."""
    return (
        select(InstallScheduling.scheduled_install_date)
        .where(InstallScheduling.fab_id == Fab.id)
        .order_by(InstallScheduling.id.desc())
        .limit(1)
        .scalar_subquery()
    )

def _first_cut_plan_date_expr():
    """Scheduled start of the FAB's first cut plan (SHOP CUT DATE SCHEDULED on Shop Planning).

    The same pick as fab_list_export.first_cut_plan: lowest sequence, then earliest start, then id.
    """
    return (
        select(ShopCutPlan.scheduled_start_date)
        .where(ShopCutPlan.fab_id == Fab.id, ShopCutPlan.planning_section_id.in_(SHOP_CUT_SECTION_IDS))
        .order_by(
            ShopCutPlan.sequence.asc().nulls_last(),
            ShopCutPlan.scheduled_start_date.asc().nulls_last(),
            ShopCutPlan.id.asc(),
        )
        .limit(1)
        .scalar_subquery()
    )


def _latest_install_end_date_expr():
    """End date of the FAB's latest install schedule (the INSTALL DATE Job Status shows)."""
    return (
        select(InstallScheduling.scheduled_end_date)
        .where(InstallScheduling.fab_id == Fab.id)
        .order_by(InstallScheduling.id.desc())
        .limit(1)
        .scalar_subquery()
    )


def _install_end_date_conditions(start: Optional[date], end: Optional[date]) -> list:
    """Filters on the scheduled install end date; FABs with no install schedule never match."""
    conditions = []
    if start or end:
        install_end = sa.cast(_latest_install_end_date_expr(), sa.Date)
        if start:
            conditions.append(install_end >= start)
        if end:
            conditions.append(install_end <= end)
    return conditions


def _shop_est_date_conditions(start: Optional[date], end: Optional[date]) -> list:
    """Filters on the shop's estimated completion date; FABs without one never match."""
    conditions = []
    if start:
        conditions.append(sa.cast(Fab.shop_est_completion_date, sa.Date) >= start)
    if end:
        conditions.append(sa.cast(Fab.shop_est_completion_date, sa.Date) <= end)
    return conditions


def _sct_submitted_date_expr():
    """When the FAB last reached SCT: its draft, or a later completed revision."""
    revision_submitted = (
        select(func.max(Revision.actual_end_date))
        .where(Revision.fab_id == Fab.id, Revision.is_completed.is_(True))
        .correlate(Fab)
        .scalar_subquery()
    )
    # greatest() ignores NULLs, so a FAB with no revision keeps its draft date.
    return func.greatest(Fab.draft_completed_date, revision_submitted)


def _revision_requested_date_expr():
    """When the current revision was requested: the latest revisions row, else the send-to-drafting stamp."""
    latest_request = (
        select(func.max(Revision.created_at))
        .where(Revision.fab_id == Fab.id)
        .correlate(Fab)
        .scalar_subquery()
    )
    # send-to-drafting writes the request time into revision_completed_date (despite the name).
    return func.coalesce(latest_request, Fab.revision_completed_date)


SORT_ORDERS = {
    "fab_id_desc": (Fab.id.desc(),),
    # job_number is text; length first keeps numeric job numbers in numeric order.
    "job_number_desc": (
        func.length(BusinessJob.job_number).desc().nullslast(),
        BusinessJob.job_number.desc().nullslast(),
        Fab.id.desc(),
    ),
    # View All Fabs' ON HOLD column: on-hold FABs (status_id 0) grouped first or last
    # across every page, newest FAB first within each group.
    "on_hold_first": (sa.case((Fab.status_id == 0, 0), else_=1), Fab.id.desc()),
    "on_hold_last": (sa.case((Fab.status_id == 0, 1), else_=0), Fab.id.desc()),
}


# Columns the FAB lists can be sorted by (sort_by=<key>&sort_dir=asc|desc). The sort runs
# over every FAB matching the filters, so the order holds across all pages.
FAB_SORT_COLUMNS = {
    "fab_id": SortColumn(Fab.id),
    "fab_type": SortColumn(func.lower(Fab.fab_type)),
    # job_number is text; length first keeps numeric job numbers in numeric order.
    "job_no": SortColumn(func.length(BusinessJob.job_number), BusinessJob.job_number, joins=("job",)),
    "job_name": SortColumn(func.lower(BusinessJob.name), joins=("job",)),
    "acct_name": SortColumn(func.lower(Account.name), joins=("job", "account")),
    "sales_person_name": SortColumn(
        func.lower(User.first_name), func.lower(User.last_name), joins=("sales_person",)
    ),
    "total_sq_ft": SortColumn(Fab.total_sqft),
    "no_of_pieces": SortColumn(Fab.no_of_pieces),
    "revenue": SortColumn(Fab.revenue),
    # Drafting shows the job's project value under REVENUE.
    "job_project_value": SortColumn(BusinessJob.project_value, joins=("job",)),
    "current_stage": SortColumn(Fab.current_stage),
    # Ascending lists active FABs first, as the ON HOLD column does on screen.
    "on_hold": SortColumn(sa.case((Fab.status_id == 0, 1), else_=0)),
    "install_date": SortColumn(_latest_install_scheduled_date_expr()),
    "install_end_date": SortColumn(_latest_install_end_date_expr()),
    "cost_of_stone": SortColumn(Fab.cost_of_stone),
    "revised": SortColumn(Fab.revised),
    "slabsmith_completed_date": SortColumn(Fab.slabsmith_completed_date),
    "created_at": SortColumn(Fab.created_at),
    "updated_at": SortColumn(Fab.updated_at),
    "template_completed_date": SortColumn(Fab.template_completed_date),
    "predraft_completed_date": SortColumn(Fab.predraft_completed_date),
    "draft_completed_date": SortColumn(Fab.draft_completed_date),
    "sct_completed_date": SortColumn(Fab.sct_completed_date),
    "shop_date_schedule": SortColumn(Fab.shop_date_schedule),
    "final_programming_completed_date": SortColumn(Fab.final_programming_completed_date),
    "shop_est_completion_date": SortColumn(Fab.shop_est_completion_date),
    # Gross profit as the list shows it (see _add_gp): revenue less cost of stone, or the stored value.
    "gp": SortColumn(sa.case(
        (sa.and_(Fab.revenue.is_(None), Fab.cost_of_stone.is_(None)), Fab.gp),
        else_=func.coalesce(Fab.revenue, 0) - func.coalesce(Fab.cost_of_stone, 0),
    )),
    # Cut List measurements: a FAB without one shows as 0, so it sorts as 0.
    **{
        name: SortColumn(func.coalesce(getattr(Fab, name), 0))
        for name in ("wj_linft", "wj_miter_lnft", "edging_linft", "cnc_linft", "miter_linft",
                     "saw_cut_lnft", "saw_miter_lnft")
    },
    # Shop Planning: TOTAL CUT LN FT (see _add_total_cut_lnft) and the first cut plan's date.
    "total_cut_lnft": SortColumn(func.coalesce(Fab.saw_cut_lnft, 0) + func.coalesce(Fab.wj_linft, 0)),
    "shop_cut_date": SortColumn(_first_cut_plan_date_expr()),
    # Shop tables show a FAB without a piece count as 0.
    "pieces": SortColumn(func.coalesce(Fab.no_of_pieces, 0)),
}


def _fab_list_order_by(sort_by: Optional[str], sort_dir: Optional[str], latest_templating):
    """(ORDER BY clauses, joins they need) for a sort_by column.

    (None, ()) when there is no sort_by or it is one of the fixed SORT_ORDERS, which are
    applied as before. An unknown column or direction is refused with 400.
    """
    if not sort_by or sort_by in SORT_ORDERS:
        return None, ()
    columns = {
        **FAB_SORT_COLUMNS,
        "template_schedule": SortColumn(latest_templating.c.schedule_start_date, joins=("templating",)),
    }
    # Fixed orders are listed too so the error names everything sort_by accepts.
    order_by = order_by_for({**dict.fromkeys(SORT_ORDERS), **columns}, sort_by, sort_dir, Fab.id)
    return order_by, columns[sort_by].joins


def _fab_list_group_order(group_by: Optional[str], sort_by: Optional[str], sort_dir: Optional[str]) -> tuple:
    """The ORDER BY that keeps each day's FABs together (``group_by``); it goes before the sort."""
    if not group_by:
        return ()
    if group_by != "shop_est_completion_date":
        raise HTTPException(status_code=400, detail="group_by must be 'shop_est_completion_date'")
    day = sa.cast(Fab.shop_est_completion_date, sa.Date)
    latest_day_first = sort_by == group_by and sort_direction(sort_dir) == "desc"
    return ((day.desc() if latest_day_first else day.asc()).nulls_last(),)


def _fab_list_ids_query(
    query, skip: int, limit: Optional[int], current_stage: Optional[str], latest_templating,
    needs_job_search: bool = False, needs_account_search: bool = False,
    sort_by: Optional[str] = None, order_by: Optional[list] = None, sort_joins=(), group_order=(),
):
    """IDs of the FABs matching the list filters, in list order; ``limit=None`` returns them all."""
    page_query = select(Fab.id).select_from(Fab)
    if group_order:
        page_query = page_query.order_by(*group_order)
    if needs_job_search or needs_account_search or sort_by == "job_number_desc" or "job" in sort_joins:
        page_query = page_query.outerjoin(BusinessJob, Fab.job_id == BusinessJob.id)
    if needs_account_search or "account" in sort_joins:
        page_query = page_query.outerjoin(Account, BusinessJob.account_id == Account.id)
    if "sales_person" in sort_joins:
        page_query = page_query.outerjoin(User, Fab.sales_person_id == User.id)
    if current_stage == "templating" or "templating" in sort_joins:
        page_query = page_query.outerjoin(latest_templating, sa.literal(True))
    if query.whereclause is not None:
        page_query = page_query.where(query.whereclause)
    if order_by:
        # A column the user sorted by: applies to every matching FAB, not just one page.
        page_query = page_query.order_by(*order_by)
        return page_query if limit is None else page_query.offset(skip).limit(limit)
    if sort_by in SORT_ORDERS:
        # Page-level overrides (View All Fabs, Job Status) ignore the stage ordering.
        page_query = page_query.order_by(*SORT_ORDERS[sort_by])
        return page_query if limit is None else page_query.offset(skip).limit(limit)
    return _apply_pagination_and_ordering(
        page_query, skip, limit, current_stage, latest_templating,
    ).order_by(Fab.id.asc())


def _paginate_fab_list_query(
    query, skip: int, limit: int, current_stage: Optional[str], latest_templating,
    needs_job_search: bool = False, needs_account_search: bool = False,
    sort_by: Optional[str] = None, order_by: Optional[list] = None, sort_joins=(), group_order=(),
):
    """Select the requested FAB IDs before joining their detail records."""
    page = _fab_list_ids_query(
        query, skip, limit, current_stage, latest_templating,
        needs_job_search, needs_account_search,
        sort_by=sort_by, order_by=order_by, sort_joins=sort_joins, group_order=group_order,
    ).subquery("fab_page")
    # Re-applying the list filters here made Postgres join every matching FAB before narrowing to the page.
    query = _fab_list_detail_select(latest_templating).where(Fab.id.in_(select(page.c.id)))
    if group_order:
        query = query.order_by(*group_order)
    if order_by:
        return query.order_by(*order_by).limit(limit)
    if sort_by in SORT_ORDERS:
        return query.order_by(*SORT_ORDERS[sort_by]).limit(limit)
    return _apply_pagination_and_ordering(
        query, 0, limit, current_stage, latest_templating,
    ).order_by(Fab.id.asc())


async def _hydrate_fab_list_rows(db: AsyncSession, rows) -> List[dict]:
    """FAB list rows as the dictionaries the list returns, with their related data loaded in batches."""
    fabs = [_convert_fab_row_to_dict(row) for row in rows]
    await _batch_load_fab_related_data(db, fabs)

    fab_ids = [f["id"] for f in fabs]
    plans_map = await get_plans_map_for_fabs(db, fab_ids)
    for f in fabs:
        plans = plans_map.get(f["id"], [])
        f["plans"] = plans
        estimated_completion_date, percentage_completion = _compute_fab_progress_fields(plans)
        f["estimated_completion_date"] = estimated_completion_date
        f["percentage_completion"] = percentage_completion
        f["shop_current_stage"] = _get_shop_current_stage(plans)
        f["needs_shop_est_date"] = _needs_shop_est_date(f, plans)

    resurface_scheduling_map = await _batch_load_resurface_scheduling_responses(db, fab_ids)
    for f in fabs:
        f["resurface_scheduling"] = resurface_scheduling_map.get(f["id"])

    install_scheduling_map = await _batch_load_install_scheduling_responses(db, fab_ids)
    for f in fabs:
        f["install_details"] = install_scheduling_map.get(f["id"])
    return fabs


# ---- Sort and export for the FAB widgets that have their own endpoint (CNC, Install to Schedule) ----


@dataclass(frozen=True)
class _FabWidgetOptions:
    """What a widget request asked for on top of its filters: a sort and/or a CSV export."""
    sort_by: Optional[str]
    order_by: Optional[list]
    export: Optional[str]  # None (JSON), "page" or "all"
    columns: list
    skipped_columns: list
    filename: str


def _fab_widget_options(
    list_key: str, sort_by: Optional[str], sort_dir: Optional[str], export_format: Optional[str],
    scope: Optional[str], columns: Optional[str], headers: Optional[str], latest_templating,
) -> _FabWidgetOptions:
    """Validated sort and export options; 400 for an unknown sort column, direction, format or scope."""
    order_by, _ = _fab_list_order_by(sort_by, sort_dir, latest_templating)
    export = export_mode(export_format, scope)
    export_columns: list = []
    skipped_columns: list = []
    export_set = fab_export_list(list_key)
    if export:
        export_columns, skipped_columns = resolve_export_columns(
            export_set.columns, export_set.default_columns, columns, headers
        )
    return _FabWidgetOptions(sort_by, order_by, export, export_columns, skipped_columns, export_set.filename)


def _page_fab_widget(query, options: _FabWidgetOptions, skip: int, limit: Optional[int], own_order):
    """One page of a widget query (``limit=None``: every row) in the requested sort.

    With no sort the widget's own order applies, through ``own_order(query, skip, limit)``;
    FAB id breaks ties there so pages and the export agree on rows the order leaves equal.
    """
    if options.order_by:
        return query.order_by(*options.order_by).offset(skip).limit(limit)
    if options.sort_by in SORT_ORDERS:
        return query.order_by(*SORT_ORDERS[options.sort_by]).offset(skip).limit(limit)
    return own_order(query, skip, limit).order_by(Fab.id.asc())


async def _export_all_fab_widget(db: AsyncSession, query, options: _FabWidgetOptions, own_order, latest_templating, hydrate):
    """CSV of every FAB the widget query matches, in the order its pages are in."""
    ids_query = _page_fab_widget(query.with_only_columns(Fab.id), options, 0, None, own_order)
    matching = (await db.execute(
        select(func.count()).select_from(ids_query.order_by(None).subquery())
    )).scalar() or 0
    ensure_within_export_limit(matching)
    export_ids = list((await db.execute(ids_query)).scalars().all())
    return csv_response(
        options.filename,
        stream_csv(options.columns, _fab_export_batches(db, export_ids, latest_templating, hydrate)),
        options.skipped_columns,
        row_count=len(export_ids),
    )


def _fab_widget_page_export(options: _FabWidgetOptions, fabs: List[dict]):
    """CSV of the page that was asked for."""
    return csv_response(
        options.filename, stream_csv(options.columns, _one_export_batch(fabs)), options.skipped_columns,
        row_count=len(fabs),
    )


def _empty_fab_widget_export(options: _FabWidgetOptions):
    return csv_response(
        options.filename, stream_csv(options.columns, _no_export_batches()), options.skipped_columns, row_count=0,
    )


async def _hydrate_shop_widget_rows(db: AsyncSession, rows) -> List[dict]:
    """Widget rows as the dictionaries the CNC and Install to Schedule lists return."""
    fabs = [_convert_fab_row_to_dict(row) for row in rows]
    await _batch_load_fab_related_data(db, fabs)

    fab_ids = [f["id"] for f in fabs]
    plans_map = await get_plans_map_for_fabs(db, fab_ids)
    for f in fabs:
        plans = plans_map.get(f["id"], [])
        f["plans"] = plans

        estimated_completion_date, percentage_completion = _compute_fab_progress_fields(plans)
        f["estimated_completion_date"] = estimated_completion_date
        f["percentage_completion"] = percentage_completion
        f["shop_est_completion_date"] = _coalesce_shop_est_completion_date(
            f.get("shop_est_completion_date"),
            plans,
            f.get("shop_est_completion_cleared_at"),
        )
        f["shop_current_stage"] = _get_shop_current_stage(plans)
    return fabs


async def _hydrate_install_to_schedule_rows(db: AsyncSession, rows) -> List[dict]:
    """Install to Schedule rows: the shop widget fields plus each FAB's install details."""
    fabs = await _hydrate_shop_widget_rows(db, rows)
    fab_ids = [f["id"] for f in fabs]

    install_scheduling_map = await _batch_load_install_scheduling_responses(db, fab_ids)
    for f in fabs:
        install_details = install_scheduling_map.get(f["id"])
        if install_details is not None:
            # Ensure JSON-safe payload in this endpoint response.
            f["install_details"] = jsonable_encoder(install_details)
        else:
            # Provide a default object so install_details is never null.
            f["install_details"] = {
                "id": None,
                "fab_id": f["id"],
                "installer_id": None,
                "installer_name": None,
                "extra_crew_1_id": None,
                "extra_crew_1_name": None,
                "extra_crew_2_id": None,
                "extra_crew_2_name": None,
                "extra_crew_3_id": None,
                "extra_crew_3_name": None,
                "scheduled_install_date": None,
                "scheduled_end_date": None,
                "actual_install_date": None,
                "total_sqft": str(f.get("total_sqft")) if f.get("total_sqft") is not None else None,
                "is_completed": False,
                "status_id": f.get("status_id"),
                "created_at": None,
                "updated_at": None,
                "updated_by": None,
            }
    return fabs


async def _no_export_batches():
    for batch in ():
        yield batch


async def _one_export_batch(rows: List[dict]):
    yield rows


async def _fab_export_batches(
    db: AsyncSession, fab_ids: List[int], latest_templating, hydrate=_hydrate_fab_list_rows,
):
    """The FABs to export, a batch at a time and in the order of ``fab_ids``.

    Runs while the file is being sent, on the request's own session so the same
    deleted/archived visibility applies as for the list. ``hydrate`` is the list's own
    row loader, so a cell is built from what that list returns.
    """
    try:
        for start in range(0, len(fab_ids), EXPORT_BATCH_SIZE):
            chunk = fab_ids[start:start + EXPORT_BATCH_SIZE]
            rows = (await db.execute(
                _fab_list_detail_select(latest_templating).where(Fab.id.in_(chunk))
            )).all()
            rows_by_id = {row[0].id: row for row in rows}
            yield await hydrate(db, [rows_by_id[i] for i in chunk if i in rows_by_id])
            # Keep memory flat on long exports: the rows are plain dictionaries by now.
            db.expunge_all()
    finally:
        await db.close()


def _apply_pagination_and_ordering(query, skip: int, limit: int, current_stage: Optional[str], latest_templating):
    """Apply pagination and stage-specific ordering."""
    if current_stage == "templating":
        return query.offset(skip).limit(limit).order_by(
            latest_templating.c.schedule_start_date.asc().nullslast(),
            Fab.updated_at.asc().nullsfirst(),
            Fab.created_at.asc()
        )
    elif current_stage == "pre_draft_review":
        return query.offset(skip).limit(limit).order_by(
            Fab.template_completed_date.asc().nullsfirst(),
            Fab.updated_at.asc().nullsfirst(),
            Fab.created_at.asc()
        )
    elif current_stage == "drafting":
        return query.offset(skip).limit(limit).order_by(
            Fab.predraft_completed_date.asc().nullsfirst(),
            Fab.updated_at.asc().nullsfirst(),
            Fab.created_at.asc()
        )
    elif current_stage == "sales_ct":
        # Oldest submission first; a FAB back from revision queues by its revision date.
        return query.offset(skip).limit(limit).order_by(
            _sct_submitted_date_expr().asc().nullslast(),
            Fab.updated_at.asc().nullsfirst(),
            Fab.created_at.asc()
        )
    elif current_stage == "revision":
        # Oldest revision request first, so the queue follows the order revisions were asked for.
        return query.offset(skip).limit(limit).order_by(
            _revision_requested_date_expr().asc().nullslast(),
            Fab.sct_completed_date.asc().nullslast(),
            Fab.created_at.asc()
        )
    elif current_stage == "cut_list":
        return query.offset(skip).limit(limit).order_by(
            Fab.shop_date_schedule.asc().nullsfirst(),
            Fab.updated_at.asc().nullsfirst(),
            Fab.created_at.asc()
        )
    elif current_stage == "shop":
        # Shop planning: office cut date scheduled, earliest first; unscheduled FABs last.
        return query.offset(skip).limit(limit).order_by(
            Fab.shop_date_schedule.asc().nullslast(),
            Fab.updated_at.asc().nullsfirst(),
            Fab.created_at.asc()
        )
    elif current_stage == "install_completion":
        install_scheduled_date = _latest_install_scheduled_date_expr()
        return query.offset(skip).limit(limit).order_by(
            install_scheduled_date.asc().nullslast(),
            Fab.updated_at.asc().nullsfirst(),
            Fab.created_at.asc()
        )
    else:
        return query.offset(skip).limit(limit).order_by(
            Fab.updated_at.asc().nullsfirst(),
            Fab.created_at.asc()
        )
    

def _convert_fab_row_to_dict(row: tuple) -> dict:
    """Convert a fab query row to a dictionary with all related data."""
    fab = row[0]
    fab_dict = {k: v.isoformat() if isinstance(v, (datetime, date)) else (float(v) if isinstance(v, Decimal) else v)
                for k, v in fab.__dict__.items() if not k.startswith('_')}
    _add_gp(fab_dict)
    
    if fab_dict.get("notes") and not isinstance(fab_dict["notes"], list):
        fab_dict["notes"] = [fab_dict["notes"]] if fab_dict["notes"] else None
    
    # Unpack remaining row data
    sales_person_first_name, sales_person_last_name = row[1], row[2]
    stone_type_name, stone_color_name, stone_thickness_value = row[3], row[4], row[5]
    edge_name = row[6]
    templating_schedule_start_date, templating_schedule_due_date, templating_notes = row[7], row[8], row[9]
    templating_actual_end_date = row[10]
    technician_first_name, technician_last_name = row[11], row[12]
    business_job = row[13]
    account_name, account_number, account_contact_person, account_email, account_phone = row[14:19]
    drafter_first_name, drafter_last_name = row[19], row[20]
    drafter_assigned_by_first_name, drafter_assigned_by_last_name = row[21], row[22]
    
    # Add related data
    fab_dict["sales_person_name"] = f"{sales_person_first_name} {sales_person_last_name}" if sales_person_first_name else None
    fab_dict["stone_type_name"] = stone_type_name
    fab_dict["stone_color_name"] = stone_color_name
    fab_dict["stone_thickness_value"] = stone_thickness_value
    fab_dict["edge_name"] = edge_name
    
    if business_job:
        job_dict = {k: v.isoformat() if isinstance(v, (datetime, date)) else (float(v) if isinstance(v, Decimal) else v)
                   for k, v in business_job.__dict__.items() if not k.startswith('_')}
        fab_dict["job_details"] = job_dict
        fab_dict["account_id"] = business_job.account_id
    else:
        fab_dict["job_details"] = None
        fab_dict["account_id"] = None
    
    fab_dict["account_name"] = account_name
    fab_dict["account_number"] = account_number
    fab_dict["account_contact_person"] = account_contact_person
    fab_dict["account_email"] = account_email
    fab_dict["account_phone"] = account_phone
    
    fab_dict["templating_schedule_start_date"] = templating_schedule_start_date.isoformat() if templating_schedule_start_date else None
    fab_dict["templating_schedule_due_date"] = templating_schedule_due_date.isoformat() if templating_schedule_due_date else None
    fab_dict["templating_notes"] = templating_notes
    fab_dict["templating_actual_end_date"] = templating_actual_end_date.isoformat() if templating_actual_end_date else None
    fab_dict["technician_name"] = f"{technician_first_name} {technician_last_name}" if technician_first_name else None
    
    fab_dict["drafter_name"] = f"{drafter_first_name} {drafter_last_name}" if drafter_first_name else None
    fab_dict["drafter_assigned_by_name"] = f"{drafter_assigned_by_first_name} {drafter_assigned_by_last_name}" if drafter_assigned_by_first_name else None
    fab_dict["next_stage"] = get_next_stage(
        fab_dict.get("current_stage"),
        drafting_needed=fab_dict.get("drafting_needed"),
        slab_smith_ag_needed=fab_dict.get("slab_smith_ag_needed"),
        slab_smith_cust_needed=fab_dict.get("slab_smith_cust_needed"),
    )    
    fab_dict["final_programming_complete"] = fab.final_programming_complete
    fab_dict["final_programming_completed_date"] = fab.final_programming_completed_date
    fab_dict["shop_est_completion_date"] = (
        fab.shop_est_completion_date.date().isoformat()
        if fab.shop_est_completion_date
        else None
    )
    
    _add_total_cut_lnft(fab_dict)

    return fab_dict


async def _get_operator_files_for_fab(db: AsyncSession, fab_id: int) -> List[dict]:
    """Get all files uploaded by operators for a given FAB."""
    from src.app.database.file import File
    from sqlalchemy.orm import aliased

    UploaderUser = aliased(User)

    file_rows = (
        await db.execute(
            select(File, UploaderUser.first_name, UploaderUser.last_name)
            .join(UploaderUser, File.uploaded_by == UploaderUser.id, isouter=True)
            .where(File.fab_id == fab_id, File.file_type == "qa")
            .order_by(File.created_at.desc(), File.id.desc())
        )
    ).all()

    operator_files = []
    for file_row in file_rows:
        file, uploader_first, uploader_last = file_row
        operator_files.append(
            {
                "id": file.id,
                "name": file.name,
                "file_url": f"{BASE_URL}/api/v1/files/{file.id}/view",
                "file_type": file.file_type,
                "file_size": file.file_size,
                "stage_name": file.stage_name,
                "uploaded_by": file.uploaded_by,
                "uploaded_by_name": f"{uploader_first} {uploader_last}".strip() if uploader_first else None,
                "created_at": file.created_at.isoformat() if file.created_at else None,
            }
        )

    return operator_files


# Desk-stage timers shown as a status column on their stage pages:
# response key -> (session model, column holding the person running it)
_STAGE_TIMER_SESSION_SOURCES = {
    "cnc_session": (CNCDraftingSession, CNCDraftingSession.drafter_id),
    "slabsmith_session": (SlabSmithSession, SlabSmithSession.user_id),
    "final_programming_session": (FinalProgrammingSession, FinalProgrammingSession.user_id),
}


async def _batch_load_stage_timer_sessions(db: AsyncSession, fab_ids: List[int]) -> dict[str, dict[int, dict]]:
    """Latest CNC / SlabSmith / Final Programming timer session per FAB (one query per stage)."""
    loaded: dict[str, dict[int, dict]] = {key: {} for key in _STAGE_TIMER_SESSION_SOURCES}
    if not fab_ids:
        return loaded

    for key, (model, user_column) in _STAGE_TIMER_SESSION_SOURCES.items():
        rows = (
            await db.execute(
                select(model.fab_id, model.id, model.status, user_column, User.first_name, User.last_name, User.username)
                .outerjoin(User, User.id == user_column)
                .where(model.fab_id.in_(fab_ids))
                .order_by(model.fab_id, model.id.desc())
            )
        ).all()
        for fab_id, session_id, session_status, user_id, first_name, last_name, username in rows:
            if fab_id in loaded[key]:
                continue  # rows are newest first per FAB
            loaded[key][fab_id] = {
                "id": session_id,
                "status": session_status,
                "user_id": user_id,
                "user_name": f"{first_name or ''} {last_name or ''}".strip() or username,
            }
    return loaded


def _attach_stage_timer_sessions(fab_dicts: List[dict], sessions: dict[str, dict[int, dict]]) -> None:
    for fab_dict in fab_dicts:
        for key in _STAGE_TIMER_SESSION_SOURCES:
            fab_dict[key] = sessions.get(key, {}).get(fab_dict["id"])


async def _batch_load_fab_related_data(db: AsyncSession, fab_dicts: List[dict]) -> None:
    """Batch load and attach notes, draft, sales CT, and slabsmith data to fab dictionaries."""
    fab_ids = [fab["id"] for fab in fab_dicts]
    
    if not fab_ids:
        for fab_dict in fab_dicts:
            fab_dict["fab_notes"] = []
            fab_dict["draft_data"] = None
            fab_dict["cnc_data"] = None
            fab_dict["sales_ct_data"] = None
            fab_dict["slabsmith_data"] = None
            fab_dict["resurface_details"] = None
            fab_dict["install_details"] = None
            fab_dict["latest_revision"] = None
            fab_dict["revision_requested_date"] = None
            fab_dict["revision_submitted_date"] = None
            fab_dict["has_pending_shop_revision"] = False
            fab_dict["drafting_session"] = None
            fab_dict["is_complete"] = False
            fab_dict["stage_data"] = None
        _attach_stage_timer_sessions(fab_dicts, {})
        return
    
    # Load notes
    notes_by_fab = await _batch_load_fab_notes(db, fab_ids)
    
    # Load drafting data
    drafting_by_fab = await _batch_load_drafting_data(db, fab_ids)

    # Load CNC data
    cnc_by_fab = await _batch_load_cnc_data(db, fab_ids)
    
    # Load sales CT data
    sales_ct_by_fab = await _batch_load_sales_ct_data(db, fab_ids)
    
    # Load slabsmith data
    slabsmith_by_fab = await _batch_load_slabsmith_data(db, fab_ids)
    
    # Load resurface scheduling data
    resurface_by_fab = await _batch_load_resurface_data(db, fab_ids)

    # Load install completion data
    install_by_fab = await _batch_load_install_completion_data(db, fab_ids)
    
    # Load stage data
    stage_data_by_fab = await _batch_load_stage_data(db, fab_ids)
    drafting_sessions_by_fab = await _batch_load_drafting_sessions(db, fab_ids)
    latest_revisions_by_fab = await _batch_load_latest_revisions(db, fab_ids)
    pending_shop_revision_by_fab = await _batch_load_pending_shop_revision_flags(db, fab_ids)
    _attach_stage_timer_sessions(fab_dicts, await _batch_load_stage_timer_sessions(db, fab_ids))
    
    # Attach to fab dicts
    for fab_dict in fab_dicts:
        fab_id = fab_dict["id"]
        _add_gp(fab_dict)
        fab_dict["fab_notes"] = notes_by_fab.get(fab_id, [])
        fab_dict["draft_data"] = drafting_by_fab.get(fab_id)
        fab_dict["cnc_data"] = cnc_by_fab.get(fab_id)
        fab_dict["sales_ct_data"] = sales_ct_by_fab.get(fab_id)
        fab_dict["slabsmith_data"] = slabsmith_by_fab.get(fab_id)
        fab_dict["resurface_details"] = resurface_by_fab.get(fab_id)
        fab_dict["install_details"] = install_by_fab.get(fab_id)
        fab_dict["install_confirm"] = (
            install_by_fab[fab_id]["install_confirm"] if fab_id in install_by_fab else False
        )
        fab_dict["latest_revision"] = latest_revisions_by_fab.get(fab_id)
        # Same date the revision list sorts by (_revision_requested_date_expr).
        fab_dict["revision_requested_date"] = (
            (fab_dict["latest_revision"] or {}).get("created_at") or fab_dict.get("revision_completed_date")
        )
        latest_revision = fab_dict["latest_revision"] or {}
        fab_dict["revision_submitted_date"] = (
            latest_revision.get("actual_end_date") if latest_revision.get("is_completed") else None
        )
        fab_dict["has_pending_shop_revision"] = pending_shop_revision_by_fab.get(fab_id, False)
        fab_dict["drafting_session"] = drafting_sessions_by_fab.get(fab_id)

        current_stage = fab_dict.get("current_stage")
        if current_stage == "templating":
            stage_info = stage_data_by_fab.get(fab_id, {"is_complete": False, "stage_data": None})
            fab_dict["is_complete"] = stage_info["is_complete"]
            fab_dict["stage_data"] = stage_info["stage_data"]
        else:
            fab_dict["is_complete"] = False
            fab_dict["stage_data"] = None


async def _batch_load_fab_notes(db: AsyncSession, fab_ids: List[int]) -> dict:
    """Load last 10 notes per FAB."""
    from sqlalchemy.orm import aliased
    
    CreatorUser = aliased(User)
    UpdaterUser = aliased(User)
    
    query = select(
        FabNotes,
        CreatorUser.first_name.label("creator_first_name"),
        CreatorUser.last_name.label("creator_last_name"),
        CreatorUser.profile_image_id.label("creator_profile_image_id"),
        UpdaterUser.first_name.label("updater_first_name"),
        UpdaterUser.last_name.label("updater_last_name"),
        UpdaterUser.profile_image_id.label("updater_profile_image_id")
    ).where(FabNotes.fab_id.in_(fab_ids))\
     .join(CreatorUser, FabNotes.created_by == CreatorUser.id, isouter=True)\
     .join(UpdaterUser, FabNotes.updated_by == UpdaterUser.id, isouter=True)\
     .order_by(FabNotes.fab_id, FabNotes.created_at.desc())
    
    result = await db.execute(query)
    rows = result.all()
    
    notes_by_fab = {}
    for row in rows:
        note = row[0]
        creator_first, creator_last = row[1], row[2]
        creator_profile_image_id = row[3]
        updater_first, updater_last = row[4], row[5]
        updater_profile_image_id = row[6]
        creator_profile_image_url = (
            f"{BASE_URL}/api/v1/files/{creator_profile_image_id}/view"
            if creator_profile_image_id
            else None
        )
        updater_profile_image_url = (
            f"{BASE_URL}/api/v1/files/{updater_profile_image_id}/view"
            if updater_profile_image_id
            else None
        )
        
        if note.fab_id not in notes_by_fab:
            notes_by_fab[note.fab_id] = []
        
        if len(notes_by_fab[note.fab_id]) < 10:
            notes_by_fab[note.fab_id].append({
                "id": note.id,
                "fab_id": note.fab_id,
                "stage": note.stage,
                "note": note.note,
                "created_by": note.created_by,
                "created_by_name": f"{creator_first} {creator_last}" if creator_first else None,
                "created_by_profile_image_id": creator_profile_image_id,
                "created_by_profile_image_url": creator_profile_image_url,
                "created_at": note.created_at.isoformat() if note.created_at else None,
                "updated_at": note.updated_at.isoformat() if note.updated_at else None,
                "updated_by": note.updated_by,
                "updated_by_name": f"{updater_first} {updater_last}" if updater_first else None,
                "updated_by_profile_image_id": updater_profile_image_id,
                "updated_by_profile_image_url": updater_profile_image_url,
            })
    
    return notes_by_fab


async def _batch_load_drafting_data(db: AsyncSession, fab_ids: List[int]) -> dict:
    """Load drafting data with files for each FAB."""
    from src.app.database.drafting import Drafting
    from src.app.database.file import File
    from sqlalchemy.orm import aliased
    
    DrafterUser = aliased(User)
    UpdaterUser = aliased(User)
    
    query = select(
        Drafting,
        DrafterUser.first_name.label("drafter_first_name"),
        DrafterUser.last_name.label("drafter_last_name"),
        UpdaterUser.first_name.label("updater_first_name"),
        UpdaterUser.last_name.label("updater_last_name")
    ).where(Drafting.fab_id.in_(fab_ids))\
     .join(DrafterUser, Drafting.drafter_id == DrafterUser.id, isouter=True)\
     .join(UpdaterUser, Drafting.updated_by == UpdaterUser.id, isouter=True)\
     .order_by(Drafting.fab_id, Drafting.id.desc())
    
    result = await db.execute(query)
    rows = result.all()
    
    # Get all file IDs first
    all_file_ids = set()
    for row in rows:
        draft = row[0]
        if draft.file_ids:
            all_file_ids.update(int(fid.strip()) for fid in draft.file_ids.split(",") if fid.strip())
    
    # Batch load files
    files_by_id = {}
    if all_file_ids:
        UploaderUser = aliased(User)
        files_query = (
            select(File, UploaderUser.first_name, UploaderUser.last_name)
            .join(UploaderUser, File.uploaded_by == UploaderUser.id, isouter=True)
            .where(File.id.in_(all_file_ids))
        )
        files_result = await db.execute(files_query)
        for row in files_result.all():
            file = row[0]
            uploader_first = row[1]
            uploader_last = row[2]
            file_url = f"{BASE_URL}/api/v1/files/{file.id}/view"
            files_by_id[file.id] = {
                "id": file.id,
                "name": file.name,
                "file_url": file_url,
                "file_type": file.file_type,
                "file_size": file.file_size,
                "stage": file.stage,
                "file_design": file.file_design,
                "stage_name": file.stage_name,
                "uploaded_by": file.uploaded_by,
                "uploaded_by_name": f"{uploader_first} {uploader_last}" if uploader_first else None,
                "created_by": file.uploaded_by,
                "created_by_name": f"{uploader_first} {uploader_last}" if uploader_first else None,
                "created_at": file.created_at.isoformat() if file.created_at else None,
            }
    # Group by FAB (get latest only)
    drafting_by_fab = {}
    for row in rows:
        draft = row[0]
        if draft.fab_id not in drafting_by_fab:
            files_data = []
            if draft.file_ids:
                file_id_list = [int(fid.strip()) for fid in draft.file_ids.split(",") if fid.strip()]
                files_data = [files_by_id[fid] for fid in file_id_list if fid in files_by_id]
            
            drafting_by_fab[draft.fab_id] = {
                "id": draft.id,
                "fab_id": draft.fab_id,
                "drafter_id": draft.drafter_id,
                "drafter_name": f"{row[1]} {row[2]}" if row[1] else None,
                "drafter_start_date": draft.drafter_start_date.isoformat() if draft.drafter_start_date else None,
                "drafter_end_date": draft.drafter_end_date.isoformat() if draft.drafter_end_date else None,
                "total_sqft_drafted": float(draft.total_sqft_drafted) if draft.total_sqft_drafted else None,
                "no_of_piece_drafted": draft.no_of_piece_drafted,
                "draft_note": draft.draft_note,
                "mentions": draft.mentions,
                "total_hours_drafted": float(draft.total_hours_drafted) if draft.total_hours_drafted else None,
                "file_ids": draft.file_ids,
                "files": files_data,
                "status_id": draft.status_id,
                "created_at": draft.created_at.isoformat() if draft.created_at else None,
                "updated_at": draft.updated_at.isoformat() if draft.updated_at else None,
                "updated_by": draft.updated_by,
                "updated_by_name": f"{row[3]} {row[4]}" if row[3] else None
            }
    
    return drafting_by_fab


async def _batch_load_cnc_data(db: AsyncSession, fab_ids: List[int]) -> dict:
    """Load CNC drafting data with files for each FAB."""
    from src.app.database.cnc import CNCDrafting
    from src.app.database.file import File
    from sqlalchemy.orm import aliased

    DrafterUser = aliased(User)
    UpdaterUser = aliased(User)

    query = select(
        CNCDrafting,
        DrafterUser.first_name.label("drafter_first_name"),
        DrafterUser.last_name.label("drafter_last_name"),
        UpdaterUser.first_name.label("updater_first_name"),
        UpdaterUser.last_name.label("updater_last_name")
    ).where(CNCDrafting.fab_id.in_(fab_ids))\
     .join(DrafterUser, CNCDrafting.drafter_id == DrafterUser.id, isouter=True)\
     .join(UpdaterUser, CNCDrafting.updated_by == UpdaterUser.id, isouter=True)\
     .order_by(CNCDrafting.fab_id, CNCDrafting.id.desc())

    result = await db.execute(query)
    rows = result.all()

    all_file_ids = set()
    for row in rows:
        cnc = row[0]
        if cnc.file_ids:
            all_file_ids.update(int(fid.strip()) for fid in cnc.file_ids.split(",") if fid.strip())

    files_by_id = {}
    if all_file_ids:
        UploaderUser = aliased(User)
        files_query = (
            select(File, UploaderUser.first_name, UploaderUser.last_name)
            .join(UploaderUser, File.uploaded_by == UploaderUser.id, isouter=True)
            .where(File.id.in_(all_file_ids))
        )
        files_result = await db.execute(files_query)
        for file_row in files_result.all():
            file = file_row[0]
            uploader_first = file_row[1]
            uploader_last = file_row[2]
            file_url = f"{BASE_URL}/api/v1/files/{file.id}/view"
            files_by_id[file.id] = {
                "id": file.id,
                "name": file.name,
                "file_url": file_url,
                "file_type": file.file_type,
                "file_size": file.file_size,
                "stage": file.stage,
                "file_design": file.file_design,
                "stage_name": file.stage_name,
                "uploaded_by": file.uploaded_by,
                "uploaded_by_name": f"{uploader_first} {uploader_last}" if uploader_first else None,
                "created_by": file.uploaded_by,
                "created_by_name": f"{uploader_first} {uploader_last}" if uploader_first else None,
                "created_at": file.created_at.isoformat() if file.created_at else None,
            }

    cnc_by_fab = {}
    for row in rows:
        cnc = row[0]
        if cnc.fab_id not in cnc_by_fab:
            files_data = []
            if cnc.file_ids:
                file_id_list = [int(fid.strip()) for fid in cnc.file_ids.split(",") if fid.strip()]
                files_data = [files_by_id[fid] for fid in file_id_list if fid in files_by_id]

            cnc_by_fab[cnc.fab_id] = {
                "id": cnc.id,
                "fab_id": cnc.fab_id,
                "drafter_id": cnc.drafter_id,
                "drafter_name": f"{row[1]} {row[2]}" if row[1] else None,
                "scheduled_start_date": cnc.scheduled_start_date.isoformat() if cnc.scheduled_start_date else None,
                "scheduled_end_date": cnc.scheduled_end_date.isoformat() if cnc.scheduled_end_date else None,
                "drafter_start_date": cnc.drafter_start_date.isoformat() if cnc.drafter_start_date else None,
                "drafter_end_date": cnc.drafter_end_date.isoformat() if cnc.drafter_end_date else None,
                "total_sqft_required_to_draft": cnc.total_sqft_required_to_draft,
                "total_sqft": float(cnc.total_sqft) if cnc.total_sqft is not None else None,
                "no_of_pieces": cnc.no_of_pieces,
                "cad_review_complete": cnc.cad_review_complete,
                "draft_completed": cnc.draft_completed,
                "notes": cnc.notes,
                "current_stage": cnc.current_stage,
                "total_sqft_drafted": float(cnc.total_sqft_drafted) if cnc.total_sqft_drafted is not None else None,
                "no_of_piece_drafted": cnc.no_of_piece_drafted,
                "draft_note": cnc.draft_note,
                "mentions": cnc.mentions,
                "total_hours_drafted": float(cnc.total_hours_drafted) if cnc.total_hours_drafted is not None else None,
                "is_completed": cnc.is_completed,
                "file_ids": cnc.file_ids,
                "files": files_data,
                "status_id": cnc.status_id,
                "created_at": cnc.created_at.isoformat() if cnc.created_at else None,
                "updated_at": cnc.updated_at.isoformat() if cnc.updated_at else None,
                "updated_by": cnc.updated_by,
                "updated_by_name": f"{row[3]} {row[4]}" if row[3] else None,
            }

    return cnc_by_fab


async def _batch_load_sales_ct_data(db: AsyncSession, fab_ids: List[int]) -> dict:
    """Load sales CT data with files for each FAB."""
    from src.app.database.sales_ct import SalesCT
    from src.app.database.file import File
    from sqlalchemy.orm import aliased
    
    DrafterUser = aliased(User)
    UpdaterUser = aliased(User)
    
    query = select(
        SalesCT,
        DrafterUser.first_name.label("drafter_first_name"),
        DrafterUser.last_name.label("drafter_last_name"),
        UpdaterUser.first_name.label("updater_first_name"),
        UpdaterUser.last_name.label("updater_last_name")
    ).where(SalesCT.fab_id.in_(fab_ids))\
     .join(DrafterUser, SalesCT.drafter_id == DrafterUser.id, isouter=True)\
     .join(UpdaterUser, SalesCT.updated_by == UpdaterUser.id, isouter=True)\
     .order_by(SalesCT.fab_id, SalesCT.id.desc())
    
    result = await db.execute(query)
    rows = result.all()

    revision_counts_query = (
        select(Revision.fab_id, func.count(Revision.id))
        .where(Revision.fab_id.in_(fab_ids))
        .group_by(Revision.fab_id)
    )
    revision_counts_result = await db.execute(revision_counts_query)
    revision_counts_by_fab = {
        fab_id: int(count or 0)
        for fab_id, count in revision_counts_result.all()
    }
    
    # Get all file IDs
    all_file_ids = set()
    for row in rows:
        sct = row[0]
        if sct.file_ids:
            all_file_ids.update(int(fid.strip()) for fid in sct.file_ids.split(",") if fid.strip())
    
    # Batch load files
    files_by_id = {}
    if all_file_ids:
        UploaderUser = aliased(User)
        files_query = (
            select(File, UploaderUser.first_name, UploaderUser.last_name)
            .join(UploaderUser, File.uploaded_by == UploaderUser.id, isouter=True)
            .where(File.id.in_(all_file_ids))
        )
        files_result = await db.execute(files_query)
        for row in files_result.all():
            file = row[0]
            uploader_first = row[1]
            uploader_last = row[2]
            file_url = f"{BASE_URL}/api/v1/files/{file.id}/view"
            files_by_id[file.id] = {
                "id": file.id,
                "name": file.name,
                "file_url": file_url,
                "file_type": file.file_type,
                "file_size": file.file_size,
                "stage": file.stage,
                "file_design": file.file_design,
                "stage_name": file.stage_name,
                "uploaded_by": file.uploaded_by,
                "uploaded_by_name": f"{uploader_first} {uploader_last}" if uploader_first else None,
                "created_by": file.uploaded_by,
                "created_by_name": f"{uploader_first} {uploader_last}" if uploader_first else None,
                "created_at": file.created_at.isoformat() if file.created_at else None
            }
    
    # Group by FAB (get latest only)
    sales_ct_by_fab = {}
    for row in rows:
        sct = row[0]
        if sct.fab_id not in sales_ct_by_fab:
            files_data = []
            if sct.file_ids:
                file_id_list = [int(fid.strip()) for fid in sct.file_ids.split(",") if fid.strip()]
                files_data = [files_by_id[fid] for fid in file_id_list if fid in files_by_id]
            
            sales_ct_by_fab[sct.fab_id] = {
                "id": sct.id,
                "fab_id": sct.fab_id,
                "slab_smith_type": sct.slab_smith_type,
                "drafter_id": sct.drafter_id,
                "drafter_name": f"{row[1]} {row[2]}" if row[1] else None,
                "start_date": sct.start_date.isoformat() if sct.start_date else None,
                "end_date": sct.end_date.isoformat() if sct.end_date else None,
                "total_sqft_completed": sct.total_sqft_completed,
                "is_revision_needed": sct.is_revision_needed,
                "is_revision_completed": sct.is_revision_completed,
                "no_of_revisions": sct.no_of_revisions,
                "current_revision_count": str(revision_counts_by_fab.get(sct.fab_id, 0)),
                "revision_reason": sct.revision_reason,
                "revision_type": sct.revision_type,
                "file_ids": sct.file_ids,
                "files": files_data,
                "status_id": sct.status_id,
                "created_at": sct.created_at.isoformat() if sct.created_at else None,
                "updated_at": sct.updated_at.isoformat() if sct.updated_at else None,
                "updated_by": sct.updated_by,
                "updated_by_name": f"{row[3]} {row[4]}" if row[3] else None
            }
    
    return sales_ct_by_fab


async def _batch_load_stage_data(db: AsyncSession, fab_ids: List[int]) -> dict:
    """Load templating stage data for templating stage FABs."""
    query = select(
        Templating,
        User.first_name.label("technician_first_name"),
        User.last_name.label("technician_last_name"),
        Status.name.label("status_name")
    ).where(
        Templating.fab_id.in_(fab_ids),
        Templating.is_templating_schedule == True
    ).outerjoin(User, Templating.technician_id == User.id)\
     .outerjoin(Status, Templating.status_id == Status.id)\
     .order_by(Templating.fab_id, Templating.id.desc())
    
    result = await db.execute(query)
    rows = result.all()
    
    stage_data_by_fab = {}
    for row in rows:
        templating = row[0]
        technician_first, technician_last = row[1], row[2]
        status_name = row[3]
        if templating.fab_id not in stage_data_by_fab:
            stage_data_by_fab[templating.fab_id] = {
                "is_complete": templating.is_completed,
                "stage_data": {
                    "templating_id": templating.id,
                    "technician_id": templating.technician_id,
                    "technician_name": f"{technician_first} {technician_last}" if technician_first else None,
                    "schedule_start_date": templating.schedule_start_date.isoformat() if templating.schedule_start_date else None,
                    "schedule_due_date": templating.schedule_due_date.isoformat() if templating.schedule_due_date else None,
                    "actual_start_date": templating.actual_start_date.isoformat() if templating.actual_start_date else None,
                    "duration": templating.duration,
                    "total_sqft": templating.total_sqft,
                    "notes": templating.notes,
                    "is_templating_schedule": templating.is_templating_schedule,
                    "is_completed": templating.is_completed,
                    "rescheduled": templating.rescheduled,
                    "status_id": templating.status_id,
                    "status_name": status_name,
                    "created_at": templating.created_at.isoformat() if templating.created_at else None,
                    "updated_at": templating.updated_at.isoformat() if templating.updated_at else None,
                    "updated_by": templating.updated_by
                }
            }
    return stage_data_by_fab


async def _batch_load_slabsmith_data(db: AsyncSession, fab_ids: List[int]) -> dict:
    """Load slabsmith data with files for each FAB."""
    from src.app.database.slab_smith import SlabSmith
    from src.app.database.file import File
    from sqlalchemy.orm import aliased
    
    UpdaterUser = aliased(User)
    DrafterUser = aliased(User)
    
    query = select(
        SlabSmith,
        DrafterUser.first_name.label("drafter_first_name"),
        DrafterUser.last_name.label("drafter_last_name"),
        UpdaterUser.first_name.label("updater_first_name"),
        UpdaterUser.last_name.label("updater_last_name")
    ).where(SlabSmith.fab_id.in_(fab_ids))\
     .join(DrafterUser, SlabSmith.drafter_id == DrafterUser.id, isouter=True)\
     .join(UpdaterUser, SlabSmith.updated_by == UpdaterUser.id, isouter=True)\
     .order_by(SlabSmith.fab_id, SlabSmith.id.desc())
    
    result = await db.execute(query)
    rows = result.all()
    
    # Get all file IDs
    all_file_ids = set()
    for row in rows:
        slabsmith = row[0]
        if slabsmith.file_ids:
            all_file_ids.update(int(fid.strip()) for fid in slabsmith.file_ids.split(",") if fid.strip())
    
    # Batch load files
    files_by_id = {}
    if all_file_ids:
        UploaderUser = aliased(User)
        files_query = (
            select(File, UploaderUser.first_name, UploaderUser.last_name)
            .join(UploaderUser, File.uploaded_by == UploaderUser.id, isouter=True)
            .where(File.id.in_(all_file_ids))
        )
        files_result = await db.execute(files_query)
        for row in files_result.all():
            file = row[0]
            uploader_first = row[1]
            uploader_last = row[2]
            file_url = f"{BASE_URL}/api/v1/files/{file.id}/view"
            files_by_id[file.id] = {
                "id": file.id,
                "name": file.name,
                "file_url": file_url,
                "file_type": file.file_type,
                "file_size": file.file_size,
                "stage": file.stage,
                "file_design": file.file_design,
                "stage_name": file.stage_name,
                "uploaded_by": file.uploaded_by,
                "uploaded_by_name": f"{uploader_first} {uploader_last}" if uploader_first else None,
                "created_by": file.uploaded_by,
                "created_by_name": f"{uploader_first} {uploader_last}" if uploader_first else None,
                "created_at": file.created_at.isoformat() if file.created_at else None
            }
    
    # Group by FAB (get latest only)
    slabsmith_by_fab = {}
    for row in rows:
        slabsmith = row[0]
        if slabsmith.fab_id not in slabsmith_by_fab:
            files_data = []
            if slabsmith.file_ids:
                file_id_list = [int(fid.strip()) for fid in slabsmith.file_ids.split(",") if fid.strip()]
                files_data = [files_by_id[fid] for fid in file_id_list if fid in files_by_id]
            
            slabsmith_by_fab[slabsmith.fab_id] = {
                "id": slabsmith.id,
                "fab_id": slabsmith.fab_id,
                "slab_smith_type": slabsmith.slab_smith_type,
                "drafter_id": slabsmith.drafter_id,
                "drafter_name": f"{row[1]} {row[2]}" if row[1] else None,
                "start_date": slabsmith.start_date.isoformat() if slabsmith.start_date else None,
                "end_date": slabsmith.end_date.isoformat() if slabsmith.end_date else None,
                "total_sqft_completed": slabsmith.total_sqft_completed,
                "file_ids": slabsmith.file_ids,
                "files": files_data,
                "status_id": slabsmith.status_id,
                "created_at": slabsmith.created_at.isoformat() if slabsmith.created_at else None,
                "updated_at": slabsmith.updated_at.isoformat() if slabsmith.updated_at else None,
                "updated_by": slabsmith.updated_by,
                "updated_by_name": f"{row[3]} {row[4]}" if row[3] else None
            }
    
    return slabsmith_by_fab

# Add these helper functions before the router endpoints

async def get_draft_data(db: AsyncSession, fab_id: int) -> Optional[dict]:
    """Get the latest drafting data for a FAB"""
    from src.app.database.drafting import Drafting
    from src.app.database.file import File
    from sqlalchemy.orm import aliased
    
    DrafterUser = aliased(User)
    UpdaterUser = aliased(User)
    
    query = select(
        Drafting,
        DrafterUser.first_name.label("drafter_first_name"),
        DrafterUser.last_name.label("drafter_last_name"),
        UpdaterUser.first_name.label("updater_first_name"),
        UpdaterUser.last_name.label("updater_last_name")
    ).where(Drafting.fab_id == fab_id)\
     .join(DrafterUser, Drafting.drafter_id == DrafterUser.id, isouter=True)\
     .join(UpdaterUser, Drafting.updated_by == UpdaterUser.id, isouter=True)\
     .order_by(Drafting.id.desc())\
     .limit(1)
    
    result = await db.execute(query)
    row = result.first()
    
    if not row:
        return None
    
    draft = row[0]
    drafter_first = row[1]
    drafter_last = row[2]
    updater_first = row[3]
    updater_last = row[4]
    
    # Get files if any
    files_data = []
    if draft.file_ids:
        file_id_list = [int(fid.strip()) for fid in draft.file_ids.split(",") if fid.strip()]
        if file_id_list:
            # Join File with User to get uploader name
            UploaderUser = aliased(User)
            files_query = (
                select(File, UploaderUser.first_name, UploaderUser.last_name)
                .join(UploaderUser, File.uploaded_by == UploaderUser.id, isouter=True)
                .where(File.id.in_(file_id_list))
            )
            files_result = await db.execute(files_query)

            for row in files_result.all():
                file = row[0]
                uploader_first = row[1]
                uploader_last = row[2]

                file_url = f"{BASE_URL}/api/v1/files/{file.id}/view"

                files_data.append({
                    "id": file.id,
                    "name": file.name,
                    "file_url": file_url,
                    "file_type": file.file_type,
                    "file_size": file.file_size,
                    "stage": file.stage,
                    "file_design": file.file_design,
                    "stage_name": file.stage_name,
                    "uploaded_by": file.uploaded_by,
                    "uploaded_by_name": f"{uploader_first} {uploader_last}" if uploader_first else None,
                    "created_by": file.uploaded_by,
                    "created_by_name": f"{uploader_first} {uploader_last}" if uploader_first else None,
                    "created_at": file.created_at.isoformat() if file.created_at else None
                })
    
    return {
        "id": draft.id,
        "fab_id": draft.fab_id,
        "drafter_id": draft.drafter_id,
        "drafter_name": f"{drafter_first} {drafter_last}" if drafter_first else None,
        "drafter_start_date": draft.drafter_start_date.isoformat() if draft.drafter_start_date else None,
        "drafter_end_date": draft.drafter_end_date.isoformat() if draft.drafter_end_date else None,
        "total_sqft_drafted": float(draft.total_sqft_drafted) if draft.total_sqft_drafted else None,
        "no_of_piece_drafted": draft.no_of_piece_drafted,
        "draft_note": draft.draft_note,
        "mentions": draft.mentions,
        "total_hours_drafted": float(draft.total_hours_drafted) if draft.total_hours_drafted else None,
        "file_ids": draft.file_ids,
        "files": files_data,
        "status_id": draft.status_id,
        "created_at": draft.created_at.isoformat() if draft.created_at else None,
        "updated_at": draft.updated_at.isoformat() if draft.updated_at else None,
        "updated_by": draft.updated_by,
        "updated_by_name": f"{updater_first} {updater_last}" if updater_first else None
    }


async def get_cnc_data(db: AsyncSession, fab_id: int) -> Optional[dict]:
    """Get the latest CNC drafting data for a FAB"""
    from src.app.database.cnc import CNCDrafting
    from src.app.database.file import File
    from sqlalchemy.orm import aliased

    DrafterUser = aliased(User)
    UpdaterUser = aliased(User)

    query = select(
        CNCDrafting,
        DrafterUser.first_name.label("drafter_first_name"),
        DrafterUser.last_name.label("drafter_last_name"),
        UpdaterUser.first_name.label("updater_first_name"),
        UpdaterUser.last_name.label("updater_last_name")
    ).where(CNCDrafting.fab_id == fab_id)\
     .join(DrafterUser, CNCDrafting.drafter_id == DrafterUser.id, isouter=True)\
     .join(UpdaterUser, CNCDrafting.updated_by == UpdaterUser.id, isouter=True)\
     .order_by(CNCDrafting.id.desc())\
     .limit(1)

    result = await db.execute(query)
    row = result.first()

    if not row:
        return None

    cnc = row[0]
    drafter_first = row[1]
    drafter_last = row[2]
    updater_first = row[3]
    updater_last = row[4]

    files_data = []
    if cnc.file_ids:
        file_id_list = [int(fid.strip()) for fid in cnc.file_ids.split(",") if fid.strip()]
        if file_id_list:
            UploaderUser = aliased(User)
            files_query = (
                select(File, UploaderUser.first_name, UploaderUser.last_name)
                .join(UploaderUser, File.uploaded_by == UploaderUser.id, isouter=True)
                .where(File.id.in_(file_id_list))
            )
            files_result = await db.execute(files_query)
            for file_row in files_result.all():
                file = file_row[0]
                uploader_first = file_row[1]
                uploader_last = file_row[2]
                file_url = f"{BASE_URL}/api/v1/files/{file.id}/view"
                files_data.append({
                    "id": file.id,
                    "name": file.name,
                    "file_url": file_url,
                    "file_type": file.file_type,
                    "file_size": file.file_size,
                    "stage": file.stage,
                    "file_design": file.file_design,
                    "stage_name": file.stage_name,
                    "uploaded_by": file.uploaded_by,
                    "uploaded_by_name": f"{uploader_first} {uploader_last}" if uploader_first else None,
                    "created_by": file.uploaded_by,
                    "created_by_name": f"{uploader_first} {uploader_last}" if uploader_first else None,
                    "created_at": file.created_at.isoformat() if file.created_at else None,
                })

    return {
        "id": cnc.id,
        "fab_id": cnc.fab_id,
        "drafter_id": cnc.drafter_id,
        "drafter_name": f"{drafter_first} {drafter_last}" if drafter_first else None,
        "scheduled_start_date": cnc.scheduled_start_date.isoformat() if cnc.scheduled_start_date else None,
        "scheduled_end_date": cnc.scheduled_end_date.isoformat() if cnc.scheduled_end_date else None,
        "drafter_start_date": cnc.drafter_start_date.isoformat() if cnc.drafter_start_date else None,
        "drafter_end_date": cnc.drafter_end_date.isoformat() if cnc.drafter_end_date else None,
        "total_sqft_required_to_draft": cnc.total_sqft_required_to_draft,
        "total_sqft": float(cnc.total_sqft) if cnc.total_sqft is not None else None,
        "no_of_pieces": cnc.no_of_pieces,
        "cad_review_complete": cnc.cad_review_complete,
        "draft_completed": cnc.draft_completed,
        "notes": cnc.notes,
        "current_stage": cnc.current_stage,
        "total_sqft_drafted": float(cnc.total_sqft_drafted) if cnc.total_sqft_drafted is not None else None,
        "no_of_piece_drafted": cnc.no_of_piece_drafted,
        "draft_note": cnc.draft_note,
        "mentions": cnc.mentions,
        "total_hours_drafted": float(cnc.total_hours_drafted) if cnc.total_hours_drafted is not None else None,
        "is_completed": cnc.is_completed,
        "file_ids": cnc.file_ids,
        "files": files_data,
        "status_id": cnc.status_id,
        "created_at": cnc.created_at.isoformat() if cnc.created_at else None,
        "updated_at": cnc.updated_at.isoformat() if cnc.updated_at else None,
        "updated_by": cnc.updated_by,
        "updated_by_name": f"{updater_first} {updater_last}" if updater_first else None,
    }


async def get_sales_ct_data(db: AsyncSession, fab_id: int) -> Optional[dict]:
    """Get the latest sales CT data for a FAB"""
    from src.app.database.file import File
    from sqlalchemy.orm import aliased
    
    DrafterUser = aliased(User)
    UpdaterUser = aliased(User)
    
    query = select(
        SalesCT,
        DrafterUser.first_name.label("drafter_first_name"),
        DrafterUser.last_name.label("drafter_last_name"),
        UpdaterUser.first_name.label("updater_first_name"),
        UpdaterUser.last_name.label("updater_last_name")
    ).where(SalesCT.fab_id == fab_id)\
     .join(DrafterUser, SalesCT.drafter_id == DrafterUser.id, isouter=True)\
     .join(UpdaterUser, SalesCT.updated_by == UpdaterUser.id, isouter=True)\
     .order_by(SalesCT.id.desc())\
     .limit(1)
    
    result = await db.execute(query)
    row = result.first()
    
    if not row:
        return None
    
    sct = row[0]
    drafter_first = row[1]
    drafter_last = row[2]
    updater_first = row[3]
    updater_last = row[4]

    revision_count_result = await db.execute(
        select(func.count(Revision.id)).where(Revision.fab_id == fab_id)
    )
    revision_count = int(revision_count_result.scalar() or 0)
    
    # Get files if any
    files_data = []
    if sct.file_ids:
        file_id_list = [int(fid.strip()) for fid in sct.file_ids.split(",") if fid.strip()]
        if file_id_list:
            # Join File with User to get uploader name
            UploaderUser = aliased(User)
            files_query = (
                select(File, UploaderUser.first_name, UploaderUser.last_name)
                .join(UploaderUser, File.uploaded_by == UploaderUser.id, isouter=True)
                .where(File.id.in_(file_id_list))
            )
            files_result = await db.execute(files_query)

            for row in files_result.all():
                file = row[0]
                uploader_first = row[1]
                uploader_last = row[2]

                file_url = f"{BASE_URL}/api/v1/files/{file.id}/view"

                files_data.append({
                    "id": file.id,
                    "name": file.name,
                    "file_url": file_url,
                    "file_type": file.file_type,
                    "file_size": file.file_size,
                    "stage": file.stage,
                    "file_design": file.file_design,
                    "stage_name": file.stage_name,
                    "uploaded_by": file.uploaded_by,
                    "uploaded_by_name": f"{uploader_first} {uploader_last}" if uploader_first else None,
                    "created_by": file.uploaded_by,
                    "created_by_name": f"{uploader_first} {uploader_last}" if uploader_first else None,
                    "created_at": file.created_at.isoformat() if file.created_at else None
                })
    
    return {
        "id": sct.id,
        "fab_id": sct.fab_id,
        "slab_smith_type": sct.slab_smith_type,
        "drafter_id": sct.drafter_id,
        "drafter_name": f"{drafter_first} {drafter_last}" if drafter_first else None,
        "start_date": sct.start_date.isoformat() if sct.start_date else None,
        "end_date": sct.end_date.isoformat() if sct.end_date else None,
        "total_sqft_completed": sct.total_sqft_completed,
        "is_revision_needed": sct.is_revision_needed,
        "is_revision_completed": sct.is_revision_completed,
        "no_of_revisions": sct.no_of_revisions,
        "current_revision_count": str(revision_count),
        "revision_reason": sct.revision_reason,
        "revision_type": sct.revision_type,
        "file_ids": sct.file_ids,
        "files": files_data,
        "status_id": sct.status_id,
        "created_at": sct.created_at.isoformat() if sct.created_at else None,
        "updated_at": sct.updated_at.isoformat() if sct.updated_at else None,
        "updated_by": sct.updated_by,
        "updated_by_name": f"{updater_first} {updater_last}" if updater_first else None
    }

async def _batch_load_resurface_data(db: AsyncSession, fab_ids: List[int]) -> dict:
    """Load latest resurface scheduling data for each FAB."""
    from src.app.interface.generated_schemas import ResurfaceScheduling

    query = (
        select(ResurfaceScheduling)
        .where(ResurfaceScheduling.fab_id.in_(fab_ids))
        .order_by(ResurfaceScheduling.fab_id, ResurfaceScheduling.id.desc())
    )

    result = await db.execute(query)
    rows = result.scalars().all()

    resurface_by_fab = {}
    for r in rows:
        if r.fab_id not in resurface_by_fab:
            resurface_by_fab[r.fab_id] = {
                "id": r.id,
                "scheduled_start_date": r.scheduled_start_date.isoformat() if r.scheduled_start_date else None,
                "scheduled_end_date": r.scheduled_end_date.isoformat() if r.scheduled_end_date else None,
                "is_completed": r.is_completed,
                "status_id": r.status_id,
            }

    return resurface_by_fab


async def _batch_load_resurface_scheduling_responses(db: AsyncSession, fab_ids: List[int]) -> dict:
    """Load full ResurfaceSchedulingResponse data for each FAB."""
    if not fab_ids:
        return {}
    
    query = (
        select(ResurfaceScheduling)
        .where(ResurfaceScheduling.fab_id.in_(fab_ids))
        .order_by(ResurfaceScheduling.fab_id, ResurfaceScheduling.id.desc())
    )

    result = await db.execute(query)
    rows = result.scalars().all()

    resurface_responses_by_fab = {}
    for r in rows:
        if r.fab_id not in resurface_responses_by_fab:
            resurface_responses_by_fab[r.fab_id] = ResurfaceSchedulingResponse(
                id=r.id,
                fab_id=r.fab_id,
                technician_id=r.technician_id,
                scheduled_start_date=r.scheduled_start_date,
                scheduled_end_date=r.scheduled_end_date,
                actual_start_date=r.actual_start_date,
                actual_end_date=r.actual_end_date,
                total_sqft=r.total_sqft,
                completed_sqft=r.completed_sqft,
                is_completed=r.is_completed,
                status_id=r.status_id,
                created_at=r.created_at,
                updated_at=r.updated_at,
                updated_by=r.updated_by
            )

    return resurface_responses_by_fab


async def _batch_load_install_scheduling_responses(db: AsyncSession, fab_ids: List[int]) -> dict:
    """Load full InstallSchedulingResponse data for each FAB."""
    if not fab_ids:
        return {}
    
    query = (
        select(InstallScheduling)
        .where(InstallScheduling.fab_id.in_(fab_ids))
        .order_by(InstallScheduling.fab_id, InstallScheduling.id.desc())
    )

    result = await db.execute(query)
    rows = result.scalars().all()

    install_scheduling_responses_by_fab = {}
    for r in rows:
        if r.fab_id not in install_scheduling_responses_by_fab:
            crew_ids = [
                crew_id
                for crew_id in [r.installer_id, r.extra_crew_1_id, r.extra_crew_2_id, r.extra_crew_3_id]
                if crew_id
            ]
            installer_name = None
            extra_crew_1_name = None
            extra_crew_2_name = None
            extra_crew_3_name = None

            if crew_ids:
                users_result = await db.execute(select(User).where(User.id.in_(crew_ids)))
                users = users_result.scalars().all()
                user_names = {
                    u.id: f"{u.first_name or ''} {u.last_name or ''}".strip() or None
                    for u in users
                }
                installer_name = user_names.get(r.installer_id)
                extra_crew_1_name = user_names.get(r.extra_crew_1_id)
                extra_crew_2_name = user_names.get(r.extra_crew_2_id)
                extra_crew_3_name = user_names.get(r.extra_crew_3_id)
            
            install_scheduling_responses_by_fab[r.fab_id] = InstallSchedulingResponse(
                id=r.id,
                fab_id=r.fab_id,
                installer_id=r.installer_id,
                installer_name=installer_name,
                extra_crew_1_id=r.extra_crew_1_id,
                extra_crew_1_name=extra_crew_1_name,
                extra_crew_2_id=r.extra_crew_2_id,
                extra_crew_2_name=extra_crew_2_name,
                extra_crew_3_id=r.extra_crew_3_id,
                extra_crew_3_name=extra_crew_3_name,
                scheduled_install_date=r.scheduled_install_date,
                scheduled_end_date=r.scheduled_end_date,
                actual_install_date=r.actual_install_date,
                total_sqft=r.total_sqft,
                is_completed=r.is_completed,
                status_id=r.status_id,
                created_at=r.created_at,
                updated_at=r.updated_at,
                updated_by=r.updated_by
            )

    return install_scheduling_responses_by_fab


async def _batch_load_install_completion_data(db: AsyncSession, fab_ids: List[int]) -> dict:
    """Load latest install completion data for each FAB."""
    from sqlalchemy.orm import aliased
    from src.app.interface.generated_schemas import InstallCompletion

    InstallerUser = aliased(User)
    UpdaterUser = aliased(User)

    query = (
        select(
            InstallCompletion,
            InstallerUser.first_name.label("installer_first_name"),
            InstallerUser.last_name.label("installer_last_name"),
            UpdaterUser.first_name.label("updater_first_name"),
            UpdaterUser.last_name.label("updater_last_name"),
            Status.name.label("status_name"),
        )
        .where(InstallCompletion.fab_id.in_(fab_ids))
        .join(InstallerUser, InstallCompletion.installer_id == InstallerUser.id, isouter=True)
        .join(UpdaterUser, InstallCompletion.updated_by == UpdaterUser.id, isouter=True)
        .join(Status, InstallCompletion.status_id == Status.value_id, isouter=True)
        .order_by(InstallCompletion.fab_id, InstallCompletion.id.desc())
    )

    result = await db.execute(query)
    rows = result.all()

    install_by_fab = {}
    for row in rows:
        install = row[0]
        if install.fab_id not in install_by_fab:
            install_by_fab[install.fab_id] = {
                "id": install.id,
                "fab_id": install.fab_id,
                "installer_id": install.installer_id,
                "installer_name": f"{row[1]} {row[2]}" if row[1] else None,
                "install_date": install.install_date.isoformat() if install.install_date else None,
                "completion_date": install.completion_date.isoformat() if install.completion_date else None,
                "total_sqft_installed": install.total_sqft_installed,
                "customer_signature": install.customer_signature,
                "completion_notes": install.completion_notes,
                "is_completed": install.is_completed,
                "install_confirm": install.is_confirmed,
                "status_id": install.status_id,
                "status_name": row[5],
                "created_at": install.created_at.isoformat() if install.created_at else None,
                "updated_at": install.updated_at.isoformat() if install.updated_at else None,
                "updated_by": install.updated_by,
                "updated_by_name": f"{row[3]} {row[4]}" if row[3] else None,
            }

    return install_by_fab

async def get_slabsmith_data(db: AsyncSession, fab_id: int) -> Optional[dict]:
    """Get the latest slabsmith data for a FAB"""
    from src.app.database.slab_smith import SlabSmith
    from src.app.database.file import File
    from sqlalchemy.orm import aliased
    
    UpdaterUser = aliased(User)
    
    query = select(
        SlabSmith,
        UpdaterUser.first_name.label("updater_first_name"),
        UpdaterUser.last_name.label("updater_last_name")
    ).where(SlabSmith.fab_id == fab_id)\
     .join(UpdaterUser, SlabSmith.updated_by == UpdaterUser.id, isouter=True)\
     .order_by(SlabSmith.fab_id, SlabSmith.id.desc())\
     .limit(1)
    
    result = await db.execute(query)
    row = result.first()
    
    if not row:
        return None
    
    slabsmith = row[0]
    updater_first = row[1]
    updater_last = row[2]
    
    # Get files if any
    files_data = []
    if slabsmith.file_ids:
        file_id_list = [int(fid.strip()) for fid in slabsmith.file_ids.split(",") if fid.strip()]
        if file_id_list:
            UploaderUser = aliased(User)
            files_query = (
                select(File, UploaderUser.first_name, UploaderUser.last_name)
                .join(UploaderUser, File.uploaded_by == UploaderUser.id, isouter=True)
                .where(File.id.in_(file_id_list))
            )
            files_result = await db.execute(files_query)
            for file_row in files_result.all():
                file = file_row[0]
                uploader_first = file_row[1]
                uploader_last = file_row[2]
                file_url = f"{BASE_URL}/api/v1/files/{file.id}/view"
                files_data.append({
                    "id": file.id,
                    "name": file.name,
                    "file_url": file_url,
                    "file_type": file.file_type,
                    "file_size": file.file_size,
                    "stage": file.stage,
                    "file_design": file.file_design,
                    "stage_name": file.stage_name,
                    "uploaded_by": file.uploaded_by,
                    "uploaded_by_name": f"{uploader_first} {uploader_last}" if uploader_first else None,
                    "created_by": file.uploaded_by,
                    "created_by_name": f"{uploader_first} {uploader_last}" if uploader_first else None,
                    "created_at": file.created_at.isoformat() if file.created_at else None
                })
    
    return {
        "id": slabsmith.id,
        "fab_id": slabsmith.fab_id,
        "slab_smith_type": slabsmith.slab_smith_type,
        "drafter_id": slabsmith.drafter_id,
        "start_date": slabsmith.start_date.isoformat() if slabsmith.start_date else None,
        "end_date": slabsmith.end_date.isoformat() if slabsmith.end_date else None,
        "total_sqft_completed": slabsmith.total_sqft_completed,
        "file_ids": slabsmith.file_ids,
        "files": files_data,
        "status_id": slabsmith.status_id,
        "created_at": slabsmith.created_at.isoformat() if slabsmith.created_at else None,
        "updated_at": slabsmith.updated_at.isoformat() if slabsmith.updated_at else None,
        "updated_by": slabsmith.updated_by,
        "updated_by_name": f"{updater_first} {updater_last}" if updater_first else None
    }

async def _batch_load_latest_revisions(db: AsyncSession, fab_ids: List[int]) -> dict:
    """Load the most recent revision for each FAB."""
    from sqlalchemy.orm import aliased
    
    RequestedByUser = aliased(User)
    AssignedToUser = aliased(User)
    UpdatedByUser = aliased(User)
    
    query = select(
        Revision,
        RequestedByUser.first_name.label("requested_by_first_name"),
        RequestedByUser.last_name.label("requested_by_last_name"),
        AssignedToUser.first_name.label("assigned_to_first_name"),
        AssignedToUser.last_name.label("assigned_to_last_name"),
        UpdatedByUser.first_name.label("updated_by_first_name"),
        UpdatedByUser.last_name.label("updated_by_last_name")
    ).where(Revision.fab_id.in_(fab_ids))\
     .join(RequestedByUser, Revision.requested_by == RequestedByUser.id, isouter=True)\
     .join(AssignedToUser, Revision.assigned_to == AssignedToUser.id, isouter=True)\
     .join(UpdatedByUser, Revision.updated_by == UpdatedByUser.id, isouter=True)\
     .order_by(Revision.fab_id, Revision.created_at.desc())
    
    result = await db.execute(query)
    rows = result.all()
    
    # Get all file IDs
    all_file_ids = set()
    for row in rows:
        rev = row[0]
        if rev.file_ids:
            all_file_ids.update(int(fid.strip()) for fid in rev.file_ids.split(",") if fid.strip())
    
    # Batch load files
    files_by_id = {}
    if all_file_ids:
        from src.app.database.file import File
        from sqlalchemy.orm import aliased as _aliased
        UploaderUser = _aliased(User)
        files_query = (
            select(File, UploaderUser.first_name, UploaderUser.last_name)
            .join(UploaderUser, File.uploaded_by == UploaderUser.id, isouter=True)
            .where(File.id.in_(all_file_ids))
        )
        files_result = await db.execute(files_query)
        for file_row in files_result.all():
            file = file_row[0]
            uploader_first = file_row[1]
            uploader_last = file_row[2]
            file_url = f"{BASE_URL}/api/v1/files/{file.id}/view"
            files_by_id[file.id] = {
                "id": file.id,
                "name": file.name,
                "file_url": file_url,
                "file_type": file.file_type,
                "file_size": file.file_size,
                "stage": file.stage,
                "file_design": file.file_design,
                "stage_name": file.stage_name,
                "uploaded_by": file.uploaded_by,
                "uploaded_by_name": f"{uploader_first} {uploader_last}" if uploader_first else None,
                "created_by": file.uploaded_by,
                "created_by_name": f"{uploader_first} {uploader_last}" if uploader_first else None,
                "created_at": file.created_at.isoformat() if file.created_at else None
            }
    
    # Group by FAB (get latest only)
    latest_revisions = {}
    for row in rows:
        rev = row[0]
        if rev.fab_id not in latest_revisions:
            files_data = []
            if rev.file_ids:
                file_id_list = [int(fid.strip()) for fid in rev.file_ids.split(",") if fid.strip()]
                files_data = [files_by_id[fid] for fid in file_id_list if fid in files_by_id]
            
            latest_revisions[rev.fab_id] = {
                "id": rev.id,
                "fab_id": rev.fab_id,
                "revision_type": rev.revision_type,
                "requested_by": rev.requested_by,
                "requested_by_name": f"{row[1]} {row[2]}" if row[1] else None,
                "assigned_to": rev.assigned_to,
                "assigned_to_name": f"{row[3]} {row[4]}" if row[3] else None,
                "scheduled_start_date": rev.scheduled_start_date.isoformat() if rev.scheduled_start_date else None,
                "scheduled_end_date": rev.scheduled_end_date.isoformat() if rev.scheduled_end_date else None,
                "actual_start_date": rev.actual_start_date.isoformat() if rev.actual_start_date else None,
                "actual_end_date": rev.actual_end_date.isoformat() if rev.actual_end_date else None,
                "revision_notes": rev.revision_notes,
                "is_completed": rev.is_completed,
                "status_id": rev.status_id,
                "file_ids": rev.file_ids,
                "files": files_data,
                "created_at": rev.created_at.isoformat() if rev.created_at else None,
                "updated_at": rev.updated_at.isoformat() if rev.updated_at else None,
                "updated_by": rev.updated_by,
                "updated_by_name": f"{row[5]} {row[6]}" if row[5] else None
            }
    
    return latest_revisions


async def _batch_load_pending_shop_revision_flags(db: AsyncSession, fab_ids: List[int]) -> dict:
    """Return a mapping of fab_id -> True when a pending shop revision exists."""
    if not fab_ids:
        return {}

    result = await db.execute(
        select(ShopRevision.fab_id)
        .where(
            ShopRevision.fab_id.in_(fab_ids),
            ShopRevision.revision_completed.is_(False),
        )
        .distinct()
    )
    return {row[0]: True for row in result.all()}


from src.app.database.drafting import DraftingSession, DraftingSessionNote  # add with other imports

async def _batch_load_drafting_sessions(db: AsyncSession, fab_ids: List[int]) -> dict:
    """Load the latest drafting session (and its notes) for each FAB."""
    # Fetch sessions ordered by latest first per fab
    session_rows = await db.execute(
        select(DraftingSession)
        .where(DraftingSession.fab_id.in_(fab_ids))
        .order_by(DraftingSession.fab_id, DraftingSession.id.desc())
    )
    sessions = session_rows.scalars().all()

    latest_by_fab = {}
    session_ids = []
    for s in sessions:
        if s.fab_id not in latest_by_fab:
            latest_by_fab[s.fab_id] = s
            session_ids.append(s.id)

    # Fetch notes for the chosen sessions
    notes_by_session = {}
    if session_ids:
        note_rows = await db.execute(
            select(DraftingSessionNote)
            .where(DraftingSessionNote.session_id.in_(session_ids))
            .order_by(DraftingSessionNote.timestamp.asc())
        )
        for n in note_rows.scalars().all():
            notes_by_session.setdefault(n.session_id, []).append({
                "timestamp": n.timestamp.isoformat() if n.timestamp else None,
                "action": n.action,
                "note": n.note,
                "sqft_drafted": n.sqft_drafted,
                "work_percentage_done": n.work_percentage_done,
            })

    # Build dict payload
    result = {}
    for fab_id, s in latest_by_fab.items():
        result[fab_id] = {
            "id": s.id,
            "fab_id": s.fab_id,
            "drafter_id": s.drafter_id,
            "status": s.status,
            "session_start_time": s.session_start_time.isoformat() if s.session_start_time else None,
            "session_end_time": s.session_end_time.isoformat() if s.session_end_time else None,
            "current_pause_start_time": s.current_pause_start_time.isoformat() if s.current_pause_start_time else None,
            "total_pause_duration": s.total_pause_duration,
            "total_time_spent": s.total_time_spent,
            "cumulative_sqft_drafted": s.cumulative_sqft_drafted,
            "work_percentage_done": s.work_percentage_done,
            "created_at": s.created_at.isoformat() if s.created_at else None,
            "updated_at": s.updated_at.isoformat() if s.updated_at else None,
            "notes": notes_by_session.get(s.id, []),
        }
    return result


async def _load_plans_for_fabs(db: AsyncSession, fab_ids: list[int]) -> dict[int, list[dict]]:
    if not fab_ids:
        return {}

    plans_result = await db.execute(
        select(ShopCutPlan).where(ShopCutPlan.fab_id.in_(fab_ids))
    )
    plans = plans_result.scalars().all()

    ws_ids = {p.workstation_id for p in plans}
    ps_ids = {p.planning_section_id for p in plans}
    user_ids = {p.user_id for p in plans}

    ws_map = {}
    if ws_ids:
        ws_result = await db.execute(select(WorkStation).where(WorkStation.id.in_(ws_ids)))
        ws_map = {w.id: w for w in ws_result.scalars().all()}

    ps_map = {}
    if ps_ids:
        ps_result = await db.execute(select(PlanningSection).where(PlanningSection.id.in_(ps_ids)))
        ps_map = {p.id: p for p in ps_result.scalars().all()}

    user_map = {}
    if user_ids:
        user_result = await db.execute(select(User).where(User.id.in_(user_ids)))
        user_map = {u.id: u for u in user_result.scalars().all()}

    by_fab = defaultdict(list)
    for p in plans:
        u = user_map.get(p.user_id)
        operator_name = None
        if u:
            operator_name = f"{u.first_name} {u.last_name}".strip() or u.username

        ws = ws_map.get(p.workstation_id)
        ps = ps_map.get(p.planning_section_id)

        by_fab[p.fab_id].append({
            "id": p.id,
            "sequence": p.sequence,
            "workstation_id": p.workstation_id,
            "workstation_name": getattr(ws, "name", None),
            "planning_section_id": p.planning_section_id,
            "plan_name": getattr(ps, "plan_name", None),
            "operator_id": p.user_id,
            "operator_name": operator_name,
            "estimated_hours": p.estimated_hours,
            "scheduled_start_date": p.scheduled_start_date,
            "actual_start_date": p.actual_start_date,
            "actual_end_date": p.actual_end_date,
            "work_percentage": p.work_percentage,
            "notes": p.notes,
        })

    return by_fab

def _resurface_plan_conditions(start: Optional[date] = None, end: Optional[date] = None) -> list:
    """A FAB's resurfacing plans, optionally only those scheduled to start within the dates."""
    conditions = [ShopCutPlan.planning_section_id == RESURFACING_SECTION_ID]
    if start:
        conditions.append(sa.cast(ShopCutPlan.scheduled_start_date, sa.Date) >= start)
    if end:
        conditions.append(sa.cast(ShopCutPlan.scheduled_start_date, sa.Date) <= end)
    return conditions


def _resurface_sort_columns(plan_date_start: Optional[date], plan_date_end: Optional[date]) -> dict:
    """Columns the shop's Resurfacing Status sorts over the whole list."""
    # The same dates the table shows: its first resurfacing plan, and the shop estimate or,
    # without one, the day the last plan ends (see _coalesce_shop_est_completion_date).
    first_plan_date = (
        select(func.min(ShopCutPlan.scheduled_start_date))
        .where(ShopCutPlan.fab_id == Fab.id, *_resurface_plan_conditions(plan_date_start, plan_date_end))
        .scalar_subquery()
    )
    last_plan_end = (
        select(func.max(func.coalesce(
            ShopCutPlan.scheduled_end_date,
            ShopCutPlan.scheduled_start_date + ShopCutPlan.estimated_hours * sa.literal_column("interval '1 hour'"),
        )))
        .where(ShopCutPlan.fab_id == Fab.id)
        .scalar_subquery()
    )
    return {
        **{
            name: FAB_SORT_COLUMNS[name]
            for name in ("fab_id", "fab_type", "job_no", "total_sq_ft", "pieces", "shop_date_schedule")
        },
        "plan_date": SortColumn(first_plan_date),
        "shop_est_date": SortColumn(sa.cast(sa.case(
            (Fab.shop_est_completion_date.isnot(None), Fab.shop_est_completion_date),
            (Fab.shop_est_completion_cleared_at.isnot(None), None),
            else_=last_plan_end,
        ), sa.Date)),
    }


async def _resurface_rows(db: AsyncSession, rows) -> List[dict]:
    """Resurface schedule rows as the dictionaries the list returns."""
    fab_ids = [row[0].id for row in rows if row[0] and row[0].id is not None]
    plans_map = await get_plans_map_for_fabs(db, fab_ids)
    notes_by_fab = await _batch_load_fab_notes(db, fab_ids)

    data = []
    for row in rows:
        fab = row[0]
        fab_dict = {
            k: (
                v.isoformat() if isinstance(v, (datetime, date))
                else (float(v) if isinstance(v, Decimal) else v)
            )
            for k, v in fab.__dict__.items()
            if not k.startswith("_")
        }

        sales_name = None
        if row.sales_first_name:
            sales_name = f"{row.sales_first_name} {row.sales_last_name}".strip()

        fab_dict["job_name"] = row.job_name
        fab_dict["job_number"] = row.job_number
        fab_dict["account_name"] = row.account_name
        fab_dict["account_number"] = row.account_number
        fab_dict["sales_person_name"] = sales_name
        fab_dict["stone_type_name"] = row.stone_type_name
        fab_dict["stone_color_name"] = row.stone_color_name
        fab_dict["stone_thickness_value"] = row.stone_thickness_value
        fab_dict["edge_name"] = row.edge_name
        fab_dict["status_name"] = row.status_name
        fab_dict["fab_notes"] = notes_by_fab.get(fab.id, [])
        
        # Attach plans array and computed shop-related fields
        plans = plans_map.get(fab.id, [])
        fab_dict["plans"] = plans
        
        stored_shop_est = (
            fab.shop_est_completion_date.date().isoformat()
            if fab.shop_est_completion_date
            else None
        )
        fab_dict["shop_est_completion_date"] = _coalesce_shop_est_completion_date(
            stored_shop_est,
            plans,
            fab.shop_est_completion_cleared_at,
        )
        
        # Compute progress fields from plans
        estimated_completion_date, percentage_completion = _compute_fab_progress_fields(plans)
        fab_dict["estimated_completion_date"] = estimated_completion_date
        fab_dict["percentage_completion"] = percentage_completion
        fab_dict["shop_current_stage"] = _get_shop_current_stage(plans)

        data.append(fab_dict)

    return data


@router.get("/resurface-schedule", response_model=SuccessResponse[dict])
async def get_resurface_schedule(
    skip: int = Query(0, ge=0, description="Number of records to skip"),
    limit: int = Query(100, ge=1, le=1000, description="Number of records to return"),
    search: Optional[str] = Query(None, description="Search value"),
    type: Optional[str] = Query(None, description="Field to apply search to: fab_id, job_number, job_name, account_name"),
    fab_type: Optional[str] = Query(None, description="Filter by fab type"),
    plan_date_start: Optional[date] = Query(None, description="Only FABs with a resurfacing plan scheduled to start on or after this date (YYYY-MM-DD)"),
    plan_date_end: Optional[date] = Query(None, description="Only FABs with a resurfacing plan scheduled to start on or before this date (YYYY-MM-DD)"),
    sort_by: Optional[str] = Query(None, description="Sort the whole list by a column: fab_id, fab_type, job_no, total_sq_ft, pieces, shop_date_schedule, shop_est_date, plan_date (with sort_dir). Without it: earliest office cut date first."),
    sort_dir: Optional[str] = Query(None, description="'asc' (default) or 'desc'; used with sort_by"),
    export_format: Optional[str] = Query(None, alias="format", description="'csv' downloads the list as a CSV file instead of JSON: one line per resurfacing plan, as the table shows it"),
    scope: Optional[str] = Query(None, description="With format=csv: 'all' for every FAB matching the filters (in the sort order), 'page' (default) for the requested page"),
    columns: Optional[str] = Query(None, description="With format=csv: comma-separated column ids, in the order the table shows them"),
    headers: Optional[str] = Query(None, description="With format=csv: JSON array of column headings, one per column"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Get all FABs where:
    - fab_type is RESURFACE
    - shop_date_schedule is set (not null)

    Enriched with label fields for frontend display.
    """
    from sqlalchemy.orm import aliased

    # Check the sort and export options before touching the list.
    order_by = order_by_for(_resurface_sort_columns(plan_date_start, plan_date_end), sort_by, sort_dir, Fab.id)
    export = export_mode(export_format, scope)
    export_columns: list = []
    skipped_columns: list = []
    export_set = fab_export_list("resurfacing_status")
    if export:
        export_columns, skipped_columns = resolve_export_columns(
            export_set.columns, export_set.default_columns, columns, headers
        )

    SalesUser = aliased(User)

    total_shop_plan_count = (
        select(func.count(ShopCutPlan.id))
        .where(ShopCutPlan.fab_id == Fab.id)
        .scalar_subquery()
    )
    completed_shop_plan_count = (
        select(func.count(ShopCutPlan.id))
        .where(
            ShopCutPlan.fab_id == Fab.id,
            func.coalesce(ShopCutPlan.work_percentage, 0) >= 100,
        )
        .scalar_subquery()
    )

    base_query = (
        select(
            Fab,
            BusinessJob.name.label("job_name"),
            BusinessJob.job_number.label("job_number"),
            Account.name.label("account_name"),
            Account.account_number.label("account_number"),
            SalesUser.first_name.label("sales_first_name"),
            SalesUser.last_name.label("sales_last_name"),
            StoneType.name.label("stone_type_name"),
            StoneColor.name.label("stone_color_name"),
            StoneThickness.thickness.label("stone_thickness_value"),
            Edge.name.label("edge_name"),
            Status.name.label("status_name"),
        )
        .select_from(Fab)
        .outerjoin(BusinessJob, Fab.job_id == BusinessJob.id)
        .outerjoin(Account, BusinessJob.account_id == Account.id)
        .outerjoin(SalesUser, Fab.sales_person_id == SalesUser.id)
        .outerjoin(StoneType, Fab.stone_type_id == StoneType.id)
        .outerjoin(StoneColor, Fab.stone_color_id == StoneColor.id)
        .outerjoin(StoneThickness, Fab.stone_thickness_id == StoneThickness.id)
        .outerjoin(Edge, Fab.edge_id == Edge.id)
        .outerjoin(Status, Fab.status_id == Status.value_id)
        .where(
            func.upper(sa.func.trim(Fab.fab_type)) == "RESURFACE",
            Fab.shop_date_schedule.isnot(None),
            # Keep FABs with no shop plans yet, or with at least one plan below 100%.
            # Exclude FABs only when all related shop plans are fully complete.
            or_(
                total_shop_plan_count == 0,
                completed_shop_plan_count < total_shop_plan_count,
            ),
        )
    )

    if fab_type:
        base_query = base_query.where(Fab.fab_type.ilike(f"%{fab_type}%"))
    if plan_date_start or plan_date_end:
        base_query = base_query.where(Fab.id.in_(
            select(ShopCutPlan.fab_id).where(*_resurface_plan_conditions(plan_date_start, plan_date_end))
        ))

    # Build search filter based on type (same behavior as get_fabs)
    search_filter = None
    if search and type:
        if type == "fab_id":
            search_filter = sa.cast(Fab.id, sa.String) == search
        elif type == "job_number":
            search_filter = job_number_search_condition(search)
        elif type == "job_name":
            search_filter = BusinessJob.name.ilike(f"%{search}%")
        elif type == "account_name":
            search_filter = Account.name.ilike(f"%{search}%")
    else:
        search_filter = None

    if search_filter is not None:
        base_query = base_query.where(search_filter)
    elif search:
        search_term = f"%{search}%"
        base_query = base_query.where(
            or_(
                sa.cast(Fab.id, sa.String) == search,
                BusinessJob.name.ilike(search_term),
                BusinessJob.job_number == search,
            )
        )

    total_result = await db.execute(
        select(func.count()).select_from(base_query.subquery())
    )
    total = total_result.scalar() or 0

    ordered_query = base_query.order_by(
        *(order_by or (Fab.shop_date_schedule.asc(), Fab.id.desc()))
    )

    def lines(fabs: List[dict]) -> List[dict]:
        return resurfacing_status_lines(fabs, plan_date_start, plan_date_end)

    if export == "all":
        ensure_within_export_limit(total)
        rows = (await db.execute(ordered_query)).all()
        export_rows = []
        for start in range(0, len(rows), EXPORT_BATCH_SIZE):
            export_rows += lines(await _resurface_rows(db, rows[start:start + EXPORT_BATCH_SIZE]))
        return csv_response(
            export_set.filename, stream_csv(export_columns, _one_export_batch(export_rows)), skipped_columns,
            row_count=len(export_rows),
        )

    rows = (await db.execute(ordered_query.offset(skip).limit(limit))).all()
    data = await _resurface_rows(db, rows)

    if export == "page":
        page_rows = lines(data)
        return csv_response(
            export_set.filename, stream_csv(export_columns, _one_export_batch(page_rows)), skipped_columns,
            row_count=len(page_rows),
        )

    return success_response(
        {
            "total": total,
            "page": (skip // limit) + 1 if limit > 0 else 1,
            "per_page": limit,
            "data": data
        },
        "Resurface schedule fetched successfully"
    )


# Cost of Stone columns the server sorts over the whole queue (its query joins the job and account only).
COST_OF_STONE_SORT_COLUMNS = {
    name: FAB_SORT_COLUMNS[name]
    for name in ("fab_id", "fab_type", "job_no", "job_name", "acct_name", "total_sq_ft", "revenue", "sct_completed_date")
}


def _cost_of_stone_row(row) -> dict:
    """One Cost of Stone queue row as the list returns it."""
    sct_completed_dt = row.sct_completed_date
    return {
        "fab_id": row.fab_id,
        "fab_type": row.fab_type,
        "job_number": row.job_number,
        "job_name": row.job_name,
        "account_name": row.account_name,
        "stone_type_name": row.stone_type_name,
        "stone_color_name": row.stone_color_name,
        "edge_name": row.edge_name,
        "stone_thickness_value": row.stone_thickness_value,
        "input_area": row.input_area,
        "fab_info": row.fab_info,
        "total_sqft": float(row.total_sqft) if row.total_sqft is not None else None,
        "revenue": float(row.revenue) if row.revenue is not None else None,
        "cost_of_stone": float(row.cost_of_stone) if row.cost_of_stone is not None else None,
        "sct_completed_date": sct_completed_dt.isoformat() if sct_completed_dt else None,
        "is_cost_of_stone_editable": True,
    }


@router.get("/fabs/cost-of-stone", response_model=SuccessResponse[dict])
async def get_fabs_cost_of_stone_queue(
    skip: int = Query(0, ge=0, description="Number of records to skip"),
    limit: int = Query(100, ge=1, le=1000, description="Number of records to return"),
    search: Optional[str] = Query(None, description="Search value"),
    type: Optional[str] = Query(None, description="Field to apply search to: fab_id, job_number, fab_info, account_name"),
    fab_type: Optional[str] = Query(None, description="Filter by fab type"),
    date_filter: Optional[str] = Query(None, description="Predefined date filter: today, this_week, last_week, this_month, last_month, next_week, next_month"),
    sct_completed_start: Optional[date] = Query(None, description="Filter by sct_completed_date on or after this date (YYYY-MM-DD)"),
    sct_completed_end: Optional[date] = Query(None, description="Filter by sct_completed_date on or before this date (YYYY-MM-DD)"),
    sort_by: Optional[str] = Query(None, description="Sort the whole queue by a column: fab_id, fab_type, job_no, job_name, acct_name, total_sq_ft, revenue, sct_completed_date (with sort_dir). Without it: oldest SCT completion first."),
    sort_dir: Optional[str] = Query(None, description="'asc' (default) or 'desc'; used with sort_by"),
    export_format: Optional[str] = Query(None, alias="format", description="'csv' downloads the queue as a CSV file instead of JSON"),
    scope: Optional[str] = Query(None, description="With format=csv: 'all' for every FAB matching the filters (in the sort order), 'page' (default) for the requested page"),
    columns: Optional[str] = Query(None, description="With format=csv: comma-separated column ids, in the order the table shows them"),
    headers: Optional[str] = Query(None, description="With format=csv: JSON array of column headings, one per column"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Queue endpoint for entering cost_of_stone values.

    Includes FABs where:
    1) cost_of_stone is blank (NULL/empty string), but not 0
    2) sct_completed is true OR sct_needed is false
    Returns rows grouped by sct_completed_date.
    """
    _ = current_user

    # Check the sort and export options before touching the queue.
    order_by = order_by_for(COST_OF_STONE_SORT_COLUMNS, sort_by, sort_dir, Fab.id) if sort_by else None
    export = export_mode(export_format, scope)
    export_columns: list = []
    skipped_columns: list = []
    export_set = fab_export_list("cost_of_stone")
    if export:
        export_columns, skipped_columns = resolve_export_columns(
            export_set.columns, export_set.default_columns, columns, headers
        )

    base_query = (
        select(
            Fab.id.label("fab_id"),
            Fab.fab_type.label("fab_type"),
            BusinessJob.job_number.label("job_number"),
            BusinessJob.name.label("job_name"),
            Account.name.label("account_name"),
            StoneType.name.label("stone_type_name"),
            StoneColor.name.label("stone_color_name"),
            Edge.name.label("edge_name"),
            StoneThickness.thickness.label("stone_thickness_value"),
            Fab.input_area.label("input_area"),
            Fab.input_area.label("fab_info"),
            Fab.total_sqft.label("total_sqft"),
            Fab.revenue.label("revenue"),
            Fab.cost_of_stone.label("cost_of_stone"),
            Fab.sct_completed_date.label("sct_completed_date"),
        )
        .select_from(Fab)
        .outerjoin(BusinessJob, Fab.job_id == BusinessJob.id)
        .outerjoin(Account, BusinessJob.account_id == Account.id)
        .outerjoin(StoneType, Fab.stone_type_id == StoneType.id)
        .outerjoin(StoneColor, Fab.stone_color_id == StoneColor.id)
        .outerjoin(Edge, Fab.edge_id == Edge.id)
        .outerjoin(StoneThickness, Fab.stone_thickness_id == StoneThickness.id)
        .where(
            or_(
                Fab.sct_completed.is_(True),
                Fab.sct_needed.is_(False),
            ),
            or_(
                Fab.cost_of_stone.is_(None),
                func.trim(sa.cast(Fab.cost_of_stone, sa.String)) == "",
            ),
            or_(
                Fab.fab_type.is_(None),
                func.upper(sa.func.trim(Fab.fab_type)).notin_(["RESURFACE", "PUNCHOUT-AG", "PUNCHOUT-BILLABLE"]),
            ),
        )
    )

    base_query = _apply_date_field_filter(
        base_query,
        Fab.sct_completed_date,
        date_filter,
        sct_completed_start,
        sct_completed_end,
    )

    if fab_type:
        base_query = base_query.where(Fab.fab_type.ilike(f"%{fab_type}%"))

    search_filter = None
    if search and type:
        if type == "fab_id":
            search_filter = sa.cast(Fab.id, sa.String) == search
        elif type == "job_number":
            search_filter = job_number_search_condition(search)
        elif type == "fab_info":
            search_filter = Fab.input_area.ilike(f"%{search}%")
        elif type == "account_name":
            search_filter = Account.name.ilike(f"%{search}%")

    if search_filter is not None:
        base_query = base_query.where(search_filter)
    elif search:
        search_term = f"%{search}%"
        base_query = base_query.where(
            or_(
                sa.cast(Fab.id, sa.String) == search,
                sa.cast(BusinessJob.job_number, sa.String) == search,
                Fab.input_area.ilike(search_term),
            )
        )

    total_result = await db.execute(select(func.count()).select_from(base_query.subquery()))
    total = total_result.scalar() or 0

    # A sorted column orders the whole queue; otherwise oldest SCT completion first, as before.
    ordered_query = base_query.order_by(
        *(order_by or (Fab.sct_completed_date.asc().nulls_last(), Fab.id.desc()))
    )

    if export == "all":
        ensure_within_export_limit(total)
        export_rows = [_cost_of_stone_row(row) for row in (await db.execute(ordered_query)).all()]
        return csv_response(
            export_set.filename, stream_csv(export_columns, _one_export_batch(export_rows)), skipped_columns,
            row_count=len(export_rows),
        )

    result = await db.execute(ordered_query.offset(skip).limit(limit))
    rows = result.all()

    if export == "page":
        page_rows = [_cost_of_stone_row(row) for row in rows]
        return csv_response(
            export_set.filename, stream_csv(export_columns, _one_export_batch(page_rows)), skipped_columns,
            row_count=len(page_rows),
        )

    data = []
    grouped_rows = defaultdict(list)
    for row in rows:
        sct_completed_dt = row.sct_completed_date
        group_key = sct_completed_dt.date().isoformat() if sct_completed_dt else "unknown"

        row_data = _cost_of_stone_row(row)

        data.append(row_data)
        grouped_rows[group_key].append(row_data)

    grouped_by_sct_completed_date = [
        {
            "sct_completed_date": date_key,
            "count": len(items),
            "rows": items,
        }
        for date_key, items in grouped_rows.items()
    ]

    return success_response(
        {
            "total": total,
            "page": (skip // limit) + 1 if limit > 0 else 1,
            "per_page": limit,
            "data": data,
            "grouped_by_sct_completed_date": grouped_by_sct_completed_date,
        },
        "Cost of stone queue fetched successfully",
    )


@router.patch("/fabs/{fab_id}/cost-of-stone", response_model=SuccessResponse[dict])
async def update_fab_cost_of_stone(
    fab_id: int,
    fab_data: FabUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Update only cost_of_stone for a FAB row in the cost-of-stone queue."""

    if fab_data.cost_of_stone is None:
        return error_response("cost_of_stone is required", 400)

    result = await db.execute(select(Fab).where(Fab.id == fab_id))
    fab = result.scalar_one_or_none()
    if not fab:
        return error_response("Fab not found", 404)

    try:
        cost_value = float(fab_data.cost_of_stone)
    except (TypeError, ValueError):
        return error_response("Invalid cost_of_stone value", 400)

    changes = audit.ChangeLog(db, current_user).watch(
        fab, "fab_cost_of_stone", f"Cost of stone entered for FAB {fab.id}"
    )
    fab.cost_of_stone = cost_value

    try:
        revenue_value = float(fab.revenue) if fab.revenue is not None else 0.0
    except (TypeError, ValueError):
        revenue_value = 0.0
    fab.gp = round(revenue_value - cost_value, 2)

    fab.updated_at = app_now()
    fab.updated_by = current_user.id

    await changes.save()
    await db.commit()
    await db.refresh(fab)

    return success_response(
        {
            "fab_id": fab.id,
            "cost_of_stone": float(fab.cost_of_stone) if fab.cost_of_stone is not None else None,
            "gp": float(fab.gp) if fab.gp is not None else None,
            "removed_from_queue": True,
        },
        "Cost of stone updated successfully",
    )
