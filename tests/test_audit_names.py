"""SOW M4: audit entries read with names instead of ids, on the Audit Log and the FAB's Activity tab."""
import pytest

from src.app.database.audit_trail import AuditTrail
from src.app.database.fab import Fab
from src.app.interface.business_schemas import (
    CNCDraftingCreate, DraftingSessionAction, DraftingUpdate, FabNotesCreate, FabNotesUpdate,
    SlabSmithCreate,
)
from src.app.routers import cnc, drafting, fab_notes, slabsmith_sales_ct
from src.app.service import audit, audit_log, audit_names, fab_activity
from tests.test_audit_coverage import ADMIN, CAD_USER, FAB, T0, _entries
from tests.test_audit_coverage_work import DAY, _drafting, db, user  # noqa: F401 (fixtures)

pytestmark = pytest.mark.asyncio

NAMES = audit_names.Names({
    "person": {12: "Cara Cad", 13: "Sam Shop"}, "workstation": {1: "Saw 1"}, "file": {7: "layout.pdf"}, "job": {40: "15234"},
})


@pytest.mark.parametrize("field, value, table, text", [
    ("drafter_id", 12, "draftings", "Cara Cad"),
    ("drafter_id", 99, "draftings", "User 99"),
    ("drafter_id", None, "draftings", None),
    ("requested_by", 13, "revisions", "Sam Shop"),
    ("mentions", "12, 13", "draftings", "Cara Cad, Sam Shop"),
    ("operator_ids", [13], "work_stations", "Sam Shop"),
    ("workstation_id", 1, "shop_cut_plans", "Saw 1"),
    ("workstation_id", 5, "shop_cut_plans", None),
    ("file_ids", "7,8", "final_programmings", "layout.pdf, (deleted file)"),
    ("job_id", 40, "installer_job_timer", "15234"),
    ("status_id", 3, "draftings", "Completed"),
    ("status_id", 3, "fabs", "Deleted"),
    ("fab_status_id", 0, "draftings", "On hold"),
    ("status_id", 1, "business_jobs", "Active"),
    ("current_stage", "wj_programmings", "wj_programmings", "WJ Programming"),
    ("status", "on_hold", "drafting_sessions", "Paused"),
    ("table_name", "templatings", "job_technician_workflows", "Templating"),
    ("total_work_seconds", 4800, "installer_job_timer", "1 h 20 min"),
    ("total_time_spent", 0, "drafting_sessions", "0 min"),
    ("wj_time_minutes", 90, "fabs", "1 h 30 min"),
    ("is_redrafting_needed", 1, "pre_draft_reviews", "Yes"),
    ("revision_type", "cad", "sales_cts", "CAD"),
    ("total_sqft", 40.0, "fabs", None),
    ("is_completed", True, "draftings", None),
    ("draft_note", "12", "draftings", None),
])
async def test_values_read_the_way_staff_know_them(field, value, table, text):
    assert NAMES.text(field, value, table) == text


async def _timeline(db, show_values=True):
    fab = await db.get(Fab, FAB)
    return (await fab_activity.fab_timeline(db, fab, show_values=show_values, newest_first=False))["events"]


async def test_the_log_and_the_csv_name_the_people_and_the_status(db, user):
    await slabsmith_sales_ct.create_slabsmith(
        SlabSmithCreate(fab_id=FAB, slab_smith_type="ag", drafter_id=CAD_USER, start_date=T0), db, user)
    [entry] = await _entries(db)
    names = await audit_names.load(db, [entry])
    changes = {change["field"]: change for change in audit_log.extra_fields(entry, user, {}, names)["changes"]}
    assert set(changes) == {"slab_smith_type", "drafter_id", "start_date"}  # not the row id or the FAB again
    assert changes["drafter_id"] == {"field": "drafter_id", "old": None, "new": CAD_USER, "new_text": "Cara Cad"}
    assert "drafter_id: (empty) -> Cara Cad" in audit_log.changes_text(entry, names)
    options = await audit_log.filter_options(db)
    assert (options["operations"], options["tables"]) == (["slabsmith_assign"], ["slab_smiths"])


async def test_completing_drafting_is_one_stage_event_on_the_activity_tab(db, user):
    record = await _drafting(db)
    await drafting.update_drafting(record.id, DraftingUpdate(is_completed=True), db, user)
    events = [event for event in await _timeline(db) if event["type"] == "stage"]
    # The FAB's "Drafting completed" date was set by this very change: not a second event.
    assert [event["summary"] for event in events] == ["Drafting completed for FAB 100 (moved from Drafting to SCT)"]
    assert (events[0]["user"], events[0]["department"]) == ("Sam Shop", "Shop")
    assert {"field": "status_id", "old": 1, "new": 3, "old_text": "Open", "new_text": "Completed"} in events[0]["details"]["changes"]

    hidden = [event for event in await _timeline(db, show_values=False) if event["type"] == "stage"]
    assert "changes" not in hidden[0]["details"]


async def test_two_codes_for_the_same_stage_are_not_listed_as_a_change():
    entry = AuditTrail(
        activity_table_name="fabs", changed_fields=["current_stage", "notes"],
        old_values={"current_stage": "sales_check", "notes": None}, new_values={"current_stage": "sales_ct", "notes": "a"},
    )
    assert [change["field"] for change in audit_log.changes_of(entry, NAMES)] == ["notes"]


async def test_a_completion_date_saved_with_another_record_is_not_a_second_event():
    fab = Fab(id=FAB, slabsmith_completed_date=T0)
    by_slabsmith = AuditTrail(new_values={"fab_slabsmith_completed_date": audit.json_safe(T0)})
    assert len(fab_activity._milestone_events(fab, [])) == 1
    assert fab_activity._milestone_events(fab, [by_slabsmith]) == []


async def test_timers_and_new_notes_are_not_shown_twice_and_files_have_their_own_type(db, user):
    for action in ("start", "pause", "end"):
        await drafting.manage_drafting_session(FAB, DraftingSessionAction(drafter_id=CAD_USER, action=action), db, user)
    await fab_notes.create_fab_note(FabNotesCreate(fab_id=FAB, note="Farmhouse sink"), db, user)
    record = await _drafting(db)
    await drafting.add_file_to_drafting(record.id, 7, None, None, db, user)
    assert len(await _entries(db)) == 5
    events = [(event["type"], event["summary"]) for event in await _timeline(db) if event["type"] != "created"]
    assert sorted(kind for kind, _ in events) == ["file", "note", "timer"]
    assert ("file", 'File "layout.pdf" added to Drafting for FAB 100') in events

    await fab_notes.update_fab_note(1, FabNotesUpdate(note="Undermount sink"), db, user)
    assert ("note", "Note changed on FAB 100") in [(e["type"], e["summary"]) for e in await _timeline(db)]


async def test_an_assignment_shows_under_scheduling(db, user):
    items = [{"fab_id": FAB, "scheduled_start_date": T0, "scheduled_end_date": T0 + DAY, "total_sqft_required_to_draft": 40}]
    for drafter_id in (CAD_USER, ADMIN):
        await cnc.create_cnc_drafting(CNCDraftingCreate(drafter_id=drafter_id, items=items), db, user)
    events = [event for event in await _timeline(db) if event["type"] == "schedule"]
    assert len(events) == 2
    assert events[-1]["details"]["changes"] == [
        {"field": "drafter_id", "old": CAD_USER, "new": ADMIN, "old_text": "Cara Cad", "new_text": "Ada Admin"}]
