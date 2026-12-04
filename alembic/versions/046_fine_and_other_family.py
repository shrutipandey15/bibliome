"""Record "it was fine" and where "something else…" was typed.

- felt_fine: the picker's "it was fine" answer (#27). It records no feeling: the
  book keeps no intensity and stays out of the DNA, like an untagged one, but
  the form and the shelf can say "it was fine" instead of "untagged".
- other_feeling_family: the feeling family the reader had open when they typed
  "something else…" (#28). Never counted; research for the vocabulary.

Revision ID: 046_fine_and_other_family
Revises: 045_drop_mirror_week_cache
Create Date: 2026-12-04 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "046_fine_and_other_family"
down_revision: Union[str, None] = "045_drop_mirror_week_cache"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("book_entries", sa.Column("felt_fine", sa.Boolean(), nullable=False,
                                            server_default=sa.false()))
    op.add_column("book_entries", sa.Column("other_feeling_family", sa.String(24)))


def downgrade() -> None:
    op.drop_column("book_entries", "other_feeling_family")
    op.drop_column("book_entries", "felt_fine")
