"""End to end from the Broker's frames: the live model's `turn_complete` now reaches the
bridge when the session is opened with `turn_ends` (her cloned voice): it closes her turns
(Dot #8934). Without it (every ordinary call) the adapter drops it as before, and the call is
byte for byte what it was (Dot #9631). Two turns, the tempo tail, an interruption and a normal end —
none of her words the caller should hear is lost, nothing he talked over is played.
Fake socket, fake call, fake tempo: no Broker, no Telegram, no ffmpeg."""
from __future__ import annotations

import asyncio
import json

from sim.telegram.calls.bridge import MODEL_DONE, AudioBridge
from sim.telegram.calls.pcm import frame_bytes
from tests.adapters.test_broker_live import DONE, Connector, FakeSocket, live, open_session
from tests.fakes.telegram import FakeIncomingCall, FakeTempoFactory

FIRST = b"\x01\x00" * 480        # 20 ms of her first turn at 24 kHz
TALKED_OVER = b"\x02\x00" * 480  # her second turn, he talks over it
THIRD = b"\x03\x00" * 480        # her answer after he spoke


def frames_of(pcm_24k: bytes) -> int:
    """10 ms frames at the call's 48 kHz."""
    return len(pcm_24k) * 2 // frame_bytes(48_000)


class Call(FakeIncomingCall):
    """The fake call that says when `want` frames of hers were played."""

    def __init__(self, want: int) -> None:
        super().__init__(hang_up=asyncio.Event())          # he stays on the line
        self.want = want
        self.enough = asyncio.Event()

    async def play(self, pcm: bytes) -> None:
        await super().play(pcm)
        if len(self.played) >= self.want:
            self.enough.set()


async def test_two_turns_an_interruption_and_the_end_lose_none_of_her_heard_words() -> None:
    socket = FakeSocket()
    session = await live(Connector(socket)).open(
        model="gemini/live", system="Ты Марина.", voice="Vindemiatrix", language="ru-RU",
        greeting="", max_seconds=300, turn_ends=True)                  # her clone's call
    call = Call(want=frames_of(FIRST))
    factory = FakeTempoFactory()
    bridge = asyncio.ensure_future(
        AudioBridge(call, session, max_seconds=5, speed=1.1, tempo=factory).run())

    # Her first turn: its end closes the tempo turn, so its tail is heard at once (before,
    # it stayed in the tempo until something else came).
    socket.push(FIRST, json.dumps({"type": "transcript", "role": "assistant", "text": "Алло!"}),
                json.dumps({"type": "turn_complete"}))
    await asyncio.wait_for(call.enough.wait(), 2)
    [tempo] = factory.made
    assert tempo.log == ["feed", "flush"]
    was_reset = asyncio.Event()
    reset = tempo.reset

    async def reset_and_say() -> None:
        await reset()
        was_reset.set()
    tempo.reset = reset_and_say                             # type: ignore[method-assign]

    # He talks over her second turn: nothing of it plays.
    socket.push(json.dumps({"type": "transcript", "role": "user", "text": "Привет"}),
                TALKED_OVER, json.dumps({"type": "interrupted"}))
    await asyncio.wait_for(was_reset.wait(), 2)

    # Her answer, its end, then the model's end: her last words play in full.
    socket.push(THIRD, json.dumps({"type": "turn_complete"}), json.dumps(DONE))
    outcome = await asyncio.wait_for(bridge, 5)
    await session.finish()

    assert outcome.reason == MODEL_DONE
    assert tempo.log == ["feed", "flush", "feed", "reset", "feed", "flush", "flush", "reset"]
    assert outcome.frames_out == frames_of(FIRST) + frames_of(THIRD)
    assert [(line["who"], line["text"]) for line in outcome.transcript] == [
        ("persona", "Алло!"), ("client", "Привет")]


async def an_ordinary_call(frames_script: list) -> tuple[object, list[str], list[bytes]]:
    """An ordinary call (no `turn_ends`); the script is pushed in two halves, like a line."""
    socket = FakeSocket()
    session = await open_session(Connector(socket))
    call = Call(want=frames_of(FIRST))
    factory = FakeTempoFactory()
    bridge = asyncio.ensure_future(
        AudioBridge(call, session, max_seconds=5, speed=1.1, tempo=factory).run())
    first, rest = frames_script
    socket.push(*first)
    await asyncio.sleep(0.1)
    socket.push(*rest)
    outcome = await asyncio.wait_for(bridge, 5)
    await session.finish()
    return outcome, factory.made[0].log, call.played


async def test_an_ordinary_call_is_byte_for_byte_what_it_was_without_turn_complete() -> None:
    """Dot #9631: with `turn_ends` off, the same call with and without the Broker's
    turn_complete frames plays the same bytes, the same tempo turns, the same transcript."""
    said = json.dumps({"type": "transcript", "role": "assistant", "text": "Алло!"})
    end = json.dumps({"type": "turn_complete"})
    with_ends = ([FIRST, said, end], [THIRD, end, json.dumps(DONE)])
    without = ([FIRST, said], [THIRD, json.dumps(DONE)])
    a, b = await an_ordinary_call(with_ends), await an_ordinary_call(without)
    assert a[1] == b[1] == ["feed", "feed", "flush", "reset"]     # no flush at a turn end
    assert a[2] == b[2]                                             # the very same bytes
    assert a[0].frames_out == b[0].frames_out
    assert a[0].transcript == b[0].transcript
