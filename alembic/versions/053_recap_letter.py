"""The weekly digest knows the week (H).

- entry_emotions.created_at: when a feeling was added. Existing rows stay NULL
  (when they were added is unknown); new rows get now(). The recap uses it to
  say "you also gave feelings to N older books" without guessing.
- notification_prefs.recap_voice: 'playful' (default) or 'plain': same facts, no teasing.

Additive only; no existing value changes. Reversible.

Revision ID: 053_recap_letter
Revises: 052_imported_rating
Create Date: 2026-12-19 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "053_recap_letter"
down_revision: Union[str, None] = "052_imported_rating"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Added without a default first, so existing rows keep NULL, then defaulted.
    op.add_column("entry_emotions", sa.Column("created_at", sa.DateTime(timezone=True), nullable=True))
    op.alter_column("entry_emotions", "created_at", server_default=sa.func.now())
    op.add_column("notification_prefs", sa.Column(
        "recap_voice", sa.String(10), nullable=False, server_default="playful"))
    op.create_check_constraint("ck_prefs_recap_voice", "notification_prefs",
                               "recap_voice IN ('playful', 'plain')")


def downgrade() -> None:
    op.drop_constraint("ck_prefs_recap_voice", "notification_prefs", type_="check")
    op.drop_column("notification_prefs", "recap_voice")
    op.drop_column("entry_emotions", "created_at")
