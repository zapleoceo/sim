"""Shared call lifecycle for both directions, from Live setup to the final transaction.

Calls wait for neither Telegram nor the Broker inside a database transaction. The call
row, its event and any planned contact are closed together before queueing follow-ups.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import partial
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from sim.config import Settings
from sim.db.models import Call, Chat, PlannedContact
from sim.db.session import transaction
from sim.domain.ai_gate import AiBlock
from sim.domain.enums import (
    CallDirection,
    CallStatus,
    ContactSource,
    ContactStatus,
    EventKind,
)
from sim.domain.initiative import NO_ANSWER_RESULTS, NO_ANSWER_TOPIC
from sim.events import append_event
from sim.ports import (
    ClockPort,
    LivePort,
    LiveSession,
    MediaStoragePort,
    MediaToolsPort,
    Peer,
    SpeechStreamPort,
    VideoLivePort,
    VoiceReplyPort,
)
from sim.services.context.render import spoken
from sim.services.initiative import PERSONA_ACTOR, finish_contact, write_first
from sim.services.recordings import RECORDING_MIME, RECORDING_PREFIX
from sim.services.turn_state import AFTER_CALL_KEY
from sim.telegram.calls.backend import CallAudio, CallGone
from sim.telegram.calls.bridge import LIVE_IN_HZ, VIDEO_LIVE_IN_HZ, AudioBridge, Outcome
from sim.telegram.calls.clone_voice import CloneGate, CloneVoiceSession
from sim.telegram.calls.recall import (
    MEMORY,
    RECALL_RULE,
    RECALL_TOOL,
    CallRecall,
    memory_log,
    memory_note,
)
from sim.telegram.calls.recording import CallRecorder
from sim.telegram.calls.tempo import TempoFactory, ffmpeg_tempo
from sim.telegram.calls.video import CameraCall, relay_camera

log = logging.getLogger(__name__)
# Facts from Vera for the owner's own call (docs/memory.md, «Звонок»): one look-up while the
# phone rings and, with `call_live_recall`, one for each `recall` of the model; each bounded by
# its own timeout (sim.services.memory.life.call_facts).
CallFacts = Callable[[Any], Awaitable[str]]

ACTORS = {CallDirection.IN: "client", CallDirection.OUT: PERSONA_ACTOR}   # who called
NO_ANSWER_TEXT_S = (60.0, 240.0)       # after a missed call of hers she texts within minutes
AFTER_CALL_TEXT_S = (15.0, 45.0)       # after a talk she does what she promised on it
OPEN_STATUSES = (CallStatus.RINGING, CallStatus.ACTIVE)


class ChatResolver(Protocol):
    async def resolve_chat(self, session: AsyncSession, channel_id: int, peer: Peer) -> Chat: ...


class CallContextSource(Protocol):
    async def for_call(self, session: AsyncSession, chat_id: int, *,
                       outgoing_topic: str | None = None) -> Any: ...


class CallTasks(Protocol):
    async def refresh_memory(self, chat_id: int) -> Any: ...

    async def phone_check(self, persona_id: int, delay_s: float = 0) -> Any: ...

    async def reply(self, chat_id: int, delay_s: float = 0) -> Any: ...


PERSONA_OFF_REASON = "persona AI is off (or the persona is archived)"
# A call's `error` for each reason of the AI gate (sim.domain.ai_gate).
GATE_REASONS = {
    AiBlock.NO_PERSONA: PERSONA_OFF_REASON,
    AiBlock.ARCHIVED: PERSONA_OFF_REASON,
    AiBlock.PERSONA_OFF: PERSONA_OFF_REASON,
    AiBlock.CLIENT_OFF: "AI is off for this client",
    AiBlock.CHAT_OFF: "AI is off in this chat",
    AiBlock.NEEDS_OPERATOR: "the chat waits for an operator",
}


def broker_transcript(summary: dict[str, Any]) -> list[dict[str, Any]]:
    """The Broker's own transcript ([{role, text}]) when the live events carried none."""
    lines = []
    for turn in summary.get("transcript") or []:
        if not isinstance(turn, dict) or not str(turn.get("text") or "").strip():
            continue
        who = "client" if turn.get("role") in ("user", "client") else "persona"
        lines.append({"who": who, "text": " ".join(str(turn["text"]).split()),
                      "t": float(turn.get("t") or 0.0)})
    return lines


def with_fallback(lines: list[dict[str, Any]], summary: dict[str, Any]) -> list[dict[str, Any]]:
    """The words heard in the call, or the Broker's own transcript when the live events carried
    none — the memory's journal lines are not words and stay either way (Dot #8693)."""
    # A cut-off clone reply must never be replaced by the live model's unheard words.
    if spoken(lines) or any(line.get("interrupted") for line in lines):
        return lines
    journal = [line for line in lines if line.get("who") == MEMORY]
    return sorted([*broker_transcript(summary), *journal], key=lambda line: line["t"])


@dataclass(frozen=True)
class Ring:
    call_id: int
    chat_id: int
    status: CallStatus                 # RINGING = may answer; DECLINED / FAILED = recorded
    context: Any = None                # CallContext when RINGING
    life_busy: bool = False            # not taken because of her life: she writes later
    persona_id: int | None = None
    check_at: datetime | None = None   # her phone check this call asked for (life_busy)
    rang_at: datetime | None = None
    contact_id: int | None = None      # her call: the planned contact it carries out
    topic: str = ""


class CallLifecycle:
    """The same facts, Live session, bridge and persistence for either direction."""

    def __init__(
        self, *, sessions: async_sessionmaker[AsyncSession], settings: Settings,
        clock: ClockPort, live: LivePort, inbox: ChatResolver, context: CallContextSource,
        tasks: CallTasks, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        uniform: Callable[[float, float], float] | None = None,
        tempo: TempoFactory | None = ffmpeg_tempo,
        tools: MediaToolsPort | None = None, storage: MediaStoragePort | None = None,
        memory: CallFacts | None = None, speech: SpeechStreamPort | None = None,
        replier: VoiceReplyPort | None = None, gate: CloneGate | None = None,
        video_live: VideoLivePort | None = None,
    ) -> None:
        self.sessions = sessions
        self.settings = settings
        self.clock = clock
        self.live = live
        self.inbox = inbox
        self.context = context
        self.tasks = tasks
        self.sleep = sleep
        self.mono = monotonic
        self.uniform = uniform or secrets.SystemRandom().uniform
        self.tempo = tempo
        self.tools = tools
        self.storage = storage
        self.memory = memory
        self.speech = speech              # her cloned voice in calls (CloneVoiceSession)
        self.replier = replier            # the words her clone speaks
        self.gate = gate                  # None: the process-wide CloneGate
        self.video_live = video_live

    async def connect(
        self, ring: Ring, call: CallAudio, facts: asyncio.Task[str] | None, *,
        on_live_failure: Callable[[], Awaitable[None]],
        answer: Callable[[], Awaitable[None]] | None = None,
    ) -> CallStatus:
        """Open Live before answering an incoming call, after pickup for outgoing calls."""
        ctx, notes = await self.with_facts(ring.context, facts)
        max_seconds = int(getattr(ctx, "max_seconds", 0) or self.settings.call_max_seconds)
        camera = None
        source = call if isinstance(call, CameraCall) and call.video_requested else None
        video_port = self.video_live if source is not None else None
        recall = None if video_port is not None else self.recall_for(ctx)
        try:
            if video_port is None or source is None:
                session = await self.open_live(ctx, max_seconds, recall)
            else:
                max_seconds = min(max_seconds, 120)
                video = await video_port.open_video(
                    system=ctx.system, language=ctx.language, max_seconds=max_seconds)
                session = video
                camera = partial(relay_camera, source.take_camera_frame, video)
        except Exception as exc:
            await on_live_failure()
            return await self.close(ring, CallStatus.FAILED, error=f"live: {short(exc)}")
        if answer is not None:
            try:
                await answer()
            except CallGone:
                await self.finish_live(session)
                return await self.close(ring, CallStatus.MISSED, error="the caller hung up first")
            except Exception as exc:
                await self.finish_live(session)
                return await self.close(ring, CallStatus.FAILED, error=f"answer: {short(exc)}")
        return await self.talk(ring, call, session, max_seconds, recall, notes,
                               system=str(getattr(ctx, "system", "") or ""), camera=camera)

    def recall_for(self, ctx: Any) -> CallRecall | None:
        """The `recall` tool, only for a call that may see his memory (`ctx.facts`)."""
        ask, memory = getattr(ctx, "facts", None), self.memory
        if ask is None or memory is None or not self.settings.call_live_recall:
            return None
        return CallRecall(lambda query: memory(replace(ask, query=query, spoken=True)))

    async def open_live(self, ctx: Any, max_seconds: int,
                        recall: CallRecall | None) -> LiveSession:
        extra: dict[str, Any] = {} if recall is None else {"tools": [RECALL_TOOL]}
        if self.clones(ctx):
            extra["turn_ends"] = True     # her clone needs the live model's turn ends
        return await self.live.open(
            model=ctx.model, system=ctx.system + (RECALL_RULE if recall else ""),
            voice=ctx.voice, language=ctx.language, greeting=ctx.greeting,
            max_seconds=max_seconds, key_tier=ctx.key_tier, **extra)

    def clones(self, ctx: Any) -> bool:
        """Her cloned voice speaks this call (docs/calls.md, «Клон в звонке»)."""
        return bool(getattr(ctx, "clone_voice", "") and self.speech is not None
                    and self.replier is not None)

    def look_up(self, ctx: Any) -> asyncio.Task[str] | None:
        """Facts from Vera for the owner's own call, looked up while the phone rings: the
        answer does not wait for them (docs/memory.md, «Звонок»)."""
        ask = getattr(ctx, "facts", None)
        if ask is None or self.memory is None or not ask.query.strip():
            return None
        return asyncio.create_task(self.memory(ask))

    async def with_facts(self, ctx: Any,
                         task: asyncio.Task[str] | None) -> tuple[Any, list[dict[str, Any]]]:
        """The call prompt with the facts found, or as it was: a look-up never fails a call.
        With the prompt, the transcript's line about the look-up (none outside his memory)."""
        ask = getattr(ctx, "facts", None)
        if ask is None or self.memory is None:
            return ctx, []
        pack, failed = "", ""
        if task is None:
            failed = "в переписке нет строк, искать не по чему"
        else:
            try:
                pack = await task
            except Exception as exc:
                failed = f"ошибка {type(exc).__name__}"
        log.info("call facts: %s", memory_log(pack, failed=failed))
        line = {"who": MEMORY, "text": memory_note("До звонка", ask.query, pack, failed=failed),
                "t": 0.0}
        return (replace(ctx, system=f"{ctx.system}\n\n{pack}") if pack else ctx), [line]

    async def talk(self, ring: Ring, call: CallAudio, session: LiveSession,
                   max_seconds: int, recall: CallRecall | None = None,
                   notes: Sequence[dict[str, Any]] = (), system: str | None = None, *,
                   camera: Callable[[], Awaitable[None]] | None = None) -> CallStatus:
        """`system`: the live model's context as it was opened, with the facts looked up while
        the phone rang — her clone's text model gets the same (Astra #9312)."""
        started_at, started = self.clock.now(), self.mono()
        await self.mark_active(ring.call_id, started_at)
        recorder = (CallRecorder() if getattr(ring.context, "record", False)
                    and self.tools is not None and self.storage is not None else None)
        clone = str(getattr(ring.context, "clone_voice", "") or "")
        if camera is None and self.clones(ring.context):
            session = CloneVoiceSession(session, self.speech, self.replier, voice=clone,
                                        system=system if system is not None else str(
                                            getattr(ring.context, "system", "") or ""),
                                        gate=self.gate, monotonic=self.mono)
        try:
            outcome = await AudioBridge(
                call, session, max_seconds=max_seconds, monotonic=self.mono,
                speed=float(getattr(ring.context, "speed", 1.0) or 1.0),
                phone=bool(getattr(ring.context, "phone_sound", False)),
                nudge=str(getattr(ring.context, "nudge", "") or "") if camera is None else "",
                she_starts=camera is None and bool(getattr(ring.context, "greeting", "")),
                tempo=self.tempo if camera is None else None, recorder=recorder, recall=recall,
                camera=camera, input_rate=LIVE_IN_HZ if camera is None else VIDEO_LIVE_IN_HZ).run()
        except Exception as exc:          # never leave the row open
            outcome = Outcome("bridge_error", short(exc), [])
        finally:
            summary = await self.finish_live(session)
            await call.hangup()
        duration = max(0.0, self.mono() - started)
        if not outcome.frames_out:
            log.warning("call %s: the caller never heard her (%s)", ring.call_id, outcome.reason)
        cost = summary.get("cost_usd")
        transcript = [*notes, *with_fallback(outcome.transcript, summary)]
        she_spoke = any(line.get("who") == "persona" for line in spoken(transcript))
        status = await self.close(
            ring, CallStatus.ENDED, error=outcome.error, started_at=started_at,
            duration_s=round(duration, 1), transcript=transcript,
            cost_usd=float(cost) if isinstance(cost, int | float) else None,
            model=str(summary.get("model") or (
                getattr(ring.context, "model", "") if camera is None else "openai/gpt-live-1.2")),
            end_reason=outcome.reason, extra={
                **({AFTER_CALL_KEY: True} if she_spoke else {}),
                **({"video": True, "request_id": summary.get("request_id"),
                    "usage_finalized": summary.get("usage_finalized", False)} if camera else {}),
            })
        try:
            # A call that made today too long for the context compresses its morning.
            await self.tasks.refresh_memory(ring.chat_id)
            if she_spoke:
                # She still holds the phone: what she promised on the call (a video note, a
                # text, a call back) she does now (docs/calls.md, «После звонка»).
                await self.tasks.reply(ring.chat_id, self.uniform(*AFTER_CALL_TEXT_S))
        except Exception:
            log.exception("call %s: the turns after the call not queued", ring.call_id)
        if recorder is not None:
            await self.save_recording(ring.call_id, recorder)
        return status

    async def save_recording(self, call_id: int, recorder: CallRecorder) -> None:
        """The talk as stereo OGG in the media storage, after the call is closed: a failure
        only loses the audio (logged), never the call (docs/calls.md, «Запись звонка»)."""
        assert self.tools is not None and self.storage is not None
        stereo = recorder.stereo()
        if not stereo:
            return
        try:
            ogg, seconds = await self.tools.call_recording(stereo, recorder.rate_hz)
            key = await self.storage.put(ogg, mime=RECORDING_MIME, prefix=RECORDING_PREFIX)
        except Exception:
            log.exception("call %s: the recording was not saved", call_id)
            return
        async with transaction(self.sessions) as session:
            row = await session.get(Call, call_id)
            if row is None:
                await self.storage.delete(key)
                return
            row.recording_key, row.recording_s = key, seconds

    async def mark_active(self, call_id: int, started_at: datetime) -> None:
        async with transaction(self.sessions) as session:
            row = await session.get(Call, call_id)
            if row is not None:
                row.status = CallStatus.ACTIVE
                row.started_at = started_at

    async def close(self, ring: Ring, status: CallStatus, *, error: str | None,
                    started_at: datetime | None = None, duration_s: float | None = None,
                    transcript: list[dict[str, Any]] | None = None,
                    cost_usd: float | None = None, model: str = "",
                    end_reason: str = "", extra: dict[str, Any] | None = None) -> CallStatus:
        ended_at = (started_at + timedelta(seconds=duration_s)
                    if started_at is not None and duration_s is not None else self.clock.now())
        texts_later = False
        async with transaction(self.sessions) as session:
            row = await session.get(Call, ring.call_id)
            if row is None:
                return status
            row.started_at = started_at or row.started_at
            row.duration_s = duration_s
            row.transcript = transcript or []
            row.cost_usd = cost_usd
            row.model = model
            await self.record(session, row, status, error=error, ended_at=ended_at,
                              end_reason=end_reason, extra=extra)
            if ring.contact_id is not None:
                texts_later = await self.close_contact(session, ring, status, error=error,
                                                       end_reason=end_reason,
                                                       duration_s=duration_s)
        if texts_later:
            try:
                await self.tasks.reply(ring.chat_id, self.uniform(*NO_ANSWER_TEXT_S))
            except Exception:
                log.exception("call %s: the text after the missed call not queued",
                              ring.call_id)
        return status

    async def close_contact(self, session: AsyncSession, ring: Ring, status: CallStatus, *,
                            error: str | None, end_reason: str,
                            duration_s: float | None) -> bool:
        """Closes the planned contact of her call. Nobody picked up -> an `initiative` event:
        she texts him why she called (True: the caller queues that turn)."""
        contact = await session.get(PlannedContact, ring.contact_id)
        if contact is None:
            return False
        now = self.clock.now()
        if status == CallStatus.ENDED:
            minutes = round((duration_s or 0.0) / 60, 1)
            finish_contact(contact, ContactStatus.DONE, f"поговорили {minutes} мин", now)
            return False
        if status in (CallStatus.MISSED, CallStatus.DECLINED):
            finish_contact(contact, ContactStatus.FAILED,
                           NO_ANSWER_RESULTS.get(end_reason, "не взял трубку"), now)
            await write_first(session, ring.chat_id, actor=PERSONA_ACTOR,
                              topic=NO_ANSWER_TOPIC.format(topic=ring.topic),
                              source=ContactSource.PERSONA, contact_id=contact.id)
            return True
        finish_contact(contact, ContactStatus.FAILED, f"звонок сорвался: {error or status}", now)
        return False

    @staticmethod
    async def record(session: AsyncSession, row: Call, status: CallStatus, *,
                     error: str | None, ended_at: datetime, end_reason: str = "",
                     extra: dict[str, Any] | None = None) -> None:
        """Final state of the row + the `call` event, in the caller's transaction."""
        row.status = status
        row.error = error
        row.ended_at = ended_at
        data: dict[str, Any] = {"direction": CallDirection(row.direction).value,
                                "status": status.value, "duration_s": row.duration_s,
                                "lines": len(row.transcript or []), **(extra or {})}
        if error:
            data["error"] = error
        if end_reason:
            data["end_reason"] = end_reason
        await append_event(session, chat_id=row.chat_id, kind=EventKind.CALL,
                           actor=ACTORS[CallDirection(row.direction)], call_id=row.id,
                           data=data)

    async def close_stale(self) -> int:
        """At process start: calls left ringing/active by a crash or restart become failed."""
        async with transaction(self.sessions) as session:
            rows = (await session.scalars(
                select(Call).where(Call.status.in_(OPEN_STATUSES)).order_by(Call.id))).all()
            for row in rows:
                await self.record(session, row, CallStatus.FAILED,
                                  error="interrupted by a restart", ended_at=self.clock.now())
        return len(rows)

    @staticmethod
    async def finish_live(session: LiveSession) -> dict[str, Any]:
        try:
            return dict(await session.finish() or {})
        except Exception as exc:
            log.warning("live session finish failed: %s", type(exc).__name__)
            return {}


def short(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {str(exc)[:300]}"


def drop(task: asyncio.Task[str] | None) -> None:
    """The call ended before it was answered: its facts look-up is cancelled, not left hanging."""
    if task is not None:
        task.cancel()
