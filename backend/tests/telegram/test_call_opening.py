"""The «алло» handshake at the start of a call (sim/telegram/calls/opening.py, docs/calls.md
«Начало звонка»): she says one or two words and waits; a silent line gets one more short
«алло», at most `OPENING_NUDGES` times; once he speaks the opening is over."""
from __future__ import annotations

import asyncio

from sim.ports import LiveEvent
from sim.telegram.calls.bridge import AudioBridge
from sim.telegram.calls.opening import OPENING_NUDGES, OPENING_SILENCE_S, Opening
from tests.fakes.telegram import FakeIncomingCall, FakeLiveSession

SPEECH_24K = b"\x05\x00" * 480                     # 20 ms of the model at 24 kHz
NUDGE = "(Он молчит. Скажи только «Алло?»)"


def test_after_her_alo_a_silence_asks_for_one_more() -> None:
    opening = Opening(nudge=NUDGE, started=0.0, her_turn=True)   # the greeting was sent
    assert not opening.due(5.0, playing=False)       # her first words are still coming
    opening.event("audio", 5.1)
    opening.event("turn_complete", 5.5)
    assert not opening.due(6.0, playing=True)        # her «Алло?» still plays
    assert not opening.due(6.0 + OPENING_SILENCE_S - 0.1, playing=False)
    assert opening.due(6.0 + OPENING_SILENCE_S, playing=False)
    opening.sent(9.0)
    assert not opening.due(20.0, playing=False)      # waits for her answer to the nudge
    opening.event("audio", 9.5)
    opening.event("turn_complete", 10.0)
    assert opening.due(10.0 + OPENING_SILENCE_S, playing=False)
    opening.sent(13.0)
    opening.event("turn_complete", 13.5)
    assert opening.nudges == OPENING_NUDGES and not opening.active
    assert not opening.due(100.0, playing=False)     # at most OPENING_NUDGES


def test_his_words_end_the_opening_and_her_own_call_counts_from_the_pickup() -> None:
    mine = Opening(nudge=NUDGE, started=10.0)        # she called: no greeting, he picked up
    assert not mine.due(10.0 + OPENING_SILENCE_S - 0.1, playing=False)
    assert mine.due(10.0 + OPENING_SILENCE_S, playing=False)
    mine.event("transcript_in", 13.5)                # «алло» from him
    assert not mine.active and not mine.due(50.0, playing=False)
    assert not Opening(nudge=" ", started=0.0).active      # no nudge text = no watch


async def test_a_silent_line_gets_one_more_alo_from_her() -> None:
    session = FakeLiveSession([LiveEvent("audio", audio=SPEECH_24K),
                               LiveEvent("turn_complete")])
    hang_up = asyncio.Event()
    bridge = AudioBridge(FakeIncomingCall(hang_up=hang_up), session, max_seconds=5,
                         nudge=NUDGE, she_starts=True, silence_s=0.05)
    run = asyncio.ensure_future(bridge.run())
    for _ in range(60):
        if session.texts:
            break
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.5)                         # no answer to the nudge: no second one
    hang_up.set()
    await run
    assert session.texts == [NUDGE]


async def test_when_he_speaks_she_is_not_nudged() -> None:
    session = FakeLiveSession([LiveEvent("audio", audio=SPEECH_24K),
                               LiveEvent("turn_complete"),
                               LiveEvent("transcript_in", text="Да, привет")])
    hang_up = asyncio.Event()
    bridge = AudioBridge(FakeIncomingCall(hang_up=hang_up), session, max_seconds=5,
                         nudge=NUDGE, she_starts=True, silence_s=0.05)
    run = asyncio.ensure_future(bridge.run())
    await asyncio.sleep(0.6)
    hang_up.set()
    outcome = await run
    assert session.texts == [] and outcome.transcript[-1]["text"] == "Да, привет"
