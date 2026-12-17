"""First-party usage events (handoff E).

- events: user (CASCADE), name, a few whitelisted scalar props, created_at.
  New table only; no existing row is read or changed.

Reversible. Downgrade drops the table.

Revision ID: 051_events
Revises: 050_moment_read
Create Date: 2026-12-14 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID


revision: str = "051_events"
down_revision: Union[str, None] = "050_moment_read"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "events",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(40), nullable=False),
        sa.Column("props", JSONB, nullable=False, server_default="{}"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_events_name_created", "events", ["name", "created_at"])
    op.create_index("ix_events_user_created", "events", ["user_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_events_user_created", table_name="events")
    op.drop_index("ix_events_name_created", table_name="events")
    op.drop_table("events")
