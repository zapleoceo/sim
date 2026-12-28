"""An initial GPT-Live video failure must not leave an answered Telegram call silent."""
from __future__ import annotations

from types import SimpleNamespace

from sim.domain.enums import CallStatus
from sim.ports import LiveEvent, PortError
from sim.telegram.calls.video import CameraFrame
from tests.fakes.telegram import FakeIncomingCall, FakeLive, FakeLiveSession
from tests.telegram.conftest import seed_world
from tests.telegram.test_calls import SILENCE_20MS, call_events, call_rows, make_service


class VideoCaller(FakeIncomingCall):
    video_requested = True

    def take_camera_frame(self) -> CameraFrame | None:
        return None


async def test_failed_direct_video_keeps_the_phone_call_and_recovers_voice(db, sessions, clock):
    world = await seed_world(db)
    video_call = FakeLiveSession(
        [LiveEvent("error", text="upstream media closed")],
        summary={"model": "openai/gpt-live-1.2", "request_id": 42,
                 "cost_usd": 0.01, "end_reason": "upstream_error"},
    )
    voice_call = FakeLiveSession(
        [LiveEvent("audio", audio=b"\x01\x00" * 480)], end=True,
        summary={"model": "gemini-live", "request_id": 43, "cost_usd": 0.02},
    )
    voice = FakeLive(voice_call)
    video = FakeLive(video_call)
    service, _, _, _ = make_service(sessions, clock, voice)
    caller = VideoCaller(frames=[SILENCE_20MS] * 3, hang_up=voice_call.finished)

    async def open_video(**kwargs):
        assert caller.log == ["answer"]
        return await video.open(**kwargs)

    service.video_live = SimpleNamespace(open_video=open_video)

    assert await service.handle(world.channel.id, caller) == CallStatus.ENDED

    assert caller.log == ["answer", "hangup"]
    assert caller.played
    assert len(video.opened) == len(voice.opened) == 1
    assert video_call.finished.is_set() and voice_call.finished.is_set()
    [row] = await call_rows(db)
    [event] = await call_events(db, world)
    assert row.cost_usd == 0.03
    assert event.data["video"]
    assert event.data["voice_fallback"]
    assert event.data["request_id"] == 42
    assert event.data["voice_request_id"] == 43
    assert event.data["broker_end_reason"] == "upstream_error"


async def test_video_pickup_failure_never_opens_a_broker_session(db, sessions, clock):
    world = await seed_world(db)
    video = FakeLive()
    voice = FakeLive()
    service, _, _, _ = make_service(sessions, clock, voice)
    service.video_live = SimpleNamespace(open_video=video.open)
    caller = VideoCaller(answer_error=RuntimeError("capture initialization failed"))

    assert await service.handle(world.channel.id, caller) == CallStatus.FAILED

    assert not voice.opened and not video.opened
    [row] = await call_rows(db)
    [event] = await call_events(db, world)
    assert row.cost_usd is None
    assert event.data["video"] and event.data["end_reason"] == "telegram_answer"
    assert "request_id" not in event.data


async def test_video_setup_refusal_recovers_voice_after_pickup(db, sessions, clock):
    world = await seed_world(db)
    voice_call = FakeLiveSession(
        [LiveEvent("audio", audio=b"\x01\x00" * 480)], end=True,
        summary={"model": "gemini-live", "request_id": 43, "cost_usd": 0.02},
    )
    voice = FakeLive(voice_call)
    video = FakeLive(error=PortError("video unavailable"))
    service, _, _, _ = make_service(sessions, clock, voice)
    service.video_live = SimpleNamespace(open_video=video.open)
    caller = VideoCaller(frames=[SILENCE_20MS] * 3, hang_up=voice_call.finished)

    assert await service.handle(world.channel.id, caller) == CallStatus.ENDED
    assert caller.log == ["answer", "hangup"] and caller.played
    assert len(video.opened) == len(voice.opened) == 1
    [row] = await call_rows(db)
    [event] = await call_events(db, world)
    assert row.model == "gemini-live" and row.cost_usd == 0.02
    assert event.data["video"] and event.data["voice_fallback"]
    assert event.data["voice_request_id"] == 43 and "request_id" not in event.data
    assert "video unavailable" in event.data["video_start_error"]


async def test_hangup_at_video_pickup_skips_broker(db, sessions, clock):
    class CallerGone(VideoCaller):
        async def answer(self) -> None:
            await super().answer()
            self._ended = True

    world = await seed_world(db)
    voice, video = FakeLive(), FakeLive()
    service, _, _, _ = make_service(sessions, clock, voice)
    service.video_live = SimpleNamespace(open_video=video.open)
    caller = CallerGone()

    assert await service.handle(world.channel.id, caller) == CallStatus.ENDED
    assert not video.opened and not voice.opened
    [event] = await call_events(db, world)
    assert event.data["video"] and event.data["end_reason"] == "hung_up_during_live_setup"


async def test_hangup_while_video_opens_closes_and_keeps_receipt(db, sessions, clock):
    world = await seed_world(db)
    video_call = FakeLiveSession([], summary={
        "model": "openai/gpt-live-1.2", "request_id": 42, "cost_usd": 0.01,
        "end_reason": "caller_ended", "usage_finalized": True,
    })
    voice, video = FakeLive(), FakeLive(video_call)
    service, _, _, _ = make_service(sessions, clock, voice)
    caller = VideoCaller()

    async def open_then_hang_up(**kwargs):
        caller._ended = True
        return await video.open(**kwargs)

    service.video_live = SimpleNamespace(open_video=open_then_hang_up)
    assert await service.handle(world.channel.id, caller) == CallStatus.ENDED
    assert len(video.opened) == 1 and not voice.opened and video_call.finished.is_set()
    assert caller.log == ["answer", "hangup"]
    [row] = await call_rows(db)
    [event] = await call_events(db, world)
    assert row.model == "openai/gpt-live-1.2" and row.cost_usd == 0.01
    assert event.data["request_id"] == 42 and event.data["usage_finalized"]
    assert event.data["end_reason"] == "hung_up_during_live_setup"
