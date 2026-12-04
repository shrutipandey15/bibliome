"""An untagged book has no intensity.

`book_entries.intensity` was NOT NULL with a default of 5, but there is no
intensity input anywhere in the app: a book's intensity is the strength of the
strongest feeling tagged on it (EntryModal, FinishFlow). So every book saved
without a feeling — TBR fast-adds, Goodreads imports, a finished book shelved
before tagging — was stored as a 5/10 it was never given, and averaged in with
the real ones (fix brief #1: the shelf average fell 8.6 → 7.8 on adding seven
untagged books).

The column becomes nullable, and every row that carries no feeling is cleared.
That backfill is exact, not a heuristic: with no feeling there was nothing for
the 5 to have come from.

Revision ID: 043_untagged_intensity_null
Revises: 042_digest_phase2
Create Date: 2026-12-03 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "043_untagged_intensity_null"
down_revision: Union[str, None] = "042_digest_phase2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column("book_entries", "intensity", existing_type=sa.Integer(), nullable=True)
    op.execute(
        """
        UPDATE book_entries b SET intensity = NULL
        WHERE NOT EXISTS (SELECT 1 FROM entry_emotions e WHERE e.entry_id = b.id)
        """
    )


def downgrade() -> None:
    op.execute("UPDATE book_entries SET intensity = 5 WHERE intensity IS NULL")
    op.alter_column("book_entries", "intensity", existing_type=sa.Integer(), nullable=False)
