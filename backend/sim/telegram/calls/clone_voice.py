"""Her cloned voice in a call (`persona.call_clone_voice`, docs/calls.md «Клон в звонке»).

Gemini Live speaks a cloned voice only on paid tier 3, so in a call with the switch on the
live model keeps listening and deciding when she answers, while the WORDS of her answer
come from a fast text model (`VoiceReplyPort`, the Broker's `/v1/voice/reply`) and are
spoken by streaming TTS with the clone (`SpeechStreamPort`, `/v1/speech/stream`). The
audio bridge sees an ordinary live session: `CloneVoiceSession` wraps it.

A turn of hers (the live model starts to answer):
- The live model's own audio and words of the turn are HELD, not played.
- The text model writes her reply from the call's system and the dialogue so far (what
  was really said, the memory she looked up); the whole reply goes to TTS in one request
  (Google allows 100 TTS requests a day per model on tier 1: one per reply).
- Her clone starts speaking within `CLONE_DEADLINE_S`: the held live audio is dropped,
  the clone's audio and words go out, the live model's turn end waits for her last words.
- Anything else BEFORE her clone's first sound — a failure, a refused quota (429 / no key
  for the TTS model), a late reply — and the held live audio plays at once: she answers in
  the live voice, a moment later, with no error and no silence for the caller. After her
  clone's first sound the held live audio is gone: a later failure cuts her reply short.
  A refused quota closes the clone (`CloneGate`) for a while, so the next turns go
  straight to the live voice.
- Calls use only `CALL_TTS_MODEL` (flash-lite-tts); her voice notes use flash-tts, so a
  call never spends the voice notes' daily quota.
- The caller talks over her: the live model's `interrupted` stops the reply, the clone and
  the held audio. The clone runs a moment behind the live model, so his words
  (`transcript_in`) after the live turn ended, while her reply is still being made or her
  clone audio still plays, stop her too.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

from sim.ports import LiveEvent, LiveSession, SpeechStreamPort, VoiceReplyPort

log = logging.getLogger(__name__)

CALL_REPLY_MODEL = "gemini/gemini-3.5-flash-lite"   # her chat's model family, answers in ~0.5 s
CALL_TTS_MODEL = "gemini/gemini-3.8-flash-lite-tts"  # first audio ~0.4 s; not the notes' model
CLONE_DEADLINE_S = 2.2      # her clone starts speaking by then, or the live voice does
VIDEO_QUIET_S = 0.4        # local playout boundary, not a provider transcript-done event
RATE_BLOCK_S = 60.0         # a per-minute limit: the live voice for a minute
QUOTA_BLOCK_S = 1800.0      # the day's quota or a spent budget: the live voice for half an hour
REPLY_MAX_TOKENS = 200
MAX_TURNS = 40
MAX_TURN_CHARS = 2000      # the Broker's /v1/voice/reply takes at most this per turn
MEMORY_CHARS = 1500
PCM_BYTES_PER_S = 24_000 * 2
REPLY_RULE = (
    "\n\n# КАК ТЫ ГОВОРИШЬ СЕЙЧАС\nЭто телефонный разговор: твой ответ сразу звучит вслух. "
    "Одна-три короткие живые фразы, без списков, разметки, ремарок и эмодзи — только то, что "
    "произносишь.")
CALL_START = "(Звонок соединился, разговор только начинается.)"
MEMORY_PREFIX = "[найдено в твоей памяти] "

INTERRUPTED_REPLY = "[реплика прервана]"
IDLE, PENDING, CLONE, LIVE = "idle", "pending", "clone", "live"


class CloneGate:
    """Closed for a while after Google refused a quota; shared by the calls of a process."""

    def __init__(self, monotonic: Callable[[], float] = time.monotonic) -> None:
        self.mono = monotonic
        self.until = 0.0

    def is_open(self) -> bool:
        return self.mono() >= self.until

    def close_for(self, seconds: float) -> None:
        if seconds > 0:
            self.until = max(self.until, self.mono() + seconds)


SHARED_GATE = CloneGate()


def block_seconds(exc: BaseException) -> float:
    """How long the clone stays closed after this failure: the day's quota (the Broker has
    no key for the model now, 503) or a spent budget for long, a per-minute limit for a
    minute, anything else not at all."""
    status = getattr(exc, "status", None)
    text = str(exc)
    if status == 503 or "budget" in text:
        return QUOTA_BLOCK_S
    if status == 429 or "rate_limited" in text:
        return RATE_BLOCK_S
    return 0.0


@dataclass
class Dialogue:
    """What was really said in the call, as (user | model, text) for the text model."""

    lines: list[list[str]] = field(default_factory=list)

    def add(self, role: str, text: str) -> None:
        if not text.strip():
            return
        if (self.lines and self.lines[-1][0] == role
                and self.lines[-1][1] != INTERRUPTED_REPLY):
            self.lines[-1][1] += text
        else:
            self.lines.append([role, text])

    def turns(self) -> list[tuple[str, str]]:
        """The last `MAX_TURNS` turns, each cut to its last `MAX_TURN_CHARS` (the newest
        words of a long one; the Broker refuses a longer turn)."""
        out = [(role, " ".join(text.split())[-MAX_TURN_CHARS:])
               for role, text in self.lines][-MAX_TURNS:]
        if not out or out[0][0] != "user":
            out.insert(0, ("user", CALL_START))
        return out


@dataclass
class CloneReply:
    """The generated text stays provisional until the bridge plays the final frame."""

    text: str
    dialogue_line: list[str]
    synthesized: bool = False

    def played(self) -> None:
        if self.synthesized:
            self.dialogue_line[1] = self.text


class CloneVoiceSession:
    """A `LiveSession` whose replies are spoken by her clone (see the module docstring)."""

    def __init__(self, session: LiveSession, speech: SpeechStreamPort,
                 replier: VoiceReplyPort, *, voice: str, system: str,
                 gate: CloneGate | None = None, use_live_words: bool = False,
                 monotonic: Callable[[], float] = time.monotonic) -> None:
        self.session = session
        self.speech = speech
        self.replier = replier
        self.use_live_words = use_live_words
        self.words_ready = asyncio.Event()
        self.quiet_timer: asyncio.TimerHandle | None = None
        self.voice = voice
        self.system = system + REPLY_RULE
        self.gate = gate or SHARED_GATE
        self.mono = monotonic
        self.dialogue = Dialogue()
        self.out: asyncio.Queue[LiveEvent | None] = asyncio.Queue()
        self.state = IDLE
        self.held: list[LiveEvent] = []        # the live model's audio and words of the turn
        self.live_turn_over = False
        self.clone_done = False
        self.clone_task: asyncio.Task[None] | None = None
        self.audio_until = 0.0                 # when the clone audio given out ends playing

    # --- the LiveSession the bridge talks to ---------------------------------------------

    async def send_audio(self, pcm16k: bytes) -> None:
        await self.session.send_audio(pcm16k)

    async def send_text(self, text: str) -> None:
        self.dialogue.add("user", text)
        await self.session.send_text(text)

    async def send_tool_result(self, call_id: str, result: str) -> None:
        self.dialogue.add("user", "\n" + MEMORY_PREFIX + result[:MEMORY_CHARS] + "\n")
        await self.session.send_tool_result(call_id, result)

    async def finish(self) -> dict[str, Any]:
        return await self.session.finish()

    async def events(self) -> AsyncIterator[LiveEvent]:
        reader = asyncio.ensure_future(self._read())
        try:
            while (event := await self.out.get()) is not None:
                yield event
        finally:
            await self._stop_clone()
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)

    # --- the live model's events ---------------------------------------------------------

    async def _read(self) -> None:
        try:
            async for event in self.session.events():
                await self._on(event)
                if event.kind in ("done", "error"):
                    return
            if self.use_live_words and self.quiet_timer is not None:
                self._end_output()
            await self._clone_finished()       # the live model is done: her last words first
        finally:
            self._cancel_quiet()
            self.out.put_nowait(None)

    def _cancel_quiet(self) -> None:
        if self.quiet_timer is not None:
            self.quiet_timer.cancel()
            self.quiet_timer = None

    def _end_output(self) -> None:
        self._cancel_quiet()
        self.live_turn_over = True
        self.words_ready.set()
        if self.state in (PENDING, CLONE):
            self._maybe_end_clone_turn()
        elif self.state != IDLE or not self.use_live_words:
            self.state = IDLE
            self._emit(LiveEvent("turn_complete"))

    async def _on(self, event: LiveEvent) -> None:
        kind = event.kind
        if kind in ("audio", "transcript_out"):
            if self.use_live_words:
                self._cancel_quiet()
                if self.live_turn_over and self.state == PENDING:
                    # Late fragment before synthesis started playing: keep the entire
                    # original track instead of speaking a truncated transcript.
                    held = self.held
                    await self._stop_clone()
                    self.live_turn_over = False
                    self.held = held
                    self._live_answers()
                elif self.live_turn_over and self.state == CLONE:
                    # A provider pause is not a user interruption. Keep the next
                    # chunk behind the current synthesis without blocking input.
                    self.held.append(event)
                    self.quiet_timer = asyncio.get_running_loop().call_later(
                        VIDEO_QUIET_S, self._end_output)
                    return
                self.quiet_timer = asyncio.get_running_loop().call_later(
                    VIDEO_QUIET_S, self._end_output)
            if self.state == IDLE:
                self._begin_turn()
            if self.state in (PENDING, CLONE):
                if self.state == PENDING:
                    self.held.append(event)      # played only if her clone does not speak
                return
            if kind == "transcript_out":
                self.dialogue.add("model", event.text)
            self._emit(event)
            return
        if kind == "turn_complete":
            self._end_output()
            return
        if kind == "interrupted":
            await self._stop_clone()
            self._emit(event)
            return
        if kind == "transcript_in":
            if self._clone_still_heard() or (self.use_live_words and self.state != IDLE):
                await self._stop_clone()
                self._emit(LiveEvent("interrupted"))   # he talks over her trailing words
            self.dialogue.add("user", event.text)
            self._emit(event)
            return
        if kind == "done":
            if self.use_live_words and self.quiet_timer is not None:
                self._end_output()
            await self._clone_finished()       # her last words, then the end
        elif kind == "error":
            await self._stop_clone()
        self._emit(event)

    def _emit(self, event: LiveEvent) -> None:
        if self.use_live_words and event.kind == "audio" and self.state != CLONE:
            duration = len(event.audio) / PCM_BYTES_PER_S
            self.audio_until = max(self.mono(), self.audio_until) + duration
        self.out.put_nowait(event)

    def _clone_still_heard(self) -> bool:
        """His words stop her when the live model has ended its turn (so it will not say
        `interrupted` itself) and her reply is still being made or played."""
        if self.state in (PENDING, CLONE):
            return self.live_turn_over
        return self.state == IDLE and self.mono() < self.audio_until

    # --- one turn of hers ----------------------------------------------------------------

    def _begin_turn(self) -> None:
        self.words_ready.clear()
        self.live_turn_over = False
        self.clone_done = False
        self.held = []
        if not self.gate.is_open():
            self.state = LIVE
            return
        self.state = PENDING
        self.clone_task = asyncio.ensure_future(self._clone_turn())

    async def _words(self) -> str:
        if not self.use_live_words:
            return await self.replier.reply(
                system=self.system, turns=self.dialogue.turns(),
                model=CALL_REPLY_MODEL, max_tokens=REPLY_MAX_TOKENS)
        # The camera belongs to Live. Never reconstruct its answer from audio history.
        await self.words_ready.wait()
        return "".join(e.text for e in self.held if e.kind == "transcript_out").strip()

    async def _clone_turn(self) -> None:
        stream: AsyncIterator[bytes] | None = None
        try:
            try:
                async with asyncio.timeout(CLONE_DEADLINE_S):
                    text = await self._words()
                    if not text:
                        self._live_answers()
                        return
                    stream = aiter(self.speech.stream(text=text, voice=self.voice,
                                                      model=CALL_TTS_MODEL))
                    first = await anext(stream)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # every failure: the live voice answers
                if not self.use_live_words or self.words_ready.is_set():
                    self.gate.close_for(block_seconds(exc))
                log.info("call clone voice: the live voice answers (%s)", type(exc).__name__)
                self._live_answers()
                return
            self.state = CLONE
            self.held = []
            # TTS gives us no word timings. Preserve the turn's place without claiming
            # the caller heard a promise from the end of a reply that may be cut short.
            reply = CloneReply(text, ["model", INTERRUPTED_REPLY])
            self.dialogue.lines.append(reply.dialogue_line)
            self._emit(LiveEvent("transcript_out", text=text, data={"clone_reply": reply}))
            self._audio(first)
            async for part in stream:
                self._audio(part)
            reply.synthesized = True
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # her reply is cut, the call goes on
            log.warning("call clone voice: the reply was cut (%s)", type(exc).__name__)
        finally:
            if stream is not None and hasattr(stream, "aclose"):
                with contextlib.suppress(Exception):
                    await stream.aclose()
            self.clone_done = True
            if self.state == CLONE:
                self._maybe_end_clone_turn()

    def _audio(self, part: bytes) -> None:
        now = self.mono()
        self.audio_until = max(now, self.audio_until) + len(part) / PCM_BYTES_PER_S
        self._emit(LiveEvent("audio", audio=part))

    def _live_answers(self) -> None:
        """The held live audio and words go out at once; the rest of the turn passes."""
        self.state = LIVE
        for event in self.held:
            if event.kind == "transcript_out":
                self.dialogue.add("model", event.text)
            self._emit(event)
        self.held = []
        if self.live_turn_over:
            self.state = IDLE
            self._emit(LiveEvent("turn_complete"))

    def _maybe_end_clone_turn(self) -> None:
        if self.state == CLONE and self.clone_done and self.live_turn_over:
            self.state = IDLE
            self._emit(LiveEvent("turn_complete"))
            if self.use_live_words and self.held:
                queued = self.held
                self._begin_turn()
                self.held = queued
                if self.state == LIVE:
                    self._live_answers()
                if self.quiet_timer is None:
                    self._end_output()

    async def _clone_finished(self) -> None:
        while (task := self.clone_task) is not None and not task.done():
            with contextlib.suppress(Exception):
                await asyncio.shield(task)

    async def _stop_clone(self) -> None:
        """Nothing she has not said yet is said: the reply, the clone, the held audio."""
        self._cancel_quiet()
        task, self.clone_task = self.clone_task, None
        self.state = IDLE
        self.held = []
        self.audio_until = 0.0
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
