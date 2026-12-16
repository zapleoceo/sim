"""Shared Live setup and outgoing cleanup. Telegram, memory and both voice paths are fakes."""
from __future__ import annotations

import asyncio

import pytest

from sim.domain.enums import CallStatus, ContactStatus
from sim.ports import LiveEvent
from sim.services.memory.life import CallFactsAsk
from sim.telegram.calls.clone_voice import CloneGate
from tests.fakes.telegram import (
    FakeCallBackend,
    FakeCallContext,
    FakeContextBuilder,
    FakeIncomingCall,
    FakeLive,
    FakeLiveSession,
    FakeOutgoingCall,
)
from tests.telegram.conftest import seed_world
from tests.telegram.test_calls import call_events, call_rows, make_service, settings
from tests.telegram.test_calls_out import contact_of, fresh_contact
from tests.telegram.test_clone_voice import LIVE_AUDIO, Replier, Speech


@pytest.mark.parametrize("outgoing", [False, True])
async def test_pickup_order_and_facts_reaching_both_voice_paths(db, sessions, clock, outgoing):
    world = await seed_world(db)
    order = []
    ask = CallFactsAsk(world.persona.id, "тема")

    async def memory(request):
        assert request == ask
        return "факт из теста"

    class Incoming(FakeIncomingCall):
        async def answer(self):
            order.append("pickup")
            await super().answer()

    class Outgoing(FakeOutgoingCall):
        async def ring(self, timeout_s):
            assert not db.in_transaction()
            await super().ring(timeout_s)
            order.append("pickup")

    class Live(FakeLive):
        async def open(self, **kwargs):
            assert not db.in_transaction()
            order.append("live")
            return await super().open(**kwargs)

    session = FakeLiveSession([
        LiveEvent("transcript_in", text="Алло?"),
        LiveEvent("audio", audio=LIVE_AUDIO),
        LiveEvent("transcript_out", text="резерв"),
        LiveEvent("turn_complete"),
        LiveEvent("done"),
    ], end=True)
    live = Live(session)
    context = FakeContextBuilder(context=FakeCallContext(facts=ask, clone_voice="fixture"))
    service, _, _, _ = make_service(sessions, clock, live, context=context,
                                    config=settings(call_live_recall=False))
    service.memory = memory
    speech, replier = Speech(), Replier()
    service.speech, service.replier, service.gate = speech, replier, CloneGate()
    async with asyncio.timeout(5):
        if outgoing:
            contact = await contact_of(db, world)
            call = Outgoing(hang_up=asyncio.Event())
            status = await service.dial(contact.id, {world.channel.id: FakeCallBackend(call)})
            assert order == ["pickup", "live"]
            assert (await fresh_contact(db, contact)).status == ContactStatus.DONE
        else:
            call = Incoming(hang_up=asyncio.Event())
            status = await service.handle(world.channel.id, call)
            assert order == ["live", "pickup"]
    assert status == CallStatus.ENDED and session.finished.is_set()
    assert call.log[-1] == "hangup" and call.played
    [opened] = live.opened
    assert opened["turn_ends"] is True
    assert opened["system"].endswith("\n\nфакт из теста")
    [reply] = replier.asked
    assert reply["system"].startswith(opened["system"])
    assert len(speech.asked) == 1
    [row] = await call_rows(db)
    assert row.transcript[0]["who"] == "memory"
    assert row.transcript[-1]["text"] == replier.text


@pytest.mark.parametrize("failure", ["no_answer", "ring_error"])
async def test_dial_cancels_pending_lookup_and_closes_contact_once(
    db, sessions, clock, failure,
):
    world = await seed_world(db)
    contact = await contact_of(db, world)
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def memory(request):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    class Ringing(FakeOutgoingCall):
        async def ring(self, timeout_s):
            await started.wait()
            await super().ring(timeout_s)

    missed = failure == "no_answer"
    call = Ringing(no_answer="no_answer") if missed else Ringing(ring_error=RuntimeError("ring"))
    live = FakeLive()
    ask = CallFactsAsk(world.persona.id, "тема")
    context = FakeContextBuilder(context=FakeCallContext(facts=ask))
    service, tasks, _, _ = make_service(sessions, clock, live, context=context)
    service.memory = memory
    backend = FakeCallBackend(call)
    backends = {world.channel.id: backend}
    async with asyncio.timeout(5):
        status = await service.dial(contact.id, backends)
        await cancelled.wait()
        assert await service.dial(contact.id, backends) is None
    assert status == (CallStatus.MISSED if missed else CallStatus.FAILED)
    assert len(backend.dialed) == 1 and live.opened == []
    assert call.log == (["ring"] if missed else ["ring", "hangup"])
    [row] = await call_rows(db)
    [event] = await call_events(db, world)
    contact = await fresh_contact(db, contact)
    assert row.id == event.call_id == contact.call_id
    assert row.status == status and contact.status == ContactStatus.FAILED
    assert tasks.replies == ([(world.chat.id, 150.0)] if missed else [])
