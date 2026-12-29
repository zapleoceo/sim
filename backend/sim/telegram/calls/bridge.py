"""The conversation of an answered call: caller audio up to the live model, model speech down
to the call, and the transcript.

Three tasks carry it: `uplink` (caller -> model, resampled to 16 kHz, 40 ms chunks), `downlink`
(model events -> outgoing buffer + transcript) and `pacer` (buffer -> the call, one 10 ms frame
at a time at real speed). The conversation ends when any of them stops: the caller hung up
(uplink), the model finished or failed (downlink), or `max_seconds` passed. After a clean model
finish her last buffered words still play (at most `DRAIN_LIMIT_S`).

With a `Tempo` (persona.call_speed and the phone sound, persona.call_phone_sound,
sim/telegram/calls/tempo.py) her audio goes through it
instead of the plain resampling: fed per model turn, flushed at the turn end, dropped when the
caller interrupts her.

With a `CallRecorder` (persona.call_recording, sim/telegram/calls/recording.py) every frame of
the caller and every frame of hers that reached the call is recorded at the time it was heard.

With a `nudge` (sim/telegram/calls/opening.py) a fourth task keeps the «алло» handshake: until
the caller speaks, a quiet line gets one more short «Алло, слышно?» from her."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from sim.ports import LiveSession
from sim.telegram.calls.backend import CallAudio
from sim.telegram.calls.clone_voice import INTERRUPTED_REPLY, CloneReply
from sim.telegram.calls.opening import OPENING_SILENCE_S, OPENING_TICK_S, Opening
from sim.telegram.calls.pcm import FRAME_MS, PcmBuffer, frame_bytes, resample
from sim.telegram.calls.recall import MEMORY, CallRecall
from sim.telegram.calls.recording import CallRecorder
from sim.telegram.calls.tempo import Tempo, TempoFactory

log = logging.getLogger(__name__)

LIVE_IN_HZ = 16_000              # to the live model
VIDEO_LIVE_IN_HZ = 24_000        # GPT-Live with camera
LIVE_OUT_HZ = 24_000             # from the live model
UPLINK_MS = 40
DRAIN_LIMIT_S = 10.0
MAX_LAG_S = 0.1                  # a pacer later than this restarts its schedule, no burst

CLIENT = "client"
PERSONA = "persona"
SPEAKER_OF = {"transcript_in": CLIENT, "transcript_out": PERSONA}

# End reasons (Call.error is filled for the failing ones).
HUNG_UP = "hung_up"
MODEL_DONE = "model_done"
MODEL_ERROR = "model_error"
TIME_LIMIT = "time_limit"
BRIDGE_ERROR = "bridge_error"
CAMERA_READY = "camera_ready"


@dataclass
class Transcript:
    """[{who, text, t}] — consecutive fragments of one speaker are joined into one line (the
    live model sends speech recognition in pieces as it hears it)."""

    lines: list[dict[str, Any]] = field(default_factory=list)

    def add(self, who: str, text: str, t: float) -> None:
        if not text.strip():
            return
        if (self.lines and self.lines[-1]["who"] == who
                and not self.lines[-1].get("interrupted")):
            last = self.lines[-1]["text"]
            glue = " " if last[-1:] in (".", "!", "?", "…") and text[:1].isalnum() else ""
            self.lines[-1]["text"] = last + glue + text
            return
        self.lines.append({"who": who, "text": text, "t": round(max(0.0, t), 1)})

    def note(self, who: str, text: str, t: float) -> None:
        """A line of its own, never joined to the one before (a memory look-up)."""
        self.lines.append({"who": who, "text": text, "t": round(max(0.0, t), 1)})

    def result(self) -> list[dict[str, Any]]:
        return [{**line, "text": " ".join(line["text"].split())} for line in self.lines
                if line["text"].strip()]


@dataclass
class Outcome:
    reason: str
    error: str | None
    transcript: list[dict[str, Any]]
    frames_out: int = 0
    pcm_in_chunks: int = 0
    pcm_out_chunks: int = 0


class AudioBridge:
    def __init__(
        self, call: CallAudio, session: LiveSession, *, max_seconds: float,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        speed: float = 1.0, phone: bool = False, tempo: TempoFactory | None = None,
        recorder: CallRecorder | None = None, nudge: str = "", she_starts: bool = False,
        silence_s: float = OPENING_SILENCE_S, recall: CallRecall | None = None,
        input_rate: int = LIVE_IN_HZ, camera: Callable[[], Awaitable[None]] | None = None,
        call_started: float | None = None,
    ) -> None:
        self.call = call
        self.session = session
        self.max_seconds = max_seconds
        self.sleep = sleep
        self.mono = monotonic
        self.out = PcmBuffer(frame_bytes(call.rate_hz))
        self.transcript = Transcript()
        self.started = monotonic() if call_started is None else call_started
        self.model_error: str | None = None
        self.frames_out = 0
        self.pcm_in_chunks = 0
        self.pcm_out_chunks = 0
        # Includes a frame currently inside call.play(). frames_out counts completed plays.
        self._started_frames = 0
        self._draft: tuple[int, CloneReply, dict[str, Any]] | None = None
        self._pending: deque[tuple[int, CloneReply, dict[str, Any]]] = deque()
        self.recorder = recorder
        self.recall = recall
        self.input_rate = input_rate
        self.camera = camera
        if recall is not None:
            recall.bind(session.send_tool_result,
                        lambda text: self.transcript.note(MEMORY, text, self.elapsed()))
        self.tempo: Tempo | None = (
            tempo(speed, LIVE_OUT_HZ, call.rate_hz, self.out.push, phone=phone) if tempo
            else None)
        # The «алло» handshake (sim/telegram/calls/opening.py): `she_starts` = the greeting
        # was sent, so her first words are on the way.
        self.opening = Opening(nudge=nudge, started=self.started, her_turn=she_starts,
                               silence_s=silence_s)

    async def run(self, camera_ready: asyncio.Event | None = None, *,
                  can_switch: Callable[[], bool] | None = None) -> Outcome:
        tasks = {
            "uplink": asyncio.ensure_future(self.uplink()),
            "downlink": asyncio.ensure_future(self.downlink()),
            "pacer": asyncio.ensure_future(self.pace()),
        }
        # Not in `tasks`: the watch ends when the opening is over, and that must not end the call.
        watch = asyncio.ensure_future(self.watch_opening())
        video = asyncio.ensure_future(self.camera()) if self.camera is not None else None
        if video is not None:
            tasks["camera"] = video
        if camera_ready is not None:
            tasks[CAMERA_READY] = asyncio.create_task(camera_ready.wait())
        reason, error = TIME_LIMIT, None
        try:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + self.max_seconds
            while True:
                done, _ = await asyncio.wait(tasks.values(), timeout=max(0, deadline - loop.time()),
                                             return_when=asyncio.FIRST_COMPLETED)
                handoff = tasks.get(CAMERA_READY)
                if handoff not in done or can_switch is None or can_switch():
                    break
                done.discard(tasks.pop(CAMERA_READY))
                if done:
                    break
            failed = [t for t in done if not t.cancelled() and t.exception() is not None]
            if failed:
                exc = failed[0].exception()
                reason, error = BRIDGE_ERROR, f"{type(exc).__name__}: {str(exc)[:300]}"
            elif tasks.get(CAMERA_READY) in done and tasks["uplink"] not in done:
                reason = CAMERA_READY
            elif tasks["downlink"] in done:
                reason = MODEL_ERROR if self.model_error else MODEL_DONE
                error = self.model_error
                if not self.model_error:
                    if self.tempo is not None:
                        await self.tempo.flush()
                    await self.drain()           # her last words before hanging up
            elif tasks["uplink"] in done:
                reason = HUNG_UP
        finally:
            for task in (*tasks.values(), watch):
                task.cancel()
            await asyncio.gather(*tasks.values(), watch, return_exceptions=True)
            if self.recall is not None:
                await self.recall.close()
            if self.tempo is not None:
                await self.tempo.reset()
        return Outcome(reason, error, self.transcript.result(), self.frames_out,
                       self.pcm_in_chunks, self.pcm_out_chunks)

    def elapsed(self) -> float:
        return self.mono() - self.started

    async def uplink(self) -> None:
        chunk = frame_bytes(self.input_rate, UPLINK_MS)
        pending = bytearray()
        async for frame in self.call.frames():
            if self.recorder is not None:
                self.recorder.client(frame, self.call.rate_hz, self.elapsed())
            pending.extend(resample(frame, self.call.rate_hz, self.input_rate))
            if len(pending) >= chunk:
                await self.session.send_audio(bytes(pending))
                self.pcm_in_chunks += 1
                pending.clear()

    async def watch_opening(self) -> None:
        """Until the caller speaks: after `silence_s` of a quiet line, one more short «алло»
        from her (at most `OPENING_NUDGES`). A failed nudge only ends the watch."""
        while self.opening.active:
            await self.sleep(OPENING_TICK_S)
            playing = len(self.out) >= self.out.frame_size
            if self.opening.due(self.mono(), playing=playing):
                self.opening.sent(self.mono())
                try:
                    await self.session.send_text(self.opening.nudge)
                except Exception as exc:     # the call goes on without the nudge
                    log.warning("call opening: nudge not sent (%s)", type(exc).__name__)
                    return

    def _output_end(self) -> int:
        return self._started_frames + len(self.out) // self.out.frame_size

    def _finish_draft(self) -> None:
        if self._draft is None:
            return
        start, reply, line = self._draft
        self._draft = None
        end = self._output_end()
        if reply.synthesized and end > start:
            self._pending.append((end, reply, line))
            self._confirm_playback()

    def _confirm_playback(self) -> None:
        while self._pending and self._pending[0][0] <= self.frames_out:
            _, reply, line = self._pending.popleft()
            reply.played()
            line["text"] = reply.text
            line.pop("interrupted", None)

    async def downlink(self) -> None:
        async for event in self.session.events():
            self.opening.event(event.kind, self.mono())
            if event.kind == "audio":
                self.pcm_out_chunks += 1
                if self.tempo is not None:
                    await self.tempo.feed(event.audio)
                else:
                    self.out.push(resample(event.audio, LIVE_OUT_HZ, self.call.rate_hz))
            elif event.kind == "transcript_out" and isinstance(
                    reply := event.data.get("clone_reply"), CloneReply):
                self.transcript.note(PERSONA, INTERRUPTED_REPLY, self.elapsed())
                line = self.transcript.lines[-1]
                line["interrupted"] = True
                self._draft = self._output_end(), reply, line
            elif event.kind in SPEAKER_OF:
                self.transcript.add(SPEAKER_OF[event.kind], event.text, self.elapsed())
            elif event.kind == "tool_call" and self.recall is not None:
                self.recall.asked(event.data)    # in its own task: her audio goes on
            elif event.kind == "tool_cancel" and self.recall is not None:
                self.recall.cancel(str(event.data.get("id") or ""))
            elif event.kind == "interrupted":
                if (interrupt := getattr(self.call, "interrupt_avatar", None)) is not None:
                    interrupt()
                self._draft = None
                self._pending.clear()
                if self.tempo is not None:
                    await self.tempo.reset()
                self.out.clear()                 # the caller talks: stop her mid-sentence
            elif event.kind == "turn_complete":
                if self.tempo is not None:
                    await self.tempo.flush()
                self.out.pad_to_frame()
                self._finish_draft()
            elif event.kind == "error":
                self.model_error = event.text or "live model error"
                return
            elif event.kind == "done":
                return

    async def pace(self) -> None:
        """One frame every 10 ms while she speaks. The schedule is absolute, so a late wake-up
        is made up by a shorter next sleep; after a stall longer than MAX_LAG_S it restarts
        instead of sending the missed frames in one burst."""
        step = FRAME_MS / 1000
        due = self.mono()
        while True:
            frame = self.out.pop_frame()
            now = self.mono()
            if frame is None:
                due = now + step
                await self.sleep(step)
                continue
            if now - due > MAX_LAG_S:
                due = now
            self._started_frames += 1
            await self.call.play(frame)
            if self.recorder is not None:
                self.recorder.persona(frame, self.call.rate_hz, self.elapsed())
            self.frames_out += 1
            self._confirm_playback()
            due += step
            await self.sleep(max(0.0, due - self.mono()))

    async def drain(self) -> None:
        deadline = self.mono() + DRAIN_LIMIT_S
        while (len(self.out) >= self.out.frame_size or self._started_frames > self.frames_out
               ) and self.mono() < deadline:
            await self.sleep(FRAME_MS / 1000)
