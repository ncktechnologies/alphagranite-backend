"""Stop a FAB from changing stage while someone is timing work on it.

Call :func:`assert_no_running_timers_for_stage_move` right before a user-initiated
``fab.current_stage = ...``. It does nothing when the stage isn't actually changing,
so endpoints that only sometimes move the stage can call it unconditionally.

Only *running* timers block. Paused or on-hold timers don't, and neither do legacy
rows whose status was imported as ``IN_PROGRESS`` (no running clock behind them).
Automatic moves that close timers themselves (delete/archive, list-side clean-ups)
must not call this.
"""

from typing import Optional

from sqlalchemy import and_, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from src.app.database.cnc import CNCDraftingSession
from src.app.database.drafting import DraftingSession
from src.app.database.fab import Fab
from src.app.database.final_programming import FinalProgrammingSession
from src.app.database.installer_job_timer_session import InstallerJobTimerSession
from src.app.database.operator_job_timer_session import OperatorJobTimerSession
from src.app.database.shop_cut_plan import ShopCutPlan
from src.app.database.shop_cut_plan_timer_session import ShopCutPlanTimerSession
from src.app.database.slab_smith import SlabSmithSession
from src.app.database.templater_job_timer_session import TemplaterJobTimerSession
from src.app.database.user import User
from src.app.utils.helpers import error_response

# FAB-level timers: (key, label, session model, column holding the person, running status)
_FAB_TIMERS = (
    ("drafting", "Drafting", DraftingSession, DraftingSession.drafter_id, "drafting"),
    ("cnc", "CNC Programming", CNCDraftingSession, CNCDraftingSession.drafter_id, "drafting"),
    ("final_programming", "Final Programming", FinalProgrammingSession, FinalProgrammingSession.user_id, "active"),
    ("slabsmith", "SlabSmith", SlabSmithSession, SlabSmithSession.user_id, "active"),
)

# Job timers can be started for one FAB or for the whole job (fab_id empty).
_JOB_TIMERS = (
    ("operator", "Shop", OperatorJobTimerSession, OperatorJobTimerSession.operator_id),
    ("installer", "Install", InstallerJobTimerSession, InstallerJobTimerSession.installer_id),
    ("templater", "Templating", TemplaterJobTimerSession, TemplaterJobTimerSession.templater_id),
)


def _person_name(first_name, last_name, username, user_id) -> str:
    full_name = f"{first_name or ''} {last_name or ''}".strip()
    return full_name or username or f"User #{user_id}"


async def running_timers_on_fab(db: AsyncSession, fab: Fab) -> list[dict]:
    """Every running timer on *fab*: ``[{timer, label, fab_id, user_id, user_name}]``."""
    found: list[tuple[str, str, Optional[int]]] = []

    for key, label, model, user_column, running_status in _FAB_TIMERS:
        rows = await db.execute(
            select(user_column).where(model.fab_id == fab.id, model.status == running_status)
        )
        found.extend((key, label, user_id) for (user_id,) in rows.all())

    for key, label, model, user_column in _JOB_TIMERS:
        rows = await db.execute(
            select(user_column).where(
                model.status == "running",
                or_(
                    model.fab_id == fab.id,
                    and_(model.fab_id.is_(None), model.job_id == fab.job_id),
                ),
            )
        )
        found.extend((key, label, user_id) for (user_id,) in rows.all())

    rows = await db.execute(
        select(ShopCutPlanTimerSession.operator_id)
        .join(ShopCutPlan, ShopCutPlan.id == ShopCutPlanTimerSession.shop_cut_plan_id)
        .where(ShopCutPlan.fab_id == fab.id, ShopCutPlanTimerSession.status == "running")
    )
    found.extend(("shop_cut_plan", "Shop cut plan", user_id) for (user_id,) in rows.all())

    if not found:
        return []

    user_ids = sorted({user_id for _key, _label, user_id in found if user_id is not None})
    names: dict[int, str] = {}
    if user_ids:
        user_rows = await db.execute(
            select(User.id, User.first_name, User.last_name, User.username).where(User.id.in_(user_ids))
        )
        names = {row[0]: _person_name(row[1], row[2], row[3], row[0]) for row in user_rows.all()}

    timers: list[dict] = []
    seen: set[tuple[str, Optional[int]]] = set()
    for key, label, user_id in found:
        if (key, user_id) in seen:
            continue
        seen.add((key, user_id))
        timers.append(
            {
                "timer": key,
                "label": label,
                "fab_id": fab.id,
                "user_id": user_id,
                "user_name": names.get(user_id) or (f"User #{user_id}" if user_id else "Unknown user"),
            }
        )
    return timers


async def assert_no_running_timers_for_stage_move(
    db: AsyncSession,
    fab: Optional[Fab],
    new_stage: Optional[str],
) -> None:
    """Raise HTTP 409 if *fab* would change stage while a timer is running on it.

    The 409 body is ``{"success": False, "message": ..., "details": {"fab_id", "running_timers"}}``;
    the message reads e.g. "FAB #12 can't change stage while a timer is running: Drafting timer
    running – Jane Smith. Stop the timer first."
    """
    if fab is None or fab.id is None or not new_stage or new_stage == fab.current_stage:
        return

    timers = await running_timers_on_fab(db, fab)
    if not timers:
        return

    running = "; ".join(f"{t['label']} timer running – {t['user_name']}" for t in timers)
    noun = "a timer is" if len(timers) == 1 else "timers are"
    raise error_response(
        f"FAB #{fab.id} can't change stage while {noun} running: {running}. Stop the timer first.",
        409,
        details={"fab_id": fab.id, "running_timers": timers},
    )
