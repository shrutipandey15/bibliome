"""Public surface — reduced to the one legitimate case (Phase 5 B5.1).

The old username/entry-based public endpoints (stream, echoes, card, room, per-echo
images) are gone — they bypassed the visibility spine. The one image left is
the share card's link preview, served beside the page on /s/ (og.py). What
remains here is the share-token DNA card as JSON: a revocable, opt-in capability link the user creates
for themselves (visibility spine, B2.1). Echo is the one real public surface.
"""

import logging
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.middleware.rate_limit import RateLimiter
from app.services.card_counts import bump, crawler_name
from app.services.dna_service import card_payload
from app.services.visibility import resolve_share_token

logger = logging.getLogger("bibliome.public")

router = APIRouter(prefix="/public", tags=["public"])

# Unauthenticated → rate-limited (audit P1-6). No longer heavy: the card is a
# cached-column read now, which is also why the Redis layer that used to sit in
# front of the live DNA compute is gone.
public_limiter = RateLimiter(max_requests=30, window_seconds=60, prefix="public")


@router.get("/shared/{token}")
async def get_shared_card(token: str, request: Request, db: AsyncSession = Depends(get_db)):
    """DNA profile via a revocable share token — the one way to share a profile."""
    await public_limiter.check(request)
    # Token validity is always resolved live (two indexed lookups) so revocation
    # and expiry are immediate.
    user = await resolve_share_token(db, token)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Link invalid or expired")

    # Cache read only, and the same cache the owner's own DNA tab renders. This
    # endpoint used to recompute a *second*, older engine live, which meant a
    # reader's share link could name a different archetype than the app showed
    # them — and could name one at all for a 3-book reader the app told to keep
    # reading. One engine, every surface.
    card = card_payload(user)
    if card is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="This reader's DNA isn't ready yet")

    return {"handle": user.handle, "share_token": token, **card}


count_limiter = RateLimiter(max_requests=60, window_seconds=60, prefix="pub_count")


class WebCount(BaseModel):
    # The app sends the first six at most once per browser tab, so they are near
    # enough "people"; the last two are every time. Finished sign-ups are counted
    # by /auth/register.
    what: Literal["visit", "saw_book", "explored", "guest_log", "form_shown", "form_started", "book_page", "search"]
    page: Literal["landing", "book", "search", "card", "dna", "other"]


@router.post("/counts", status_code=status.HTTP_204_NO_CONTENT)
async def count_visit(data: WebCount, request: Request, db: AsyncSession = Depends(get_db)):
    """One more in today's total. No cookie, and the address is only looked at to
    stop floods: neither it nor anything else about the visitor is stored."""
    await count_limiter.check(request)
    if crawler_name(request.headers.get("user-agent")) is None:
        await bump(db, f"web_{data.what}", data.page)
