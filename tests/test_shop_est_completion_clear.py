"""P1-08: a FAB's shop est. completion date can be cleared, and a cleared date stays empty."""
from datetime import datetime

import src.app.database.model_registry  # noqa: F401
from src.app.database.audit_trail import AuditTrail
from src.app.database.fab import Fab
from src.app.routers import fabs as fabs_router

PLANS = [
    {"scheduled_end_date": "2026-12-10T15:00:00"},
    {"scheduled_end_date": "2026-12-14T11:00:00"},
]


class _RecordingSession:
    def __init__(self):
        self.added = []

    def add(self, obj):
        self.added.append(obj)


def test_stored_date_wins():
    assert fabs_router._coalesce_shop_est_completion_date("2026-12-20", PLANS) == "2026-12-20"


def test_never_set_date_still_comes_from_the_latest_plan_end():
    derived = fabs_router._coalesce_shop_est_completion_date(None, PLANS)
    assert derived is not None and derived.startswith("2026-12-14")


def test_cleared_date_stays_empty_even_with_scheduled_plans():
    assert fabs_router._coalesce_shop_est_completion_date(None, PLANS, "2026-12-22T09:00:00") is None
    assert fabs_router._coalesce_shop_est_completion_date(None, PLANS, datetime(2026, 12, 22, 9)) is None


def test_clearing_marks_the_fab_and_writes_an_audit_row():
    db = _RecordingSession()
    fab = Fab(id=14945, shop_est_completion_date=None)

    fabs_router._record_shop_est_completion_change(db, fab, datetime(2026, 12, 18), user_id=7)

    assert fab.shop_est_completion_cleared_at is not None
    [audit] = db.added
    assert isinstance(audit, AuditTrail)
    assert audit.operation == "shop_est_completion_cleared"
    assert audit.record_id == 14945 and audit.user_id == 7
    assert audit.old_values == {"shop_est_completion_date": "2026-12-18"}
    assert audit.new_values == {"shop_est_completion_date": None}
    assert "was 2026-12-18" in audit.activity_message


def test_clearing_a_date_that_was_never_stored_is_still_recorded():
    # The page may have shown a plan-derived date; clearing it must stop that too.
    db = _RecordingSession()
    fab = Fab(id=1, shop_est_completion_date=None)
    fabs_router._record_shop_est_completion_change(db, fab, None, user_id=7)
    assert fab.shop_est_completion_cleared_at is not None
    assert "was not set" in db.added[0].activity_message


def test_setting_a_date_again_removes_the_cleared_mark_without_an_audit_row():
    db = _RecordingSession()
    fab = Fab(id=1, shop_est_completion_date=datetime(2026, 12, 30), shop_est_completion_cleared_at=datetime(2026, 12, 22))
    fabs_router._record_shop_est_completion_change(db, fab, None, user_id=7)
    assert fab.shop_est_completion_cleared_at is None
    assert db.added == []
