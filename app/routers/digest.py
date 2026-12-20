"""The weekly digest page.

- GET  /digest/{period}         the week's digest, nothing held back.
- POST /digest/{period}/click   the reader opened it, or tapped through a section.
- POST /digest/{period}/answer  the reader's answer to that week's question.
"""

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.middleware.auth import get_current_user
from app.models.book_entry import BookEntry
from app.models.notification import DigestClick, NotificationDigest
from app.models.digest_extra import QuestionAnswer
from app.models.user import User
from app.services import event_service, question_service
from app.services.digest_service import question_for

router = APIRouter(prefix="/digest", tags=["digest"])


@router.get("/{period}")
async def get_digest(
    period: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    row = (await db.execute(select(NotificationDigest).where(
        NotificationDigest.user_id == current_user.id, NotificationDigest.period == period,
    ))).scalar_one_or_none()
    if row is None or not (row.payload or {}).get("sections"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No digest for that week")
    d = row.payload
    sections = []
    for s in d["sections"]:
        s = {k: v for k, v in s.items() if k != "tease"}
        # The past-self note is read live, never copied into the digest: if the
        # reader edited or deleted it since, the page says what's there now.
        if s["kind"] == "past_self":
            e = (await db.execute(select(BookEntry).where(
                BookEntry.id == uuid.UUID(s["data"]["entry_id"]), BookEntry.user_id == current_user.id,
            ))).scalar_one_or_none()
            s["reveal"] = {"note": e.notes, "finish_thought": e.finish_thought} if e else None
        # This week's own notes, read live for the same reason.
        if s["kind"] == "this_week" and s["data"].get("books"):
            ids = [uuid.UUID(b["entry_id"]) for b in s["data"]["books"]]
            rows = (await db.execute(select(BookEntry.id, BookEntry.notes, BookEntry.finish_thought).where(
                BookEntry.id.in_(ids), BookEntry.user_id == current_user.id))).all()
            s["reveal"] = {"notes": {str(r.id): ((r.notes or "").strip() or (r.finish_thought or "").strip())
                                     for r in rows if (r.notes or "").strip() or (r.finish_thought or "").strip()}}
        if s["kind"] == "weekly_question":
            a = (await db.execute(select(QuestionAnswer).where(
                QuestionAnswer.user_id == current_user.id, QuestionAnswer.period == row.period,
            ))).scalar_one_or_none()
            rp = s["data"].get("results_period")
            s["reveal"] = {"mine": question_service.mine(a),
                           "results": await question_service.results(db, rp) if rp else None}
        sections.append(s)
    return {"period": row.period, "subject": row.subject, "intro": d.get("intro"),
            "sections": sections, "action": d.get("action"), "sent_at": row.sent_at,
            "voice": d.get("voice")}


class ClickIn(BaseModel):
    # "open" (the page itself), a section kind, or "action".
    section: str = Field(min_length=1, max_length=30)
    # Where the page was opened from: the push links carry ?from=push. (There is
    # no digest email; it is in-app on purpose, see digest_service.)
    source: Literal["app", "push"] = "app"


@router.post("/{period}/click", status_code=status.HTTP_204_NO_CONTENT)
async def record_click(
    period: str,
    data: ClickIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Click-through, once per (digest, section): the digest's success metric."""
    digest_id = (await db.execute(select(NotificationDigest.id).where(
        NotificationDigest.user_id == current_user.id, NotificationDigest.period == period,
    ))).scalar_one_or_none()
    if digest_id is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No digest for that week")
    new = (await db.execute(insert(DigestClick).values(
        id=uuid.uuid4(), digest_id=digest_id, section=data.section,
    ).on_conflict_do_nothing(constraint="uq_digest_click").returning(DigestClick.id))).scalar_one_or_none()
    if new is not None:  # once per (digest, section), like the click itself
        if data.section == "open":
            await event_service.record(db, current_user.id, "digest_opened", source=data.source)
        else:
            await event_service.record(db, current_user.id, "digest_section_tapped", section=data.section)


class AnswerIn(BaseModel):
    entry_id: uuid.UUID | None = None      # a book from the reader's shelf...
    book_title: str | None = Field(default=None, max_length=300)   # ...or one typed in
    book_author: str | None = Field(default=None, max_length=200)
    note: str | None = Field(default=None, max_length=280)
    share: bool = False                    # others may see it, anonymously


@router.post("/{period}/answer")
async def answer(
    period: str,
    data: AnswerIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Answer the question of a digest you were sent. One answer per week; sending
    again replaces it."""
    row = (await db.execute(select(NotificationDigest).where(
        NotificationDigest.user_id == current_user.id, NotificationDigest.period == period,
    ))).scalar_one_or_none()
    if row is None or not any(s["kind"] == "weekly_question" for s in (row.payload or {}).get("sections", [])):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No question that week")
    try:
        a = await question_service.save_answer(
            db, current_user.id, period, question_for(period)["id"], entry_id=data.entry_id,
            book_title=data.book_title, book_author=data.book_author, note=data.note, share=data.share)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e))
    return question_service.mine(a)
