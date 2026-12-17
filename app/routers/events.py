"""POST /events: the few usage events only the app can see (handoff E).

First-party, signed-in readers only, names from event_service.CLIENT_EVENTS and
no props: the server already knows who and when, and that is all it keeps.
"""

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.middleware.auth import get_current_user
from app.middleware.rate_limit import RateLimiter
from app.models.user import User
from app.services import event_service

router = APIRouter(prefix="/events", tags=["events"])
events_limiter = RateLimiter(max_requests=60, window_seconds=60, prefix="events")


class EventIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)


@router.post("", status_code=status.HTTP_204_NO_CONTENT)
async def post_event(
    data: EventIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if data.name not in event_service.CLIENT_EVENTS:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Unknown event")
    await events_limiter.check_key(str(current_user.id))
    await event_service.record(db, current_user.id, data.name)
