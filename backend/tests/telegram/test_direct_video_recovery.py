"""An initial GPT-Live video failure must not leave an answered Telegram call silent."""
from __future__ import annotations

from types import SimpleNamespace

from sim.domain.enums import CallStatus
from sim.ports import LiveEvent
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
    service.video_live = SimpleNamespace(open_video=video.open)
    caller = VideoCaller(frames=[SILENCE_20MS] * 3, hang_up=voice_call.finished)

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


async def test_answered_video_receipt_survives_a_telegram_pickup_failure(db, sessions, clock):
    world = await seed_world(db)
    video_call = FakeLiveSession(
        [], summary={"model": "openai/gpt-live-1.2", "request_id": 42,
                     "cost_usd": 0.01, "end_reason": "caller_ended", "usage_finalized": True},
    )
    voice = FakeLive()
    service, _, _, _ = make_service(sessions, clock, voice)
    service.video_live = SimpleNamespace(open_video=FakeLive(video_call).open)
    caller = VideoCaller(answer_error=RuntimeError("capture initialization failed"))

    assert await service.handle(world.channel.id, caller) == CallStatus.FAILED

    assert not voice.opened
    assert video_call.finished.is_set()
    [row] = await call_rows(db)
    [event] = await call_events(db, world)
    assert row.model == "openai/gpt-live-1.2"
    assert row.cost_usd == 0.01
    assert event.data["video"]
    assert event.data["request_id"] == 42
