"""The star rating a reader gave a book elsewhere, kept from an import (G).

- book_entries.imported_rating: 1-5, NULL when the export had none. Only orders
  "Sort your shelf" (rated books are the remembered ones). It is never a feeling
  and never feeds DNA. New nullable column; no existing row is changed.

Reversible. Downgrade drops the column.

Revision ID: 052_imported_rating
Revises: 051_events
Create Date: 2026-12-19 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "052_imported_rating"
down_revision: Union[str, None] = "051_events"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("book_entries", sa.Column("imported_rating", sa.SmallInteger(), nullable=True))
    op.create_check_constraint(
        "check_imported_rating_range", "book_entries",
        "imported_rating IS NULL OR (imported_rating >= 1 AND imported_rating <= 5)",
    )


def downgrade() -> None:
    op.drop_constraint("check_imported_rating_range", "book_entries", type_="check")
    op.drop_column("book_entries", "imported_rating")
