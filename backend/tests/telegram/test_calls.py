"""CallService: who she answers, the live session, transcript, the Call row and its `call`
event, memory refresh. Fake call backend and fake Broker live session; the test's database."""
from __future__ import annotations

import asyncio
import dataclasses
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sim.clock import FixedClock
from sim.config import Settings
from sim.db.models import Call, ChatEvent
from sim.domain.enums import CallDirection, CallStatus, EventKind
from sim.ports import LiveEvent, PortError
from sim.services.context.builder import CallContext
from sim.telegram.calls.service import CallService, refuse_reason
from sim.telegram.calls.video import CameraFrame
from tests.fakes.telegram import (
    FakeCallContext,
    FakeChatResolver,
    FakeContextBuilder,
    FakeIncomingCall,
    FakeLive,
    FakeLiveSession,
    FakeTasks,
    RecordingSleep,
    TestSessions,
    gone,
)
from tests.telegram.conftest import World, seed_world

SILENCE_20MS = b"\x00\x00" * 960            # 48 kHz mono s16le


def settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {"calls_enabled": True, "call_ring_min_s": 3.0,
                              "call_ring_max_s": 7.0, "call_max_seconds": 30}
    return Settings(**{**values, **overrides})


def make_service(sessions: TestSessions, clock: FixedClock, live: FakeLive, *,
                 context: FakeContextBuilder | None = None,
                 config: Settings | None = None) -> tuple[CallService, FakeTasks, RecordingSleep,
                                                          FakeContextBuilder]:
    tasks, sleep = FakeTasks(), RecordingSleep()
    context = context or FakeContextBuilder()
    service = CallService(
        sessions=sessions, settings=config or settings(), clock=clock, live=live,
        inbox=FakeChatResolver(), context=context, tasks=tasks, sleep=sleep,
        uniform=lambda low, high: (low + high) / 2)
    return service, tasks, sleep, context


async def call_rows(db: AsyncSession) -> list[Call]:
    return list((await db.scalars(select(Call).order_by(Call.id))).all())


async def call_events(db: AsyncSession, world: World) -> list[ChatEvent]:
    return list((await db.scalars(select(ChatEvent).where(
        ChatEvent.chat_id == world.chat.id, ChatEvent.kind == EventKind.CALL)
        .order_by(ChatEvent.id))).all())


async def test_an_answered_call_is_bridged_transcribed_and_recorded(db, sessions, clock):
    world = await seed_world(db)
    session = FakeLiveSession([
        LiveEvent("audio", audio=b"\x01\x00" * 480),
        LiveEvent("transcript_in", text="Привет"),
        LiveEvent("transcript_out", text="Привет, "),
        LiveEvent("transcript_out", text="как дела?"),
    ])
    live = FakeLive(session)
    call = FakeIncomingCall(frames=[SILENCE_20MS] * 3, hang_up=session.emitted)
    service, tasks, sleep, context = make_service(sessions, clock, live)

    status = await service.handle(world.channel.id, call)

    assert status == CallStatus.ENDED
    assert sleep.calls == [5.0]                         # the ring delay
    assert call.log == ["answer", "hangup"]
    assert live.opened == [{"model": "gemini-live", "system": "Ты Марина.",
                            "voice": "Vindemiatrix", "language": "ru", "greeting": "Алло?",
                            "max_seconds": 30, "key_tier": "paid"}]
    assert context.chats == [world.chat.id]
    assert session.audio_in and all(len(chunk) >= 1280 for chunk in session.audio_in)
    assert session.finished.is_set()
    [row] = await call_rows(db)
    assert (row.status, row.direction, row.external_id) == (CallStatus.ENDED, CallDirection.IN,
                                                            "1001")
    assert [(line["who"], line["text"]) for line in row.transcript] == [
        ("client", "Привет"), ("persona", "Привет, как дела?")]
    assert all(line["t"] >= 0 for line in row.transcript)
    assert row.started_at == clock.now()
    assert row.duration_s is not None and row.ended_at is not None
    assert (row.cost_usd, row.model, row.error) == (0.12, "gemini-live", None)
    [event] = await call_events(db, world)
    assert event.call_id == row.id and event.actor == "client" and event.in_context
    assert event.data["status"] == "ended" and event.data["end_reason"] == "hung_up"
    assert tasks.memory == [world.chat.id]
    assert context.topics == [None]                     # an incoming call: no reason of hers
    # She spoke: what she promised on the call she does in a turn right after it.
    assert event.data["after_call"] is True
    assert tasks.replies == [(world.chat.id, 30.0)]


async def test_video_call_uses_gpt_live_pcm_and_records_receipt(db, sessions, clock):
    class VideoCall(FakeIncomingCall):
        video_requested = True

        def take_camera_frame(self) -> CameraFrame | None:
            return None

    world = await seed_world(db)
    session = FakeLiveSession([LiveEvent("transcript_in", text="Что видишь?")], summary={
        "model": "openai/gpt-live-1.2", "cost_usd": 0.01, "request_id": 42,
        "usage_finalized": True,
    })
    voice = FakeLive()
    video = FakeLive(session)
    service, _, _, _ = make_service(sessions, clock, voice)
    service.video_live = SimpleNamespace(open_video=video.open)
    call = VideoCall(frames=[SILENCE_20MS] * 3, hang_up=session.emitted)
    assert await service.handle(world.channel.id, call) == CallStatus.ENDED
    assert not voice.opened
    assert video.opened == [{"system": "Ты Марина.", "language": "ru", "max_seconds": 30}]
    assert len(session.audio_in[0]) == 1920
    assert session.texts == []
    assert call.log == ["answer", "hangup"]
    [row] = await call_rows(db)
    assert row.model == "openai/gpt-live-1.2"
    [event] = await call_events(db, world)
    assert event.data["video"] and event.data["usage_finalized"]
    assert event.data["request_id"] == 42


@pytest.mark.parametrize("video_result", ["ready", "refused", "silent_failure", "stale"])
async def test_camera_upgrades_current_voice_call_or_recovers(db, sessions, clock, video_result):
    class VoiceCaller(FakeIncomingCall):
        video_requested = False
        capture_camera = True

        async def wait_for_camera(self) -> None:
            await camera_on.wait()

        def has_fresh_camera(self) -> bool:
            return camera_on.is_set()

        def take_camera_frame(self) -> CameraFrame | None:
            return None

    world = await seed_world(db)
    camera_on, opening, ready, hang_up = (asyncio.Event() for _ in range(4))
    voice = FakeLiveSession([LiveEvent("transcript_in", text="Теперь камера.")], summary={
        "model": "gemini-live", "cost_usd": 0.02, "request_id": 42,
    })
    video_failed = video_result == "silent_failure"
    video_events = ([LiveEvent("error", text="No media")] if video_failed
                    else [LiveEvent("audio", audio=b"\x01\x00" * 480)])
    video = FakeLiveSession(video_events, end=True, summary={
        "model": "openai/gpt-live-1.2", "cost_usd": 0.01, "request_id": 43,
        "end_reason": "upstream_error" if video_failed else "time_limit", "usage_finalized": True,
    })
    recovery = FakeLiveSession([LiveEvent("audio", audio=b"\x01\x00" * 480)], end=True, summary={
        "model": "gemini-live", "cost_usd": 0.04, "request_id": 44,
    })
    voice_port = FakeLive(voice)
    opened = []

    async def open_video(**kwargs):
        opened.append(kwargs)
        opening.set()
        await ready.wait()
        if video_result == "refused":
            raise PortError("camera lane unavailable")
        if video_failed:
            voice_port.session = recovery
        return video

    service, _, _, _ = make_service(sessions, clock, voice_port)
    service.video_live = SimpleNamespace(open_video=open_video)
    call = VoiceCaller(frames=[SILENCE_20MS] * 3, hang_up=hang_up)
    running = asyncio.create_task(service.handle(world.channel.id, call))
    try:
        await asyncio.wait_for(voice.emitted.wait(), 2)
        assert not opened
        camera_on.set()
        await asyncio.wait_for(opening.wait(), 2)
        assert not voice.finished.is_set() and call.log == ["answer"]
        assert "Теперь камера." in opened[0]["system"]
        if video_result == "stale":
            camera_on.clear()
        ready.set()
        if video_result == "refused":
            await asyncio.sleep(0)
            assert not running.done()
            hang_up.set()
        elif video_result == "stale":
            await asyncio.wait_for(video.finished.wait(), 2)
            assert not running.done() and not voice.finished.is_set()
            hang_up.set()
        assert await asyncio.wait_for(running, 2) == CallStatus.ENDED
    finally:
        if not running.done():
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)

    assert call.log == ["answer", "hangup"] and voice.finished.is_set()
    assert len(opened) == 1
    [row] = await call_rows(db)
    [event] = await call_events(db, world)
    if video_result == "refused":
        assert row.model == "gemini-live" and row.cost_usd == 0.02
        assert "video" not in event.data
        assert len(voice_port.opened) == 1
    elif video_result == "stale":
        assert row.model == "gemini-live" and row.cost_usd == pytest.approx(0.03)
        assert "video" not in event.data and event.data["unused_video_request_id"] == 43
        assert len(voice_port.opened) == 1 and not video.emitted.is_set()
    elif video_failed:
        assert row.model == "gemini-live" and row.cost_usd == pytest.approx(0.07)
        assert video.finished.is_set() and recovery.finished.is_set() and call.played
        assert event.data["request_id"] == 43
        assert event.data["initial_voice_request_id"] == 42
        assert event.data["voice_request_id"] == 44 and event.data["voice_fallback"]
        assert len(voice_port.opened) == 2 and voice_port.opened[-1]["greeting"] == ""
    else:
        assert row.model == "openai/gpt-live-1.2" and row.cost_usd == pytest.approx(0.03)
        assert video.finished.is_set() and call.played
        assert event.data["request_id"] == 43 and event.data["voice_request_id"] == 42


async def test_a_call_where_she_said_nothing_asks_for_no_turn(db, sessions, clock):
    world = await seed_world(db)
    session = FakeLiveSession([LiveEvent("transcript_in", text="алло?")])
    call = FakeIncomingCall(frames=[SILENCE_20MS], hang_up=session.emitted)
    service, tasks, _, _ = make_service(sessions, clock, FakeLive(session))
    assert await service.handle(world.channel.id, call) == CallStatus.ENDED
    [event] = await call_events(db, world)
    assert "after_call" not in event.data
    assert tasks.replies == [] and tasks.memory == [world.chat.id]


@pytest.mark.parametrize(("seed", "config", "reason"), [
    ({}, {"calls_enabled": False}, "calls are disabled"),
    ({"persona_calls": False}, {}, "persona calls are off"),
    ({"live_model": ""}, {}, "no live model"),
    ({"client_ai": False}, {}, "AI is off for this client"),
    ({"chat_ai": False}, {}, "AI is off in this chat"),
    # The AI gate is the same as for messages: a chat waiting for an operator is silent.
    ({"needs_operator": True}, {}, "the chat waits for an operator"),
])
async def test_calls_she_must_not_take_are_declined_and_recorded(db, sessions, clock, seed,
                                                                 config, reason):
    world = await seed_world(db, **seed)
    live = FakeLive()
    call = FakeIncomingCall()
    service, tasks, sleep, context = make_service(sessions, clock, live,
                                                  config=settings(**config))
    assert await service.handle(world.channel.id, call) == CallStatus.DECLINED
    assert call.log == ["decline"]
    assert live.opened == [] and context.chats == [] and sleep.calls == []
    [row] = await call_rows(db)
    assert row.status == CallStatus.DECLINED and reason in (row.error or "")
    assert row.ended_at == clock.now()
    [event] = await call_events(db, world)
    assert event.data["status"] == "declined" and reason in event.data["error"]
    assert tasks.memory == []


async def test_a_caller_who_hangs_up_while_ringing_is_a_missed_call(db, sessions, clock):
    world = await seed_world(db)
    live = FakeLive()
    call = FakeIncomingCall(ended=True)
    service, tasks, _, _ = make_service(sessions, clock, live)
    assert await service.handle(world.channel.id, call) == CallStatus.MISSED
    assert live.opened == [] and call.log == []
    [row] = await call_rows(db)
    assert row.status == CallStatus.MISSED
    [event] = await call_events(db, world)
    assert event.data["status"] == "missed"
    assert tasks.memory == []


async def test_a_caller_gone_during_pick_up_is_missed_and_the_session_closed(db, sessions, clock):
    world = await seed_world(db)
    live = FakeLive()
    call = FakeIncomingCall(answer_error=gone())
    service, _, _, _ = make_service(sessions, clock, live)
    assert await service.handle(world.channel.id, call) == CallStatus.MISSED
    assert live.session.finished.is_set()
    assert (await call_rows(db))[0].status == CallStatus.MISSED


async def test_a_broker_refusal_fails_the_call_before_picking_up(db, sessions, clock):
    world = await seed_world(db)
    live = FakeLive(error=PortError("no paid key"))
    call = FakeIncomingCall()
    service, _, _, _ = make_service(sessions, clock, live)
    assert await service.handle(world.channel.id, call) == CallStatus.FAILED
    assert call.log == ["decline"]
    [row] = await call_rows(db)
    assert row.status == CallStatus.FAILED and row.error == "live: PortError: no paid key"
    [event] = await call_events(db, world)
    assert event.data["status"] == "failed"


async def test_an_answer_error_fails_the_call(db, sessions, clock):
    world = await seed_world(db)
    live = FakeLive()
    call = FakeIncomingCall(answer_error=RuntimeError("ntgcalls"))
    service, _, _, _ = make_service(sessions, clock, live)
    assert await service.handle(world.channel.id, call) == CallStatus.FAILED
    assert (await call_rows(db))[0].error == "answer: RuntimeError: ntgcalls"


async def test_a_context_failure_fails_the_call(db, sessions, clock):
    world = await seed_world(db)
    live = FakeLive()
    call = FakeIncomingCall()
    builder = FakeContextBuilder(error=RuntimeError("no persona prompt"))
    service, _, _, _ = make_service(sessions, clock, live, context=builder)
    assert await service.handle(world.channel.id, call) == CallStatus.FAILED
    assert call.log == ["decline"] and live.opened == []
    assert "no persona prompt" in ((await call_rows(db))[0].error or "")


async def test_a_model_error_ends_the_call_with_the_error(db, sessions, clock):
    world = await seed_world(db)
    session = FakeLiveSession([LiveEvent("transcript_out", text="Алло?"),
                               LiveEvent("error", text="quota exceeded")], end=True)
    call = FakeIncomingCall(hang_up=asyncio.Event())       # the caller would stay on
    service, tasks, _, _ = make_service(sessions, clock, FakeLive(session))
    assert await service.handle(world.channel.id, call) == CallStatus.ENDED
    [row] = await call_rows(db)
    assert row.error == "quota exceeded"
    assert row.transcript[0]["text"] == "Алло?"
    [event] = await call_events(db, world)
    assert event.data["end_reason"] == "model_error"
    assert call.log == ["answer", "hangup"]
    assert tasks.memory == [world.chat.id]


async def test_when_the_model_finishes_the_broker_transcript_is_the_fallback(db, sessions,
                                                                            clock):
    world = await seed_world(db)
    summary = {"cost_usd": 0.05, "model": "live-x",
               "transcript": [{"role": "user", "text": "алло"},
                              {"role": "assistant", "text": " привет  "}, {"role": "user"}]}
    session = FakeLiveSession([LiveEvent("done")], end=True, summary=summary)
    call = FakeIncomingCall(hang_up=asyncio.Event())
    service, _, _, _ = make_service(sessions, clock, FakeLive(session))
    assert await service.handle(world.channel.id, call) == CallStatus.ENDED
    [row] = await call_rows(db)
    assert [(line["who"], line["text"]) for line in row.transcript] == [
        ("client", "алло"), ("persona", "привет")]
    assert (row.model, row.cost_usd, row.error) == ("live-x", 0.05, None)


async def test_calls_left_open_by_a_restart_are_closed_as_failed(db, sessions, clock):
    world = await seed_world(db)
    db.add_all([Call(chat_id=world.chat.id, direction=CallDirection.IN,
                     status=CallStatus.ACTIVE),
                Call(chat_id=world.chat.id, direction=CallDirection.IN,
                     status=CallStatus.ENDED)])
    await db.flush()
    await db.commit()
    service, _, _, _ = make_service(sessions, clock, FakeLive())
    assert await service.close_stale() == 1
    rows = await call_rows(db)
    assert [r.status for r in rows] == [CallStatus.FAILED, CallStatus.ENDED]
    [event] = await call_events(db, world)
    assert event.data["status"] == "failed"


LIVE = {"live": {"model": "m"}}         # persona.agents with the call agent's model


def test_refuse_reason_order():
    persona = SimpleNamespace(id=1, is_active=True, ai_enabled=True, calls_enabled=True,
                              agents=LIVE)
    client = SimpleNamespace(ai_enabled=True)
    chat = SimpleNamespace(ai_enabled=True, persona_id=1, needs_operator=False)
    off = "persona AI is off (or the persona is archived)"
    assert refuse_reason(calls_enabled=True, persona=persona, client=client, chat=chat) is None
    assert refuse_reason(calls_enabled=True, persona=SimpleNamespace(
        id=1, is_active=True, ai_enabled=False, calls_enabled=True, agents=LIVE),
        client=client, chat=chat) == off
    archived = SimpleNamespace(id=1, is_active=False, ai_enabled=True, calls_enabled=True,
                               agents=LIVE)
    assert refuse_reason(calls_enabled=True, persona=archived, client=client, chat=chat) == off
    other = SimpleNamespace(id=2, is_active=True, ai_enabled=True, calls_enabled=True,
                            agents=LIVE)
    assert refuse_reason(calls_enabled=True, persona=other, client=client, chat=chat) == off
    assert refuse_reason(calls_enabled=True, persona=persona, client=None,
                         chat=chat) == "AI is off for this client"
    waiting = SimpleNamespace(ai_enabled=True, persona_id=1, needs_operator=True)
    assert refuse_reason(calls_enabled=True, persona=persona, client=client,
                         chat=waiting) == "the chat waits for an operator"
    # The AI gate comes before her own call settings: a call-less persona in a chat waiting
    # for an operator is declined for the operator.
    no_calls = SimpleNamespace(id=1, is_active=True, ai_enabled=True, calls_enabled=False,
                               agents=LIVE)
    assert refuse_reason(calls_enabled=True, persona=no_calls, client=client,
                         chat=waiting) == "the chat waits for an operator"
    assert refuse_reason(calls_enabled=False, persona=persona, client=client,
                         chat=waiting) == "calls are disabled (SIM_CALLS_ENABLED)"


def test_fake_context_matches_the_shared_contract():
    fields = {"system", "greeting", "language", "voice", "model", "max_seconds", "key_tier",
              "speed", "record", "phone_sound", "nudge", "facts", "clone_voice"}
    assert set(vars(FakeCallContext())) == fields
    assert {f.name for f in dataclasses.fields(CallContext)} == fields
