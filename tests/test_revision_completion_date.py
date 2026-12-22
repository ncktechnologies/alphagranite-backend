from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.app.interface.business_schemas import RevisionCreate, RevisionUpdate
from src.app.routers import revisions


@pytest.mark.asyncio
async def test_completing_a_revision_stamps_when_it_was_submitted():
    revision = SimpleNamespace(
        id=3, fab_id=9, assigned_to=None, actual_end_date=None, is_completed=False, revision_type="sales",
        requested_by=1, scheduled_start_date=None, scheduled_end_date=None, actual_start_date=None,
        revision_reason=None, revision_notes=None, department=None, person_name=None, status_id=1,
        created_at=datetime(2026, 10, 30), updated_at=None, updated_by=None, file_ids=None,
    )
    result = MagicMock()
    result.scalar_one_or_none.side_effect = [revision, None]
    db = SimpleNamespace(execute=AsyncMock(return_value=result), commit=AsyncMock(), refresh=AsyncMock())

    with patch.object(revisions, "notify_fab_event", AsyncMock()), \
         patch.object(revisions, "app_now", return_value=datetime(2026, 11, 2, 9, 30)):
        try:
            await revisions.update_revision(3, RevisionUpdate(is_completed=True), db, SimpleNamespace(id=4))
        except Exception:
            pass  # response building isn't under test

    assert revision.actual_end_date == datetime(2026, 11, 2, 9, 30)


@pytest.mark.asyncio
async def test_saving_a_revision_keeps_the_type_the_requester_chose():
    # The revisor screen used to send another (migrated, "SHOP") revision's type here.
    revision = SimpleNamespace(
        id=5, fab_id=9, assigned_to=None, actual_end_date=None, is_completed=False, revision_type="cad",
        requested_by=1, scheduled_start_date=None, scheduled_end_date=None, actual_start_date=None,
        revision_reason=None, revision_notes=None, department=None, person_name=None, status_id=1,
        created_at=datetime(2026, 11, 4), updated_at=None, updated_by=None, file_ids=None,
    )
    result = MagicMock()
    result.scalar_one_or_none.side_effect = [revision, None]
    db = SimpleNamespace(execute=AsyncMock(return_value=result), commit=AsyncMock(), refresh=AsyncMock())

    with patch.object(revisions, "notify_fab_event", AsyncMock()):
        try:
            await revisions.update_revision(
                5, RevisionUpdate(revision_type="SHOP", revision_notes="done", is_completed=True), db, SimpleNamespace(id=5)
            )
        except Exception:
            pass  # response building isn't under test

    assert revision.revision_type == "cad"
    assert revision.revision_notes == "done"


async def _created_revision(**payload):
    """The Revision row create_revision adds for this request."""
    result = MagicMock()
    result.scalar_one_or_none.return_value = SimpleNamespace(id=9, current_stage="sales_ct")
    db = SimpleNamespace(execute=AsyncMock(return_value=result), add=MagicMock(), commit=AsyncMock(),
                         refresh=AsyncMock(), rollback=AsyncMock())
    try:
        # The stage-move timer check has its own tests (test_stage_guard.py).
        with patch.object(revisions, "assert_no_running_timers_for_stage_move", AsyncMock()):
            await revisions.create_revision(
                RevisionCreate(fab_id=9, revision_type="cad", requested_by=4, **payload), db, SimpleNamespace(id=4)
            )
    except Exception:
        pass  # response building isn't under test
    return db.add.call_args.args[0]


@pytest.mark.asyncio
async def test_a_request_sent_as_notes_is_stored_as_the_revision_reason():
    # The Sales CT screen used to send its note as revision_notes with no reason at all.
    revision = await _created_revision(revision_notes="PLEASE REMOVE SCRIBE ON PC 1 OF 4")
    assert (revision.revision_reason, revision.revision_notes) == ("PLEASE REMOVE SCRIBE ON PC 1 OF 4", None)


@pytest.mark.asyncio
async def test_a_request_with_a_reason_keeps_its_reason_and_notes_apart():
    revision = await _created_revision(revision_reason="Faucet hole missing")
    assert (revision.revision_reason, revision.revision_notes) == ("Faucet hole missing", None)
    # The revisor screen sends a reason (even an empty one) alongside the revisor's own notes.
    revision = await _created_revision(revision_reason="", revision_notes="Added faucet hole")
    assert (revision.revision_reason, revision.revision_notes) == ("", "Added faucet hole")
