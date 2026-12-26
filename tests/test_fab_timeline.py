"""M2 T1: the stage timeline of a FAB, built from the dates Odyssey already keeps."""
from datetime import datetime

import pytest

from src.app.service.fab_timeline import (
    JOB_SIDE,
    SHOP_SIDE,
    STAGES,
    FabFacts,
    ShopPlanFacts,
    build_timeline,
    current_stage_keys,
    parse_hold_events,
)
from src.app.utils.helpers import to_app_tz
from tests.fab_timeline_support import FIXTURE_JOB_DAYS, FIXTURE_SHOP_DAYS, FIXTURE_STAGE_DAYS, NOW


def at(day, hour=0, minute=0, month=11):
    return to_app_tz(datetime(2026, month, day, hour, minute))


def fixture_facts(**changes) -> FabFacts:
    """The fixture FAB from tests/fab_timeline_support.py, as plain facts."""
    facts = FabFacts(
        fab_id=9001, job_id=1, job_number="21076", account_id=1, fab_type="STANDARD",
        current_stage="install_completion",
        created_at=at(2, 9),
        template_completed_date=at(4, 15),
        predraft_completed_date=at(5, 10),
        draft_completed_date=at(9, 11),
        slabsmith_completed_date=at(10, 16),
        revision_start_date=at(11, 9),
        revision_completed_date=at(12, 14),
        sct_date=at(13, 10),
        final_programming_completed_date=at(17, 12),
        cnc_date=at(18, 9),
        shop_date_schedule=at(19),
        cut_end_date=at(23, 10),
        shop_est_completion_date=at(25),
        install_completed_date=at(30, 16),
        work_seconds={"templating": 3 * 3600, "drafting": 5 * 3600, "revision": 3600, "slab_smith": 1800,
                      "final_programming": 2 * 3600, "cnc_programming": 3600, "cut": 4 * 3600,
                      "fabrication": 4 * 3600, "install": 6 * 3600},
        hold_periods=[(at(10, 12), at(12, 12))],
        shop_plans=[
            ShopPlanFacts("CUT - SAW", at(19, 8), at(20, 15), 100, 2 * 3600),
            ShopPlanFacts("CUT - WJ", at(20, 9), at(23, 10), 100, 2 * 3600),
            ShopPlanFacts("EDGING", at(23, 13), at(24, 16), 100, 3 * 3600),
        ],
    )
    for name, value in changes.items():
        setattr(facts, name, value)
    return facts


def by_stage(timeline):
    return {interval.stage: interval for interval in timeline.intervals}


def test_fixture_fab_gives_the_exact_intervals():
    timeline = build_timeline(fixture_facts(), NOW)
    got = [
        (i.stage, i.side, i.in_total, i.entered_at, i.exited_at, i.working_days, i.on_hold_days, i.is_open)
        for i in timeline.intervals
    ]
    assert got == [
        ("templating", "job", True, at(2, 9), at(4, 15), 2, 0, False),
        ("pre_draft_review", "job", True, at(4, 15), at(5, 10), 1, 0, False),
        ("drafting", "job", True, at(5, 10), at(9, 11), 3, 0, False),
        ("sales_ct", "job", True, at(9, 11), at(13, 10), 4, 2, False),
        ("slab_smith", "job", False, at(9, 11), at(10, 16), 1, 0, False),
        ("revision", "job", False, at(11, 9), at(12, 14), 1, 1, False),
        ("final_programming", "job", True, at(13, 10), at(17, 12), 2, 0, False),
        ("cnc_programming", "job", True, at(17, 12), at(18, 9), 1, 0, False),
        ("cut", "shop", True, at(19), at(23, 10), 2, 0, False),
        ("fabrication", "shop", True, at(23, 10), at(25), 2, 0, False),
        ("shop_plan:cut_saw", "shop", False, at(19, 8), at(20, 15), 1, 0, False),
        ("shop_plan:cut_wj", "shop", False, at(20, 9), at(23, 10), 1, 0, False),
        ("shop_plan:edging", "shop", False, at(23, 13), at(24, 16), 1, 0, False),
        ("install", "install", False, at(25), at(30, 16), 3, 0, False),
    ]
    assert {i.stage: i.working_days for i in timeline.intervals if i.kind != "shop_activity"} == FIXTURE_STAGE_DAYS


def test_job_side_plus_shop_side_is_the_total():
    timeline = build_timeline(fixture_facts(), NOW)
    assert (timeline.job_days, timeline.shop_days) == (FIXTURE_JOB_DAYS, FIXTURE_SHOP_DAYS)
    assert timeline.total_days == timeline.job_days + timeline.shop_days == 17
    # The totals are the stages that follow one another; SlabSmith and Revisions run inside
    # them, and Install is separate.
    counted = [i for i in timeline.intervals if i.in_total]
    assert sum(i.working_days for i in counted if i.side == JOB_SIDE) == timeline.job_days
    assert sum(i.working_days for i in counted if i.side == SHOP_SIDE) == timeline.shop_days
    assert timeline.install_days == 3


def test_counted_stages_follow_one_another_with_no_gap_or_overlap_on_each_side():
    timeline = build_timeline(fixture_facts(), NOW)
    for side in (JOB_SIDE, SHOP_SIDE):
        counted = [i for i in timeline.intervals if i.in_total and i.side == side]
        for earlier, later in zip(counted, counted[1:]):
            assert earlier.exited_at == later.entered_at


def test_hold_days_are_reported_inside_the_stage_without_changing_its_days():
    timeline = build_timeline(fixture_facts(), NOW)
    sct = by_stage(timeline)["sales_ct"]
    # Tue 10 Nov 12:00 to Thu 12 Nov 12:00 is 2 working days and 48 weekday hours.
    assert (sct.working_days, sct.on_hold_days, sct.on_hold_minutes) == (4, 2, 48 * 60)
    assert timeline.on_hold_days == 2  # counted once, not again for Revisions
    without_hold = build_timeline(fixture_facts(hold_periods=[]), NOW)
    assert by_stage(without_hold)["sales_ct"].working_days == 4


def test_a_hold_over_a_weekend_only_counts_the_weekdays():
    # Held Fri 6 Nov 09:00 to Mon 9 Nov 09:00, during Drafting.
    timeline = build_timeline(fixture_facts(hold_periods=[(at(6, 9), at(9, 9))]), NOW)
    drafting = by_stage(timeline)["drafting"]
    assert drafting.on_hold_days == 1
    assert drafting.on_hold_minutes == (15 + 9) * 60  # Friday 09:00-24:00 and Monday 00:00-09:00


def test_hands_on_waiting_and_hold_minutes_add_up_to_the_stage():
    timeline = build_timeline(fixture_facts(), NOW)
    sct = by_stage(timeline)["sales_ct"]
    # Mon 9 Nov 11:00 to Fri 13 Nov 10:00, all weekdays: 95 hours.
    assert sct.elapsed_minutes == 95 * 60
    assert sct.active_work_minutes + sct.on_hold_minutes + sct.waiting_minutes == sct.elapsed_minutes
    drafting = by_stage(timeline)["drafting"]
    assert (drafting.elapsed_minutes, drafting.active_work_minutes) == (49 * 60, 5 * 60)
    assert drafting.waiting_minutes == 44 * 60
    assert timeline.job_active_work_minutes == (3 + 5 + 1 + 2 + 1) * 60 + 30
    assert timeline.shop_active_work_minutes == 8 * 60


def test_a_fab_still_in_drafting_has_an_open_interval_counted_up_to_now():
    facts = fixture_facts(
        current_stage="drafting", draft_completed_date=None, slabsmith_completed_date=None,
        revision_start_date=None, revision_completed_date=None, sct_date=None,
        final_programming_completed_date=None, cnc_date=None, shop_date_schedule=None, cut_end_date=None,
        shop_est_completion_date=None, install_completed_date=None, hold_periods=[], shop_plans=[],
    )
    timeline = build_timeline(facts, to_app_tz(datetime(2026, 11, 10, 9)))
    assert [i.stage for i in timeline.intervals] == ["templating", "pre_draft_review", "drafting"]
    drafting = timeline.intervals[-1]
    assert (drafting.is_open, drafting.exited_at) == (True, None)
    # Thu 5 Nov 10:00 to Tue 10 Nov 09:00: 14 + 24 + 24 + 9 = 71 weekday hours, 3 days.
    assert drafting.working_days == 3
    assert "Still in progress" in drafting.note
    assert (timeline.job_days, timeline.shop_days, timeline.total_days) == (6, None, 6)
    assert timeline.open_interval.stage == "drafting"


def test_a_missing_finish_date_is_not_treated_as_still_running():
    # No SCT date, but the FAB has moved on to the shop: SCT is left out, and Final
    # Programming has no start date to count from.
    timeline = build_timeline(fixture_facts(sct_date=None, current_stage="shop"), NOW)
    stages = by_stage(timeline)
    assert "sales_ct" not in stages
    assert stages["final_programming"].working_days is None
    assert "start date wasn't recorded" in stages["final_programming"].note
    assert timeline.job_days == 2 + 1 + 3 + 1  # templating, pre-draft, drafting, CNC programming
    assert any("no start date" in note for note in timeline.notes)


def test_a_stage_that_never_happened_is_left_out():
    timeline = build_timeline(fixture_facts(cnc_date=None, slabsmith_completed_date=None,
                                            revision_start_date=None, revision_completed_date=None), NOW)
    assert not {"cnc_programming", "slab_smith", "revision"} & set(by_stage(timeline))
    assert timeline.job_days == FIXTURE_JOB_DAYS - 1


def test_an_est_completion_date_in_the_future_is_still_in_progress():
    facts = fixture_facts(current_stage="shop", install_completed_date=None)
    timeline = build_timeline(facts, to_app_tz(datetime(2026, 11, 24, 9)))
    fabrication = by_stage(timeline)["fabrication"]
    assert (fabrication.is_open, fabrication.exited_at, fabrication.expected_exit_at) == (True, None, at(25))
    assert fabrication.working_days == 1  # Mon 23 Nov to Tue 24 Nov so far
    assert "install" not in by_stage(timeline)


def test_a_planned_completion_date_alone_does_not_make_a_fabrication_stage():
    # The shop est. completion date is a plan. With no cut finished, nothing was measured in
    # Fabrication, so a FAB still on the Job side must not show it as a finished stage.
    facts = fixture_facts(current_stage="pre_draft_review", predraft_completed_date=None, draft_completed_date=None,
                          slabsmith_completed_date=None, revision_start_date=None, revision_completed_date=None,
                          sct_date=None, final_programming_completed_date=None, cnc_date=None,
                          shop_date_schedule=None, cut_end_date=None, install_completed_date=None,
                          shop_est_completion_date=at(10), shop_plans=[], hold_periods=[], work_seconds={})
    timeline = build_timeline(facts, NOW)
    assert set(by_stage(timeline)) == {"templating", "pre_draft_review"}
    assert timeline.shop_days is None
    assert not any("no start date" in note for note in timeline.notes)


def test_a_shop_date_in_the_future_has_not_started():
    facts = fixture_facts(current_stage="cut_list", cut_end_date=None, shop_est_completion_date=None,
                          install_completed_date=None, shop_plans=[])
    timeline = build_timeline(facts, to_app_tz(datetime(2026, 11, 18, 12)))
    assert "cut" not in by_stage(timeline)
    assert timeline.shop_days is None


def test_shop_activity_is_open_until_every_plan_of_the_section_is_done():
    plans = [ShopPlanFacts("EDGING", at(23, 13), at(24, 16), 100, 0), ShopPlanFacts("EDGING", at(24, 8), None, 40, 0)]
    facts = fixture_facts(current_stage="shop", shop_plans=plans, install_completed_date=None)
    edging = by_stage(build_timeline(facts, to_app_tz(datetime(2026, 11, 26, 9))))["shop_plan:edging"]
    assert (edging.is_open, edging.entered_at, edging.working_days) == (True, at(23, 13), 3)


def test_templating_is_skipped_when_no_template_was_needed():
    timeline = build_timeline(fixture_facts(template_needed=False, template_completed_date=None), NOW)
    stages = by_stage(timeline)
    assert "templating" not in stages
    assert stages["pre_draft_review"].working_days is None  # as Turnaround Times: no template date, no days


def test_dates_out_of_order_count_as_zero_days():
    timeline = build_timeline(fixture_facts(predraft_completed_date=at(3, 10)), NOW)
    pre_draft = by_stage(timeline)["pre_draft_review"]
    assert pre_draft.working_days == 0
    assert "before the start date" in pre_draft.note


def test_top_stages_are_the_three_longest():
    timeline = build_timeline(fixture_facts(), NOW)
    assert [(top["stage"], top["days"]) for top in timeline.top_stages()] == [
        ("sales_ct", 4), ("drafting", 3), ("templating", 2),
    ]


@pytest.mark.parametrize("current_stage, sct_done, expected", [
    ("templating", False, {"templating"}),
    ("pre_draft_review", False, {"pre_draft_review"}),
    ("drafting", False, {"drafting"}),
    ("sales_ct", False, {"sales_ct"}),
    ("sales_check", False, {"sales_ct"}),
    ("revision", False, {"sales_ct", "revision"}),
    ("slab_smith_request", False, {"slab_smith", "sales_ct"}),
    ("slab_smith_request", True, {"slab_smith", "final_programming"}),
    ("cut_list", True, {"final_programming"}),
    ("final_programming", True, {"final_programming"}),
    ("cnc", True, {"cnc_programming"}),
    ("shop", True, {"cut", "fabrication", "shop_activity"}),
    ("install_scheduling", True, {"install"}),
    ("resurface_scheduling", True, set()),
    (None, False, set()),
])
def test_current_stage_decides_which_stage_may_be_open(current_stage, sct_done, expected):
    facts = FabFacts(fab_id=1, current_stage=current_stage, sct_date=at(13) if sct_done else None)
    assert current_stage_keys(facts) == expected


def test_cut_list_without_final_programming_leaves_nothing_open():
    facts = FabFacts(fab_id=1, current_stage="cut_list", final_programming_expected=False)
    assert current_stage_keys(facts) == set()


def test_every_stage_has_a_side_and_a_documented_source():
    assert {stage.side for stage in STAGES} == {"job", "shop", "install"}
    assert all(stage.source for stage in STAGES)
    # Stages left out of the totals say why.
    assert all(stage.inside_note for stage in STAGES if not stage.in_total)


def hold_row(fab_id, moment, on_hold):
    return (f"/api/v1/fabs/{fab_id}/hold", moment, {"query": {"on_hold": on_hold}})


def test_hold_periods_come_from_the_hold_toggle_audit_trail():
    periods = parse_hold_events([
        hold_row(7, datetime(2026, 11, 3, 9), "true"),
        hold_row(7, datetime(2026, 11, 3, 10), "true"),   # already on hold: ignored
        hold_row(8, datetime(2026, 11, 4, 9), "false"),   # was never put on hold here: ignored
        hold_row(7, datetime(2026, 11, 5, 9), "false"),
        hold_row(7, datetime(2026, 11, 9, 9), "1"),       # still on hold
        ("/api/v1/fabs/7", datetime(2026, 11, 9, 10), {"query": {"on_hold": "true"}}),  # not the hold endpoint
        ("/api/v1/fabs/7/hold", datetime(2026, 11, 9, 11), None),                        # no on_hold value
    ])
    assert periods == {7: [(at(3, 9), at(5, 9)), (at(9, 9), None)]}


def hold_event(fab_id, moment, operation):
    """A hold event as service/fab_hold.py records it (no request query)."""
    return (f"/fabs/{fab_id}/hold", moment, {"status_id": 0}, operation, fab_id)


def test_recorded_hold_events_count_too_including_holds_set_from_the_fab_form():
    periods = parse_hold_events([
        hold_event(7, datetime(2026, 11, 3, 9), "fab_hold"),
        hold_event(7, datetime(2026, 11, 5, 9), "fab_release"),
        hold_event(8, datetime(2026, 11, 6, 9), "fab_release"),  # never put on hold here: ignored
        (None, datetime(2026, 11, 9, 9), None, "fab_hold", 7),   # set from the FAB form: no request path
    ])
    assert periods == {7: [(at(3, 9), at(5, 9)), (at(9, 9), None)]}


def test_the_hold_switch_leaves_a_request_row_and_an_event_and_counts_once():
    periods = parse_hold_events([
        hold_event(7, datetime(2026, 11, 3, 9, 0, 0), "fab_hold"),
        hold_row(7, datetime(2026, 11, 3, 9, 0, 1), "true") + ("UPDATE", 7),
        hold_event(7, datetime(2026, 11, 5, 9, 0, 0), "fab_release"),
        hold_row(7, datetime(2026, 11, 5, 9, 0, 1), "false") + ("UPDATE", 7),
    ])
    assert periods == {7: [(at(3, 9), at(5, 9))]}


def test_an_open_hold_runs_up_to_now():
    facts = fixture_facts(current_stage="sales_ct", sct_date=None, final_programming_completed_date=None,
                          cnc_date=None, shop_date_schedule=None, cut_end_date=None, shop_est_completion_date=None,
                          install_completed_date=None, shop_plans=[], on_hold_now=True,
                          hold_periods=[(at(11, 9), None)])
    sct = by_stage(build_timeline(facts, to_app_tz(datetime(2026, 11, 13, 9))))["sales_ct"]
    assert (sct.is_open, sct.working_days, sct.on_hold_days) == (True, 4, 2)
