"""A call WITHOUT her clone, end to end from the Broker's frames (Dot #8934): the live
model's `turn_complete` now reaches the bridge (docs/broker.md; the adapter used to drop
it). Two turns, the tempo tail, an interruption and a normal end — none of her words the
caller should hear is lost, nothing he talked over is played. Fake socket, fake call, fake
tempo: no Broker, no Telegram, no ffmpeg."""
from __future__ import annotations

import asyncio
import json

from sim.telegram.calls.bridge import MODEL_DONE, AudioBridge
from sim.telegram.calls.pcm import frame_bytes
from tests.adapters.test_broker_live import DONE, Connector, FakeSocket, open_session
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
    session = await open_session(Connector(socket))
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
