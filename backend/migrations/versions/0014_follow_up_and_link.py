"""She leads the client (docs/follow-up.md):

- `chat.follow_up` — her current decision about the next touch in this chat: when and about
  what she writes first, or that she does not write and why (`{}` = not decided yet);
- `client.registration_link` — the client's personal registration link (empty = not ready yet,
  she gives no link).

Existing rows get the empty values. Downgrade drops both columns.

Revision ID: 0014
Revises: 0013
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0014"
down_revision: str | Sequence[str] | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COLUMNS: tuple[tuple[str, str], ...] = (("chat", "follow_up"), ("client", "registration_link"))


def upgrade() -> None:
    op.add_column("chat", sa.Column("follow_up", JSONB(),
                                    server_default=sa.text("'{}'::jsonb"), nullable=False))
    op.add_column("client", sa.Column("registration_link", sa.Text(),
                                      server_default=sa.text("''"), nullable=False))


def downgrade() -> None:
    op.drop_column("client", "registration_link")
    op.drop_column("chat", "follow_up")
