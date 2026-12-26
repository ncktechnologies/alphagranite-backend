"""M2 T3: SLA breach maths - on target, at risk, breached, and no target configured."""
from datetime import datetime
from types import SimpleNamespace

import pytest

from src.app.service.fab_timeline import FabFacts, build_timeline
from src.app.service.sla_delays import (
    AT_RISK,
    ON_TRACK,
    OVER_SLA,
    SlaTarget,
    SlaTargets,
    check_timeline,
    sla_status,
    stage_key_for_sla_name,
    stages_without_target,
)
from src.app.utils.helpers import to_app_tz
from tests.fab_timeline_support import NOW


def setting(stage_name, target_days, at_risk_days=0.0, fab_type="DEFAULT", is_applicable=True):
    return SimpleNamespace(stage_name=stage_name, target_days=target_days, at_risk_days=at_risk_days,
                           fab_type=fab_type, is_applicable=is_applicable)


@pytest.mark.parametrize("actual, expected", [
    (0, ON_TRACK), (2, ON_TRACK),      # at the target is on time
    (2.5, AT_RISK), (3, AT_RISK),      # inside the at-risk window
    (3.01, OVER_SLA), (10, OVER_SLA),
])
def test_status_follows_the_service_level_rule(actual, expected):
    assert sla_status(actual, SlaTarget(target_days=2, at_risk_days=1)) == expected


def test_no_at_risk_window_means_any_overage_is_a_breach():
    assert sla_status(2, SlaTarget(2, 0)) == ON_TRACK
    assert sla_status(3, SlaTarget(2, 0)) == OVER_SLA


@pytest.mark.parametrize("name, key", [
    ("Pre-Draft Review", "pre_draft_review"), ("Drafting", "drafting"), ("SCT", "sales_ct"),
    ("SlabSmith", "slab_smith"), ("Final Programming", "final_programming"), ("CNC", "cnc_programming"),
    ("Revisions", "revision"), ("Templating", "templating"), ("Cut", "cut"), ("Something else", None),
])
def test_sla_settings_stage_names_map_to_timeline_stages(name, key):
    assert stage_key_for_sla_name(name) == key


def test_targets_use_the_fab_type_row_then_default():
    targets = SlaTargets([
        setting("Drafting", 3, 1),
        setting("Drafting", 5, 0, fab_type="AG Redo"),
        setting("SCT", 2, fab_type="PUNCHOUT", is_applicable=False),
        setting("SCT", 4),
    ])
    assert targets.for_stage("STANDARD", "drafting") == SlaTarget(3, 1)
    assert targets.for_stage(" ag redo ", "drafting") == SlaTarget(5, 0)
    assert targets.for_stage(None, "sales_ct") == SlaTarget(4, 0)
    assert targets.for_stage("Punchout", "sales_ct") is None       # marked not applicable for that FAB type
    assert targets.for_stage("STANDARD", "final_programming") is None  # nothing configured


def _timeline():
    at = lambda day, hour=9: to_app_tz(datetime(2026, 11, day, hour))
    facts = FabFacts(
        fab_id=1, job_id=1, account_id=1, fab_type="STANDARD", current_stage="cut_list",
        final_programming_expected=False,
        created_at=at(2, 8), template_completed_date=at(2), predraft_completed_date=at(3),
        draft_completed_date=at(6), sct_date=at(13),
        hold_periods=[(at(9), at(11))],
    )
    return build_timeline(facts, NOW)


def test_each_stage_with_days_and_a_target_is_checked():
    # Pre-draft 1 day, drafting 3 days, SCT 5 days (2 of them on hold).
    targets = SlaTargets([setting("Pre-Draft Review", 2), setting("Drafting", 2, 1), setting("SCT", 3)])
    checks = {check.interval.stage: check for check in check_timeline(_timeline(), targets)}
    assert {key: (c.actual_days, c.status, c.delay_days, c.breached) for key, c in checks.items()} == {
        "pre_draft_review": (1.0, ON_TRACK, 0.0, False),
        "drafting": (3.0, AT_RISK, 1.0, False),
        "sales_ct": (5.0, OVER_SLA, 2.0, True),
    }


def test_stages_without_a_target_are_not_checked():
    checks = check_timeline(_timeline(), SlaTargets([setting("SCT", 3)]))
    assert [check.interval.stage for check in checks] == ["sales_ct"]  # templating, pre-draft, drafting left out
    assert check_timeline(_timeline(), SlaTargets([])) == []
    assert "Drafting" in stages_without_target(SlaTargets([setting("SCT", 3)]))
    assert "SCT" not in stages_without_target(SlaTargets([setting("SCT", 3)]))


def test_hold_days_can_be_taken_out_before_comparing():
    targets = SlaTargets([setting("SCT", 3)])
    counted = check_timeline(_timeline(), targets)[0]
    excluded = check_timeline(_timeline(), targets, exclude_hold_days=True)[0]
    assert (counted.actual_days, counted.status) == (5.0, OVER_SLA)
    assert (excluded.actual_days, excluded.status, excluded.delay_days) == (3.0, ON_TRACK, 0.0)
