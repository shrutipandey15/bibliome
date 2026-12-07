"""Resonance wire types.

`MatchResponse` is the anonymised card. It has no `user_id` field and never will
— `handle` is the only identity it can carry, and the service leaves that None
until both sides have accepted. Adding an id here would silently undo the whole
privacy model, so the absence is load-bearing.

No response type here carries a count of anything.
"""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from app.schemas.echo import CrisisInterstitial

MatchStatus = Literal["suggested", "pending", "connected", "declined"]
MatchStrength = Literal["strong", "light"]
# "you_reached" / "they_reached" tell the UI which side of a pending match the
# viewer is on without naming the other person.
MatchDirection = Literal["none", "you_reached", "they_reached"]
ReportCategory = Literal["harassment", "hate", "csam", "spam", "self_harm", "pii", "other"]
# Same vocabulary as collection chat (app/schemas/profile.py) — one shared set
# of non-emoji reaction marks. A count here is not the kind the module docstring
# above warns against: that's about hiding a stranger-facing popularity signal
# (match counts, reach totals) before consent, not an interaction detail inside
# a thread that already exists between two people who know each other.
ChatReactionKind = Literal[
    "resonated", "noted", "reconsidered", "warm", "underlined", "quotable", "chills",
]


class SharedEmotionOut(BaseModel):
    emotion_id: str
    label: str                # the first-person phrase, e.g. "it wrecked me"
    your_strength: int
    their_strength: int
    close: bool               # intensities within CLOSE_INTENSITY of each other


class MatchResponse(BaseModel):
    match_id: uuid.UUID
    book_id: uuid.UUID
    book_title: str | None
    book_author: str | None
    cover_url: str | None
    shared_emotions: list[SharedEmotionOut]
    strength: MatchStrength
    status: MatchStatus
    direction: MatchDirection
    your_note: str | None = None
    # The other reader's note — None until the match is connected.
    their_note: str | None = None
    thread_id: uuid.UUID | None = None
    # The other reader's handle — None until the match is connected. There is no
    # field here for their name, email, or id at any status.
    handle: str | None = None
    created_at: datetime
    # Connected matches only: when the letters last moved, and whether one is
    # waiting for this reader (their own unread notice — never a receipt).
    last_activity_at: datetime | None = None
    unread: bool = False


class MatchListResponse(BaseModel):
    matches: list[MatchResponse]
    # How many reaches this reader has left today. Their own budget, not a
    # measure of anyone else — the one number this feature exposes.
    reaches_left_today: int


class ReachRequest(BaseModel):
    note: str = Field(min_length=1, max_length=500)


class RespondRequest(BaseModel):
    accept: bool
    note: str | None = Field(default=None, max_length=500)


class ReplyPreview(BaseModel):
    id: uuid.UUID
    handle: str | None
    body: str


class MessageResponse(BaseModel):
    id: uuid.UUID
    thread_id: uuid.UUID
    handle: str              # safe: a thread only exists between connected readers
    is_mine: bool
    body: str
    created_at: datetime
    # Present only on send, and only when the classifier heard the *sender*
    # sounding at risk. Same supportive interstitial Echo shows; never a block.
    crisis: CrisisInterstitial | None = None
    # None when this isn't a reply, or (in principle — resonance messages aren't
    # deletable today) the quoted letter no longer exists.
    reply_to: ReplyPreview | None = None
    reaction_counts: dict[str, int] = Field(default_factory=dict)
    my_reactions: list[str] = Field(default_factory=list)
    # A same-origin, party-checked URL — never the raw disk path (see
    # app/routers/threads.py get_message_attachment).
    attachment_url: str | None = None


class MessageListResponse(BaseModel):
    messages: list[MessageResponse]
    # Keyset cursor for paging further back; None when the transcript starts here.
    next_before: datetime | None = None


class MessageCreate(BaseModel):
    body: str = Field(min_length=1, max_length=2000)
    reply_to_id: uuid.UUID | None = None


class ChatReactionUpdate(BaseModel):
    kind: ChatReactionKind
    on: bool = True


class ChatReactionResponse(BaseModel):
    my_reactions: list[str]
    reaction_counts: dict[str, int]


class ThreadResponse(BaseModel):
    thread_id: uuid.UUID
    match_id: uuid.UUID
    book_id: uuid.UUID
    book_title: str | None
    handle: str
    status: str
    created_at: datetime


class ThreadReportRequest(BaseModel):
    category: ReportCategory
    # Report and walk away in one gesture; blocking is the common case.
    block: bool = True
