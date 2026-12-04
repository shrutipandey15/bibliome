"""The daily book fact, for the card at the top of the shelf."""

from datetime import date, datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.middleware.auth import get_current_user
from app.models.notification import NotificationPrefs
from app.models.user import User
from app.services.fact_service import fact_for_day, local_today

router = APIRouter(prefix="/facts", tags=["facts"])


@router.get("/today")
async def today(
    day: date | None = Query(default=None, description="The reader's local date, from the browser"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The fact for the reader's own today (fix brief #9).

    `day` is the browser's local date — the one thing that is always right about
    where the reader is, even before their timezone preference is saved. Every
    real local date is within a day of UTC's, so anything further is refused.
    Without it, the saved timezone decides.
    """
    prefs = (await db.execute(select(NotificationPrefs).where(
        NotificationPrefs.user_id == current_user.id))).scalar_one_or_none()
    if day is None:
        day = local_today(prefs)
    elif abs((day - datetime.now(timezone.utc).date()).days) > 1:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Not today anywhere")
    fact = await fact_for_day(db, current_user, prefs, day)
    if fact is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No fact today")
    return fact
