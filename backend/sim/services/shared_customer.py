"""A narrow profile shared only for a proved, exact provider identity.

Never copy persona notes, histories, passports in full, or infer identity from names.
A trusted service must verify the login before calling resolve_telegram_customer.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from sim.config import Settings
from sim.db.models import Chat, Client, ClientDistinct, ClientIdentity, CustomerIdentity, Persona
from sim.domain.enums import ChannelKind
from sim.domain.passport import Passport, passport_of, valid_timezone

PROVIDER = "telegram"
SUBJECT = re.compile(r"[1-9][0-9]{0,18}")


def enabled_key(settings: Settings) -> str | None:
    key = settings.academy_passport_key.get_secret_value()
    if len(key) < 32 or key in (settings.broker_project_key, settings.secret_key,
                                settings.tg_login_bot_token,
                                settings.cisbi_api_key.get_secret_value()):
        return None
    return key


def subject_allowed(settings: Settings, subject: str) -> bool:
    return bool(SUBJECT.fullmatch(subject) and subject not in
                {str(item) for item in settings.superadmin_ids}
                and subject not in settings.vera_owners.values())


@dataclass(frozen=True)
class SharedCustomer:
    customer_id: str
    known_to_sim: bool
    profile: dict[str, str]


def projection(passports: list[Passport]) -> dict[str, str]:
    """Only operator-locked, non-conflicting structured name/timezone facts are eligible."""
    result: dict[str, str] = {}
    for field in ("name", "timezone"):
        values = {str(getattr(passport, field)) for passport in passports
                  if field in passport.locked_fields and getattr(passport, field)}
        # Conflicting un-locked observations also veto the field.
        all_values = {str(getattr(passport, field)) for passport in passports
                      if getattr(passport, field)}
        if len(values) == 1 and len(all_values) == 1:
            value = next(iter(values))
            if field != "timezone" or valid_timezone(value):
                result[field] = value
    return result


async def candidate_profile(db: AsyncSession, subject: str) -> tuple[bool, dict[str, str]] | None:
    # Client identities are already verified by each Telegram connector. Exact match only.
    rows = (await db.execute(
        select(Client, Persona).select_from(Client)
        .join(ClientIdentity, ClientIdentity.client_id == Client.id)
        .join(Persona, Persona.id == Client.persona_id)
        .where(ClientIdentity.channel_kind == ChannelKind.TELEGRAM_USER,
               ClientIdentity.external_id == subject,
               ClientIdentity.persona_id == Client.persona_id)
    )).all()
    if any(not client.ai_enabled or not persona.ai_enabled or not persona.is_active
           for client, persona in rows):
        return None
    ids = [client.id for client, _persona in rows]
    if ids:
        refused = await db.scalar(select(ClientDistinct.id).where(
            ClientDistinct.client_id.in_(ids), ClientDistinct.other_id.in_(ids)).limit(1))
        opted_out = await db.scalar(select(Chat.id).where(
            Chat.client_id.in_(ids), Chat.ai_enabled.is_(False)).limit(1))
        if refused is not None or opted_out is not None:
            return None

    return bool(ids), projection([passport_of(client.passport) for client, _ in rows])


async def resolve_telegram_customer(db: AsyncSession, subject: str) -> SharedCustomer | None:
    candidate = await candidate_profile(db, subject)
    if candidate is None:
        return None
    known, profile = candidate
    # Serialize canonical ID creation on the unique, proved provider identity, without rewriting
    # any ClientIdentity, ClientDistinct, persona-specific passport, or Chat.
    await db.execute(insert(CustomerIdentity).values(
        provider=PROVIDER, subject=subject, customer_id=str(uuid4()),
    ).on_conflict_do_nothing(index_elements=["provider", "subject"]))
    canonical = await db.scalar(select(CustomerIdentity.customer_id).where(
        CustomerIdentity.provider == PROVIDER, CustomerIdentity.subject == subject))
    if canonical is None:
        return None
    return SharedCustomer(canonical, known, profile)


async def shared_profile_for_client(
    db: AsyncSession, settings: Settings, client_id: int,
) -> dict[str, str]:
    # Default-off, and an ordinary SIM message cannot create a cross-service identity. Only a
    # prior trusted proof establishes the mapping; the current chat must match that exact ID.
    if enabled_key(settings) is None:
        return {}
    subjects = (await db.scalars(select(ClientIdentity.external_id).where(
        ClientIdentity.client_id == client_id,
        ClientIdentity.channel_kind == ChannelKind.TELEGRAM_USER,
    ))).all()
    if len(subjects) != 1 or not subject_allowed(settings, subjects[0]):
        return {}
    subject = subjects[0]
    exists = await db.scalar(select(CustomerIdentity.id).where(
        CustomerIdentity.provider == PROVIDER, CustomerIdentity.subject == subject))
    if exists is None:
        return {}
    candidate = await candidate_profile(db, subject)
    return candidate[1] if candidate is not None else {}
