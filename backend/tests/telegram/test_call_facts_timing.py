"""Ring-to-answer time of an incoming call with and without the look-up (Dot #8375). Scaled
1:10 and synthetic: the ring is 0.3 s for production's shortest 3 s, the fake Vera answers in
0.27 s for her p90 of 2.7 s, and the look-up limit is 0.3 s for 3 s. It measures what SIM adds,
not the network, Vera or the Broker. The times are printed as a warning, so CI logs keep them."""
from __future__ import annotations

import asyncio
import statistics
import time
import warnings
from functools import partial
from typing import Any

import pytest

from sim.ports import LiveEvent, OwnMessage
from sim.services.memory.life import CallFactsAsk, call_facts
from sim.telegram.calls.service import CallService
from tests.fakes.telegram import (
    FakeCallContext,
    FakeChatResolver,
    FakeContextBuilder,
    FakeIncomingCall,
    FakeLive,
    FakeLiveSession,
    FakeTasks,
)
from tests.telegram.conftest import seed_world
from tests.telegram.test_calls import SILENCE_20MS, settings

RING_S, VERA_S, RUNS = 0.3, 0.27, 5
NOISE_S = 0.15          # scheduler and database jitter on a shared CI runner


class Vera:
    def __init__(self, delay_s: float) -> None:
        self.delay_s = delay_s

    async def live_messages(self, query: str, *, author_id: int,
                            limit: int) -> list[OwnMessage]:
        await asyncio.sleep(self.delay_s)
        return [OwnMessage(day="2026-07-01", text="летом были в Далате")]


class TimedCall(FakeIncomingCall):
    answered_at = 0.0

    async def answer(self) -> None:
        self.answered_at = time.perf_counter()
        await super().answer()


async def test_the_look_up_adds_nothing_to_an_incoming_ring(
        db, sessions, clock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sim.services.memory.life.CALL_FACTS_TIMEOUT_S", RING_S)
    world = await seed_world(db)
    config = settings(call_ring_min_s=RING_S, call_ring_max_s=RING_S).model_copy(
        update={"vera_memory": {2: 18}})

    async def ring_to_answer(vera: Vera | None) -> float:
        session = FakeLiveSession([LiveEvent("transcript_in", text="алло")])
        facts: Any = CallFactsAsk(2, "отпуск") if vera else None
        service = CallService(
            sessions=sessions, settings=config, clock=clock, live=FakeLive(session),
            inbox=FakeChatResolver(), tasks=FakeTasks(),
            context=FakeContextBuilder(context=FakeCallContext(facts=facts)),
            memory=partial(call_facts, vera, config) if vera else None)
        call = TimedCall(frames=[SILENCE_20MS], hang_up=session.emitted)
        started = time.perf_counter()
        await service.handle(world.channel.id, call)
        return call.answered_at - started

    times: dict[str, list[float]] = {"base": [], "found": [], "timeout": []}
    for _ in range(RUNS):                   # interleaved, so drift hits all three alike
        times["base"].append(await ring_to_answer(None))
        times["found"].append(await ring_to_answer(Vera(VERA_S)))
        times["timeout"].append(await ring_to_answer(Vera(60)))

    medians = {name: statistics.median(values) for name, values in times.items()}
    warnings.warn(f"ring-to-answer, scaled 1:10, {RUNS} runs, seconds: "
                  + "; ".join(f"{name} median {medians[name]:.3f} "
                              f"({', '.join(f'{v:.3f}' for v in values)})"
                              for name, values in times.items()), stacklevel=1)
    assert medians["found"] - medians["base"] < NOISE_S
    assert medians["timeout"] - medians["base"] < NOISE_S
