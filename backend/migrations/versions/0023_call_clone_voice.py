"""«Клон в звонке» (docs/calls.md): `persona.call_clone_voice` — in a call she speaks with
her cloned voice: the live model's words are re-spoken by streaming TTS with the clone
(Gemini Live takes a cloned voice only on paid tier 3). Off by default, so every persona
keeps the prebuilt call voice; one switch turns it back.

Revision ID: 0023
Revises: 0022
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0023"
down_revision: str | Sequence[str] | None = "0022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("persona", sa.Column("call_clone_voice", sa.Boolean(), nullable=False,
                                       server_default=sa.text("false")))


def downgrade() -> None:
    op.drop_column("persona", "call_clone_voice")
