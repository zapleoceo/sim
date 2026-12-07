"""«Своя манера» (docs/writing.md): `persona.writing` — her own manner counted on the real
person's messages, numbers and a few words only (`sim.domain.writing.WritingProfile`). `{}` — no
profile: the common writing rules, as before. «Главный», 2026-12-07: a blind test found СимДима
by length, punctuation and stock phrases.

Revision ID: 0022
Revises: 0021
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0022"
down_revision: str | Sequence[str] | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("persona", sa.Column("writing", JSONB(), server_default=sa.text("'{}'::jsonb"),
                                       nullable=False))


def downgrade() -> None:
    op.drop_column("persona", "writing")
