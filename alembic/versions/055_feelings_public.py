"""users.feelings_public: may this reader's feelings count towards what a book's
open page says?

Counted unless False, which is a reader saying to leave theirs out. NULL = hasn't
answered the notice yet (the app shows it until they do). Additive only. Reversible.

Revision ID: 055_feelings_public
Revises: 054_book_details
Create Date: 2026-12-26 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "055_feelings_public"
down_revision: Union[str, None] = "054_book_details"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("users", sa.Column("feelings_public", sa.Boolean(), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "feelings_public")
