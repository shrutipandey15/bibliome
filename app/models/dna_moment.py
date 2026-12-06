import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class DNAMoment(Base):
    """A DNA moment ("A first: …", a return, the full spectrum), recorded on the
    book it happened on when it happened (fix brief 2, #33).

    Moments used to be re-derived from a replay of the shelf on every request, so
    an edit to one book could hand another book's moment to it. Once recorded, a
    moment stays on its book; it goes only when that book no longer carries the
    feeling, or is deleted (dna_signals.settle_moments).
    """
    __tablename__ = "dna_moments"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    entry_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("book_entries.id", ondelete="CASCADE"), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)      # first | return | spectrum
    emotion: Mapped[str | None] = mapped_column(String(40))            # None for spectrum
    gap: Mapped[int | None] = mapped_column(Integer)                   # books away, for a return
    # The read it happened on (migration 050): firsts stay with the read, even
    # after a later read of the same book becomes the one that counts.
    read_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("entry_reads.id", ondelete="CASCADE"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    # One row per moment, even when two computations for the same reader race
    # (dna_service._store_moments inserts with ON CONFLICT DO NOTHING).
    __table_args__ = (
        Index("ux_dna_moments_key", "user_id", "kind", text("coalesce(emotion, '')"), "entry_id", unique=True),
    )
