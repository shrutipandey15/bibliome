"""Reads: each time through a book is its own record (book page spec 5c).

- entry_reads / entry_read_emotions: one row per read, with its own feelings,
  land, line, notes, dates and arc. Every existing entry is copied into Read 1,
  feelings included, so nothing is lost and nothing changes for a one-read book.
- book_entries keeps its columns: from now on they are a copy of the read that
  counts (entry_service.project), which every DNA, figures and shelf reader uses.
- The old resting status 'reread' becomes 'finished'. Only one set of feelings
  was ever kept for those books and there is no telling which read it came from,
  so it becomes Read 1 with its finish date; no Read 2 is invented.

Reversible. Downgrade drops both tables and puts 'reread' back on the entries
that had it (entry_reads.was_reread). book_entries still holds the counted read,
so a one-read book comes back exactly. What is lost: any read beyond Read 1, and
edits made to an earlier read that is not the counted one.

Revision ID: 048_entry_reads
Revises: 047_dna_moments
Create Date: 2026-12-06 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID


revision: str = "048_entry_reads"
down_revision: Union[str, None] = "047_dna_moments"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_COPIED = (
    "started_at, finished_at, progress, intensity, quote, notes, verdict, verdict_reason, "
    "felt_fine, other_feeling, other_feeling_family, dnf_reason, arc_start_emotion_id, "
    "arc_middle_emotion_id, arc_end_emotion_id, finish_thought"
)


def upgrade() -> None:
    op.create_table(
        "entry_reads",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("entry_id", UUID(as_uuid=True),
                  sa.ForeignKey("book_entries.id", ondelete="CASCADE"), nullable=False),
        sa.Column("read_number", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="finished"),
        sa.Column("started_at", sa.Date()),
        sa.Column("finished_at", sa.Date()),
        sa.Column("set_down_at", sa.Date()),
        sa.Column("stopped_at", sa.String(40)),
        sa.Column("progress", sa.Integer()),
        sa.Column("intensity", sa.Integer()),
        sa.Column("quote", sa.Text()),
        sa.Column("notes", sa.Text()),
        sa.Column("verdict", sa.String(10)),
        sa.Column("verdict_reason", sa.String(24)),
        sa.Column("felt_fine", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("other_feeling", sa.String(80)),
        sa.Column("other_feeling_family", sa.String(24)),
        sa.Column("dnf_reason", sa.String(20)),
        sa.Column("arc_start_emotion_id", sa.String(30)),
        sa.Column("arc_middle_emotion_id", sa.String(30)),
        sa.Column("arc_end_emotion_id", sa.String(30)),
        sa.Column("finish_thought", sa.String(120)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("was_reread", sa.Boolean(), nullable=False, server_default="false"),
        sa.UniqueConstraint("entry_id", "read_number", name="uq_entry_read_number"),
        sa.CheckConstraint(
            "status IN ('want_to_read','reading','finished','abandoned','paused')",
            name="check_read_status"),
        sa.CheckConstraint("intensity IS NULL OR (intensity >= 1 AND intensity <= 10)",
                           name="check_read_intensity"),
    )
    op.create_index("ix_entry_reads_entry_id", "entry_reads", ["entry_id"])
    op.create_table(
        "entry_read_emotions",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("read_id", UUID(as_uuid=True),
                  sa.ForeignKey("entry_reads.id", ondelete="CASCADE"), nullable=False),
        sa.Column("emotion_id", sa.String(30), nullable=False),
        sa.Column("strength", sa.Integer(), nullable=False, server_default="5"),
        sa.UniqueConstraint("read_id", "emotion_id", name="uq_read_emotion"),
        sa.CheckConstraint("strength >= 1 AND strength <= 10", name="check_read_strength_range"),
    )
    op.create_index("ix_entry_read_emotions_read_id", "entry_read_emotions", ["read_id"])

    op.execute(f"""
        INSERT INTO entry_reads (id, entry_id, read_number, status, created_at, was_reread, {_COPIED})
        SELECT gen_random_uuid(), id, 1,
               CASE WHEN status = 'reread' THEN 'finished' ELSE status END,
               created_at, status = 'reread', {_COPIED}
        FROM book_entries
    """)
    op.execute("""
        INSERT INTO entry_read_emotions (id, read_id, emotion_id, strength)
        SELECT gen_random_uuid(), r.id, ee.emotion_id, ee.strength
        FROM entry_emotions ee JOIN entry_reads r ON r.entry_id = ee.entry_id
    """)
    op.execute("UPDATE book_entries SET status = 'finished' WHERE status = 'reread'")


def downgrade() -> None:
    op.execute("""
        UPDATE book_entries b SET status = 'reread'
        FROM entry_reads r
        WHERE r.entry_id = b.id AND r.read_number = 1 AND r.was_reread
          AND b.status = 'finished'
          AND NOT EXISTS (SELECT 1 FROM entry_reads r2
                          WHERE r2.entry_id = b.id AND r2.read_number > 1)
    """)
    op.drop_index("ix_entry_read_emotions_read_id", table_name="entry_read_emotions")
    op.drop_table("entry_read_emotions")
    op.drop_index("ix_entry_reads_entry_id", table_name="entry_reads")
    op.drop_table("entry_reads")
