"""SLA delays: which stages of a FAB went over their SLA target, and by how much.

Targets are the working-day targets on the SLA Settings page (``service_level_settings``),
looked up the way the Service Level report does: the FAB type's own row first, then the
DEFAULT row. The days compared against them are the stage's working days from
``service/fab_timeline.py`` (the Turnaround Times figures).

* A stage with no target (no row for the FAB type and no DEFAULT row, or the FAB type's
  row is marked not applicable) is not checked at all. There is no built-in fallback
  target here: every target used can be seen on the SLA Settings page.
* Status follows the Service Level report: on track up to the target, at risk up to
  target + at-risk days, over SLA beyond that. Only "over SLA" counts as a breach.
* ``delay_days`` is the stage's days minus its target.
* Days on hold are part of the stage's days unless ``exclude_hold_days`` is set.

Roll-ups (job, account) are sums of the FAB-level breaches under them, so an account's
figures equal the sum of its jobs, and a job's equal the sum of its FAB rows.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Iterable, Optional, Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.database.service_level_setting import ServiceLevelSetting
from src.app.service.fab_timeline import STAGE_BY_KEY, STAGE_ORDER, STAGES, FabTimeline, StageInterval
from src.app.utils.helpers import to_app_tz

ON_TRACK = "on_track"
AT_RISK = "at_risk"
OVER_SLA = "over_sla"
STATUS_LABELS = {ON_TRACK: "On track", AT_RISK: "At risk", OVER_SLA: "Over SLA"}
DEFAULT_FAB_TYPE = "DEFAULT"

# SLA Settings stage names (and near spellings) -> timeline stage key.
_SLA_STAGE_ALIASES = {
    "templating": "templating",
    "predraftreview": "pre_draft_review",
    "predraft": "pre_draft_review",
    "drafting": "drafting",
    "draft": "drafting",
    "sct": "sales_ct",
    "salesct": "sales_ct",
    "salescheck": "sales_ct",
    "slabsmith": "slab_smith",
    "revisions": "revision",
    "revision": "revision",
    "finalprogramming": "final_programming",
    "cnc": "cnc_programming",
    "cncprogramming": "cnc_programming",
    "cut": "cut",
    "fabrication": "fabrication",
}


def stage_key_for_sla_name(stage_name: Optional[str]) -> Optional[str]:
    return _SLA_STAGE_ALIASES.get(re.sub(r"[^a-z0-9]+", "", (stage_name or "").lower()))


@dataclass(frozen=True)
class SlaTarget:
    target_days: float
    at_risk_days: float


class SlaTargets:
    """SLA targets by FAB type and stage."""

    def __init__(self, settings: Iterable) -> None:
        # fab type (upper) -> stage key -> (target or None when not applicable)
        self._by_type: dict[str, dict[str, Optional[SlaTarget]]] = {}
        for setting in settings:
            stage_key = stage_key_for_sla_name(setting.stage_name)
            if stage_key is None:
                continue
            fab_type = (setting.fab_type or "").strip().upper()
            target = (
                SlaTarget(float(setting.target_days or 0), float(setting.at_risk_days or 0))
                if setting.is_applicable
                else None
            )
            self._by_type.setdefault(fab_type, {})[stage_key] = target

    def for_stage(self, fab_type: Optional[str], stage_key: str) -> Optional[SlaTarget]:
        own = self._by_type.get((fab_type or "").strip().upper(), {})
        if stage_key in own:
            return own[stage_key]  # None when the FAB type's row says "not applicable"
        return self._by_type.get(DEFAULT_FAB_TYPE, {}).get(stage_key)

    def stage_keys_with_any_target(self) -> set[str]:
        return {
            stage_key
            for stages in self._by_type.values()
            for stage_key, target in stages.items()
            if target is not None
        }


async def load_sla_targets(db: AsyncSession) -> SlaTargets:
    return SlaTargets((await db.execute(select(ServiceLevelSetting))).scalars().all())


def sla_status(actual_days: float, target: SlaTarget) -> str:
    if actual_days > target.target_days + target.at_risk_days:
        return OVER_SLA
    if actual_days > target.target_days:
        return AT_RISK
    return ON_TRACK


@dataclass
class StageCheck:
    """One stage of one FAB measured against its SLA target."""

    timeline: FabTimeline
    interval: StageInterval
    target: SlaTarget
    actual_days: float
    status: str

    @property
    def breached(self) -> bool:
        return self.status == OVER_SLA

    @property
    def delay_days(self) -> float:
        return round(max(0.0, self.actual_days - self.target.target_days), 2)

    def as_row(self) -> dict:
        facts = self.timeline.facts
        return {
            "fab_id": facts.fab_id,
            "job_id": facts.job_id,
            "job_number": facts.job_number,
            "job_name": facts.job_name,
            "account_id": facts.account_id,
            "account_name": facts.account_name,
            "fab_type": facts.fab_type,
            "stage": self.interval.stage,
            "stage_label": self.interval.label,
            "side": self.interval.side,
            "target_days": self.target.target_days,
            "at_risk_days": self.target.at_risk_days,
            "actual_days": self.actual_days,
            "delay_days": self.delay_days,
            "on_hold_days": self.interval.on_hold_days,
            "status": self.status,
            "status_label": STATUS_LABELS[self.status],
            "entered_at": self.interval.entered_at.isoformat(timespec="seconds") if self.interval.entered_at else None,
            "exited_at": self.interval.exited_at.isoformat(timespec="seconds") if self.interval.exited_at else None,
            "is_open": self.interval.is_open,
        }


def check_timeline(timeline: FabTimeline, targets: SlaTargets, exclude_hold_days: bool = False) -> list[StageCheck]:
    """Every Job-side / Shop-side stage of the FAB that has both days and a target."""
    checks = []
    for interval in timeline.stage_intervals:
        if interval.working_days is None:
            continue
        target = targets.for_stage(timeline.facts.fab_type, interval.stage)
        if target is None:
            continue
        actual = float(interval.working_days - (interval.on_hold_days if exclude_hold_days else 0))
        checks.append(StageCheck(timeline, interval, target, actual, sla_status(actual, target)))
    return checks


def _worst_stage(breaches: Sequence[StageCheck]) -> dict:
    """The stage with the most delay days among the breaches (ties: more breaches, then stage order)."""
    by_stage: dict[str, list[StageCheck]] = {}
    for check in breaches:
        by_stage.setdefault(check.interval.stage, []).append(check)
    if not by_stage:
        return {"worst_stage": None, "worst_stage_label": None, "worst_stage_delay_days": 0.0, "worst_stage_breaches": 0}
    stage, items = min(
        by_stage.items(),
        key=lambda pair: (-sum(c.delay_days for c in pair[1]), -len(pair[1]), STAGE_ORDER.get(pair[0], 99)),
    )
    return {
        "worst_stage": stage,
        "worst_stage_label": items[0].interval.label,
        "worst_stage_delay_days": round(sum(c.delay_days for c in items), 2),
        "worst_stage_breaches": len(items),
    }


def _group_figures(checks: Sequence[StageCheck]) -> dict:
    breaches = [check for check in checks if check.breached]
    return {
        "fabs_measured": len({check.timeline.facts.fab_id for check in checks}),
        "fabs_breached": len({check.timeline.facts.fab_id for check in breaches}),
        "stages_checked": len(checks),
        "breached_stages": len(breaches),
        "total_delay_days": round(sum(check.delay_days for check in breaches), 2),
        **_worst_stage(breaches),
    }


def fab_rows(checks: Sequence[StageCheck]) -> list[dict]:
    """One row per breached stage of a FAB, worst first."""
    rows = [check.as_row() for check in checks if check.breached]
    rows.sort(key=lambda row: (-row["delay_days"], -(row["fab_id"] or 0), STAGE_ORDER.get(row["stage"], 99)))
    return rows


def job_rows(checks: Sequence[StageCheck], include_on_time: bool = False) -> list[dict]:
    """One row per job with at least one breach (every checked job with ``include_on_time``)."""
    groups: dict[Optional[int], list[StageCheck]] = {}
    for check in checks:
        groups.setdefault(check.timeline.facts.job_id, []).append(check)
    rows = []
    for job_id, items in groups.items():
        figures = _group_figures(items)
        if not figures["breached_stages"] and not include_on_time:
            continue
        facts = items[0].timeline.facts
        rows.append({
            "job_id": job_id,
            "job_number": facts.job_number,
            "job_name": facts.job_name,
            "account_id": facts.account_id,
            "account_name": facts.account_name,
            **figures,
        })
    rows.sort(key=lambda row: (-row["total_delay_days"], row["job_number"] or ""))
    return rows


def account_rows(checks: Sequence[StageCheck], include_on_time: bool = False) -> list[dict]:
    """One row per account with at least one breach (every checked account with ``include_on_time``)."""
    groups: dict[Optional[int], list[StageCheck]] = {}
    for check in checks:
        groups.setdefault(check.timeline.facts.account_id, []).append(check)
    rows = []
    for account_id, items in groups.items():
        figures = _group_figures(items)
        if not figures["breached_stages"] and not include_on_time:
            continue
        rows.append({
            "account_id": account_id,
            "account_name": items[0].timeline.facts.account_name,
            "jobs_measured": len({check.timeline.facts.job_id for check in items}),
            "jobs_breached": len({check.timeline.facts.job_id for check in items if check.breached}),
            **figures,
        })
    rows.sort(key=lambda row: (-row["total_delay_days"], row["account_name"] or ""))
    return rows


def summarize(checks: Sequence[StageCheck]) -> dict:
    figures = _group_figures(checks)
    measured = figures["fabs_measured"]
    on_time = measured - figures["fabs_breached"]
    return {
        **figures,
        "fabs_on_time": on_time,
        "on_time_percent": round(on_time / measured * 100, 2) if measured else None,
        "at_risk_stages": sum(1 for check in checks if check.status == AT_RISK),
    }


def _week_start(value: datetime) -> str:
    local = to_app_tz(value)
    return (local.date() - timedelta(days=local.weekday())).isoformat()


def build_series(checks: Sequence[StageCheck], now: datetime) -> dict:
    """Chart data from the same checks as the rows: breaches per stage, and stages on time per week.

    A stage belongs to the week (starting Monday) it was finished in, or to the current
    week when it is still in progress.
    """
    by_stage: dict[str, list[StageCheck]] = {}
    by_week: dict[str, list[StageCheck]] = {}
    for check in checks:
        by_stage.setdefault(check.interval.stage, []).append(check)
        by_week.setdefault(_week_start(check.interval.exited_at or now), []).append(check)

    breaches_by_stage = []
    for stage in STAGES:
        items = by_stage.get(stage.key)
        if not items:
            continue
        breaches = [check for check in items if check.breached]
        breaches_by_stage.append({
            "stage": stage.key,
            "label": stage.label,
            "side": stage.side,
            "stages_checked": len(items),
            "breaches": len(breaches),
            "total_delay_days": round(sum(check.delay_days for check in breaches), 2),
        })

    on_time_by_week = []
    for week in sorted(by_week):
        items = by_week[week]
        on_time = sum(1 for check in items if not check.breached)
        on_time_by_week.append({
            "week_start": week,
            "stages_checked": len(items),
            "stages_on_time": on_time,
            "on_time_percent": round(on_time / len(items) * 100, 2),
        })
    return {"breaches_by_stage": breaches_by_stage, "on_time_by_week": on_time_by_week}


def stages_without_target(targets: SlaTargets) -> list[str]:
    """Labels of the Job-side / Shop-side stages that no SLA Settings row covers."""
    covered = targets.stage_keys_with_any_target()
    return [stage.label for stage in STAGES if stage.key not in covered and stage.side in ("job", "shop")]


def stage_label(stage_key: str) -> str:
    stage = STAGE_BY_KEY.get(stage_key)
    return stage.label if stage else stage_key
