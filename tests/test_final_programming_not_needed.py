from datetime import datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import Boolean, Column, DateTime, Integer, MetaData, String, Table, create_engine, select

from src.app.database.fab import Fab
from src.app.routers import cut_list, fabs

SHOP_DATE = datetime(2026, 12, 10)

# fab_id: (current_stage, shop_date_schedule, final_programming_complete, final_programming_needed, fp_not_needed)
FABS = {
    1: ("cut_list", SHOP_DATE, False, True, False),    # scheduled, FP pending      -> shown
    2: ("cut_list", SHOP_DATE, False, False, False),   # created "FP not needed"    -> hidden
    3: ("cut_list", SHOP_DATE, False, True, True),     # cut list "FP not needed"   -> hidden
    4: ("cut_list", SHOP_DATE, True, True, False),     # FP done                    -> hidden
    5: ("cut_list", None, False, True, False),         # not scheduled              -> hidden
    6: ("final_programming", None, False, True, False),  # explicitly in FP stage   -> shown
}


@pytest.fixture
def connection():
    # Only the columns the filter reads (the real fabs table uses JSONB, which SQLite lacks).
    metadata = MetaData()
    fab_table = Table(
        Fab.__tablename__, metadata, Column("id", Integer, primary_key=True),
        Column("current_stage", String), Column("shop_date_schedule", DateTime),
        Column("final_programming_complete", Boolean), Column("final_programming_needed", Boolean),
        Column("fp_not_needed", Boolean),
    )
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(fab_table.insert(), [
            {
                "id": fab_id, "current_stage": stage, "shop_date_schedule": shop_date,
                "final_programming_complete": fp_complete, "final_programming_needed": fp_needed,
                "fp_not_needed": fp_not_needed,
            }
            for fab_id, (stage, shop_date, fp_complete, fp_needed, fp_not_needed) in FABS.items()
        ])
        yield conn
    engine.dispose()


def test_final_programming_queue_skips_fabs_that_do_not_need_it(connection):
    visible = connection.execute(
        select(Fab.id).where(fabs._stage_filter_condition("final_programming")).order_by(Fab.id)
    ).scalars().all()

    assert visible == [1, 6]


@pytest.mark.parametrize("fp_needed, fp_not_needed, expected", [
    (True, False, True),
    (False, False, False),
    (True, True, False),
    (None, False, True),
])
def test_requires_final_programming(fp_needed, fp_not_needed, expected):
    fab = SimpleNamespace(final_programming_needed=fp_needed, fp_not_needed=fp_not_needed)
    assert cut_list._requires_final_programming(fab) is expected


# P1-02 "No FP needed": a FAB created with the box ticked goes from the cut list straight to the Shop.

@pytest.mark.parametrize("fp_needed, fp_not_needed, expected", [
    (True, False, "final_programming"),
    (False, False, "shop"),   # "No FP needed" ticked when the FAB was created
    (True, True, "shop"),     # FP marked not needed from the cut list
    (None, False, "final_programming"),
])
def test_stage_after_cut_list(fp_needed, fp_not_needed, expected):
    from src.app.service.fab_flow import stage_after_cut_list

    fab = SimpleNamespace(final_programming_needed=fp_needed, fp_not_needed=fp_not_needed)
    assert stage_after_cut_list(fab) == expected


@pytest.mark.asyncio
async def test_no_fp_needed_fab_moves_from_cut_list_to_shop_without_final_programming():
    fab = SimpleNamespace(
        id=2, current_stage="cut_list", cutlist_complete=True, cnc_linft=None,
        final_programming_needed=False, fp_not_needed=False, final_programming_complete=False,
        next_stage="shop", updated_at=None, updated_by=None,
    )
    moved = await cut_list._transition_to_shop_if_cutlist_complete(db=None, fab=fab, user_id=7)
    assert moved is True
    assert (fab.current_stage, fab.next_stage, fab.updated_by) == ("shop", None, 7)
