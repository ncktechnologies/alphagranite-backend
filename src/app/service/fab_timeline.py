"""Stage timeline of a FAB: how long it spent in each stage, on the Job side and the Shop side.

Odyssey keeps no log of stage moves. What it does keep is a completion date for each
stage on the FAB (the dates the Turnaround Times report already uses), the shop plans
with their actual start and finish, the timer sessions, and the audit trail of the
hold toggle. The timeline is built from those and nothing else, so every figure can be
traced back to a date on the FAB.

Days are WORKING days (Monday to Friday, Chicago calendar days) counted with
``service/business_days.py``, exactly as the Turnaround Times and Service Level reports
count them. Each stage that Turnaround Times reports uses the same two dates and the
same counting rule here, so the figures are equal for the same FAB
(``tests/test_fab_timeline_reconciliation.py`` holds the two together).

Stage -> source
===============

Counted in the Job-side / Shop-side totals (these follow one another, so no day is
counted twice):

================== ===== ===================================== ====================================== ==================
Stage              Side  Entered                               Exited                                 Turnaround Times
================== ===== ===================================== ====================================== ==================
Templating         Job   fabs.created_at                       fabs.template_completed_date           (not reported)
Pre-draft review   Job   fabs.template_completed_date          fabs.predraft_completed_date           predraft_days
Drafting           Job   fabs.predraft_completed_date          fabs.draft_completed_date              draft_days [1]
SCT                Job   fabs.draft_completed_date             fabs.sales_ct_completed_date, else     sct_days
                                                               fabs.sct_completed_date
Final Programming  Job   SCT exit (above)                      fabs.final_programming_completed_date  final_prog_days
CNC Programming    Job   fabs.final_programming_completed_date latest cnc_draftings.drafter_end_date  cnc_days
Cut                Shop  fabs.shop_date_schedule               latest shop_cut_plans.actual_end_date  cut_days
                                                               of the CUT - SAW / CUT - WJ plans
Fabrication        Shop  Cut exit (above)                      fabs.shop_est_completion_date [2]      fab_days
================== ===== ===================================== ====================================== ==================

Shown, but NOT added to the totals (they run inside the stages above):

================== ===== ===================================== ====================================== ==================
SlabSmith          Job   fabs.draft_completed_date             fabs.slabsmith_completed_date          slabsmith_days
Revisions          Job   latest revision's actual_start_date,  fabs.revision_completed_date           revision_days
                         else scheduled_start_date, else
                         created_at
Shop activity      Shop  first shop_cut_plans.actual_start_date last actual_end_date, once every plan (not reported)
(one per planning        of that planning section              of the section is at 100%
section: CUT - SAW,
EDGING, CNC, ...)
================== ===== ===================================== ====================================== ==================

Reported separately (not Job side, not Shop side):

================== ======= =================================== ====================================== ==================
Install            Install fabs.shop_est_completion_date       latest install_completions             (not reported)
                                                               .completion_date
================== ======= =================================== ====================================== ==================

[1] Drafting counts any part of a working day as a full day
    (``business_days_between_count_partial_day_as_full``), as Turnaround Times does.
[2] A date in the future isn't time spent yet: the stage is shown as still in progress
    and counted up to now. This is the one place a FAB that is still in the shop can
    differ from Turnaround Times, which counts up to the estimated date.
    The estimated date is also a plan, not a measurement: without a finished cut there
    is no Fabrication stage at all (Turnaround Times shows no fab_days then either).

Stages with no date recorded in Odyssey (Draft review, Cost of stone, Resurfacing, WJ
programming/scheduling) are left out rather than estimated.

Still in progress
=================
A stage with a start but no finish is counted up to now only when the FAB is in that
stage right now (``fabs.current_stage``). Otherwise the stage is left out: a missing
date is not treated as "still running".

On hold
=======
Hold periods come from the audit trail of ``PATCH /fabs/{id}/hold`` (``audit_trails``:
the request path, its ``on_hold`` query value and a 2xx response). The days on hold
that fall inside a stage are reported next to the stage; they are NOT taken out of the
stage's days, so the days still equal Turnaround Times. A hold from before the audit
trail recorded the toggle can't be seen and counts as 0.

Hands-on time
=============
``active_work_minutes`` is timer time: templater timers (Templating), drafting sessions
(Drafting, or Revisions when the session started after drafting was completed),
SlabSmith, Final Programming and CNC programming sessions, shop plan timers and shop
operator timers (Cut when the planning section is a cut section, otherwise
Fabrication), installer timers (Install). Timers started for a whole job (no FAB) are
left out. A timer that is running right now is counted up to its last pause.
``waiting_minutes`` is the rest of the stage's weekday time that isn't on hold.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, time
from typing import Iterable, Optional, Sequence

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.database.account import Account
from src.app.database.audit_trail import AuditTrail
from src.app.database.business_job import BusinessJob
from src.app.database.fab import Fab
from src.app.database.installer_job_timer_session import InstallerJobTimerSession
from src.app.database.operator_job_timer_session import OperatorJobTimerSession
from src.app.database.shop_cut_plan import ShopCutPlan
from src.app.database.shop_cut_plan_timer_session import ShopCutPlanTimerSession
from src.app.database.status import Status
from src.app.database.templater_job_timer_session import TemplaterJobTimerSession
from src.app.database.work_station import WorkStation
from src.app.interface.generated_schemas import (
    CNCDrafting,
    CNCDraftingSession,
    DraftingSession,
    FinalProgrammingSession,
    InstallCompletion,
    PlanningSection,
    Revision,
    SlabSmithSession,
)
from src.app.service.business_days import (
    business_days_between,
    business_days_between_count_partial_day_as_full,
    business_seconds_between,
)
from src.app.utils.helpers import to_app_tz

JOB_SIDE = "job"
SHOP_SIDE = "shop"
INSTALL_SIDE = "install"
SIDE_LABELS = {JOB_SIDE: "Job side", SHOP_SIDE: "Shop side", INSTALL_SIDE: "Install"}

# Lowercased planning section names of the two cut activities (same list as routers/fabs.py
# CUT_PLAN_NAMES, which the Turnaround Times report uses for the cut end date).
CUT_PLAN_NAMES = ("cut - saw", "cut", "cut - wj", "wj")

# Slugs an on-hold status may carry; without one, value_id 0 is on hold (the convention
# PATCH /fabs/{id}/hold uses).
_HOLD_STATUS_SLUGS = ("on_hold", "on-hold", "onhold", "hold")
_HOLD_PATH = re.compile(r"/fabs/(\d+)/hold/?$")
# Hold events recorded by service/fab_hold.py: (put on hold, released).
_HOLD_EVENT_OPERATIONS = ("fab_hold", "fab_release")
_FAB_ID_BATCH = 5000


@dataclass(frozen=True)
class StageDef:
    key: str
    label: str
    side: str
    # False: shown but not added to the side totals (runs inside another stage, or Install).
    in_total: bool
    # The Turnaround Times column this stage equals for the same FAB.
    turnaround_field: Optional[str] = None
    partial_day_counts_as_full: bool = False
    source: str = ""
    inside_note: Optional[str] = None


# Stage -> side mapping. Change a stage's side here (AG to confirm CNC Programming).
STAGES: tuple[StageDef, ...] = (
    StageDef("templating", "Templating", JOB_SIDE, True, None,
             source="FAB created → template completed"),
    StageDef("pre_draft_review", "Pre-draft review", JOB_SIDE, True, "predraft_days",
             source="Template completed → pre-draft review completed"),
    StageDef("drafting", "Drafting", JOB_SIDE, True, "draft_days", partial_day_counts_as_full=True,
             source="Pre-draft review completed → drafting completed (part of a day counts as a day)"),
    StageDef("sales_ct", "SCT", JOB_SIDE, True, "sct_days",
             source="Drafting completed → SCT completed"),
    StageDef("slab_smith", "SlabSmith", JOB_SIDE, False, "slabsmith_days",
             source="Drafting completed → SlabSmith completed",
             inside_note="Runs alongside SCT and Final Programming; not added to the totals again."),
    StageDef("revision", "Revisions", JOB_SIDE, False, "revision_days",
             source="Latest revision started → revision completed",
             inside_note="Happens while the FAB is in SCT; not added to the totals again."),
    StageDef("final_programming", "Final Programming", JOB_SIDE, True, "final_prog_days",
             source="SCT completed → final programming completed"),
    StageDef("cnc_programming", "CNC Programming", JOB_SIDE, True, "cnc_days",
             source="Final programming completed → CNC programming completed"),
    StageDef("cut", "Cut", SHOP_SIDE, True, "cut_days",
             source="Shop date → last cut plan (saw / waterjet) finished"),
    StageDef("fabrication", "Fabrication", SHOP_SIDE, True, "fab_days",
             source="Last cut plan finished → shop est. completion date"),
    StageDef("install", "Install", INSTALL_SIDE, False, None,
             source="Shop est. completion date → install completed",
             inside_note="Reported separately from the Job side and the Shop side."),
)
STAGE_BY_KEY = {stage.key: stage for stage in STAGES}
STAGE_ORDER = {stage.key: index for index, stage in enumerate(STAGES)}
SHOP_ACTIVITY_PREFIX = "shop_plan:"
_SHOP_ACTIVITY_NOTE = "Part of the Shop side; already inside Cut / Fabrication, so not added again."


@dataclass
class ShopPlanFacts:
    plan_name: str
    actual_start: Optional[datetime]
    actual_end: Optional[datetime]
    work_percentage: int = 0
    work_seconds: int = 0


@dataclass
class FabFacts:
    """Everything the timeline needs about one FAB, read from the database once."""

    fab_id: int
    job_id: Optional[int] = None
    job_number: Optional[str] = None
    job_name: Optional[str] = None
    account_id: Optional[int] = None
    account_name: Optional[str] = None
    fab_type: Optional[str] = None
    input_area: Optional[str] = None
    current_stage: Optional[str] = None
    on_hold_now: bool = False
    is_migrated: bool = False
    template_needed: bool = True
    final_programming_expected: bool = True
    created_at: Optional[datetime] = None
    template_completed_date: Optional[datetime] = None
    predraft_completed_date: Optional[datetime] = None
    draft_completed_date: Optional[datetime] = None
    slabsmith_completed_date: Optional[datetime] = None
    sct_date: Optional[datetime] = None
    revision_start_date: Optional[datetime] = None
    revision_completed_date: Optional[datetime] = None
    final_programming_completed_date: Optional[datetime] = None
    cnc_date: Optional[datetime] = None
    shop_date_schedule: Optional[datetime] = None
    cut_end_date: Optional[datetime] = None
    shop_est_completion_date: Optional[datetime] = None
    install_completed_date: Optional[datetime] = None
    # Timer seconds per stage key (see "Hands-on time" in the module docstring).
    work_seconds: dict[str, int] = field(default_factory=dict)
    # (start, end); end None = still on hold.
    hold_periods: list[tuple[datetime, Optional[datetime]]] = field(default_factory=list)
    shop_plans: list[ShopPlanFacts] = field(default_factory=list)


@dataclass
class StageInterval:
    stage: str
    label: str
    side: str
    kind: str  # "stage" | "shop_activity" | "install"
    in_total: bool
    entered_at: Optional[datetime]
    exited_at: Optional[datetime]
    is_open: bool
    working_days: Optional[int]
    on_hold_days: int
    elapsed_minutes: Optional[int]
    active_work_minutes: int
    on_hold_minutes: int
    waiting_minutes: Optional[int]
    source: str
    note: Optional[str] = None
    turnaround_field: Optional[str] = None
    expected_exit_at: Optional[datetime] = None

    def as_dict(self) -> dict:
        return {
            "stage": self.stage,
            "label": self.label,
            "side": self.side,
            "kind": self.kind,
            "in_total": self.in_total,
            "entered_at": _iso(self.entered_at),
            "exited_at": _iso(self.exited_at),
            "expected_exit_at": _iso(self.expected_exit_at),
            "is_open": self.is_open,
            "working_days": self.working_days,
            "on_hold_days": self.on_hold_days,
            "elapsed_minutes": self.elapsed_minutes,
            "active_work_minutes": self.active_work_minutes,
            "on_hold_minutes": self.on_hold_minutes,
            "waiting_minutes": self.waiting_minutes,
            "source": self.source,
            "note": self.note,
            "turnaround_field": self.turnaround_field,
        }


@dataclass
class FabTimeline:
    facts: FabFacts
    intervals: list[StageInterval]
    # None = nothing recorded on that side yet.
    job_days: Optional[int]
    shop_days: Optional[int]
    install_days: Optional[int]
    on_hold_days: int
    job_active_work_minutes: int
    shop_active_work_minutes: int
    waiting_minutes: int
    notes: list[str]

    @property
    def total_days(self) -> Optional[int]:
        """Job side + Shop side, by definition."""
        if self.job_days is None and self.shop_days is None:
            return None
        return (self.job_days or 0) + (self.shop_days or 0)

    @property
    def active_work_minutes(self) -> int:
        return self.job_active_work_minutes + self.shop_active_work_minutes

    @property
    def stage_intervals(self) -> list[StageInterval]:
        """Job-side and Shop-side stages (no shop activity detail, no Install)."""
        return [interval for interval in self.intervals if interval.kind == "stage"]

    @property
    def open_interval(self) -> Optional[StageInterval]:
        for interval in self.intervals:
            if interval.is_open and interval.in_total:
                return interval
        return next((interval for interval in self.intervals if interval.is_open), None)

    def stage_days(self) -> dict[str, Optional[int]]:
        return {interval.stage: interval.working_days for interval in self.intervals if interval.kind != "shop_activity"}

    def top_stages(self, count: int = 3) -> list[dict]:
        ranked = sorted(
            (interval for interval in self.stage_intervals if interval.working_days),
            key=lambda interval: (-interval.working_days, STAGE_ORDER.get(interval.stage, 99)),
        )
        return [
            {"stage": interval.stage, "label": interval.label, "side": interval.side, "days": interval.working_days}
            for interval in ranked[:count]
        ]


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat(timespec="seconds") if value else None


def _aware(value) -> Optional[datetime]:
    """Chicago-aware datetime; a plain date is read as midnight."""
    if value is None:
        return None
    if not isinstance(value, datetime):
        value = datetime.combine(value, time.min)
    return to_app_tz(value)


def _normalized_stage(value: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (value or "").strip().lower()).strip("_")


def current_stage_keys(facts: FabFacts) -> set[str]:
    """The timeline stages the FAB can be sitting in right now, from fabs.current_stage."""
    stage = _normalized_stage(facts.current_stage)
    if not stage:
        return set()
    if "pre_draft" in stage or "predraft" in stage:
        return {"pre_draft_review"}
    if "shop_revision" in stage:
        return set()
    if "revision" in stage:
        return {"sales_ct", "revision"}
    if "slab_smith" in stage or "slabsmith" in stage:
        # SlabSmith sits between SCT and Final Programming: which of the two is running
        # depends on whether SCT has been completed yet.
        return {"slab_smith", "sales_ct" if facts.sct_date is None else "final_programming"}
    if stage in {"sct", "sales_ct", "sales_check", "salesct"} or "sales_ct" in stage:
        return {"sales_ct"}
    if stage == "cut_list" or "final_program" in stage:
        return {"final_programming"} if facts.final_programming_expected else set()
    if "cnc" in stage:
        return {"cnc_programming"}
    if "draft" in stage:
        return {"drafting"}
    if "templat" in stage:
        return {"templating"}
    if stage == "shop":
        return {"cut", "fabrication", "shop_activity"}
    if stage.startswith("install"):
        return {"install"}
    return set()


def _count_days(stage: StageDef, start: datetime, end: datetime) -> int:
    if stage.partial_day_counts_as_full:
        return business_days_between_count_partial_day_as_full(start, end) or 0
    return business_days_between(start, end) or 0


def _hold_overlap(
    hold_periods: Sequence[tuple[datetime, Optional[datetime]]],
    start: datetime,
    end: datetime,
    now: datetime,
) -> tuple[int, int]:
    """(working days, weekday seconds) on hold between start and end."""
    days = 0
    seconds = 0.0
    for hold_start, hold_end in hold_periods:
        overlap_start = max(hold_start, start)
        overlap_end = min(hold_end or now, end)
        if overlap_end <= overlap_start:
            continue
        days += business_days_between(overlap_start, overlap_end) or 0
        seconds += business_seconds_between(overlap_start, overlap_end)
    return days, int(seconds)


def _make_interval(
    *,
    key: str,
    label: str,
    side: str,
    kind: str,
    in_total: bool,
    stage: Optional[StageDef],
    entered: Optional[datetime],
    exited: Optional[datetime],
    may_be_open: bool,
    facts: FabFacts,
    now: datetime,
    work_seconds: int,
    source: str,
    note: Optional[str],
) -> Optional[StageInterval]:
    if entered is not None and entered > now:
        return None  # scheduled, not started
    expected_exit = None
    if exited is not None and exited > now:
        # A planned date in the future: the stage is still running.
        expected_exit, exited, may_be_open = exited, None, True
    if exited is None and (entered is None or not may_be_open):
        return None

    is_open = exited is None
    end = now if is_open else exited
    notes = [note] if note else []
    if entered is None:
        working_days = elapsed_minutes = None
        on_hold_days = on_hold_seconds = 0
        notes.append("The start date wasn't recorded, so the days can't be counted.")
    else:
        if stage is not None:
            working_days = _count_days(stage, entered, end)
        else:
            working_days = business_days_between(entered, end) or 0
        elapsed_minutes = int(business_seconds_between(entered, end) // 60)
        on_hold_days, on_hold_seconds = _hold_overlap(facts.hold_periods, entered, end, now)
        on_hold_days = min(on_hold_days, working_days)
        if end < entered:
            notes.append("The finish date is before the start date, so it counts as 0 days.")
    if is_open:
        notes.append(
            "Still in progress: counted up to now."
            if expected_exit is None
            else "Still in progress: counted up to now (the est. completion date is in the future)."
        )

    active_minutes = int(work_seconds // 60)
    on_hold_minutes = int(on_hold_seconds // 60)
    waiting_minutes = (
        max(0, elapsed_minutes - on_hold_minutes - active_minutes) if elapsed_minutes is not None else None
    )
    return StageInterval(
        stage=key,
        label=label,
        side=side,
        kind=kind,
        in_total=in_total,
        entered_at=entered,
        exited_at=exited,
        is_open=is_open,
        working_days=working_days,
        on_hold_days=on_hold_days,
        elapsed_minutes=elapsed_minutes,
        active_work_minutes=active_minutes,
        on_hold_minutes=on_hold_minutes,
        waiting_minutes=waiting_minutes,
        source=source,
        note=" ".join(notes) or None,
        turnaround_field=stage.turnaround_field if stage else None,
        expected_exit_at=expected_exit,
    )


def _stage_windows(facts: FabFacts) -> dict[str, tuple[Optional[datetime], Optional[datetime]]]:
    """Entry and exit date of every stage: the same dates the Turnaround Times report uses."""
    templating_started = (
        facts.created_at if (facts.template_needed or facts.template_completed_date is not None) else None
    )
    return {
        "templating": (templating_started, facts.template_completed_date),
        "pre_draft_review": (facts.template_completed_date, facts.predraft_completed_date),
        "drafting": (facts.predraft_completed_date, facts.draft_completed_date),
        "sales_ct": (facts.draft_completed_date, facts.sct_date),
        "slab_smith": (facts.draft_completed_date, facts.slabsmith_completed_date),
        "revision": (facts.revision_start_date, facts.revision_completed_date),
        "final_programming": (facts.sct_date, facts.final_programming_completed_date),
        "cnc_programming": (facts.final_programming_completed_date, facts.cnc_date),
        "cut": (facts.shop_date_schedule, facts.cut_end_date),
        # The shop est. completion date is a plan: it only closes Fabrication once a cut has
        # actually finished. On its own it measures nothing, so the stage is left out.
        "fabrication": (
            facts.cut_end_date,
            facts.shop_est_completion_date if facts.cut_end_date is not None else None,
        ),
        "install": (facts.shop_est_completion_date, facts.install_completed_date),
    }


def _shop_activity_intervals(facts: FabFacts, now: datetime, shop_is_current: bool) -> list[StageInterval]:
    sections: dict[str, list[ShopPlanFacts]] = {}
    for plan in facts.shop_plans:
        name = (plan.plan_name or "").strip() or "Shop plan"
        sections.setdefault(name, []).append(plan)

    intervals = []
    for name, plans in sections.items():
        starts = [plan.actual_start for plan in plans if plan.actual_start is not None]
        all_done = all((plan.work_percentage or 0) >= 100 and plan.actual_end is not None for plan in plans)
        interval = _make_interval(
            key=f"{SHOP_ACTIVITY_PREFIX}{_normalized_stage(name)}",
            label=name,
            side=SHOP_SIDE,
            kind="shop_activity",
            in_total=False,
            stage=None,
            entered=min(starts) if starts else None,
            exited=max(plan.actual_end for plan in plans) if all_done else None,
            may_be_open=shop_is_current,
            facts=facts,
            now=now,
            work_seconds=sum(plan.work_seconds for plan in plans),
            source="Shop plan: first actual start → last actual finish (every plan at 100%)",
            note=_SHOP_ACTIVITY_NOTE,
        )
        if interval is not None:
            intervals.append(interval)
    intervals.sort(key=lambda interval: (interval.entered_at is None, interval.entered_at or now, interval.label))
    return intervals


def build_timeline(facts: FabFacts, now: datetime) -> FabTimeline:
    """The FAB's stage intervals, in stage order, with the Job-side and Shop-side totals."""
    now = _aware(now)
    current = current_stage_keys(facts)
    windows = _stage_windows(facts)

    intervals: list[StageInterval] = []
    for stage in STAGES:
        entered, exited = windows[stage.key]
        interval = _make_interval(
            key=stage.key,
            label=stage.label,
            side=stage.side,
            kind="install" if stage.side == INSTALL_SIDE else "stage",
            in_total=stage.in_total,
            stage=stage,
            entered=entered,
            exited=exited,
            may_be_open=stage.key in current,
            facts=facts,
            now=now,
            work_seconds=facts.work_seconds.get(stage.key, 0),
            source=stage.source,
            note=stage.inside_note,
        )
        if interval is not None:
            intervals.append(interval)
    # Shop activity detail sits after the Shop-side stages and before Install.
    activities = _shop_activity_intervals(facts, now, "shop_activity" in current)
    if activities:
        install_at = next((i for i, interval in enumerate(intervals) if interval.kind == "install"), len(intervals))
        intervals[install_at:install_at] = activities

    def side_days(side: str) -> Optional[int]:
        counted = [i.working_days for i in intervals if i.side == side and i.in_total and i.working_days is not None]
        return sum(counted) if counted else None

    counted = [i for i in intervals if i.in_total]
    install = next((i for i in intervals if i.kind == "install"), None)
    job_active = sum(
        seconds for key, seconds in facts.work_seconds.items()
        if key in STAGE_BY_KEY and STAGE_BY_KEY[key].side == JOB_SIDE
    ) // 60
    shop_active = sum(
        seconds for key, seconds in facts.work_seconds.items()
        if key in STAGE_BY_KEY and STAGE_BY_KEY[key].side == SHOP_SIDE
    ) // 60
    elapsed = sum(i.elapsed_minutes or 0 for i in counted)
    on_hold_minutes = sum(i.on_hold_minutes for i in counted)

    notes: list[str] = []
    if facts.is_migrated:
        notes.append("Imported from the old system: dates from before Odyssey may be missing.")
    if facts.on_hold_now and not any(end is None for _start, end in facts.hold_periods):
        notes.append("On hold now, but when the hold started wasn't recorded, so it isn't counted.")
    if any(i.entered_at is None for i in intervals):
        notes.append("Some stages have no start date, so their days aren't counted.")

    return FabTimeline(
        facts=facts,
        intervals=intervals,
        job_days=side_days(JOB_SIDE),
        shop_days=side_days(SHOP_SIDE),
        install_days=install.working_days if install else None,
        on_hold_days=sum(i.on_hold_days for i in counted),
        job_active_work_minutes=int(job_active),
        shop_active_work_minutes=int(shop_active),
        waiting_minutes=max(0, elapsed - on_hold_minutes - int(job_active) - int(shop_active)),
        notes=notes,
    )


# --------------------------------------------------------------------------------------
# Reading the facts
# --------------------------------------------------------------------------------------

@dataclass
class TimelineFilters:
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    # "created": FAB created date. "shop_completion": shop est. completion date (as Turnaround Times).
    date_basis: str = "created"
    account_id: Optional[int] = None
    job_id: Optional[int] = None
    job_number: Optional[str] = None
    fab_id: Optional[int] = None
    fab_type: Optional[str] = None


def parse_hold_events(rows: Iterable[tuple]) -> dict[int, list[tuple[datetime, Optional[datetime]]]]:
    """Hold periods per FAB from audit rows in time order.

    A row is ``(request_path, created_at, new_values)`` for the hold switch's request log,
    optionally followed by ``(operation, fab_id)`` for a recorded hold event
    (``fab_hold`` / ``fab_release``). The switch now leaves both kinds of row; an "on"
    while already on hold and an "off" while not on hold are ignored, so it counts once.
    """
    periods: dict[int, list[tuple[datetime, Optional[datetime]]]] = {}
    open_since: dict[int, datetime] = {}
    for row in rows:
        request_path, created_at, new_values = row[0], row[1], row[2]
        operation = row[3] if len(row) > 3 else None
        event_fab_id = row[4] if len(row) > 4 else None
        if created_at is None:
            continue
        if operation in _HOLD_EVENT_OPERATIONS:
            # A hold event written by service/fab_hold.py (the switch, or the FAB form).
            if event_fab_id is None:
                continue
            fab_id = int(event_fab_id)
            on_hold = operation == _HOLD_EVENT_OPERATIONS[0]
        else:
            # The request log of the hold switch (all there is for holds before hold events).
            match = _HOLD_PATH.search(request_path or "")
            if not match:
                continue
            query = (new_values or {}).get("query") if isinstance(new_values, dict) else None
            raw = str((query or {}).get("on_hold", "")).strip().lower()
            if raw in {"true", "1", "on", "yes", "t", "y"}:
                on_hold = True
            elif raw in {"false", "0", "off", "no", "f", "n"}:
                on_hold = False
            else:
                continue
            fab_id = int(match.group(1))
        at = _aware(created_at)
        if on_hold:
            open_since.setdefault(fab_id, at)
        elif fab_id in open_since:
            periods.setdefault(fab_id, []).append((open_since.pop(fab_id), at))
    for fab_id, started in open_since.items():
        periods.setdefault(fab_id, []).append((started, None))
    return periods


async def _hold_status_value_ids(db: AsyncSession) -> set[int]:
    rows = (await db.execute(select(Status.value_id, Status.slug))).all()
    by_slug = {value_id for value_id, slug in rows if (slug or "").strip().lower() in _HOLD_STATUS_SLUGS}
    return by_slug or {0}


def _batches(values: Sequence[int]) -> Iterable[Sequence[int]]:
    for index in range(0, len(values), _FAB_ID_BATCH):
        yield values[index:index + _FAB_ID_BATCH]


async def _sum_by_fab(db: AsyncSession, model, seconds_column, fab_ids: Sequence[int]) -> dict[int, int]:
    rows = await db.execute(
        select(model.fab_id, func.coalesce(func.sum(seconds_column), 0))
        .where(model.fab_id.in_(fab_ids))
        .group_by(model.fab_id)
    )
    return {fab_id: int(seconds or 0) for fab_id, seconds in rows.all()}


def _is_cut_plan(plan_name: Optional[str]) -> bool:
    return (plan_name or "").strip().lower() in CUT_PLAN_NAMES


async def load_fab_facts(db: AsyncSession, filters: TimelineFilters) -> list[FabFacts]:
    """Read the FABs that match the filters, newest first. Deleted and archived FABs are
    left out by ``database/fab_visibility.py``."""
    # The three sub-queries below are the ones the Turnaround Times report uses for its
    # cut end, CNC and revision start dates (routers/reports.py).
    cut_end = (
        select(ShopCutPlan.fab_id.label("fab_id"), func.max(ShopCutPlan.actual_end_date).label("cut_end_date"))
        .join(PlanningSection, PlanningSection.id == ShopCutPlan.planning_section_id)
        .where(func.lower(func.trim(PlanningSection.plan_name)).in_(CUT_PLAN_NAMES))
        .group_by(ShopCutPlan.fab_id)
        .subquery()
    )
    cnc_end = (
        select(CNCDrafting.fab_id.label("fab_id"), func.max(CNCDrafting.drafter_end_date).label("cnc_date"))
        .group_by(CNCDrafting.fab_id)
        .subquery()
    )
    revision_start = (
        select(
            Revision.fab_id.label("fab_id"),
            func.max(
                func.coalesce(Revision.actual_start_date, Revision.scheduled_start_date, Revision.created_at)
            ).label("revision_start_date"),
        )
        .group_by(Revision.fab_id)
        .subquery()
    )

    query = (
        select(
            Fab.id,
            Fab.job_id,
            BusinessJob.job_number,
            BusinessJob.name.label("job_name"),
            BusinessJob.account_id,
            Account.name.label("account_name"),
            Fab.fab_type,
            Fab.input_area,
            Fab.current_stage,
            Fab.status_id,
            Fab.is_migrated,
            Fab.template_needed,
            Fab.final_programming_needed,
            Fab.fp_not_needed,
            Fab.created_at,
            Fab.template_completed_date,
            Fab.predraft_completed_date,
            Fab.draft_completed_date,
            Fab.slabsmith_completed_date,
            func.coalesce(Fab.sales_ct_completed_date, Fab.sct_completed_date).label("sct_date"),
            revision_start.c.revision_start_date,
            Fab.revision_completed_date,
            Fab.final_programming_completed_date,
            cnc_end.c.cnc_date,
            Fab.shop_date_schedule,
            cut_end.c.cut_end_date,
            Fab.shop_est_completion_date,
        )
        .select_from(Fab)
        .join(BusinessJob, BusinessJob.id == Fab.job_id, isouter=True)
        .join(Account, Account.id == BusinessJob.account_id, isouter=True)
        .join(cut_end, cut_end.c.fab_id == Fab.id, isouter=True)
        .join(cnc_end, cnc_end.c.fab_id == Fab.id, isouter=True)
        .join(revision_start, revision_start.c.fab_id == Fab.id, isouter=True)
        .order_by(Fab.id.desc())
    )

    basis = Fab.shop_est_completion_date if filters.date_basis == "shop_completion" else Fab.created_at
    if filters.date_basis == "shop_completion":
        query = query.where(Fab.shop_est_completion_date.is_not(None))
    if filters.start_date is not None:
        query = query.where(basis >= to_app_tz(datetime.combine(filters.start_date, time.min)))
    if filters.end_date is not None:
        query = query.where(basis <= to_app_tz(datetime.combine(filters.end_date, time.max)))
    if filters.account_id is not None:
        query = query.where(BusinessJob.account_id == filters.account_id)
    if filters.job_id is not None:
        query = query.where(Fab.job_id == filters.job_id)
    if filters.job_number and filters.job_number.strip():
        query = query.where(BusinessJob.job_number.ilike(f"%{filters.job_number.strip()}%"))
    if filters.fab_id is not None:
        query = query.where(Fab.id == filters.fab_id)
    if filters.fab_type and filters.fab_type.strip():
        query = query.where(func.lower(Fab.fab_type) == filters.fab_type.strip().lower())

    records = (await db.execute(query)).all()
    if not records:
        return []
    hold_status_ids = await _hold_status_value_ids(db)

    facts_by_id: dict[int, FabFacts] = {}
    for row in records:
        facts_by_id[row.id] = FabFacts(
            fab_id=row.id,
            job_id=row.job_id,
            job_number=row.job_number,
            job_name=row.job_name,
            account_id=row.account_id,
            account_name=row.account_name,
            fab_type=row.fab_type,
            input_area=row.input_area,
            current_stage=row.current_stage,
            on_hold_now=row.status_id in hold_status_ids,
            is_migrated=bool(row.is_migrated),
            template_needed=row.template_needed is not False,
            final_programming_expected=row.final_programming_needed is not False and not row.fp_not_needed,
            created_at=_aware(row.created_at),
            template_completed_date=_aware(row.template_completed_date),
            predraft_completed_date=_aware(row.predraft_completed_date),
            draft_completed_date=_aware(row.draft_completed_date),
            slabsmith_completed_date=_aware(row.slabsmith_completed_date),
            sct_date=_aware(row.sct_date),
            revision_start_date=_aware(row.revision_start_date),
            revision_completed_date=_aware(row.revision_completed_date),
            final_programming_completed_date=_aware(row.final_programming_completed_date),
            cnc_date=_aware(row.cnc_date),
            shop_date_schedule=_aware(row.shop_date_schedule),
            cut_end_date=_aware(row.cut_end_date),
            shop_est_completion_date=_aware(row.shop_est_completion_date),
        )

    def add_work(fab_id: int, stage_key: str, seconds) -> None:
        facts = facts_by_id.get(fab_id)
        if facts is not None and seconds:
            facts.work_seconds[stage_key] = facts.work_seconds.get(stage_key, 0) + int(seconds)

    for fab_ids in _batches(list(facts_by_id)):
        install_rows = await db.execute(
            select(InstallCompletion.fab_id, func.max(InstallCompletion.completion_date))
            .where(InstallCompletion.fab_id.in_(fab_ids))
            .group_by(InstallCompletion.fab_id)
        )
        for fab_id, completed in install_rows.all():
            facts_by_id[fab_id].install_completed_date = _aware(completed)

        for stage_key, model, column in (
            ("templating", TemplaterJobTimerSession, TemplaterJobTimerSession.total_work_seconds),
            ("slab_smith", SlabSmithSession, SlabSmithSession.total_time_spent),
            ("final_programming", FinalProgrammingSession, FinalProgrammingSession.total_time_spent),
            ("cnc_programming", CNCDraftingSession, CNCDraftingSession.total_time_spent),
            ("install", InstallerJobTimerSession, InstallerJobTimerSession.total_work_seconds),
        ):
            for fab_id, seconds in (await _sum_by_fab(db, model, column, fab_ids)).items():
                add_work(fab_id, stage_key, seconds)

        # Revision work is timed with drafting sessions: a session that started after
        # drafting was completed is revision work.
        drafting_rows = await db.execute(
            select(DraftingSession.fab_id, DraftingSession.session_start_time, DraftingSession.total_time_spent)
            .where(DraftingSession.fab_id.in_(fab_ids))
        )
        for fab_id, started, seconds in drafting_rows.all():
            drafted = facts_by_id[fab_id].draft_completed_date
            is_revision = drafted is not None and started is not None and _aware(started) > drafted
            add_work(fab_id, "revision" if is_revision else "drafting", seconds)

        plan_seconds = (
            select(
                ShopCutPlanTimerSession.shop_cut_plan_id.label("plan_id"),
                func.coalesce(func.sum(ShopCutPlanTimerSession.total_work_seconds), 0).label("seconds"),
            )
            .group_by(ShopCutPlanTimerSession.shop_cut_plan_id)
            .subquery()
        )
        plan_rows = await db.execute(
            select(
                ShopCutPlan.fab_id,
                PlanningSection.plan_name,
                ShopCutPlan.actual_start_date,
                ShopCutPlan.actual_end_date,
                ShopCutPlan.work_percentage,
                plan_seconds.c.seconds,
            )
            .join(PlanningSection, PlanningSection.id == ShopCutPlan.planning_section_id, isouter=True)
            .join(plan_seconds, plan_seconds.c.plan_id == ShopCutPlan.id, isouter=True)
            .where(ShopCutPlan.fab_id.in_(fab_ids))
            .order_by(ShopCutPlan.fab_id, ShopCutPlan.sequence, ShopCutPlan.id)
        )
        for fab_id, plan_name, started, ended, percentage, seconds in plan_rows.all():
            facts_by_id[fab_id].shop_plans.append(
                ShopPlanFacts(
                    plan_name=plan_name or "",
                    actual_start=_aware(started),
                    actual_end=_aware(ended),
                    work_percentage=int(percentage or 0),
                    work_seconds=int(seconds or 0),
                )
            )
            add_work(fab_id, "cut" if _is_cut_plan(plan_name) else "fabrication", seconds)

        operator_rows = await db.execute(
            select(
                OperatorJobTimerSession.fab_id,
                PlanningSection.plan_name,
                func.coalesce(func.sum(OperatorJobTimerSession.total_work_seconds), 0),
            )
            .join(WorkStation, WorkStation.id == OperatorJobTimerSession.workstation_id, isouter=True)
            .join(PlanningSection, PlanningSection.id == WorkStation.planning_section_id, isouter=True)
            .where(OperatorJobTimerSession.fab_id.in_(fab_ids))
            .group_by(OperatorJobTimerSession.fab_id, PlanningSection.plan_name)
        )
        for fab_id, plan_name, seconds in operator_rows.all():
            add_work(fab_id, "cut" if _is_cut_plan(plan_name) else "fabrication", seconds)

        hold_rows = await db.execute(
            select(
                AuditTrail.request_path,
                AuditTrail.created_at,
                AuditTrail.new_values,
                AuditTrail.operation,
                func.coalesce(AuditTrail.fab_id, AuditTrail.record_id),
            )
            .where(
                or_(
                    and_(
                        AuditTrail.request_method == "PATCH",
                        AuditTrail.record_id.in_(fab_ids),
                        AuditTrail.request_path.like("%/hold%"),
                        AuditTrail.response_status_code >= 200,
                        AuditTrail.response_status_code < 300,
                    ),
                    and_(
                        AuditTrail.operation.in_(_HOLD_EVENT_OPERATIONS),
                        or_(
                            AuditTrail.fab_id.in_(fab_ids),
                            and_(
                                AuditTrail.fab_id.is_(None),
                                AuditTrail.activity_table_name == Fab.__tablename__,
                                AuditTrail.record_id.in_(fab_ids),
                            ),
                        ),
                    ),
                )
            )
            .order_by(AuditTrail.created_at, AuditTrail.id)
        )
        for fab_id, periods in parse_hold_events(hold_rows.all()).items():
            if fab_id in facts_by_id:
                # An open hold on a FAB that is no longer on hold was released some other
                # way; when isn't known, so it isn't counted.
                facts_by_id[fab_id].hold_periods = [
                    (start, end) for start, end in periods if end is not None or facts_by_id[fab_id].on_hold_now
                ]

    return list(facts_by_id.values())


async def load_fab_timelines(db: AsyncSession, filters: TimelineFilters, now: datetime) -> list[FabTimeline]:
    return [build_timeline(facts, now) for facts in await load_fab_facts(db, filters)]
