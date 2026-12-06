"""Private media (docs/api.md «Медиатека», docs/persona-life.md «Гардероб»): `media_asset.private`
— a file never offered to send, only used as a reference (the owner's wardrobe photos). An audit
(2026-12-06): privacy used to be computed from the wardrobe links, so removing a look or cloning
a persona made the owner's photos sendable again. The photos the wardrobe looks point to now are
marked private.

Revision ID: 0019
Revises: 0018
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0019"
down_revision: str | Sequence[str] | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MARK_WARDROBE = """
UPDATE media_asset SET private = true
WHERE id IN (
    SELECT (look->>'media_id')::bigint
    FROM persona, jsonb_array_elements(COALESCE(persona.life->'wardrobe', '[]'::jsonb)) AS look
    WHERE jsonb_typeof(look->'media_id') = 'number'
)
"""


def upgrade() -> None:
    op.add_column("media_asset", sa.Column("private", sa.Boolean(), nullable=False,
                                           server_default=sa.text("false")))
    op.execute(MARK_WARDROBE)


def downgrade() -> None:
    op.drop_column("media_asset", "private")
