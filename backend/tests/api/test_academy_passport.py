"""A synthetic service proof never elevates a browser session or shares persona history."""
from __future__ import annotations

from uuid import UUID

from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sim.config import Settings
from sim.db.models import Client, ClientDistinct, ClientIdentity, CustomerIdentity, Persona
from sim.domain.enums import ChannelKind
from sim.services.shared_customer import shared_profile_for_client
from tests.api.helpers import ApiClient

PATH = "/api/integrations/academy/passport"
KEY = "fixture-academy-only-credential-32bytes"
HEADERS = {"X-Academy-Passport-Key": KEY}
BODY = {"provider": "telegram", "subject": "1234567"}


async def seed_pair(db: AsyncSession) -> tuple[int, int]:
    clients = []
    for index in (1, 2):
        persona = Persona(name=f"Persona {index}", prompt="Fixture")
        db.add(persona)
        await db.flush()
        client = Client(persona_id=persona.id, name="not proof", notes="private notes",
                        passport={"text": "private passport", "name": "Student",
                                  "timezone": "Asia/Ho_Chi_Minh",
                                  "locked_fields": ["name", "timezone"], "stage": "hot"})
        db.add(client)
        await db.flush()
        db.add(ClientIdentity(client_id=client.id, persona_id=persona.id,
                              channel_kind=ChannelKind.TELEGRAM_USER,
                              external_id=BODY["subject"], access_hash="private hash"))
        clients.append(client.id)
    await db.commit()
    return clients[0], clients[1]


async def test_default_off_and_even_admin_needs_dedicated_key(
    api: ApiClient, settings: Settings,
) -> None:
    assert (await api.post(PATH, json=BODY, headers=HEADERS)).status_code == 404
    settings.academy_passport_key = SecretStr(KEY)
    assert (await api.post(PATH, json=BODY)).status_code == 403
    settings.broker_project_key = KEY
    assert (await api.post(PATH, json=BODY, headers=HEADERS)).status_code == 404


async def test_exact_verified_link_is_stable_shared_and_minimal(
    client: ApiClient, db: AsyncSession, settings: Settings,
) -> None:
    a, b = await seed_pair(db)
    settings.academy_passport_key = SecretStr(KEY)
    # No link created just because two SIMs share an identity.
    assert await shared_profile_for_client(db, settings, a) == {}
    first = await client.post(PATH, json=BODY, headers=HEADERS)
    assert first.status_code == 200 and first.headers["cache-control"] == "no-store"
    payload = first.json()
    assert UUID(payload["customer_id"]).version == 4
    assert payload == {"customer_id": payload["customer_id"], "known_to_sim": True,
                       "profile": {"name": "Student", "timezone": "Asia/Ho_Chi_Minh"}}
    assert (await client.post(PATH, json=BODY, headers=HEADERS)).json() == payload
    assert await shared_profile_for_client(db, settings, a) == payload["profile"]
    assert await shared_profile_for_client(db, settings, b) == payload["profile"]
    stored = (await db.scalars(select(CustomerIdentity))).all()
    assert len(stored) == 1
    assert (await db.get(Client, a)).passport["text"] == "private passport"  # type: ignore[union-attr]
    assert (await db.get(Client, b)).notes == "private notes"  # type: ignore[union-attr]


async def test_conflicts_distinct_and_opt_out_fail_closed(
    client: ApiClient, db: AsyncSession, settings: Settings,
) -> None:
    a, b = await seed_pair(db)
    settings.academy_passport_key = SecretStr(KEY)
    other = await db.get(Client, b)
    assert other is not None
    other.passport = {**other.passport, "name": "Another name"}
    await db.commit()
    result = (await client.post(PATH, json=BODY, headers=HEADERS)).json()
    assert result["profile"] == {"timezone": "Asia/Ho_Chi_Minh"}
    distinct = ClientDistinct(client_id=a, other_id=b)
    db.add(distinct)
    await db.commit()
    assert (await client.post(PATH, json=BODY, headers=HEADERS)).status_code == 404
    assert await shared_profile_for_client(db, settings, a) == {}
    await db.delete(distinct)
    other.ai_enabled = False
    await db.commit()
    assert (await client.post(PATH, json=BODY, headers=HEADERS)).status_code == 404
    assert await shared_profile_for_client(db, settings, a) == {}


async def test_owner_unknown_and_invalid_identity_handling(
    client: ApiClient, db: AsyncSession, settings: Settings,
) -> None:
    settings.academy_passport_key = SecretStr(KEY)
    settings.vera_owners = {1: BODY["subject"]}
    assert (await client.post(PATH, json=BODY, headers=HEADERS)).status_code == 404
    assert not (await db.scalars(select(CustomerIdentity))).all()
    assert (await client.post(PATH, json={"provider": "google", "subject": BODY["subject"]},
                              headers=HEADERS)).status_code == 400
    assert (await client.post(PATH, json={**BODY, "name": "not proof"},
                              headers=HEADERS)).status_code == 400
    unknown = await client.post(PATH, json={**BODY, "subject": "987654"}, headers=HEADERS)
    assert unknown.status_code == 200
    assert unknown.json()["known_to_sim"] is False and unknown.json()["profile"] == {}
