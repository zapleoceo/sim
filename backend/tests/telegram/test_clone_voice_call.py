"""Her cloned voice in a whole call, end to end without a paid call (Dot, 13.12): a
synthetic Broker (the real live adapter over a fake socket), the real CloneVoiceSession and
AudioBridge, a fake call, and a fake text model and TTS that count every (would-be paid)
request.

- She finishes her clone reply, then he hangs up: every part of it is heard, one reply and
  one TTS request.
- He talks over her clone in the middle of the reply, then hangs up: the rest is never
  synthesized or played, no second paid request, the call ends cleanly.
- The text model fails before her clone's first sound: the live voice (Achird) answers at
  once, no TTS request at all."""
from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Sequence
from typing import Any

from sim.ports import PortError
from sim.services.context.render import spoken
from sim.telegram.calls.bridge import HUNG_UP, AudioBridge
from sim.telegram.calls.clone_voice import INTERRUPTED_REPLY, CloneGate, CloneVoiceSession
from sim.telegram.calls.pcm import frame_bytes
from sim.telegram.calls.service import with_fallback
from tests.adapters.test_broker_live import Connector, FakeSocket
from tests.adapters.test_broker_live import live as broker_live
from tests.fakes.telegram import FakeIncomingCall

CLONE = "voice_pj4pw8ivyagl"
LIVE_AUDIO = b"\x01\x00" * 2400                  # 0.1 s of the live model at 24 kHz
PART = b"\x02\x00" * 2400                        # 0.1 s of her clone
REPLY = "Привет! Да вот, завтракаю."


def frames_of(pcm_24k: bytes) -> int:
    return len(pcm_24k) * 2 // frame_bytes(48_000)


class Call(FakeIncomingCall):
    """A call that says when `want` frames of hers were played; he hangs up on `hang_up`."""

    def __init__(self, want: int) -> None:
        super().__init__(hang_up=asyncio.Event())
        self.want = want
        self.enough = asyncio.Event()

    async def play(self, pcm: bytes) -> None:
        await super().play(pcm)
        if len(self.played) >= self.want:
            self.enough.set()


class Replier:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.asked = 0

    async def reply(self, *, system: str, turns: Sequence[tuple[str, str]], model: str,
                    max_tokens: int = 200) -> str:
        self.asked += 1
        if self.error is not None:
            raise self.error
        return REPLY


class Speech:
    """Yields `parts`; with `hold`, waits before every part after the first."""

    def __init__(self, parts: int, hold: asyncio.Event | None = None) -> None:
        self.parts, self.hold = parts, hold
        self.asked = 0
        self.yielded = 0
        self.stopped = False

    async def stream(self, *, text: str, voice: str, model: str,
                     key_tier: str = "auto") -> AsyncIterator[bytes]:
        self.asked += 1
        try:
            for i in range(self.parts):
                if i and self.hold is not None:
                    await self.hold.wait()
                self.yielded += 1
                yield PART
        except (asyncio.CancelledError, GeneratorExit):
            self.stopped = True
            raise


async def a_call(
    speech: Speech, replier: Replier, want: int,
) -> tuple[Any, Call, FakeSocket, CloneVoiceSession]:
    socket = FakeSocket()
    live_session = await broker_live(Connector(socket)).open(        # as a clone call opens it
        model="gemini/live", system="Ты Дима.", voice="Achird", language="ru-RU",
        greeting="", max_seconds=300, turn_ends=True)
    session = CloneVoiceSession(live_session, speech, replier, voice=CLONE, system="Ты Дима.",
                                gate=CloneGate())
    call = Call(want)
    bridge = asyncio.ensure_future(AudioBridge(call, session, max_seconds=10).run())
    return bridge, call, socket, session


def her_live_turn(socket: FakeSocket) -> None:
    """He asked; the live model starts answering in its own voice."""
    socket.push(json.dumps({"type": "transcript", "role": "user", "text": "Привет, как дела?"}),
                LIVE_AUDIO,
                json.dumps({"type": "transcript", "role": "assistant", "text": "живой текст"}))


async def test_her_whole_clone_reply_is_heard_before_he_hangs_up() -> None:
    speech, replier = Speech(parts=3), Replier()
    bridge, call, socket, session = await a_call(speech, replier, want=3 * frames_of(PART))
    her_live_turn(socket)
    socket.push(json.dumps({"type": "turn_complete"}))
    await asyncio.wait_for(call.enough.wait(), 3)
    call.hang_up.set()
    outcome = await asyncio.wait_for(bridge, 3)
    await socket.close()

    assert outcome.reason == HUNG_UP
    assert session.dialogue.turns()[-1] == ("model", REPLY)
    assert outcome.frames_out == 3 * frames_of(PART)            # every part, no live audio
    assert (replier.asked, speech.asked) == (1, 1)
    assert [(line["who"], line["text"]) for line in outcome.transcript] == [
        ("client", "Привет, как дела?"), ("persona", REPLY)]


async def test_he_talks_over_her_clone_then_hangs_up_and_nothing_more_is_paid() -> None:
    hold = asyncio.Event()                                      # the rest is never released
    speech, replier = Speech(parts=5, hold=hold), Replier()
    bridge, call, socket, session = await a_call(speech, replier, want=frames_of(PART))
    her_live_turn(socket)
    await asyncio.wait_for(call.enough.wait(), 3)               # her first words are heard
    socket.push(json.dumps({"type": "interrupted"}),
                json.dumps({"type": "transcript", "role": "user", "text": "Подожди"}))
    await asyncio.sleep(0.05)
    call.hang_up.set()
    outcome = await asyncio.wait_for(bridge, 3)
    await socket.close()

    assert outcome.reason == HUNG_UP
    assert speech.stopped and speech.yielded == 1               # the rest never synthesized
    assert outcome.frames_out == frames_of(PART)                # and never played
    assert (replier.asked, speech.asked) == (1, 1)              # no second paid request
    assert [(line["who"], line["text"]) for line in outcome.transcript] == [
        ("client", "Привет, как дела?"), ("persona", INTERRUPTED_REPLY),
        ("client", "Подожди")]
    assert all(text != REPLY for _, text in session.dialogue.turns())
    assert all(line["who"] == "client" for line in spoken(outcome.transcript))


async def test_hangup_while_synthesized_audio_is_still_queued() -> None:
    speech, replier = Speech(parts=5), Replier()
    bridge, call, socket, session = await a_call(speech, replier, want=frames_of(PART))
    her_live_turn(socket)
    socket.push(json.dumps({"type": "turn_complete"}))
    await asyncio.wait_for(call.enough.wait(), 3)
    call.hang_up.set()
    outcome = await asyncio.wait_for(bridge, 3)
    await socket.close()
    assert speech.yielded == 5 and 0 < outcome.frames_out < 5 * frames_of(PART)
    assert outcome.transcript[-1]["interrupted"] is True
    assert session.dialogue.turns()[-1] == ("model", INTERRUPTED_REPLY)
    assert all(line["who"] == "client" for line in spoken(outcome.transcript))


async def test_a_late_tts_failure_does_not_publish_unspoken_words() -> None:
    class BrokenSpeech(Speech):
        async def stream(self, **kwargs: Any) -> AsyncIterator[bytes]:
            yield PART
            raise PortError("stream ended unexpectedly")

    bridge, call, socket, session = await a_call(BrokenSpeech(1), Replier(), want=frames_of(PART))
    her_live_turn(socket)
    socket.push(json.dumps({"type": "turn_complete"}))
    await asyncio.wait_for(call.enough.wait(), 3)
    call.hang_up.set()
    outcome = await asyncio.wait_for(bridge, 3)
    await socket.close()
    assert outcome.transcript[-1]["text"] == INTERRUPTED_REPLY
    assert session.dialogue.turns()[-1] == ("model", INTERRUPTED_REPLY)
    interrupted = [outcome.transcript[-1]]
    summary = {"transcript": [{"role": "assistant", "text": REPLY}]}
    assert with_fallback(interrupted, summary) == interrupted
    assert spoken(interrupted) == []


async def test_a_failed_reply_and_the_live_voice_answers_at_once_with_no_tts() -> None:
    speech = Speech(parts=3)
    replier = Replier(error=PortError("voice reply: HTTP 502: voice reply failed: "
                                      "provider_error"))
    bridge, call, socket, _ = await a_call(speech, replier, want=frames_of(LIVE_AUDIO))
    her_live_turn(socket)
    socket.push(json.dumps({"type": "turn_complete"}))
    await asyncio.wait_for(call.enough.wait(), 3)
    call.hang_up.set()
    outcome = await asyncio.wait_for(bridge, 3)
    await socket.close()

    assert outcome.frames_out == frames_of(LIVE_AUDIO)          # the live voice, in full
    assert (replier.asked, speech.asked) == (1, 0)              # no TTS request at all
    assert [(line["who"], line["text"]) for line in outcome.transcript] == [
        ("client", "Привет, как дела?"), ("persona", "живой текст")]
