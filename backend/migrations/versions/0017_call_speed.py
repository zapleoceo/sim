"""«Скорость в звонках» (docs/calls.md): `persona.call_speed` — how fast she speaks in a call,
apart from `voice_speed` (voice notes). The owner, 2026-12-06: voice notes of the cloned voice
slower (×0.85), calls on the stand-in voice faster (×1.1). Every persona keeps her pace: the
new column starts as her current `voice_speed`.

Revision ID: 0017
Revises: 0016
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0017"
down_revision: str | Sequence[str] | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COPY_PACE = "UPDATE persona SET call_speed = voice_speed"


def upgrade() -> None:
    op.add_column("persona", sa.Column("call_speed", sa.Float(), nullable=False,
                                       server_default=sa.text("1.0")))
    op.execute(COPY_PACE)


def downgrade() -> None:
    op.drop_column("persona", "call_speed")
