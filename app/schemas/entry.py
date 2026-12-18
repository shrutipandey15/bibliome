import uuid
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from app.utils.emotions import VALID_EMOTION_IDS, canonicalize
from app.utils.url_safety import validate_cover_url

# want_to_read / reading are the pre-completion pipeline; finished / abandoned /
# paused / reread are the states a book lands in once you've engaged with it.
EntryStatus = Literal["want_to_read", "reading", "finished", "abandoned", "paused", "reread"]

# "How did it land?" — separate axis from emotion. Replaced "would you read it
# again?" (yes | no | not_sure) in migration 036.
Verdict = Literal["loved", "liked", "mixed", "not_for_me"]

# Why a finished book disappointed. Only meaningful after mixed / not_for_me.
VerdictReason = Literal["ending_let_me_down", "overhyped", "didnt_connect", "badly_written", "forgettable"]

# The picker's "something else…" free text.
MAX_OTHER_FEELING_CHARS = 80
# The family open when "something else…" was typed (app/utils/emotions FAMILY_*).
FeelingFamily = Literal["it broke me", "it hooked me", "it held me", "it lit me up",
                        "it got my heart", "it opened my eyes"]

# Why a book was abandoned. Only meaningful when status == "abandoned".
DnfReason = Literal["bored", "too_much", "badly_written", "wrong_time", "lost_me", "drifted"]


def _validate_cover(v: str | None) -> str | None:
    """Reject cover URLs that aren't https + an allowlisted host (SSRF guard, B1.8)."""
    return validate_cover_url(v)


class EmotionIn(BaseModel):
    emotion_id: str
    strength: int = Field(default=5, ge=1, le=10)

    def model_post_init(self, __context):
        if self.emotion_id not in VALID_EMOTION_IDS:
            raise ValueError(f"Invalid emotion: {self.emotion_id}. Valid: {VALID_EMOTION_IDS}")


class EmotionOut(BaseModel):
    emotion_id: str
    strength: int

    model_config = {"from_attributes": True}

    @field_validator("emotion_id", mode="before")
    @classmethod
    def _canonicalize(cls, v):
        # Remap legacy slugs on read so historical rows surface under their
        # canonical name; keep the raw value if there's no canonical target.
        if isinstance(v, str):
            return canonicalize(v) or v
        return v


# `quote` and `notes` are TEXT columns, so nothing downstream would have stopped
# a multi-megabyte value reaching the DB. Generous enough for a long passage and
# a real set of notes; finite so the shelf can't be used as a blob store.
MAX_QUOTE_CHARS = 5_000
MAX_NOTES_CHARS = 20_000


class EntryCreate(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    author: str | None = Field(default=None, max_length=200)
    cover_url: str | None = Field(default=None, max_length=500)
    isbn: str | None = Field(default=None, max_length=13)
    # Ignored without a feeling: an untagged book has no intensity (#1). With
    # feelings and no value, it is the strongest feeling's strength.
    intensity: int | None = Field(default=None, ge=1, le=10)
    quote: str | None = Field(default=None, max_length=MAX_QUOTE_CHARS)
    notes: str | None = Field(default=None, max_length=MAX_NOTES_CHARS)
    emotions: list[EmotionIn] = Field(default_factory=list)
    started_at: date | None = None
    finished_at: date | None = None
    status: EntryStatus | None = None
    verdict: Verdict | None = None
    verdict_reason: VerdictReason | None = None
    dnf_reason: DnfReason | None = None
    other_feeling: str | None = Field(default=None, max_length=MAX_OTHER_FEELING_CHARS)
    other_feeling_family: FeelingFamily | None = None
    felt_fine: bool | None = None
    # How far in, 0-100. Omitted means "hasn't said" and stays NULL. [F2.8]
    progress: int | None = Field(default=None, ge=0, le=100)
    # Where a set-down book was left, as the reader puts it ("p. 140", "35%").
    stopped_at: str | None = Field(default=None, max_length=40)

    _check_cover = field_validator("cover_url")(_validate_cover)


class TbrAdd(BaseModel):
    """One-tap shelving from a search result (B2.2).

    Deliberately only the identity fields a search result carries. No intensity,
    no emotions, no dates: the reader has not read this book, and a fast-add that
    accepted a rating would be inventing one. `status` is not a field either —
    this endpoint shelves as `want_to_read` or it does nothing.
    """
    title: str = Field(min_length=1, max_length=300)
    author: str | None = Field(default=None, max_length=200)
    cover_url: str | None = Field(default=None, max_length=500)
    isbn: str | None = Field(default=None, max_length=13)

    _check_cover = field_validator("cover_url")(_validate_cover)


class TbrAddResponse(BaseModel):
    entry: "EntryResponse"
    # False when the book was already on the shelf, so the UI can say "already
    # there" instead of falsely confirming a new add.
    created: bool


class EntryUpdate(BaseModel):
    # Bounds mirror EntryCreate exactly. They were missing here, so an update
    # could put a value past the column width and turn a 422 into a 500.
    title: str | None = Field(default=None, min_length=1, max_length=300)
    author: str | None = Field(default=None, max_length=200)
    cover_url: str | None = Field(default=None, max_length=500)
    isbn: str | None = Field(default=None, max_length=13)
    intensity: int | None = Field(default=None, ge=1, le=10)
    quote: str | None = Field(default=None, max_length=MAX_QUOTE_CHARS)
    notes: str | None = Field(default=None, max_length=MAX_NOTES_CHARS)
    emotions: list[EmotionIn] | None = None
    started_at: date | None = None
    finished_at: date | None = None
    status: EntryStatus | None = None
    verdict: Verdict | None = None
    verdict_reason: VerdictReason | None = None
    dnf_reason: DnfReason | None = None
    other_feeling: str | None = Field(default=None, max_length=MAX_OTHER_FEELING_CHARS)
    other_feeling_family: FeelingFamily | None = None
    felt_fine: bool | None = None
    # How far in, 0-100. Omitted means "hasn't said" and stays NULL. [F2.8]
    progress: int | None = Field(default=None, ge=0, le=100)
    stopped_at: str | None = Field(default=None, max_length=40)
    # Which read this edit is for; omitted means the newest (spec 5c).
    read_number: int | None = Field(default=None, ge=1)

    _check_cover = field_validator("cover_url")(_validate_cover)


class EntryResponse(BaseModel):
    id: uuid.UUID
    # Canonical book this entry resolved to (B8.1). Null when the title matched
    # nothing and nothing could be created — the entry still lives on the shelf.
    book_id: uuid.UUID | None = None
    title: str
    author: str | None
    cover_url: str | None
    isbn: str | None
    intensity: int | None = None
    quote: str | None
    notes: str | None
    emotions: list[EmotionOut]
    started_at: date | None
    finished_at: date | None
    created_at: datetime
    updated_at: datetime
    status: EntryStatus = "finished"
    verdict: Verdict | None = None
    verdict_reason: VerdictReason | None = None
    dnf_reason: DnfReason | None = None
    other_feeling: str | None = None
    other_feeling_family: FeelingFamily | None = None
    felt_fine: bool = False
    progress: int | None = None
    arc_start_emotion_id: str | None = None
    arc_middle_emotion_id: str | None = None
    arc_end_emotion_id: str | None = None
    finish_thought: str | None = None
    imported_rating: int | None = None

    model_config = {"from_attributes": True}


# TbrAddResponse forward-references EntryResponse, declared above it.
TbrAddResponse.model_rebuild()


class EntryFinish(BaseModel):
    start_emotion_slug: str
    middle_emotion_slug: str
    end_emotion_slug: str
    thought: str | None = Field(default=None, max_length=120)
    intensity: int = Field(ge=1, le=10)


class ShelfPositionUpdate(BaseModel):
    shelf_position: int


class ImportResponse(BaseModel):
    parsed: int          # rows that parsed into a book
    imported: int        # new entries created
    skipped: int         # duplicates skipped
    errors: list[str]    # per-row parse errors (capped)
    # Goodreads custom shelves, offered as Collections; nothing is created here.
    shelves: list["ImportShelf"] = []


class ImportShelf(BaseModel):
    name: str
    entry_ids: list[uuid.UUID]


class EntryListResponse(BaseModel):
    entries: list[EntryResponse]
    total: int
    next_cursor: str | None = None
    has_more: bool = False
    # Legacy — kept for backward compat
    page: int | None = None
    per_page: int | None = None


ImportResponse.model_rebuild()
