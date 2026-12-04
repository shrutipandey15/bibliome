"""Drop the Mirror's per-week sentence cache.

The insight and weekly-memory sentences were cached on the user row per ISO
week and never invalidated when the shelf changed, so the Mirror kept saying
"You have not tagged catharsis since" for days after the reader tagged it (fix
brief #3). They are now computed per read — one query, pure functions — and
nothing reads these columns.

Revision ID: 045_drop_mirror_week_cache
Revises: 044_legacy_slugs_forward
Create Date: 2026-12-03 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "045_drop_mirror_week_cache"
down_revision: Union[str, None] = "044_legacy_slugs_forward"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_COLUMNS = (
    ("cached_insight", sa.Text()),
    ("cached_insight_week", sa.String(10)),
    ("cached_weekly_memory", sa.Text()),
    ("cached_weekly_memory_week", sa.String(10)),
)


def upgrade() -> None:
    for name, _ in _COLUMNS:
        op.drop_column("users", name)


def downgrade() -> None:
    for name, type_ in _COLUMNS:
        op.add_column("users", sa.Column(name, type_, nullable=True))
