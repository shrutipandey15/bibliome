"""Rewrite the rest of the legacy feeling slugs in place.

036 rewrote three legacy slugs (devastation, tenderness, seen) and left the rest
of LEGACY_EMOTION_MAP — healing, obsession, wit, two_am, 2am, fascination — to
read-time canonicalize(). That holds on every path that remembers to call it,
but not on the raw-SQL ones: resonance matches readers by joining
entry_emotions.emotion_id across users, and the shelf's ?emotion= filter
compares it directly, so a reader's old `obsession` never meets anyone's
`desire`. users.reads_for (JSONB) was not touched at all. (Fix brief #3.)

Same merge rule as 036: where an entry already carries the target, keep the
stronger strength and drop the legacy row instead of colliding with the unique
constraint. Retired tags (boredom, revulsion, confusion, indifference) still
stay as the reader's history. Idempotent.

Revision ID: 044_legacy_slugs_forward
Revises: 043_untagged_intensity_null
Create Date: 2026-12-03 00:00:00.000000
"""
import json
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "044_legacy_slugs_forward"
down_revision: Union[str, None] = "043_untagged_intensity_null"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# A frozen copy of app.utils.emotions.LEGACY_EMOTION_MAP as of this revision — a
# migration must not change meaning if the live map is edited later.
_MERGE = {
    "devastation": "grief", "tenderness": "comfort", "healing": "catharsis",
    "obsession": "desire", "seen": "comfort", "wit": "amusement",
    "two_am": "longing", "2am": "longing", "fascination": "insight",
}

_TAG_TABLES = (("entry_emotions", "entry_id"), ("journal_emotions", "journal_entry_id"))
_SLUG_COLUMNS = (
    ("book_entries", "arc_start_emotion_id"),
    ("book_entries", "arc_middle_emotion_id"),
    ("book_entries", "arc_end_emotion_id"),
    ("entry_checkins", "emotion_id"),
    ("echoes", "primary_emotion"),
    ("echoes", "secondary_emotion"),
)


def upgrade() -> None:
    for old, new in _MERGE.items():
        for table, parent in _TAG_TABLES:
            op.execute(sa.text(
                f"UPDATE {table} AS t SET strength = GREATEST(t.strength, o.strength) "
                f"FROM {table} AS o WHERE t.{parent} = o.{parent} "
                f"AND t.emotion_id = :new AND o.emotion_id = :old"
            ).bindparams(old=old, new=new))
            op.execute(sa.text(
                f"DELETE FROM {table} WHERE emotion_id = :old AND {parent} IN "
                f"(SELECT {parent} FROM {table} WHERE emotion_id = :new)"
            ).bindparams(old=old, new=new))
            op.execute(sa.text(
                f"UPDATE {table} SET emotion_id = :new WHERE emotion_id = :old"
            ).bindparams(old=old, new=new))
        for table, col in _SLUG_COLUMNS:
            op.execute(sa.text(
                f"UPDATE {table} SET {col} = :new WHERE {col} = :old"
            ).bindparams(old=old, new=new))

    # reads_for: a 1–2 item list. Map forward and de-duplicate, keeping order.
    conn = op.get_bind()
    rows = conn.execute(sa.text("SELECT id, reads_for FROM users WHERE reads_for IS NOT NULL")).all()
    for user_id, reads_for in rows:
        mapped: list[str] = []
        for slug in reads_for or []:
            slug = _MERGE.get(slug, slug)
            if slug not in mapped:
                mapped.append(slug)
        if mapped != reads_for:
            conn.execute(
                sa.text("UPDATE users SET reads_for = CAST(:v AS jsonb) WHERE id = :id"),
                {"v": json.dumps(mapped), "id": user_id},
            )


def downgrade() -> None:
    # Not reversible: the legacy slugs are dead vocabulary (as in 036).
    pass
