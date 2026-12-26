"""``GET /reports/drill``: what a report figure counts, and the FABs behind it."""
from collections import Counter

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.database import get_db
from src.app.database.account import Account
from src.app.database.business_job import BusinessJob
from src.app.database.fab import Fab
from src.app.database.fab_visibility import INCLUDE_REMOVED_FABS, REMOVED_FAB_STATUS_SLUGS
from src.app.database.status import Status
from src.app.database.user import User
from src.app.middleware.jwt_auth import get_current_user
from src.app.service.report_drill import fab_ids_condition, open_figure
from src.app.utils.helpers import success_response

router = APIRouter(prefix="/reports", tags=["Reports"])


@router.get("/drill")
async def get_report_drill(
    drill: str = Query(..., description="A drill key taken from a report's `drills`"),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=0, le=500, description="Rows to return; 0 for the counts only"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    report, figures, figure = await open_figure(db, drill, current_user)
    fab_ids = figure.distinct_fab_ids
    db.info[INCLUDE_REMOVED_FABS] = True
    condition = fab_ids_condition(fab_ids)
    # value_id has no unique constraint, so the slug is looked up rather than joined.
    slugs = dict((await db.execute(select(Status.value_id, Status.slug))).all())
    removed_ids = [value_id for value_id, slug in slugs.items() if slug in REMOVED_FAB_STATUS_SLUGS]

    found, jobs = (await db.execute(
        select(func.count(Fab.id), func.count(func.distinct(Fab.job_id))).where(condition)
    )).one()
    removed = (await db.execute(
        select(func.count(Fab.id)).where(condition, Fab.status_id.in_(removed_ids))
    )).scalar() or 0

    rows = []
    if limit:
        times = Counter(figure.fab_ids)
        result = await db.execute(
            select(Fab.id, Fab.fab_type, Fab.current_stage, Fab.input_area, Fab.total_sqft, Fab.status_id, Fab.job_id,
                   BusinessJob.job_number, BusinessJob.name.label("job_name"), Account.name.label("account_name"))
            .join(BusinessJob, BusinessJob.id == Fab.job_id, isouter=True)
            .join(Account, Account.id == BusinessJob.account_id, isouter=True)
            .where(condition).order_by(Fab.id.desc()).offset(skip).limit(limit)
        )
        for row in result.mappings():
            slug = slugs.get(row["status_id"])
            rows.append({
                **{key: value for key, value in row.items() if key not in {"id", "status_id"}},
                "fab_id": row["id"],
                "removed": slug if slug in REMOVED_FAB_STATUS_SLUGS else None,
                "records": times[row["id"]],
            })

    return success_response(
        {
            "report": report.title,
            "label": figure.label,
            "period": figures.period,
            "unit": {"one": figure.unit[0], "many": figure.unit[1]},
            "count": figure.count,
            "fab_count": found,
            "job_count": jobs,
            "removed_count": removed,
            # Records with no FAB, or whose FAB no longer exists: nothing to list for them.
            "without_fab_count": sum(1 for fab_id in figure.fab_ids if fab_id is None),
            "missing_fab_count": len(fab_ids) - found,
            "why": figure.why,
            "rows": rows,
        },
        "Report drill-down retrieved",
    )
