"""Canonical links for verified service identities; no migration/merge of persona client data.

Revision ID: 0024
Revises: 0023
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0024"
down_revision: str | Sequence[str] | None = "0023"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES: tuple[str, ...] = ("customer_identity",)


def upgrade() -> None:
    op.execute("CREATE SEQUENCE customer_identity_id_seq")
    op.create_table(
        "customer_identity",
        sa.Column("id", sa.BigInteger(), nullable=False, autoincrement=False),
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column("subject", sa.String(64), nullable=False),
        sa.Column("customer_id", sa.String(36), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_customer_identity")),
        sa.UniqueConstraint("provider", "subject", name=op.f("uq_customer_identity_provider")),
        sa.UniqueConstraint("customer_id", name=op.f("uq_customer_identity_customer_id")),
    )


def downgrade() -> None:
    op.drop_table("customer_identity")
    op.execute("DROP SEQUENCE IF EXISTS customer_identity_id_seq")
