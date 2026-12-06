"""Where a canon fact comes from (docs/memory.md, «Память Веры»): `persona_canon.source` —
"invented" (the persona made it up in a chat) or "vera" (taken from the real person's own
messages in Vera), and `vera_event_ids` — those messages. A review (2026-12-06): a made-up fact
must never look confirmed by Vera. Every fact so far was made up: they start as "invented".

Revision ID: 0018
Revises: 0017
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0018"
down_revision: str | Sequence[str] | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("persona_canon", sa.Column("source", sa.String(16), nullable=False,
                                             server_default=sa.text("'invented'")))
    op.add_column("persona_canon", sa.Column("vera_event_ids", postgresql.JSONB(),
                                             nullable=False,
                                             server_default=sa.text("'[]'::jsonb")))


def downgrade() -> None:
    op.drop_column("persona_canon", "vera_event_ids")
    op.drop_column("persona_canon", "source")
