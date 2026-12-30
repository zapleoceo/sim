"""No native library, Telegram connection, portraits or real audio."""
import asyncio
from types import SimpleNamespace

import pytest

from sim.telegram.calls.avatar_output import FPS, HEIGHT, WIDTH, pattern
from sim.telegram.calls.avatar_portrait import Portrait
from sim.telegram.calls.pytgcalls_backend import PyTgCallsBackend, TelegramCall
from sim.telegram.calls.video import CameraFrame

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


def incoming(*, enabled=False, video=True, supported=True, portrait=False):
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
    backend = PyTgCallsBackend(client, lib=lib, video_enabled=True, avatar_enabled=enabled,
                               portrait_enabled=portrait)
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


class Binding:
    def __init__(self):
        self.sources = []
        self.start = asyncio.Event()
        self.release = asyncio.Event()

    def on_remote_source_change(self, callback):
        self.callback = callback

    async def set_stream_sources(self, chat_id, mode, description):
        self.start.set()
        await self.release.wait()
        self.sources.append((chat_id, mode, description))


async def upgrading(*, enabled=True):
    call, transport = incoming(enabled=enabled, video=False)
    call.capture_camera = True
    call.backend.active[42] = call
    binding = Binding()
    transport._binding = binding

    async def describe(stream):
        return SimpleNamespace(microphone=stream[1], camera=stream[2])

    call.backend.lib.StreamParams = SimpleNamespace(get_stream_params=describe)
    call.backend.lib.StreamMode = SimpleNamespace(CAPTURE="capture")
    if enabled:
        call.backend._watch_remote_camera()
    await call.answer()
    return call, transport, binding


def signal(binding, state, device="CAMERA"):
    binding.callback(42, SimpleNamespace(
        device=SimpleNamespace(name=device), state=SimpleNamespace(name=state)))


async def test_handoff_needs_remote_camera_signal_and_preserves_one_microphone():
    call, transport, binding = await upgrading()
    call.feed_camera(CameraFrame(bytes(6), 2, 2))
    call.upgrade_avatar()
    signal(binding, "ACTIVE", "SCREEN")
    await asyncio.sleep(0)
    assert call.avatar_upgrade is None
    try:
        async with asyncio.timeout(2):
            signal(binding, "ACTIVE")
            await binding.start.wait()
            await call.play(PCM)
            call.upgrade_avatar()
            binding.release.set()
            await transport.entered.wait()
            await call.play(PCM)
        assert len(binding.sources) == 1
        chat_id, mode, description = binding.sources[0]
        assert (chat_id, mode, description.microphone) == (42, "capture", (48000, 1))
        assert description.camera == (WIDTH, HEIGHT, FPS)
        assert transport.streams == [(1, (48000, 1))]
        assert [row[0] for row in transport.frames] == ["mic", "camera", "mic"]
        signal(binding, "PAUSED")
        await asyncio.sleep(0)
        assert not call._camera_active()
    finally:
        call.remote_ended()
        if call.avatar:
            await asyncio.gather(call.avatar.worker, return_exceptions=True)


async def test_opt_out_and_stale_camera_do_not_attach():
    for enabled in (False, True):
        call, transport, binding = await upgrading(enabled=enabled)
        call.backend._remote_camera(42, True)
        call.feed_camera(CameraFrame(bytes(6), 2, 2))
        assert call.avatar_upgrade is None
        if enabled:
            call.camera_until = 0
        call.upgrade_avatar()
        assert call.avatar_upgrade is None
        assert not binding.sources and len(transport.streams) == 1
        call.remote_ended()


async def test_pending_camera_upgrade_cancelled_on_hangup():
    call, transport, binding = await upgrading()
    call.backend._remote_camera(42, True)
    call.feed_camera(CameraFrame(bytes(6), 2, 2))
    call.upgrade_avatar()
    async with asyncio.timeout(2):
        await binding.start.wait()
        call.remote_ended()
        await asyncio.gather(call.avatar_upgrade, return_exceptions=True)
    assert call.avatar is None and not binding.sources
    assert not transport.frames and len(transport.streams) == 1


async def test_missing_native_upgrade_keeps_audio_without_second_play():
    call, transport, _ = await upgrading()
    del transport._binding
    call.backend._remote_camera(42, True)
    call.feed_camera(CameraFrame(bytes(6), 2, 2))
    call.upgrade_avatar()
    await call.avatar_upgrade
    await call.play(PCM)
    assert call.avatar is None and transport.frames == [("mic", PCM, None)]
    assert len(transport.streams) == 1
    call.remote_ended()


async def test_approved_poses_follow_same_pcm_and_never_leak_to_another_call():
    call, transport = incoming(portrait=True)
    poses = Portrait(pattern(1), pattern(3), pattern(7))
    call.bind_portrait(poses)
    await call.accept()
    try:
        for _ in range(4):
            await call.play(PCM)
        async with asyncio.timeout(2):
            await transport.entered.wait()
        assert transport.frames[:4] == [("mic", PCM, None)] * 4
        assert transport.frames[4][:2] == ("camera", poses.wide)
        call.interrupt_avatar()
        assert call.avatar.render(call.avatar.level) == poses.closed
        other = TelegramCall(call.backend, 43, video_requested=True)
        await other.accept()
        assert other.avatar is None and transport.streams[-1] == (1, (48000, 1))
        other.remote_ended()
    finally:
        call.remote_ended()
        await asyncio.gather(call.avatar.worker, return_exceptions=True)
