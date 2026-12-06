"""DNA moments remember the read they happened on (book page spec 5c).

- dna_moments.read_id: nullable FK to entry_reads (CASCADE). Backfilled to each
  moment's entry's Read 1 — the only read any entry has at this point (048).
  A first recorded on an earlier read stays with it after a later read of the
  same book becomes the one that counts (dna_service._moments_record).

Reversible. Downgrade drops the column; moments go back to belonging to the
entry only.

Revision ID: 050_moment_read
Revises: 049_echo_entry_link
Create Date: 2026-12-06 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID


revision: str = "050_moment_read"
down_revision: Union[str, None] = "049_echo_entry_link"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("dna_moments", sa.Column(
        "read_id", UUID(as_uuid=True),
        sa.ForeignKey("entry_reads.id", ondelete="CASCADE"), nullable=True))
    op.execute("""
        UPDATE dna_moments m SET read_id = r.id
        FROM entry_reads r WHERE r.entry_id = m.entry_id AND r.read_number = 1
    """)


def downgrade() -> None:
    op.drop_column("dna_moments", "read_id")
