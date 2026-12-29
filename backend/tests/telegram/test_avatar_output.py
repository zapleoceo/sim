"""No native library, Telegram connection, portraits or real audio."""
import asyncio
from types import SimpleNamespace

import pytest

from sim.telegram.calls.avatar_output import FPS, HEIGHT, WIDTH, pattern
from sim.telegram.calls.pytgcalls_backend import PyTgCallsBackend, TelegramCall

PCM = b"\x00\x80" * 480


class Transport:
    def __init__(self, client):
        self.streams = []
        self.frames = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.fail = False

    async def play(self, chat_id, stream, config):
        self.streams.append(stream)

    async def record(self, chat_id, stream):
        pass

    async def send_frame(self, chat_id, device, data, info=None):
        self.frames.append((device, data, info))
        if device == "camera":
            self.entered.set()
            if self.fail:
                raise RuntimeError("camera refused")
            await self.release.wait()


def incoming(*, enabled=False, video=True, supported=True):
    lib = SimpleNamespace(
        PyTgCalls=Transport, ExternalMedia=SimpleNamespace(AUDIO=1, VIDEO=2),
        Device=SimpleNamespace(MICROPHONE="mic", CAMERA="camera"),
        AudioParameters=lambda *args: args, VideoParameters=lambda *args: args,
        CallConfig=SimpleNamespace, Frame=SimpleNamespace(Info=SimpleNamespace),
        MediaStream=lambda *args: args, RecordStream=lambda *args, **kwargs: args,
    )
    if not supported:
        del lib.Frame
    client = SimpleNamespace(add_event_handler=lambda *args: None)
    backend = PyTgCallsBackend(client, lib=lib, video_enabled=True, avatar_enabled=enabled)
    return TelegramCall(backend, 42, video_requested=video), backend.calls


@pytest.mark.parametrize("options", [{}, {"enabled": True, "video": False},
                                     {"enabled": True, "supported": False}])
async def test_audio_only_without_opt_in_direct_video_and_native_support(options):
    call, transport = incoming(**options)
    await call.accept()
    await call.play(PCM)
    assert transport.streams == [(1, (48000, 1))]
    assert transport.frames == [("mic", PCM, None)]
    assert call.avatar is None


async def test_camera_cannot_hold_microphone_and_hangup_cancels_it():
    call, transport = incoming(enabled=True)
    await call.accept()
    worker = call.avatar.worker
    try:
        async with asyncio.timeout(2):
            await transport.entered.wait()
            for _ in range(4):
                await call.play(PCM)
        assert transport.streams == [(3, (48000, 1), (WIDTH, HEIGHT, FPS))]
        device, data, info = transport.frames[0]
        assert device == "camera" and (info.width, info.height) == (WIDTH, HEIGHT)
        assert info.capture_time > 0 and len(data) == WIDTH * HEIGHT * 3 // 2
        assert data == pattern(0) and data != pattern(8)
        assert transport.frames[1:] == [("mic", PCM, None)] * 4
        assert call.avatar.level == 8
        call.interrupt_avatar()
        assert call.avatar.level == 0
    finally:
        call.remote_ended()
        await asyncio.gather(worker, return_exceptions=True)
    assert worker.cancelled()


async def test_camera_failure_keeps_audio_without_redial():
    call, transport = incoming(enabled=True)
    transport.fail = True
    await call.accept()
    async with asyncio.timeout(2):
        await call.avatar.worker
    await call.play(PCM)
    assert not call.ended and len(transport.streams) == 1
    assert [device for device, _, _ in transport.frames] == ["camera", "mic"]
    call.remote_ended()


async def test_first_video_frame_uses_last_played_pcm_only():
    call, transport = incoming(enabled=True)
    await call.accept()
    try:
        # This fake microphone completes inline before the camera task first runs.
        for _ in range(4):
            await call.play(PCM)
        async with asyncio.timeout(2):
            await transport.entered.wait()
        assert transport.frames[-1][:2] == ("camera", pattern(8))
    finally:
        call.remote_ended()
        await asyncio.gather(call.avatar.worker, return_exceptions=True)
