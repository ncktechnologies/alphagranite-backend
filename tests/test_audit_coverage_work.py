"""SOW M4: the CAD, water jet, resurfacing, SCT, timer, note, file and report write paths.

Each action leaves exactly one audit entry, on the right FAB or job, holding the
changed fields with their values before and after."""
import io
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi import HTTPException, UploadFile
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.app.database.audit_trail import AuditTrail
from src.app.database.fab import Fab
from src.app.database.edge import Edge
from src.app.database.fab_notes import FabNotes
from src.app.database.file import File
from src.app.database.job_note import JobNote
from src.app.database.installer_job_timer_session import InstallerJobTimerSession
from src.app.database.pre_draft_review import PreDraftReview
from src.app.database.shop_cut_plan import ShopCutPlan
from src.app.database.account import Account
from src.app.database.business_job import BusinessJob
from src.app.database.stone_color import StoneColor
from src.app.database.stone_thickness import StoneThickness
from src.app.database.stone_type import StoneType
from src.app.database.templating import Templating
from src.app.database.user import User
from src.app.database.work_station import WorkStation
from src.app.interface.business_schemas import (
    CNCDraftingCreate, CNCDraftingSessionAction, CNCDraftingSubmitUpdate, CNCDraftingUpdate, DraftingSessionAction,
    DraftingUpdate, FabNotesCreate, FabNotesUpdate, FinalProgrammingCreate, FinalProgrammingSessionUpdate,
    FinalProgrammingUpdate, InstallerJobTimerCommandRequest, OperatorWorkstationTaskUpdateRequest, PreDraftReviewCreate,
    ResurfaceSchedulingCreate, ResurfaceSchedulingUpdate, SalesCTApprove, SalesCTCreate, SalesCTReviewUpdate,
    SalesCTRevisionUpdate, SalesCTSendToDrafting, ShopCutPlanTimerActionRequest, SlabSmithCreate,
    SlabSmithSessionUpdate, SlabSmithUpdate, TemplaterJobTimerCommandRequest, WJProgrammingCreate, WJProgrammingUpdate,
    WJSchedulingCreate, WJSchedulingUpdate,
)
from src.app.interface.generated_schemas import (
    CNCDrafting, CostOfStone, Drafting, FinalProgramming, InstallCompletion, InstallScheduling, JobTechnicianWorkflow,
    ResurfaceScheduling, SalesCT, ShopRevision, SlabSmith, WJProgramming, WJScheduling,
)
from src.app.routers import (
    cnc, cut_list, drafting, fab_notes, fabs, file as file_router, final_programming, job_extras, job_timers, jobs,
    operators, reports, resurface_scheduling, sales_ct, shop_cut_plan, shop_revisions, slabsmith, slabsmith_sales_ct,
    wj_programming, wj_scheduling,
)
from src.app.service import audit
from src.app.service.file import FileService
from tests.test_audit_coverage import (
    ADMIN, CAD_USER, FAB, JOB, SAM, SHOP_USER, T0, TABLES, _entries, _filled, _seed, _who,
)

pytestmark = pytest.mark.asyncio

FAB_2 = 101
MORE_TABLES = [
    File, JobNote, PreDraftReview, SlabSmith, SalesCT, Drafting, CNCDrafting, FinalProgramming, WJProgramming,
    WJScheduling, ResurfaceScheduling, JobTechnicianWorkflow, StoneType, StoneColor, StoneThickness, Edge,
]
DAY = timedelta(days=1)


def _more(sync):
    _seed(sync)
    for model, row in (
        (Fab, {"id": FAB_2, "job_id": JOB, "fab_type": "STANDARD", "sales_person_id": 1, "stone_type_id": 1,
               "stone_color_id": 1, "stone_thickness_id": 1, "edge_id": 1, "total_sqft": 20.0, "created_by": 1,
               "current_stage": "drafting", "status_id": 1}),
        (File, {"id": 7, "name": "layout.pdf", "file_path": "secret/path.pdf", "file_type": "application/pdf", "file_size": "1"}),
        (File, {"id": 8, "name": "photo.jpg", "file_path": "secret/path.jpg", "file_type": "image/jpeg", "file_size": "1"}),
    ):
        sync.execute(model.__table__.insert(), _filled(model, row))


@pytest_asyncio.fixture
async def db(monkeypatch):
    monkeypatch.setattr(job_extras, "notify_fab_event", AsyncMock())
    for router in (drafting, sales_ct, slabsmith_sales_ct):
        monkeypatch.setattr(router, "notify_fab_event", AsyncMock())
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync: [model.__table__.create(sync) for model in [*TABLES, *MORE_TABLES]])
        await conn.run_sync(_more)
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as session:
        yield session
    await engine.dispose()


@pytest_asyncio.fixture
async def user(db):
    return await db.get(User, SHOP_USER)


async def _add(db, model, **row):
    record = model(**_filled(model, row))
    db.add(record)
    await db.commit()
    return record


async def _only(db, operation, table, fab_id=FAB, who=SAM):
    """The one and only entry written so far; it is removed so the next step starts clean."""
    [entry] = await _entries(db)
    assert (entry.operation, entry.activity_table_name, entry.fab_id) == (operation, table, fab_id)
    assert _who(entry) == who
    assert entry.created_at is not None
    assert set(entry.changed_fields) <= set(entry.old_values) and set(entry.changed_fields) <= set(entry.new_values)
    await db.delete(entry)
    await db.commit()
    return entry


def _change(entry, field):
    assert field in entry.changed_fields, entry.changed_fields
    return entry.old_values[field], entry.new_values[field]


STAGE = {"current_stage", "next_stage"}
ASSIGNED = {"drafter_id", "scheduled_start_date", "scheduled_end_date", "total_sqft_required_to_draft"}


# ── Drafting ─────────────────────────────────────────────────────────────────

async def _drafting(db, **row):
    return await _add(db, Drafting, **{"fab_id": FAB, "drafter_id": CAD_USER, "status_id": 1,
                                       "total_sqft_required_to_draft": "40", **row})


async def test_assigning_drafting_to_two_fabs_writes_one_entry_for_each(db, user):
    items = [{"fab_id": fab_id, "scheduled_start_date": T0, "scheduled_end_date": T0 + DAY, "total_sqft_required_to_draft": 40}
             for fab_id in (FAB, FAB_2)]
    await drafting.create_drafting(drafting.DraftingCreateBulk(drafter_id=CAD_USER, items=items), db, user)

    entries = await _entries(db)
    assert [(e.operation, e.activity_table_name, e.fab_id) for e in entries] == [
        ("drafting_assign", "draftings", FAB), ("drafting_assign", "draftings", FAB_2)]
    assert [e.activity_message for e in entries] == ["Drafting assigned for FAB 100", "Drafting assigned for FAB 101"]
    for entry in entries:
        assert _who(entry) == SAM
        assert set(entry.changed_fields) == ASSIGNED
        assert _change(entry, "drafter_id") == (None, CAD_USER)


async def test_a_reassignment_shows_who_had_it_before(db, user):
    """Reassigning adds a new row; the entry still reads "from Cara to Sam", with unchanged values left out."""
    before = await _add(db, FinalProgramming, fab_id=FAB, drafter_id=CAD_USER, status_id=1, scheduled_start_date=T0,
                        scheduled_end_date=T0 + DAY, total_sqft_required_to_draft="40")
    after = FinalProgramming(fab_id=FAB, drafter_id=SHOP_USER, status_id=1, scheduled_start_date=T0,
                             scheduled_end_date=T0 + 2 * DAY, total_sqft_required_to_draft="40", created_at=T0)
    previous = await audit.latest_by_fab(db, FinalProgramming, [FAB])
    assert previous[FAB].id == before.id
    db.add(after)
    await audit.ChangeLog(db, user, fab_id=FAB).created(
        after, fields=ASSIGNED, replaces=previous[FAB]).save_action("final_programming_assign", "Assigned")
    await db.commit()
    entry = await _only(db, "final_programming_assign", "final_programmings")
    assert set(entry.changed_fields) == {"drafter_id", "scheduled_end_date"}
    assert _change(entry, "drafter_id") == (CAD_USER, SHOP_USER)


async def test_drafting_update_and_completion(db, user):
    record = await _drafting(db)
    await drafting.update_drafting(record.id, DraftingUpdate(no_of_piece_drafted=3, draft_note="Check sink"), db, user)
    entry = await _only(db, "drafting_update", "draftings")
    assert set(entry.changed_fields) == {"no_of_piece_drafted", "draft_note"}
    assert _change(entry, "draft_note") == (None, "Check sink")
    assert entry.record_id == record.id

    await drafting.update_drafting(record.id, DraftingUpdate(draft_note="Check sink"), db, user)
    assert await _entries(db) == []  # nothing changed

    # Completing drafting also moves the FAB: still one entry.
    await drafting.update_drafting(record.id, DraftingUpdate(is_completed=True), db, user)
    entry = await _only(db, "drafting_complete", "draftings")
    assert entry.activity_message == "Drafting completed for FAB 100"
    assert _change(entry, "status_id") == (1, 3)
    assert _change(entry, "current_stage") == ("drafting", "sales_ct")
    assert _change(entry, "draft_completed") == (False, True)


async def test_drafting_submit(db, user):
    record = await _drafting(db)
    await drafting.submit_draft_for_review(record.id, 38.5, 4, True, "Ready", "1,3", db, user)
    entry = await _only(db, "drafting_submit", "draftings")
    assert _change(entry, "total_sqft_drafted") == (None, 38.5)
    assert _change(entry, "no_of_piece_drafted") == (None, 4)
    assert _change(entry, "current_stage") == ("drafting", "sales_check")


async def test_attaching_and_removing_a_drafting_file_names_the_file(db, user):
    record = await _drafting(db)
    await drafting.add_file_to_drafting(record.id, 7, None, None, db, user)
    entry = await _only(db, "file_add", "files")
    assert (entry.changed_fields, entry.record_id) == (["files"], 7)
    assert _change(entry, "files") == (None, ["layout.pdf"])
    assert entry.activity_message == 'File "layout.pdf" added to Drafting for FAB 100'
    assert "secret" not in str(entry.new_values)

    await drafting.add_file_to_drafting(record.id, 7, None, None, db, user)
    assert await _entries(db) == []  # already attached

    await drafting.delete_file_from_drafting(record.id, 7, db, user)
    entry = await _only(db, "file_remove", "files")
    assert _change(entry, "files") == (["layout.pdf"], None)
    assert entry.activity_message == 'File "layout.pdf" removed from Drafting for FAB 100'


async def test_pre_draft_review_create_complete_and_redraft(db, user):
    await drafting.create_pre_draft_review(PreDraftReviewCreate(fab_id=FAB, draft_notes="Looks fine"), db, user)
    entry = await _only(db, "pre_draft_review_create", "pre_draft_reviews")
    assert _change(entry, "draft_notes") == (None, "Looks fine")
    review = (await db.execute(select(PreDraftReview))).scalar_one()

    await drafting.set_predraft_to_redraft(review.id, "Measure again", db, user)
    entry = await _only(db, "pre_draft_review_redraft", "pre_draft_reviews")
    assert _change(entry, "draft_notes") == ("Looks fine", "Measure again")
    assert _change(entry, "current_stage") == ("drafting", "templating")

    await drafting.mark_predraft_review_completed(review.id, True, None, db, user)
    entry = await _only(db, "pre_draft_review_complete", "pre_draft_reviews")
    assert _change(entry, "is_redrafting_needed") == (1, 0)
    assert _change(entry, "current_stage") == ("templating", "drafting")
    assert entry.new_values["predraft_completed_date"]


# ── CNC ──────────────────────────────────────────────────────────────────────

async def test_cnc_assign_reassign_update_submit(db, user):
    def payload(drafter_id):
        return CNCDraftingCreate(drafter_id=drafter_id, items=[{
            "fab_id": FAB, "scheduled_start_date": T0, "scheduled_end_date": T0 + DAY, "total_sqft_required_to_draft": 40}])

    await cnc.create_cnc_drafting(payload(CAD_USER), db, user)
    entry = await _only(db, "cnc_assign", "cnc_draftings")
    assert set(entry.changed_fields) == ASSIGNED

    await cnc.create_cnc_drafting(payload(SHOP_USER), db, user)
    entry = await _only(db, "cnc_assign", "cnc_draftings")
    assert _change(entry, "drafter_id") == (CAD_USER, SHOP_USER)
    record = (await db.execute(select(CNCDrafting))).scalar_one()

    await cnc.update_cnc_drafting(record.id, CNCDraftingUpdate(no_of_pieces=5), db, user)
    entry = await _only(db, "cnc_update", "cnc_draftings")
    assert (entry.changed_fields, _change(entry, "no_of_pieces")) == (["no_of_pieces"], (None, 5))

    fab = await db.get(Fab, FAB)
    fab.current_stage, fab.cutlist_complete, fab.cnc_linft = "cut_list", True, 12.0
    await db.commit()
    await cnc.submit_cnc_draft(FAB, CNCDraftingSubmitUpdate(total_sqft=39, is_completed=True), db, user)
    entry = await _only(db, "cnc_submit", "cnc_draftings")
    assert _change(entry, "total_sqft_drafted") == (None, 39)
    assert _change(entry, "is_completed") == (False, True)
    assert _change(entry, "current_stage") == ("cut_list", "shop")

    await cnc.update_cnc_drafting(record.id, CNCDraftingUpdate(is_completed=True, no_of_pieces=6), db, user)
    entry = await _only(db, "cnc_complete", "cnc_draftings")
    assert _change(entry, "no_of_pieces") == (5, 6)


@pytest.fixture
def uploads(tmp_path, monkeypatch):
    monkeypatch.setattr("src.app.service.file.schedule_clean_copy", lambda path: None)
    monkeypatch.setattr(job_extras, "schedule_clean_copy", lambda path: None)
    monkeypatch.setattr(job_extras, "UPLOAD_DIR", tmp_path)
    settings = SimpleNamespace(STATIC_DIR=str(tmp_path), API_BASE_URL="http://test", MAX_UPLOAD_SIZE=10_000,
                               ALLOWED_EXTENSIONS=["pdf", "jpg"])
    monkeypatch.setattr("src.app.utils.config.get_settings", lambda: settings)
    monkeypatch.setattr(operators, "get_settings", lambda: settings)
    return settings


def _upload(name):
    return UploadFile(file=io.BytesIO(b"file contents"), filename=name, headers={"content-type": "application/pdf"})


async def test_two_files_uploaded_together_are_one_entry(db, user, uploads):
    record = await _add(db, CNCDrafting, fab_id=FAB, drafter_id=CAD_USER)
    await cnc.add_file_to_cnc_drafting(record.id, None, [_upload("a.pdf"), _upload("b.pdf")], None, None, db, user)
    entry = await _only(db, "file_add", "files")
    assert _change(entry, "files") == (None, ["a.pdf", "b.pdf"])
    assert entry.activity_message == "2 files added to CNC Programming for FAB 100"
    assert "file contents" not in str(entry.new_values)


async def test_uploads_on_drafting_slabsmith_final_programming_and_shop_revisions(db, user, uploads):
    draft = await _drafting(db)
    slab = await _add(db, SlabSmith, fab_id=FAB, drafter_id=CAD_USER, slab_smith_type="ag")
    program = await _add(db, FinalProgramming, fab_id=FAB, drafter_id=CAD_USER)
    revision = await _add(db, ShopRevision, fab_id=FAB)
    for call, record, form, place in (
        (job_extras.add_files_to_drafting, draft, {"stage": None, "file_design": None, "stage_name": None}, "Drafting"),
        (job_extras.add_files_to_slabsmith, slab, {"file_design": None, "stage_name": None}, "SlabSmith"),
        (job_extras.add_files_to_final_programming, program, {}, "Final Programming"),
    ):
        await call(record.id, [_upload("a.pdf")], **form, db=db, current_user=user)
        entry = await _only(db, "file_add", "files")
        assert entry.activity_message == f'File "a.pdf" added to {place} for FAB 100'
        assert _change(entry, "files") == (None, ["a.pdf"])
    await shop_revisions.add_file_to_shop_revision(revision.id, None, [_upload("chip.jpg")], None, None, None, db, user)
    entry = await _only(db, "file_add", "files")
    assert entry.activity_message == 'File "chip.jpg" added to Shop Revision for FAB 100'

    await operators.upload_operator_job_qa_file(SHOP_USER, FAB, None, [_upload("qa.pdf")], "qa", "qa", None, None, None, db, user)
    entry = await _only(db, "file_add", "files")
    assert entry.activity_message == 'File "qa.pdf" added to Shop for FAB 100'


async def test_removing_a_listed_file_whose_record_is_gone_adds_no_second_entry(db, user):
    """Deleting the file itself wrote the entry; tidying the list afterwards is not another action."""
    record = await _drafting(db, file_ids="55")
    await job_extras.delete_file_from_drafting(record.id, 55, db, user)
    assert record.file_ids == "" and await _entries(db) == []


async def test_deleting_a_file_is_recorded_on_the_fab_that_lists_it(db, user, uploads):
    await _add(db, SlabSmith, fab_id=FAB, drafter_id=CAD_USER, slab_smith_type="ag", file_ids="17,7,8")
    await file_router.delete_file(None, 7, db, user)
    entry = await _only(db, "file_remove", "files")
    assert _change(entry, "files") == (["layout.pdf"], None)
    assert entry.activity_message == 'File "layout.pdf" removed from SlabSmith for FAB 100'

    await _add(db, File, id=9, name="avatar.jpg", file_path="x", file_type="image/jpeg", file_size="1")
    await file_router.delete_file(None, 9, db, user)
    assert await _entries(db) == []  # belongs to no FAB or job


# ── SlabSmith and SCT ────────────────────────────────────────────────────────

async def test_slabsmith_assign_update_complete_and_files(db, user):
    await slabsmith_sales_ct.create_slabsmith(
        SlabSmithCreate(fab_id=FAB, slab_smith_type="ag", drafter_id=CAD_USER, start_date=T0), db, user)
    entry = await _only(db, "slabsmith_assign", "slab_smiths")
    assert set(entry.changed_fields) == {"slab_smith_type", "drafter_id", "start_date"}
    record = (await db.execute(select(SlabSmith))).scalar_one()

    await slabsmith_sales_ct.create_slabsmith(
        SlabSmithCreate(fab_id=FAB, slab_smith_type="ag", drafter_id=SHOP_USER, start_date=T0), db, user)
    entry = await _only(db, "slabsmith_assign", "slab_smiths")
    assert entry.changed_fields == ["drafter_id"] and _change(entry, "drafter_id") == (CAD_USER, SHOP_USER)

    await slabsmith_sales_ct.update_slabsmith(record.id, SlabSmithUpdate(total_sqft_completed="20"), db, user)
    entry = await _only(db, "slabsmith_update", "slab_smiths")
    assert _change(entry, "total_sqft_completed") == (None, "20")

    await slabsmith_sales_ct.update_slabsmith(record.id, SlabSmithUpdate(is_completed=True), db, user)
    entry = await _only(db, "slabsmith_complete", "slab_smiths")
    assert _change(entry, "is_completed") == (False, True)
    assert _change(entry, "current_stage") == ("drafting", "cut_list")

    await slabsmith_sales_ct.mark_slabsmith_completed(record.id, db, user)
    entry = await _only(db, "slabsmith_complete", "slab_smiths")
    assert _change(entry, "status_id") == (1, 3)
    assert _change(entry, "current_stage") == ("cut_list", "sales_ct")

    await slabsmith_sales_ct.add_file_to_slabsmith(record.id, 7, None, None, db, user)
    assert _change(await _only(db, "file_add", "files"), "files") == (None, ["layout.pdf"])
    await slabsmith_sales_ct.delete_file_from_slabsmith(record.id, 7, db, user)
    assert _change(await _only(db, "file_remove", "files"), "files") == (["layout.pdf"], None)


async def test_sct_review_revision_and_completion(db, user):
    await slabsmith_sales_ct.create_sales_ct(SalesCTCreate(fab_id=FAB, is_revision_needed=False), db, user)
    entry = await _only(db, "sct_create", "sales_cts")
    assert entry.changed_fields == ["is_revision_needed"]  # none of the placeholder columns
    record = (await db.execute(select(SalesCT))).scalar_one()

    await slabsmith_sales_ct.set_review_needed_yes(record.id, "Wrong sink", "customer", None, db, user)
    entry = await _only(db, "sct_revision_request", "sales_cts")
    assert _change(entry, "is_revision_needed") == (False, True)
    assert _change(entry, "revision_reason") == (None, "Wrong sink")

    await slabsmith_sales_ct.update_revision_type(
        record.id, SalesCTRevisionUpdate(is_revision_completed=True, revision_type="drafting"), db, user)
    entry = await _only(db, "sct_revision_update", "sales_cts")
    assert _change(entry, "revision_type") == ("customer", "drafting")
    assert _change(entry, "current_stage") == ("drafting", "revision")

    await slabsmith_sales_ct.set_review_needed_no(record.id, None, None, db, user)
    entry = await _only(db, "sct_review_complete", "sales_cts")
    assert _change(entry, "is_revision_needed") == (True, False)
    assert _change(entry, "current_stage") == ("revision", "cut_list")


async def test_sct_review_send_back_and_approve_on_the_fab(db, user):
    await sales_ct.update_sct_review(FAB, SalesCTReviewUpdate(sct_completed=False, revenue=900, notes="Price agreed"), db, user)
    entry = await _only(db, "sct_review", "fabs")
    assert entry.changed_fields == ["revenue"] and entry.new_values["revenue"] == 900.0
    assert entry.new_values["notes"] == "Price agreed"  # kept with the entry, not reported as a changed field

    await sales_ct.send_to_drafting(FAB, SalesCTSendToDrafting(notes="Move the seam"), db, user)
    entry = await _only(db, "sct_revision_request", "fabs")
    assert _change(entry, "revised") == (False, True)
    assert _change(entry, "current_stage") == ("drafting", "revision")

    await sales_ct.approve_and_send_to_slabsmith(FAB, SalesCTApprove(), db, user)
    entry = await _only(db, "sct_approve", "fabs")
    assert _change(entry, "sct_completed") == (False, True)
    assert entry.old_values["current_stage"] == "revision"

    fab = await db.get(Fab, FAB)
    fab.sct_completed, fab.current_stage = False, "sales_ct"
    await db.commit()
    await sales_ct.update_sct_review(FAB, SalesCTReviewUpdate(sct_completed=True), db, user)
    entry = await _only(db, "sct_review_complete", "fabs")
    assert _change(entry, "current_stage") == ("sales_ct", "cut_list")


# ── Final Programming, water jet, resurfacing ────────────────────────────────

async def test_final_programming_assign_and_update(db, user):
    await final_programming.create_final_programming(FinalProgrammingCreate(
        drafter_id=CAD_USER, fab_id=FAB, scheduled_start_date=T0, scheduled_end_date=T0 + DAY, status_id=1,
        total_sqft_required_to_draft="40"), db, user)
    entry = await _only(db, "final_programming_assign", "final_programmings")
    assert ASSIGNED <= set(entry.changed_fields) and _change(entry, "drafter_id") == (None, CAD_USER)
    record = (await db.execute(select(FinalProgramming))).scalar_one()

    await final_programming.update_final_programming_record(record.id, FinalProgrammingUpdate(drafter_id=SHOP_USER), db, user)
    entry = await _only(db, "final_programming_update", "final_programmings")
    assert entry.changed_fields == ["drafter_id"] and _change(entry, "drafter_id") == (CAD_USER, SHOP_USER)

    await final_programming.update_final_programming_by_fab_id(FAB, FinalProgrammingUpdate(no_of_piece_drafted="4"), db, user)
    entry = await _only(db, "final_programming_update", "final_programmings")
    assert _change(entry, "no_of_piece_drafted") == (None, "4")


async def test_water_jet_programming_and_schedule(db, user):
    await wj_programming.create_wj_programming(WJProgrammingCreate(
        fab_id=FAB, drafter_id=CAD_USER, scheduled_start_date=T0, scheduled_end_date=T0 + DAY), db, user)
    entry = await _only(db, "wj_programming_create", "wj_programmings")
    assert _change(entry, "drafter_id") == (None, CAD_USER)
    assert _change(entry, "current_stage") == ("drafting", "wj_programmings")
    record = (await db.execute(select(WJProgramming))).scalar_one()
    await wj_programming.update_wj_programming(record.id, WJProgrammingUpdate(total_ln_ft="12", is_completed=True), db, user)
    entry = await _only(db, "wj_programming_complete", "wj_programmings")
    assert (_change(entry, "total_ln_ft"), _change(entry, "is_completed")) == ((None, "12"), (False, True))

    await wj_scheduling.create_wj_scheduling(WJSchedulingCreate(fab_id=FAB, scheduled_start_date=T0), db, user)
    entry = await _only(db, "wj_scheduling_create", "wj_schedulings")
    assert _change(entry, "current_stage") == ("wj_programmings", "wj_schedulings")
    record = (await db.execute(select(WJScheduling))).scalar_one()
    await wj_scheduling.update_wj_scheduling(record.id, WJSchedulingUpdate(technician_id=CAD_USER), db, user)
    entry = await _only(db, "wj_scheduling_update", "wj_schedulings")
    assert _change(entry, "technician_id") == (None, CAD_USER)


async def test_resurface_schedule_and_completion(db, user):
    fab = await db.get(Fab, FAB)
    fab.shop_date_schedule = T0
    await db.commit()
    await resurface_scheduling.create_resurface_scheduling(ResurfaceSchedulingCreate(fab_id=FAB, total_sqft="10"), db, user)
    entry = await _only(db, "resurface_scheduling_create", "resurface_schedulings")
    assert _change(entry, "total_sqft") == (None, "10")
    assert _change(entry, "current_stage") == ("drafting", "resurface_scheduling")
    record = (await db.execute(select(ResurfaceScheduling))).scalar_one()

    await resurface_scheduling.update_resurface_scheduling(record.id, ResurfaceSchedulingUpdate(is_completed=True), db, user)
    entry = await _only(db, "resurface_scheduling_complete", "resurface_schedulings")
    assert _change(entry, "is_completed") == (False, True)
    assert _change(entry, "current_stage") == ("resurface_scheduling", "install_scheduling")


# ── Timers: one entry for each button press ──────────────────────────────────

BOOKKEEPING = {"current_pause_start_time", "current_pause_start_at", "current_run_start_at", "session_start_time",
               "session_start_at", "session_end_time", "stopped_at", "total_pause_duration", "total_pause_seconds"}


async def _press(db, call, table, label, steps, fab_id=FAB, target="FAB 100"):
    verbs = {"start": "started", "pause": "paused", "on_hold": "paused", "resume": "resumed", "end": "stopped", "stop": "stopped"}
    entries = []
    for action in steps:
        await call(action)
        operation = {"on_hold": "timer_pause", "end": "timer_stop"}.get(action, f"timer_{action}")
        entry = await _only(db, operation, table, fab_id=fab_id)
        assert entry.activity_message == f"{label} timer {verbs[action]} for {target}"
        assert "status" in entry.changed_fields and not BOOKKEEPING & set(entry.changed_fields)
        entries.append(entry)
    return entries


async def test_drafting_and_cnc_timers(db, user):
    for call, schema, table, label in (
        (drafting.manage_drafting_session, DraftingSessionAction, "drafting_sessions", "Drafting"),
        (cnc.manage_cnc_session, CNCDraftingSessionAction, "cnc_drafting_sessions", "CNC"),
    ):
        async def press(action):
            await call(FAB, schema(drafter_id=CAD_USER, action=action, sqft_drafted="12" if action == "end" else None,
                                   note="Lunch" if action == "pause" else None), db, user)

        started, paused, _, _, stopped = await _press(
            db, press, table, label, ["start", "pause", "resume", "on_hold", "end"])
        assert _change(started, "status") == (None, "drafting") and _change(started, "drafter_id") == (None, CAD_USER)
        assert _change(paused, "status") == ("drafting", "paused")
        # Sam pressed the button on Cara's timer: both are in the entry.
        assert paused.user_id == SHOP_USER and paused.new_values["timer_person_id"] == CAD_USER
        assert paused.new_values["note"] == "Lunch"
        assert _change(stopped, "cumulative_sqft_drafted") == ("0", "12")


async def test_slabsmith_and_final_programming_timers(db, user):
    for call, schema, table, label in (
        (slabsmith.manage_slabsmith_session, SlabSmithSessionUpdate, "slab_smith_sessions", "SlabSmith"),
        (final_programming.manage_programming_session, FinalProgrammingSessionUpdate, "final_programming_sessions", "Final Programming"),
    ):
        async def press(action):
            await call(FAB, schema(action=action, work_percentage_done=100 if action == "end" else None), db, user)

        entries = await _press(db, press, table, label, ["start", "pause", "resume", "end"])
        assert "timer_person_id" not in entries[1].new_values  # their own timer
        assert entries[-1].new_values["work_percentage_done"] == 100


async def test_shop_timer_and_a_refused_press(db, user):
    async def press(action):
        await operators._process_current_operator_job_timer_action(
            job_id=JOB, fab_id=FAB, action=action, db=db, current_user=user)

    await _press(db, press, "operator_job_timer_sessions", "Shop", ["start", "pause", "resume", "stop"])
    with pytest.raises(HTTPException):
        await press("pause")  # nothing is running
    assert await _entries(db) == []


async def _plan(db):
    station = await db.get(WorkStation, 1)
    station.operator_ids = [SHOP_USER]
    return await _add(db, ShopCutPlan, fab_id=FAB, user_id=SHOP_USER, workstation_id=1, planning_section_id=1,
                      estimated_hours=2, work_percentage=0, created_by=1)


async def test_shop_plan_timer_also_shows_the_progress_it_set(db, user):
    plan = await _plan(db)

    async def press(action):
        await shop_cut_plan.manage_shop_cut_plan_timer(
            plan.id, ShopCutPlanTimerActionRequest(action=action, work_percentage={"pause": 40, "stop": 100}.get(action)), db, user)

    started, paused, _, stopped = await _press(
        db, press, "shop_cut_plan_timer_sessions", "Shop plan", ["start", "pause", "resume", "stop"])
    assert "actual_start_date" in started.changed_fields
    assert _change(paused, "work_percentage") == (0, 40)
    assert _change(stopped, "work_percentage") == (40, 100) and "actual_end_date" in stopped.changed_fields


async def test_shop_plan_progress_typed_in_by_the_operator(db, user, monkeypatch):
    plan = await _plan(db)
    changes_before_response = AsyncMock(side_effect=RuntimeError("response needs Postgres"))
    monkeypatch.setattr(operators, "_recalculate_operator_job_work_totals", changes_before_response)
    row = (plan, SimpleNamespace(id=FAB), SimpleNamespace(id=JOB))
    real_execute = db.execute

    async def execute(statement, *args, **kwargs):
        if "shop_cut_plans" in str(statement) and "business_jobs" in str(statement):
            return SimpleNamespace(first=lambda: row)
        return await real_execute(statement, *args, **kwargs)

    monkeypatch.setattr(db, "execute", execute)
    with pytest.raises(RuntimeError):
        await operators.update_workstation_task_by_id(
            SHOP_USER, 1, plan.id, OperatorWorkstationTaskUpdateRequest(work_percentage=60), None, db, user)
    entry = await _only(db, "shop_plan_progress", "shop_cut_plans")
    assert entry.changed_fields == ["work_percentage"] and _change(entry, "work_percentage") == (0, 60)


async def test_install_and_templating_timers(db, user):
    await _add(db, InstallScheduling, fab_id=FAB, installer_id=SHOP_USER)

    async def install(action):
        await getattr(job_timers, f"{action}_installer_job_timer")(
            JOB, InstallerJobTimerCommandRequest(sqft_installed=30, sqft_not_installed=10) if action == "stop" else None,
            FAB, db, user)

    entries = await _press(db, install, "installer_job_timer", "Install", ["start", "pause", "resume", "stop"])
    assert _change(entries[-1], "sqft_installed") == (None, 30)

    async def template(action):
        await getattr(job_timers, f"{action}_templater_job_timer")(
            JOB, CAD_USER, TemplaterJobTimerCommandRequest(sqft_templated=40) if action == "stop" else None, None, db, user)

    # A timer on the whole job has no FAB: the entry names the job.
    entries = await _press(db, template, "templater_job_timer", "Templating", ["start", "pause", "resume", "stop"],
                           fab_id=None, target="job 15234")
    assert _change(entries[-1], "sqft_templated") == (None, 40)
    assert entries[-1].new_values["job_id"] == JOB


async def test_technician_work_log(db, user):
    await job_extras.save_technician_clock(job_extras.TechnicianClockInput(
        fab_id=FAB, technician_id=CAD_USER, table_name="templating", started_at=T0, completed_at=T0 + DAY,
        total_sqft_done="40", table_id=1), db, user)
    [entry] = await _entries(db)
    assert (entry.operation, entry.fab_id, _who(entry)) == ("work_log_create", FAB, SAM)
    assert entry.new_values["technician_id"] == CAD_USER and entry.new_values["total_sqft_done"] == "40"


# ── Notes and job media ──────────────────────────────────────────────────────

async def test_fab_note_add_edit_delete(db, user):
    await fab_notes.create_fab_note(FabNotesCreate(fab_id=FAB, note="Farmhouse sink"), db, user)
    [entry] = await _entries(db)
    assert (entry.operation, entry.fab_id, entry.new_values["note"]) == ("fab_note_create", FAB, "Farmhouse sink")
    await db.delete(entry)
    note = (await db.execute(select(FabNotes))).scalar_one()

    await fab_notes.update_fab_note(note.id, FabNotesUpdate(note="Undermount sink"), db, user)
    entry = await _only(db, "fab_note_update", "fab_notes")
    assert entry.changed_fields == ["note"] and _change(entry, "note") == ("Farmhouse sink", "Undermount sink")

    await fab_notes.delete_fab_note(note.id, db, user)
    [entry] = await _entries(db)
    assert (entry.operation, entry.fab_id, entry.record_id) == ("fab_note_delete", FAB, note.id)
    assert entry.old_values["note"] == "Undermount sink" and entry.new_values is None


async def test_job_note_and_job_media(db, user, uploads):
    await jobs.add_job_note(JOB, jobs.JobNoteRequest(note="Gate code 12"), db, user)
    entry = await _only(db, "job_note_create", "business_jobs", fab_id=None)
    assert (entry.record_id, entry.activity_message) == (JOB, "Note added to job 15234")
    assert _change(entry, "note") == (None, "Gate code 12")

    await jobs.upload_job_media(JOB, [_upload("a.pdf"), _upload("b.pdf")], "install", "photo", None, db, user, uploads)
    entry = await _only(db, "file_add", "business_jobs", fab_id=None)
    assert (entry.record_id, entry.activity_message) == (JOB, "2 files added to Job Media for job 15234")

    saved = (await db.execute(select(File).where(File.name == "a.pdf"))).scalar_one()
    await jobs.delete_job_media(JOB, saved.id, db, user)
    entry = await _only(db, "file_remove", "business_jobs", fab_id=None)
    assert _change(entry, "files") == (["a.pdf"], None)

    await file_router.upload_file(None, _upload("c.pdf"), None, None, None, JOB, "uploads", db, user, uploads)
    entry = await _only(db, "file_add", "business_jobs", fab_id=None)
    assert entry.activity_message == 'File "c.pdf" added to job 15234'
    await file_router.upload_file(None, _upload("d.pdf"), None, None, None, None, "uploads", db, user, uploads)
    assert await _entries(db) == []  # attached to nothing yet


# ── Corrections made from reports ────────────────────────────────────────────

async def test_report_edits_of_revenue_cost_and_installer(db, user):
    await reports.patch_owner_monthly_cut_completion(
        FAB, reports.MonthlyCutCompletionPatchRequest(revenue=1200, cost_of_stone=300), db, user)
    entry = await _only(db, "report_correction", "fabs")
    assert set(entry.changed_fields) == {"revenue", "cost_of_stone"}
    assert _change(entry, "revenue") == (None, 1200.0)
    assert entry.activity_message == "FAB 100 corrected from the Monthly Cut Completion report"

    await _add(db, InstallCompletion, fab_id=FAB, installer_id=SHOP_USER, total_sqft_installed="40")
    await reports.patch_owner_monthly_install_completion(
        FAB, reports.MonthlyInstallCompletionPatchRequest(sq_ft=35, installer_id=CAD_USER), db, user)
    entry = await _only(db, "report_correction", InstallCompletion.__tablename__)
    assert _change(entry, "installer_id") == (SHOP_USER, CAD_USER)
    assert _change(entry, "total_sqft_installed") == ("40", "35.00")

    await reports.patch_owner_daily_install_completion(
        FAB, reports.DailyInstallCompletionPatchRequest(revenue=1500, sq_ft=36), db, user)
    entry = await _only(db, "report_correction", InstallCompletion.__tablename__)
    assert _change(entry, "revenue") == (1200.0, 1500.0) and _change(entry, "total_sqft_installed") == ("35.00", "36.00")


async def test_dashboard_edit_writes_one_entry_per_fab(db, user):
    for fab_id in (FAB, FAB_2):
        await _add(db, Templating, fab_id=fab_id, technician_id=CAD_USER, is_completed=False)
    await reports.update_owner_installation_template_dashboard(
        reports.InstallationTemplateDashboardPatchRequest(**{"type": "templater", "job_id": JOB, "Activity Complete": True}), db, user)
    entries = await _entries(db)
    assert sorted((e.operation, e.fab_id) for e in entries) == [("report_correction", FAB), ("report_correction", FAB_2)]
    assert all(_change(entry, "is_completed") == (False, True) for entry in entries)
    for entry in entries:
        await db.delete(entry)

    await _add(db, InstallCompletion, fab_id=FAB, installer_id=SHOP_USER, completion_notes=None)
    timer = await _add(db, InstallerJobTimerSession, job_id=JOB, fab_id=FAB, installer_id=SHOP_USER, status="stopped",
                       total_work_seconds=60, created_by=1)
    await reports.update_owner_installation_template_dashboard(reports.InstallationTemplateDashboardPatchRequest(
        **{"type": "installer", "job_id": JOB, "fab_id": FAB, "timer_session_id": timer.id, "total work seconds": 3600,
           "reason": "Forgot to stop"}), db, user)
    entry = await _only(db, "report_correction", InstallCompletion.__tablename__)
    assert _change(entry, "total_work_seconds") == (60, 3600)
    assert _change(entry, "completion_notes") == (None, "Forgot to stop")


# ── Moves nobody chose ───────────────────────────────────────────────────────

async def test_the_automatic_move_to_shop_says_it_was_automatic(db, user):
    fab = await db.get(Fab, FAB)
    fab.current_stage, fab.cutlist_complete = "cut_list", True
    from src.app.interface.generated_schemas import PlanningSection
    wj = await _add(db, PlanningSection, id=2, plan_name="WJ")
    cut = await _add(db, PlanningSection, id=3, plan_name="Cut")
    for section in (cut, wj):
        await _add(db, ShopCutPlan, fab_id=FAB, user_id=SHOP_USER, workstation_id=1, planning_section_id=section.id,
                   estimated_hours=1, work_percentage=100, created_by=1)
    await fabs._transition_completed_cutlist_fabs_to_shop(db, SHOP_USER)
    entry = await _only(db, "fab_stage_change", "fabs")
    assert _change(entry, "current_stage") == ("cut_list", "shop")
    assert "automatically" in entry.activity_message

    await fabs._transition_completed_cutlist_fabs_to_shop(db, SHOP_USER)
    assert await _entries(db) == []


async def test_opening_the_cut_list_of_a_finished_fab_records_the_automatic_move(db, user):
    fab = await db.get(Fab, FAB)
    fab.current_stage, fab.cutlist_complete = "cut_list", True
    (await db.get(BusinessJob, JOB)).account_id = 1
    for model in (Account, StoneType, StoneColor, StoneThickness, Edge):
        await _add(db, model, id=1)
    await cut_list.get_cut_list_details(FAB, db, user)
    entry = await _only(db, "fab_stage_change", "fabs")
    assert _change(entry, "current_stage") == ("cut_list", "shop")
    assert "automatically" in entry.activity_message

    await cut_list.get_cut_list_details(FAB, db, user)
    assert await _entries(db) == []  # just reading


# ── Failures ─────────────────────────────────────────────────────────────────

async def test_a_change_that_is_rolled_back_leaves_no_entry(db, user, monkeypatch):
    record = await _drafting(db)
    monkeypatch.setattr(db, "commit", AsyncMock(side_effect=RuntimeError("database went away")))
    with pytest.raises(RuntimeError):
        await drafting.update_drafting(record.id, DraftingUpdate(draft_note="Lost"), db, user)
    await db.rollback()
    assert (await db.execute(select(AuditTrail))).scalars().all() == []
    assert (await db.execute(select(Drafting.draft_note))).scalar_one() is None


async def test_an_entry_that_cannot_be_written_does_not_stop_the_action(db, user, monkeypatch):
    record = await _drafting(db)
    monkeypatch.setattr(audit, "actor_for", AsyncMock(side_effect=RuntimeError("no department")))
    await drafting.update_drafting(record.id, DraftingUpdate(draft_note="Kept"), db, user)
    await drafting.add_file_to_drafting(record.id, 7, None, None, db, user)
    assert await _entries(db) == []
    assert (record.draft_note, record.file_ids) == ("Kept", "7")
