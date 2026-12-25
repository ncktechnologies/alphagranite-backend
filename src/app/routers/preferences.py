"""The signed-in user's own preferences (saved table defaults).

A preference is a small JSON value under a key such as ``sct.sales_person`` or
``table.view-all-fabs.page_size``. Every signed-in user can read and change their own;
nobody can see or change anyone else's.
"""
import json
from typing import Any

from fastapi import APIRouter, Depends, Path
from pydantic import BaseModel
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.database import get_db
from src.app.database.user import User
from src.app.database.user_preference import UserPreference
from src.app.middleware.jwt_auth import get_current_user
from src.app.utils.helpers import app_now, error_response, success_response

router = APIRouter(prefix="/me/preferences", tags=["User Preferences"])

KEY_PATTERN = r"^[a-z0-9][a-z0-9_.:-]{0,99}$"
MAX_VALUE_BYTES = 4096
MAX_PREFERENCES_PER_USER = 200

PreferenceKey = Path(..., pattern=KEY_PATTERN, description="Lower-case key, e.g. sct.sales_person")


class PreferenceValue(BaseModel):
    value: Any


@router.get("")
async def get_my_preferences(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """All of the current user's preferences as one ``{key: value}`` object."""
    rows = (
        await db.execute(
            select(UserPreference.key, UserPreference.value)
            .where(UserPreference.user_id == current_user.id)
            .order_by(UserPreference.key)
        )
    ).all()
    return success_response({key: value for key, value in rows}, "Preferences retrieved")


@router.put("/{key}")
async def set_my_preference(
    body: PreferenceValue,
    key: str = PreferenceKey,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Save (or replace) one preference for the current user."""
    if len(json.dumps(body.value).encode("utf-8")) > MAX_VALUE_BYTES:
        raise error_response("This setting is too large to save.", 422)

    preference = (
        await db.execute(
            select(UserPreference).where(UserPreference.user_id == current_user.id, UserPreference.key == key)
        )
    ).scalar_one_or_none()

    if preference is None:
        count = (
            await db.execute(
                select(func.count()).select_from(UserPreference).where(UserPreference.user_id == current_user.id)
            )
        ).scalar_one()
        if count >= MAX_PREFERENCES_PER_USER:
            raise error_response("You have saved the maximum number of settings.", 400)
        preference = UserPreference(user_id=current_user.id, key=key)
        db.add(preference)

    preference.value = body.value
    preference.updated_at = app_now()
    await db.commit()
    return success_response(
        {"key": key, "value": preference.value, "updated_at": preference.updated_at.isoformat()},
        "Preference saved",
    )


@router.delete("/{key}")
async def clear_my_preference(
    key: str = PreferenceKey,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Forget one preference, so the table goes back to its built-in default."""
    result = await db.execute(
        delete(UserPreference).where(UserPreference.user_id == current_user.id, UserPreference.key == key)
    )
    await db.commit()
    return success_response({"key": key, "removed": bool(result.rowcount)}, "Preference removed")
