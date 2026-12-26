"""The book page: full blurb, opening and preview, stored on the catalog row.

- books.details: what app/services/book_details.py fetched (NULL = never asked).
- books.details_at: when, so it can be refreshed or a failed source retried.

Additive only; no existing value changes. Reversible.

Revision ID: 054_book_details
Revises: 053_recap_letter
Create Date: 2026-12-26 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


revision: str = "054_book_details"
down_revision: Union[str, None] = "053_recap_letter"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("books", sa.Column("details", JSONB(), nullable=True))
    op.add_column("books", sa.Column("details_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("books", "details_at")
    op.drop_column("books", "details")
