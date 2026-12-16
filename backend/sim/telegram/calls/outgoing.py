"""Dial a started planned contact through its chat's Telegram account (docs/initiative.md).

Place the call in one short transaction, then ring without holding it open. Only a
successful pickup proceeds to the shared Live session. A missed call can instead
schedule a text explaining why the persona called.
"""
from __future__ import annotations

import logging
from collections.abc import Mapping

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sim.channels.delivery import peer_of
from sim.db.models import Call, Chat, Client, Persona, PlannedContact
from sim.db.session import transaction
from sim.domain.ai_gate import ai_block
from sim.domain.enums import CallDirection, CallStatus, ContactSource, ContactStatus
from sim.domain.initiative import RING_OUT_S, quiet_hour
from sim.ports import Peer, PortError
from sim.services.context.facts import to_local
from sim.services.initiative import calls_unavailable, channel_kind_of, finish_contact
from sim.telegram.calls.backend import CallBackend, NoAnswer, OutgoingCall
from sim.telegram.calls.lifecycle import (
    GATE_REASONS,
    OPEN_STATUSES,
    CallLifecycle,
    Ring,
    drop,
    short,
)

log = logging.getLogger(__name__)


async def dial(calls: CallLifecycle, contact_id: int,
               backends: Mapping[int, CallBackend]) -> CallStatus | None:
    """Her call of a started planned contact, to the end; None = it was not placed (the
    contact is closed with the reason)."""
    placed = await _place(calls, contact_id)
    if placed is None:
        return None
    ring, channel_id, peer = placed
    backend = backends.get(channel_id)
    if backend is None:
        return await calls.close(ring, CallStatus.FAILED,
                                 error="calls of this account are not connected")
    call: OutgoingCall | None = None
    facts = calls.look_up(ring.context)
    try:
        call = await backend.dial(peer)
        await call.ring(RING_OUT_S)
    except NoAnswer as exc:
        drop(facts)
        status = CallStatus.MISSED if exc.reason == "no_answer" else CallStatus.DECLINED
        return await calls.close(ring, status, error=None, end_reason=exc.reason)
    except Exception as exc:
        drop(facts)
        if call is not None:
            await call.hangup()
        return await calls.close(ring, CallStatus.FAILED, error=f"dial: {short(exc)}")
    return await calls.connect(ring, call, facts, on_live_failure=call.hangup)


async def _place(calls: CallLifecycle, contact_id: int) -> tuple[Ring, int, Peer] | None:
    """Checks and records her call (the `call` row, ringing) for a started contact:
    (ring, channel id, the client's peer), or None with the contact closed."""
    async with transaction(calls.sessions) as session:
        contact = await session.get(PlannedContact, contact_id, with_for_update=True)
        if contact is None or contact.status != ContactStatus.STARTED:
            return None
        chat = await session.get(Chat, contact.chat_id)
        persona = await session.get(Persona, chat.persona_id) if chat else None
        client = await session.get(Client, chat.client_id) if chat else None
        reason = await _dial_refusal(calls, session, contact, chat, persona, client)
        peer: Peer | None = None
        if reason is None and chat is not None:
            try:
                peer = await peer_of(session, chat)
            except PortError as exc:
                reason = str(exc)
        if reason is not None or chat is None or persona is None or peer is None:
            finish_contact(contact, ContactStatus.FAILED,
                           f"не позвонила: {reason or 'чат пропал'}", calls.clock.now())
            return None
        row = Call(chat_id=chat.id, direction=CallDirection.OUT, status=CallStatus.RINGING,
                   external_id=peer.external_id, transcript=[])
        session.add(row)
        await session.flush()
        contact.call_id = row.id
        try:
            context = await calls.context.for_call(
                session, chat.id, outgoing_topic=contact.topic)
        except Exception as exc:
            log.exception("call %s: context not built", row.id)
            finish_contact(contact, ContactStatus.FAILED, "не позвонила: контекст",
                           calls.clock.now())
            await calls.record(session, row, CallStatus.FAILED,
                               error=f"context: {short(exc)}", ended_at=calls.clock.now())
            return None
        ring = Ring(row.id, chat.id, CallStatus.RINGING, context, persona_id=persona.id,
                    contact_id=contact.id, topic=contact.topic)
        return ring, chat.channel_id, peer


async def _dial_refusal(
    calls: CallLifecycle, session: AsyncSession, contact: PlannedContact, chat: Chat | None,
    persona: Persona | None, client: Client | None,
) -> str | None:
    """Why she must not call now, or None: the same gate as for her answers, the call
    switches and the messenger; her own idea also needs «Звонит сама» still on."""
    if chat is None or persona is None:
        return "чат пропал"
    blocked = ai_block(persona, client, chat)
    if blocked is not None:
        return GATE_REASONS[blocked]
    unavailable = calls_unavailable(persona, await channel_kind_of(session, chat),
                                    calls_enabled=calls.settings.calls_enabled)
    if unavailable:
        return unavailable
    if contact.source == ContactSource.PERSONA:
        if not chat.calls_out:
            return "«Звонит сама» выключили"
        if quiet_hour(to_local(calls.clock.now(), persona.timezone).hour):
            return "поздно для звонка (её ночь)"
    busy = await session.scalar(select(Call.id).where(
        Call.chat_id == chat.id, Call.status.in_(OPEN_STATUSES)).limit(1))
    return "с ним уже идёт звонок" if busy is not None else None
