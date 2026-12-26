"""Echoes anyone can read, and a book summary of our own.

echoes.opened_at: when its author let people without an account read it. Until now
the composer promised "Nobody outside Bibliome can reach it", whatever the stored
visibility, so every echo so far goes back to members only and waits for its
author. Replies older than `opened_at` were written under the same promise and
stay with members too.

books.summary: written for Bibliome (scripts/import_summaries.py). Kept apart from
`details`, which is refetched from outside every couple of months.

Revision ID: 056_open_echoes
Revises: 055_feelings_public
Create Date: 2026-12-26 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "056_open_echoes"
down_revision: Union[str, None] = "055_feelings_public"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("echoes", sa.Column("opened_at", sa.DateTime(timezone=True), nullable=True))
    op.execute("UPDATE echoes SET visibility = 'community' WHERE visibility = 'public'")
    op.add_column("books", sa.Column("summary", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("books", "summary")
    op.drop_column("echoes", "opened_at")
