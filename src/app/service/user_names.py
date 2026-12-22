"""Display names for user IDs, looked up in one query."""
from typing import Dict, Iterable, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.database.user import User


async def user_names_by_id(db: AsyncSession, user_ids: Iterable[Optional[int]]) -> Dict[int, str]:
    """Map each known user ID to "First Last". Unknown or empty IDs are left out."""
    ids = {uid for uid in user_ids if uid is not None}
    if not ids:
        return {}
    rows = (await db.execute(select(User.id, User.first_name, User.last_name).where(User.id.in_(ids)))).all()
    names = {r.id: f"{r.first_name or ''} {r.last_name or ''}".strip() for r in rows}
    return {uid: name for uid, name in names.items() if name}
