"""Echo ↔ shelf entry: a real link between an Echo and the entry it's about
(book page spec 5b).

- echoes.entry_id: nullable FK to book_entries, ON DELETE SET NULL, so deleting a
  book from your shelf never deletes something you said in public.
- echoes.read_number: which read of that entry was current when it was written.
- Backfill: each Echo with a book anchor is matched against its AUTHOR's own
  entries by echo_service.match_entry (case, accents, punctuation and a leading
  article ignored). Exactly one match links it, as Read 1 (every entry has only
  Read 1 at this point, migration 048). None or several: left unlinked, and the
  ambiguous ones are logged by id.

Reversible. Downgrade drops both columns; nothing else is touched.

Revision ID: 049_echo_entry_link
Revises: 048_entry_reads
Create Date: 2026-12-06 00:00:00.000000
"""
import logging
from collections import defaultdict
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID


revision: str = "049_echo_entry_link"
down_revision: Union[str, None] = "048_entry_reads"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

log = logging.getLogger("alembic.049")


def upgrade() -> None:
    from app.services.echo_service import entry_matches

    op.add_column("echoes", sa.Column(
        "entry_id", UUID(as_uuid=True),
        sa.ForeignKey("book_entries.id", ondelete="SET NULL"), nullable=True))
    op.add_column("echoes", sa.Column("read_number", sa.Integer(), nullable=True))
    op.create_index("ix_echoes_entry_id", "echoes", ["entry_id"])

    conn = op.get_bind()
    echoes = conn.execute(sa.text(
        "SELECT id, author_id, book_title, book_author FROM echoes WHERE book_title IS NOT NULL"
    )).all()
    if not echoes:
        return
    shelves = defaultdict(list)
    for entry_id, user_id, title, author in conn.execute(sa.text(
        "SELECT id, user_id, title, author FROM book_entries WHERE user_id = ANY(:ids)"
    ), {"ids": list({e.author_id for e in echoes})}):
        shelves[user_id].append((entry_id, title, author))

    linked = ambiguous = 0
    for echo_id, author_id, title, author in echoes:
        hits = entry_matches(title, author, shelves[author_id])
        if len(hits) == 1:
            conn.execute(sa.text(
                "UPDATE echoes SET entry_id = :e, read_number = 1 WHERE id = :id"
            ), {"e": hits[0], "id": echo_id})
            linked += 1
        elif hits:
            ambiguous += 1
            log.warning("049: echo %s matches %d shelf entries; left unlinked", echo_id, len(hits))
    log.info("049: linked %d of %d anchored echoes; %d ambiguous left unlinked",
             linked, len(echoes), ambiguous)


def downgrade() -> None:
    op.drop_index("ix_echoes_entry_id", table_name="echoes")
    op.drop_column("echoes", "read_number")
    op.drop_column("echoes", "entry_id")
