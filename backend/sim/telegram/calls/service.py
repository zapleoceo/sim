"""Entry points for both call directions and the policy for incoming calls (docs/calls.md).

  ring -> resolve the chat -> may she answer? (the AI gate, sim.domain.ai_gate, then her
          calls switch and the call model; no: decline, recorded)
       -> is she free? (her availability after the attention settings, docs/attention.md:
          away — it rings unanswered, missed; busy — she may decline; either way the `call`
          event carries `life_busy` and her phone check decides when she texts back)
       -> wait a human ring delay -> answer and open Broker (voice opens before answering;
          direct video starts Telegram capture first) -> talk (AudioBridge) -> hang up
       -> Call row + `call` event in one transaction (the passport learns it at night).

Outgoing placement lives in outgoing.py. Both paths share CallLifecycle.
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from sim.db.models import Call, Chat, Client, Persona
from sim.db.session import transaction
from sim.domain.agents import AgentKey, agent_config
from sim.domain.ai_gate import AiBlock, ai_block
from sim.domain.attention import attention_settings
from sim.domain.enums import CallDirection, CallStatus
from sim.domain.life import BusyLevel
from sim.ports import Peer
from sim.services.attention.schedule import check_after_notice, queue_check
from sim.services.attention.timing import Availability, availability
from sim.services.life.store import load_life
from sim.services.turn_state import LIFE_ACTIVITY_KEY, LIFE_REFUSED_KEY
from sim.telegram.calls.avatar_portrait import approved_portrait
from sim.telegram.calls.backend import CallBackend, IncomingCall
from sim.telegram.calls.lifecycle import (
    ACTORS,
    AFTER_CALL_TEXT_S,
    GATE_REASONS,
    NO_ANSWER_TEXT_S,
    OPEN_STATUSES,
    PERSONA_OFF_REASON,
    CallContextSource,
    CallFacts,
    CallLifecycle,
    CallTasks,
    ChatResolver,
    Ring,
    broker_transcript,
    drop,
    short,
    with_fallback,
)
from sim.telegram.calls.outgoing import dial

log = logging.getLogger(__name__)

# Preserve the existing import path for call contracts and helpers.
__all__ = [
    "ACTORS",
    "AFTER_CALL_TEXT_S",
    "GATE_REASONS",
    "MISSED_RING_S",
    "NO_ANSWER_TEXT_S",
    "OPEN_STATUSES",
    "PARTIAL_DECLINE_SHARE",
    "PERSONA_OFF_REASON",
    "RING_POLL_S",
    "CallContextSource",
    "CallFacts",
    "CallService",
    "CallTasks",
    "ChatResolver",
    "Refusal",
    "Ring",
    "broker_transcript",
    "drop",
    "life_refusal",
    "refuse_reason",
    "short",
    "with_fallback",
]

PARTIAL_DECLINE_SHARE = 0.5            # busy: she declines about every second call
MISSED_RING_S = 45.0                   # away: it rings this long, then the caller gets nothing
RING_POLL_S = 1.0


@dataclass(frozen=True)
class Refusal:
    status: CallStatus                 # MISSED (away) or DECLINED (busy)
    busy: BusyLevel
    activity: str


def life_refusal(av: Availability, uniform: Callable[[float, float], float]) -> Refusal | None:
    """Decided at ring time from her availability after the attention settings
    (docs/attention.md): away (asleep, running) — she does not pick up, a missed call; busy —
    she may decline (`PARTIAL_DECLINE_SHARE`); free — she answers after the ring delay."""
    if av.level == BusyLevel.AWAY:
        return Refusal(CallStatus.MISSED, av.level, av.activity)
    if av.level == BusyLevel.PARTIAL and uniform(0.0, 1.0) < PARTIAL_DECLINE_SHARE:
        return Refusal(CallStatus.DECLINED, av.level, av.activity)
    return None


def refuse_reason(*, calls_enabled: bool, persona: Persona | None, client: Client | None,
                  chat: Chat) -> str | None:
    """Why she must not pick up, or None. Checked in this order, first reason wins: calls
    switched off for the process, the AI gate (the same rule as for messages), her calls, the
    call agent's model."""
    if not calls_enabled:
        return "calls are disabled (SIM_CALLS_ENABLED)"
    blocked = ai_block(persona, client, chat)
    if blocked is not None or persona is None:
        return GATE_REASONS[blocked or AiBlock.NO_PERSONA]
    if not persona.calls_enabled:
        return "persona calls are off"
    if not agent_config(persona, AgentKey.LIVE).model:
        return "no live model chosen for the persona"
    return None


class CallService(CallLifecycle):
    async def handle(self, channel_id: int, call: IncomingCall) -> CallStatus:
        """Runs one incoming call to the end and returns its final status."""
        peer = await call.peer()
        ring = await self.ring(channel_id, peer, call.external_id)
        if ring.status != CallStatus.RINGING:
            if ring.status == CallStatus.MISSED:
                await self.let_ring(call)
            else:
                await call.decline()
            if ring.life_busy:
                await self.write_later(ring)
            return ring.status
        bind = getattr(call, "bind_portrait", None)
        if bind is not None and not getattr(ring.context, "clone_voice", ""):
            portrait = await approved_portrait(self.settings, ring.persona_id, ring.chat_id)
            if portrait is not None:
                bind(portrait)
        facts = self.look_up(ring.context)
        low, high = sorted((self.settings.call_ring_min_s, self.settings.call_ring_max_s))
        await self.sleep(max(0.0, self.uniform(low, high)))
        if call.ended:
            drop(facts)
            return await self.close(ring, CallStatus.MISSED, error="the caller hung up first")
        return await self.connect(ring, call, facts, on_live_failure=call.decline,
                                  answer=call.answer)

    async def dial(self, contact_id: int, backends: Mapping[int, CallBackend]) -> CallStatus | None:
        """Her call of a started planned contact, to the end; None = it was not placed (the
        contact is closed with the reason)."""
        return await dial(self, contact_id, backends)

    async def let_ring(self, call: IncomingCall) -> None:
        """Nobody picks up: it rings until the caller gives up (or `MISSED_RING_S`)."""
        waited = 0.0
        while not call.ended and waited < MISSED_RING_S:
            await self.sleep(RING_POLL_S)
            waited += RING_POLL_S
        if not call.ended:
            await call.decline()

    async def write_later(self, ring: Ring) -> None:
        """Her phone check sees the missed call and decides when she texts back
        (docs/attention.md); the reply turn counts the call as unanswered (turn_state)."""
        if ring.persona_id is None or ring.rang_at is None:
            return
        try:
            await queue_check(self.tasks, ring.persona_id, ring.check_at, ring.rang_at)
        except Exception:
            log.exception("call %s: phone check after the call not queued", ring.call_id)

    async def ring(self, channel_id: int, peer: Peer, external_id: str) -> Ring:
        """Records the ringing call and decides. A refused call is closed right here."""
        async with transaction(self.sessions) as session:
            chat = await self.inbox.resolve_chat(session, channel_id, peer)
            persona = await session.get(Persona, chat.persona_id)
            client = await session.get(Client, chat.client_id)
            reason = refuse_reason(calls_enabled=self.settings.calls_enabled, persona=persona,
                                   client=client, chat=chat)
            row = Call(chat_id=chat.id, direction=CallDirection.IN, status=CallStatus.RINGING,
                       external_id=external_id, transcript=[])
            session.add(row)
            await session.flush()
            if reason is None and persona is not None:
                refused = await self.refuse_by_life(session, row, persona, chat)
                if refused is not None:
                    return refused
            context = None
            if reason is None:
                try:
                    context = await self.context.for_call(session, chat.id)
                except Exception as exc:
                    log.exception("call %s: context not built", row.id)
                    reason = f"context: {short(exc)}"
                    status = CallStatus.FAILED
                else:
                    return Ring(row.id, chat.id, CallStatus.RINGING, context,
                                persona_id=chat.persona_id)
            else:
                status = CallStatus.DECLINED
            await self.record(session, row, status, error=reason, ended_at=self.clock.now())
            return Ring(row.id, chat.id, status)

    async def refuse_by_life(self, session: AsyncSession, row: Call, persona: Persona,
                             chat: Chat) -> Ring | None:
        """Her life may keep her from the call (docs/attention.md, «Звонки»). A refused call
        is closed here, and unless the owner turned it off («Писать после пропущенного
        звонка») it asks for her phone check: she texts back when she can."""
        now = self.clock.now()
        settings = attention_settings(persona.attention)
        av = availability(await load_life(session, persona, now), settings,
                          instant=chat.attention_instant)
        refusal = life_refusal(av, self.uniform)
        if refusal is None:
            return None
        await self.record(session, row, refusal.status,
                          error=f"{refusal.busy.value}: {refusal.activity}", ended_at=now,
                          extra={LIFE_REFUSED_KEY: refusal.busy.value,
                                 LIFE_ACTIVITY_KEY: refusal.activity})
        check_at = None
        if settings.after_missed_call:
            check_at = await check_after_notice(session, persona, now,
                                                self.uniform(0.0, 1.0), av=av)
        return Ring(row.id, chat.id, refusal.status, life_busy=True, persona_id=persona.id,
                    check_at=check_at, rang_at=now)
