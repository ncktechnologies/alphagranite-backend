"""
Hide deleted and archived FABs from every ORM query by default.

A FAB that is deleted or archived (see ``service/fab_removal.py``) keeps its
rows in every stage table, so an archived FAB can be restored. Rather than
adding a status filter to each of the many widget, list, calendar and report
queries, this listener adds ``fabs.status_id NOT IN (deleted, archived)`` to any
ORM SELECT that involves ``Fab`` (including aliases, joins and subqueries).

Opt out when a query must see removed FABs (restore, the archived list, a
single FAB's details):

    db.info[INCLUDE_REMOVED_FABS] = True                      # whole session
    select(Fab).execution_options(include_removed_fabs=True)  # one statement

Queries that never mention ``Fab`` (e.g. ``select(ShopCutPlan)``) are not
affected; removal handles those by stopping timers and clearing schedules.
"""
from sqlalchemy import event, select
from sqlalchemy.orm import ORMExecuteState, Session, with_loader_criteria

from src.app.database.fab import Fab
from src.app.database.status import Status

REMOVED_FAB_STATUS_SLUGS = ("deleted", "archived")
INCLUDE_REMOVED_FABS = "include_removed_fabs"

# Looked up by slug inside the query, so no status IDs are hard-coded.
_REMOVED_STATUS_IDS = select(Status.value_id).where(Status.slug.in_(REMOVED_FAB_STATUS_SLUGS))


def _visible_fabs(cls):
    return cls.status_id.notin_(_REMOVED_STATUS_IDS)


def removed_fabs_included(session: Session, execution_options) -> bool:
    return bool(execution_options.get(INCLUDE_REMOVED_FABS) or session.info.get(INCLUDE_REMOVED_FABS))


@event.listens_for(Session, "do_orm_execute")
def _hide_removed_fabs(state: ORMExecuteState) -> None:
    # Refreshes and lazy column loads target a row already in hand; leave them alone.
    if not state.is_select or state.is_column_load:
        return
    if removed_fabs_included(state.session, state.execution_options):
        return
    state.statement = state.statement.options(
        with_loader_criteria(Fab, _visible_fabs, include_aliases=True)
    )
