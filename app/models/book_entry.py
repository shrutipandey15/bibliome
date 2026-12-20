import uuid
from datetime import date, datetime

from sqlalchemy import (
    SmallInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class BookEntry(Base):
    __tablename__ = "book_entries"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    author: Mapped[str | None] = mapped_column(String(200))
    cover_url: Mapped[str | None] = mapped_column(String(500))
    isbn: Mapped[str | None] = mapped_column(String(13))
    # The strongest feeling's strength. NULL when no feeling is tagged: there is
    # no intensity input, so an untagged book has none (migration 043).
    intensity: Mapped[int | None] = mapped_column(Integer)
    quote: Mapped[str | None] = mapped_column(Text)
    notes: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[date | None] = mapped_column(Date)
    finished_at: Mapped[date | None] = mapped_column(Date)
    # Stars from a Goodreads/StoryGraph import (migration 052). Orders "Sort your
    # shelf" only; never a feeling, never read by DNA.
    imported_rating: Mapped[int | None] = mapped_column(SmallInteger)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    # Canonical book identity (B8.1). Nullable: an entry whose title resolves to
    # nothing still belongs on the shelf, it just cannot feed the aggregate.
    book_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("books.id", ondelete="SET NULL"), nullable=True, index=True
    )

    status: Mapped[str] = mapped_column(String(20), nullable=False, server_default="finished")
    # "How did it land?" — loved | liked | mixed | not_for_me (nullable). Replaced
    # "would you read it again?" in migration 036; old answers were mapped forward.
    verdict: Mapped[str | None] = mapped_column(String(10))
    # Why a finished book disappointed — only after mixed / not_for_me (nullable).
    verdict_reason: Mapped[str | None] = mapped_column(String(24))
    # The reader's own words from the picker's "something else…" (nullable).
    other_feeling: Mapped[str | None] = mapped_column(String(80))
    # The feeling family the reader had open when they typed it. Not a tag and
    # never counted — research for the vocabulary: what's missing, and near what.
    other_feeling_family: Mapped[str | None] = mapped_column(String(24))
    # "It was fine": an answer that records no feeling. Kept so the form and the
    # shelf can say so instead of "untagged"; the book stays out of the DNA and
    # has no intensity, exactly like an untagged one (migration 046).
    felt_fine: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    # Why a book was abandoned — only set when status == 'abandoned' (nullable).
    dnf_reason: Mapped[str | None] = mapped_column(String(20))
    arc_start_emotion_id: Mapped[str | None] = mapped_column(String(30))
    arc_middle_emotion_id: Mapped[str | None] = mapped_column(String(30))
    arc_end_emotion_id: Mapped[str | None] = mapped_column(String(30))
    finish_thought: Mapped[str | None] = mapped_column(String(120))
    shelf_position: Mapped[int | None] = mapped_column(Integer)
    # How far in, 0–100. NULL means "hasn't said", which is not the same as 0% and
    # must not render as a bar at zero. Only meaningful while a book is open.
    progress: Mapped[int | None] = mapped_column(Integer)

    __table_args__ = (
        CheckConstraint("intensity >= 1 AND intensity <= 10", name="check_intensity_range"),
        CheckConstraint("imported_rating IS NULL OR (imported_rating >= 1 AND imported_rating <= 5)",
                        name="check_imported_rating_range"),
        CheckConstraint(
            "status IN ('want_to_read','reading','finished','abandoned','paused','reread')",
            name="check_entry_status",
        ),
        CheckConstraint(
            "verdict IS NULL OR verdict IN ('loved','liked','mixed','not_for_me')",
            name="check_entry_verdict",
        ),
        CheckConstraint(
            "verdict_reason IS NULL OR verdict_reason IN "
            "('ending_let_me_down','overhyped','didnt_connect','badly_written','forgettable')",
            name="check_entry_verdict_reason",
        ),
        CheckConstraint(
            "dnf_reason IS NULL OR dnf_reason IN "
            "('bored','too_much','badly_written','wrong_time','lost_me','drifted')",
            name="check_entry_dnf_reason",
        ),
        CheckConstraint(
            "progress IS NULL OR (progress >= 0 AND progress <= 100)",
            name="ck_book_entries_progress_range",
        ),
    )

    # Relationships
    user: Mapped["User"] = relationship("User", back_populates="entries")
    emotions: Mapped[list["EntryEmotion"]] = relationship(
        "EntryEmotion", back_populates="entry", cascade="all, delete-orphan"
    )
    checkins: Mapped[list["EntryCheckin"]] = relationship(
        "EntryCheckin", back_populates="entry", cascade="all, delete-orphan"
    )
    # Oldest first. Load with selectinload(BookEntry.reads) — never lazily.
    reads: Mapped[list["EntryRead"]] = relationship(
        "EntryRead", cascade="all, delete-orphan", order_by="EntryRead.read_number"
    )


class EntryEmotion(Base):
    __tablename__ = "entry_emotions"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    entry_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("book_entries.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    emotion_id: Mapped[str] = mapped_column(String(30), nullable=False)
    strength: Mapped[int] = mapped_column(Integer, default=5)
    # When the feeling was added (migration 053); NULL for feelings from before.
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        UniqueConstraint("entry_id", "emotion_id", name="uq_entry_emotion"),
        CheckConstraint("strength >= 1 AND strength <= 10", name="check_strength_range"),
        # Resonance matches readers by joining this column across users.
        Index("ix_entry_emotions_emotion_id", "emotion_id"),
    )

    # Relationships
    entry: Mapped["BookEntry"] = relationship("BookEntry", back_populates="emotions")


# The fields that belong to one read of a book rather than to the book. They live
# on EntryRead (the truth) and are copied onto BookEntry for the read that counts
# (entry_service.project), which is what every DNA, figures and shelf reader uses.
READ_FIELDS = (
    "status", "started_at", "finished_at", "progress", "intensity", "quote", "notes",
    "verdict", "verdict_reason", "felt_fine", "other_feeling", "other_feeling_family",
    "dnf_reason", "arc_start_emotion_id", "arc_middle_emotion_id", "arc_end_emotion_id",
    "finish_thought",
)


class EntryRead(Base):
    """One time through a book (migration 048). Read 1 is the first; a reread
    adds Read N+1 and never touches the reads before it."""
    __tablename__ = "entry_reads"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    entry_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("book_entries.id", ondelete="CASCADE"), nullable=False, index=True)
    read_number: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, server_default="finished")
    started_at: Mapped[date | None] = mapped_column(Date)
    finished_at: Mapped[date | None] = mapped_column(Date)
    # When this read was set down. Stamped on the way into 'abandoned', never
    # back-filled: an old set-down has no date and says so.
    set_down_at: Mapped[date | None] = mapped_column(Date)
    # Where the reader stopped, as they typed it ("p. 140", "35%"). Optional.
    stopped_at: Mapped[str | None] = mapped_column(String(40))
    progress: Mapped[int | None] = mapped_column(Integer)
    intensity: Mapped[int | None] = mapped_column(Integer)
    quote: Mapped[str | None] = mapped_column(Text)
    notes: Mapped[str | None] = mapped_column(Text)
    verdict: Mapped[str | None] = mapped_column(String(10))
    verdict_reason: Mapped[str | None] = mapped_column(String(24))
    felt_fine: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    other_feeling: Mapped[str | None] = mapped_column(String(80))
    other_feeling_family: Mapped[str | None] = mapped_column(String(24))
    dnf_reason: Mapped[str | None] = mapped_column(String(20))
    arc_start_emotion_id: Mapped[str | None] = mapped_column(String(30))
    arc_middle_emotion_id: Mapped[str | None] = mapped_column(String(30))
    arc_end_emotion_id: Mapped[str | None] = mapped_column(String(30))
    finish_thought: Mapped[str | None] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Set only by migration 048 on entries whose status was the old resting
    # 'reread', so its downgrade can put that status back. Nothing reads it.
    was_reread: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")

    __table_args__ = (
        UniqueConstraint("entry_id", "read_number", name="uq_entry_read_number"),
        # 'reread' is an action (start the next read), never the state of a read.
        CheckConstraint(
            "status IN ('want_to_read','reading','finished','abandoned','paused')",
            name="check_read_status"),
        CheckConstraint("intensity IS NULL OR (intensity >= 1 AND intensity <= 10)",
                        name="check_read_intensity"),
    )

    emotions: Mapped[list["EntryReadEmotion"]] = relationship(
        "EntryReadEmotion", cascade="all, delete-orphan", lazy="selectin")


class EntryReadEmotion(Base):
    __tablename__ = "entry_read_emotions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    read_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("entry_reads.id", ondelete="CASCADE"), nullable=False, index=True)
    emotion_id: Mapped[str] = mapped_column(String(30), nullable=False)
    strength: Mapped[int] = mapped_column(Integer, nullable=False, default=5)

    __table_args__ = (
        UniqueConstraint("read_id", "emotion_id", name="uq_read_emotion"),
        CheckConstraint("strength >= 1 AND strength <= 10", name="check_read_strength_range"),
    )