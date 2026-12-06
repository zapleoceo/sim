"""Her films (docs/persona-life.md, «Фильмотека»): `persona_film` — the films the persona has
seen, many of them (the owner, 2026-12-07: «все фильмы на насе я смотрел», «Их там много»), so
they live in a table, not in the prompt or the canon. The context shows only «the last one»
and a few favourites; a recall searches the rest.

`title_key` is the title lowercased with spaces squeezed, `year` 0 when unknown: one film once
per persona. Downgrade drops the table.

Revision ID: 0021
Revises: 0020
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0021"
down_revision: str | Sequence[str] | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES: tuple[str, ...] = ("persona_film",)


def tstz() -> sa.DateTime:
    return sa.DateTime(timezone=True)


def upgrade() -> None:
    op.execute("CREATE SEQUENCE persona_film_id_seq")
    op.create_table(
        "persona_film",
        sa.Column("id", sa.BigInteger(), nullable=False, autoincrement=False),
        sa.Column("persona_id", sa.BigInteger(), nullable=False),
        sa.Column("title", sa.String(300), nullable=False),
        sa.Column("title_key", sa.String(300), nullable=False),
        sa.Column("year", sa.Integer(), nullable=False),
        sa.Column("genres", sa.String(200), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("favorite", sa.Boolean(), nullable=False),
        sa.Column("created_at", tstz(), nullable=False),
        sa.Column("updated_at", tstz(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_persona_film")),
        sa.ForeignKeyConstraint(["persona_id"], ["persona.id"],
                                name=op.f("fk_persona_film_persona_id_persona"),
                                ondelete="CASCADE"),
        sa.UniqueConstraint("persona_id", "title_key", "year",
                            name=op.f("uq_persona_film_persona_id")),
    )
    op.create_index(op.f("ix_persona_film_persona_id"), "persona_film", ["persona_id"])


def downgrade() -> None:
    op.drop_index(op.f("ix_persona_film_persona_id"), table_name="persona_film")
    op.drop_table("persona_film")
    op.execute("DROP SEQUENCE IF EXISTS persona_film_id_seq")
