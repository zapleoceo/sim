"""«Живой звук в звонке» (docs/calls.md): `persona.call_phone_sound` — her voice in a call
goes through a small room and a phone microphone instead of the studio-clean live model voice
(the owner, 2026-12-06: «звучит очень качественно, так не должно быть»). Off by default, so
every existing persona keeps her sound; the owner turns it on per persona.

Revision ID: 0016
Revises: 0015
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0016"
down_revision: str | Sequence[str] | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("persona", sa.Column("call_phone_sound", sa.Boolean(), nullable=False,
                                       server_default=sa.text("false")))


def downgrade() -> None:
    op.drop_column("persona", "call_phone_sound")
