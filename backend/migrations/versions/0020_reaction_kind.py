"""«Реакция» (docs/reply.md): `message.kind` allows `reaction` — her emoji on his message, the
emoji is the text and `reply_to_external_id` the message it goes on. Existing rows are not
touched. CHECK name `ck_message_messagekind` as in 0001. Downgrade deletes the reactions before
the old CHECK returns.

Revision ID: 0020
Revises: 0019
"""
from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0020"
down_revision: str | Sequence[str] | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PREVIOUS_KINDS: tuple[str, ...] = ("text", "photo", "video", "voice", "video_note", "file",
                                   "sticker")
# (table, column) -> (enum name, allowed values) changed by this revision; with 0001-0013 this
# is the frozen copy of sim/domain/enums.py.
ENUM_CHECKS: dict[tuple[str, str], tuple[str, tuple[str, ...]]] = {
    ("message", "kind"): ("messagekind", (*PREVIOUS_KINDS, "reaction")),
}


def allowed(values: Sequence[str]) -> str:
    return ", ".join(f"'{value}'" for value in values)


def _replace_kind_check(values: Sequence[str]) -> None:
    name, _ = ENUM_CHECKS[("message", "kind")]
    constraint = op.f(f"ck_message_{name}")
    op.drop_constraint(constraint, "message", type_="check")
    op.create_check_constraint(constraint, "message", f"kind IN ({allowed(values)})")


def upgrade() -> None:
    _replace_kind_check(ENUM_CHECKS[("message", "kind")][1])


def downgrade() -> None:
    op.execute("DELETE FROM message WHERE kind = 'reaction'")
    _replace_kind_check(PREVIOUS_KINDS)
