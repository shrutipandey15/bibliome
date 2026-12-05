"""Record DNA moments where they happen (fix brief 2, #33).

- dna_moments: one row per moment, on the entry it happened on. Moments were
  re-derived from a replay of the whole shelf on every request, so editing one
  book could move another book's "A first" onto it.
  A reader's first DNA computation after this migration records the current
  replay as their history.

Downgrade drops the table. Nothing else reads it, so the app goes back to the
pure replay; the recorded history is lost (an upgrade re-seeds it from the
replay).

Revision ID: 047_dna_moments
Revises: 046_fine_and_other_family
Create Date: 2026-12-05 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID


revision: str = "047_dna_moments"
down_revision: Union[str, None] = "046_fine_and_other_family"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "dna_moments",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("entry_id", UUID(as_uuid=True), sa.ForeignKey("book_entries.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("emotion", sa.String(40)),
        sa.Column("gap", sa.Integer()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_dna_moments_user_id", "dna_moments", ["user_id"])
    # One row per moment even when two computations race (spectrum has no emotion).
    op.execute("CREATE UNIQUE INDEX ux_dna_moments_key "
               "ON dna_moments (user_id, kind, coalesce(emotion, ''), entry_id)")


def downgrade() -> None:
    op.drop_index("ux_dna_moments_key", table_name="dna_moments")
    op.drop_index("ix_dna_moments_user_id", table_name="dna_moments")
    op.drop_table("dna_moments")
