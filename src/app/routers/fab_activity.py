"""GET /fabs/{fab_id}/activity: one FAB's activity timeline (SOW M4 T2)."""
from typing import Any, Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.database import get_db
from src.app.database.fab import Fab
from src.app.database.fab_visibility import INCLUDE_REMOVED_FABS
from src.app.database.user import User
from src.app.interface.response_wrappers import SuccessResponse
from src.app.middleware.jwt_auth import get_current_user
from src.app.service import audit_log, fab_activity
from src.app.utils.helpers import error_response, success_response

router = APIRouter()


@router.get("/fabs/{fab_id:int}/activity", response_model=SuccessResponse[dict])
async def get_fab_activity(
    fab_id: int,
    types: Optional[str] = Query(None, description="Only these event types, comma separated (hold,stage,timer,...)"),
    order: str = Query("desc", description="desc = newest first (default), asc = oldest first"),
    offset: int = Query(0, ge=0),
    limit: int = Query(200, ge=1, le=1000),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Any:
    """Everything that happened to a FAB, newest first: holds, stage moves, field changes,
    schedules, shop plans, revisions, timers and notes.

    Anyone who can open the FAB can see its activity. The old and new values of a
    change are only included for people who may see the Audit Log.
    """
    if order.lower() not in ("asc", "desc"):
        raise error_response("order must be asc or desc", 400)
    try:
        wanted_types = fab_activity.parse_types(types)
    except ValueError as exc:
        raise error_response(str(exc), 400)

    # Like the FAB details, the activity of a deleted or archived FAB stays viewable.
    db.info[INCLUDE_REMOVED_FABS] = True
    fab = (await db.execute(select(Fab).where(Fab.id == fab_id))).scalar_one_or_none()
    if fab is None:
        raise error_response("Fab not found", 404)

    show_values = await audit_log.can_view_audit_log(db, current_user)
    timeline = await fab_activity.fab_timeline(
        db, fab, show_values=show_values, types=wanted_types,
        newest_first=order.lower() == "desc", offset=offset, limit=limit,
    )
    return success_response(
        {
            "fab_id": fab_id,
            "total": timeline["total"],
            "offset": offset,
            "limit": limit,
            "order": order.lower(),
            "can_see_values": show_values,
            "types": list(fab_activity.EVENT_TYPES),
            "counts": timeline["counts"],
            "events": timeline["events"],
        },
        "FAB activity retrieved successfully",
    )
