"""Facts from Vera in the owner's own call (docs/memory.md, «Звонок»; the owner 2026-12-08, Dot
#8328): looked up while the phone rings, put into the call prompt, cancelled when the call ends
before it is answered, never failing a call. Fakes only."""
from __future__ import annotations

import asyncio
from typing import Any

from sim.domain.enums import CallStatus
from sim.ports import LiveEvent
from sim.services.memory.life import CallFactsAsk
from sim.telegram.calls.service import CallService
from tests.fakes.telegram import (
    FakeCallContext,
    FakeChatResolver,
    FakeContextBuilder,
    FakeIncomingCall,
    FakeLive,
    FakeLiveSession,
    FakeTasks,
    RecordingSleep,
)
from tests.telegram.conftest import seed_world
from tests.telegram.test_calls import SILENCE_20MS, call_rows, settings

ASK = CallFactsAsk(persona_id=2, query="где отдыхал летом")
PACK = "# Твои сообщения по теме разговора\n- 2026-07-01: были в Далате, холодно)"


class Memory:
    def __init__(self, answer: str = PACK, *, error: Exception | None = None,
                 hold: bool = False) -> None:
        self.answer, self.error, self.hold = answer, error, hold
        self.asked: list[Any] = []
        self.cancelled = False

    async def __call__(self, ask: Any) -> str:
        self.asked.append(ask)
        if self.hold:
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        if self.error is not None:
            raise self.error
        return self.answer


def service(sessions, clock, live: FakeLive, memory: Memory, *, facts: Any = ASK,
            sleep: Any = None) -> tuple[CallService, Any]:
    sleep = sleep or RecordingSleep()
    context = FakeContextBuilder(context=FakeCallContext(facts=facts))
    return CallService(sessions=sessions, settings=settings(), clock=clock, live=live,
                       inbox=FakeChatResolver(), context=context, tasks=FakeTasks(),
                       sleep=sleep, uniform=lambda low, high: (low + high) / 2,
                       memory=memory), sleep


def answered_call() -> tuple[FakeLive, FakeIncomingCall]:
    session = FakeLiveSession([LiveEvent("transcript_in", text="где был летом?")])
    return FakeLive(session), FakeIncomingCall(frames=[SILENCE_20MS] * 2,
                                               hang_up=session.emitted)


async def test_found_facts_go_into_the_call_prompt_while_it_rings(db, sessions, clock):
    world = await seed_world(db)
    live, call = answered_call()
    memory = Memory()
    calls, sleep = service(sessions, clock, live, memory)

    assert await calls.handle(world.channel.id, call) == CallStatus.ENDED

    assert memory.asked == [ASK]
    assert sleep.calls == [5.0]                    # the usual ring: the answer waits no longer
    assert live.opened[0]["system"] == f"Ты Марина.\n\n{PACK}"


async def test_no_ask_no_look_up_and_nothing_found_changes_nothing(db, sessions, clock):
    world = await seed_world(db)
    for facts, memory in ((None, Memory()), (ASK, Memory(answer=""))):
        live, call = answered_call()
        calls, _ = service(sessions, clock, live, memory, facts=facts)
        await calls.handle(world.channel.id, call)
        assert live.opened[0]["system"] == "Ты Марина."
        assert memory.asked == ([] if facts is None else [ASK])


async def test_a_look_up_error_never_fails_the_call(db, sessions, clock):
    world = await seed_world(db)
    live, call = answered_call()
    calls, _ = service(sessions, clock, live, Memory(error=RuntimeError("vera down")))

    assert await calls.handle(world.channel.id, call) == CallStatus.ENDED
    assert live.opened[0]["system"] == "Ты Марина."


async def test_a_call_gone_while_ringing_cancels_the_look_up(db, sessions, clock):
    world = await seed_world(db)
    live, memory = FakeLive(), Memory(hold=True)

    async def ring(seconds: float) -> None:      # the ring lets the look-up start
        await asyncio.sleep(0)

    calls, _ = service(sessions, clock, live, memory, sleep=ring)

    status = await calls.handle(world.channel.id, FakeIncomingCall(ended=True))
    await asyncio.sleep(0)                          # let the cancellation reach the task

    assert status == CallStatus.MISSED and live.opened == []
    assert memory.asked == [ASK] and memory.cancelled


async def test_the_look_up_while_it_rings_is_the_first_line_of_the_transcript(db, sessions,
                                                                               clock):
    """Call 39: after the call it is clear what his memory gave before the first word."""
    world = await seed_world(db)
    live, call = answered_call()
    calls, _ = service(sessions, clock, live, Memory())

    await calls.handle(world.channel.id, call)

    [row] = await call_rows(db)
    assert row.transcript[0] == {"who": "memory", "t": 0.0,
                                 "text": "До звонка «где отдыхал летом» → найдено 1: 2026-07-01"}
    assert [line["who"] for line in row.transcript] == ["memory", "client"]


async def test_no_lines_today_means_no_look_up_and_says_so(db, sessions, clock):
    """Call 39: the owner's chat had nothing since two days — the empty topic was searched for
    nothing, silently. Now no look-up, and the transcript tells why."""
    world = await seed_world(db)
    live, call = answered_call()
    memory = Memory()
    calls, _ = service(sessions, clock, live, memory, facts=CallFactsAsk(persona_id=2, query=" "))

    await calls.handle(world.channel.id, call)

    [row] = await call_rows(db)
    assert memory.asked == []
    assert row.transcript[0]["text"] == (
        "До звонка: ничего (в переписке нет строк, искать не по чему)")
