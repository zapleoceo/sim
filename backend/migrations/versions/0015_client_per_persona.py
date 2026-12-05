"""Every persona has her own clients (docs/leads.md, «У каждого персонажа свои клиенты»):

- `client_identity.persona_id` — the persona of the identity's client;
- the unique key is (persona, messenger, external id) instead of (messenger, external id): the
  same person writing to two personas is two clients, each with its own passport, notes,
  registration link and AI switch. Nothing one persona learned about a person reaches another
  (the owner, 2026-12-05: Marina's passport must not be read by Dima's persona).

A chat answered by a persona other than its client's (possible before this revision) moves to
a new client of that persona: the profile is copied, the passport, notes and link are empty, the
AI is on, the same messenger ids. Downgrade restores the old key and fails if two clients share
a messenger id (two personas met the same person after the upgrade).

Revision ID: 0015
Revises: 0014
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0015"
down_revision: str | Sequence[str] | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_KEY = ("channel_kind", "external_id")
NEW_KEY = ("persona_id", "channel_kind", "external_id")

MIXED_CHATS = sa.text(
    "SELECT DISTINCT chat.client_id, chat.persona_id FROM chat "
    "JOIN client ON client.id = chat.client_id WHERE chat.persona_id <> client.persona_id "
    "ORDER BY chat.client_id, chat.persona_id")
NEW_CLIENT = sa.text(
    "INSERT INTO client (id, persona_id, name, username, phone, timezone, notes, ai_enabled, "
    "registration_link, passport, last_seen_at, created_at, updated_at) "
    "SELECT nextval('client_id_seq'), :persona, name, username, phone, timezone, '', true, '', "
    "'{}'::jsonb, last_seen_at, now(), now() FROM client WHERE id = :client RETURNING id")
COPY_IDENTITIES = sa.text(
    "INSERT INTO client_identity (id, client_id, persona_id, channel_kind, external_id, "
    "access_hash, created_at, updated_at) "
    "SELECT nextval('client_identity_id_seq'), :new, :persona, channel_kind, external_id, "
    "access_hash, now(), now() FROM client_identity WHERE client_id = :client")
MOVE_CHATS = sa.text(
    "UPDATE chat SET client_id = :new WHERE client_id = :client AND persona_id = :persona")


def _split_mixed_chats() -> None:
    bind = op.get_bind()
    for client_id, persona_id in bind.execute(MIXED_CHATS).all():
        args = {"client": client_id, "persona": persona_id}
        new_id = bind.execute(NEW_CLIENT, args).scalar_one()
        bind.execute(COPY_IDENTITIES, {**args, "new": new_id})
        bind.execute(MOVE_CHATS, {**args, "new": new_id})


def upgrade() -> None:
    op.add_column("client_identity", sa.Column("persona_id", sa.BigInteger(), nullable=True))
    op.execute("UPDATE client_identity SET persona_id = client.persona_id FROM client "
               "WHERE client.id = client_identity.client_id")
    op.drop_constraint(op.f("uq_client_identity_channel_kind"), "client_identity",
                       type_="unique")
    _split_mixed_chats()
    op.alter_column("client_identity", "persona_id", nullable=False)
    op.create_foreign_key(op.f("fk_client_identity_persona_id_persona"), "client_identity",
                          "persona", ["persona_id"], ["id"], ondelete="CASCADE")
    op.create_unique_constraint(op.f("uq_client_identity_persona_id"), "client_identity",
                                list(NEW_KEY))


def downgrade() -> None:
    op.drop_constraint(op.f("uq_client_identity_persona_id"), "client_identity", type_="unique")
    op.drop_constraint(op.f("fk_client_identity_persona_id_persona"), "client_identity",
                       type_="foreignkey")
    op.drop_column("client_identity", "persona_id")
    op.create_unique_constraint(op.f("uq_client_identity_channel_kind"), "client_identity",
                                list(OLD_KEY))
