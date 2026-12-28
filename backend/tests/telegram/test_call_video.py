from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from sim.telegram.calls.video import CameraFrame, encode_jpeg, relay_camera


async def test_encodes_native_i420_as_jpeg_and_rejects_wrong_size():
    frame = CameraFrame(b"\x80" * (32 * 24 * 3 // 2), 32, 24, 90)
    jpeg = await encode_jpeg(frame)
    assert jpeg.startswith(b"\xff\xd8") and jpeg.endswith(b"\xff\xd9")
    assert await encode_jpeg(CameraFrame(b"wrong", 32, 24)) == b""


async def test_jpeg_has_even_dimensions_when_source_width_is_odd():
    width, height = 359, 360
    size = width * height + 2 * ((width + 1) // 2) * ((height + 1) // 2)
    jpeg = await encode_jpeg(CameraFrame(b"\x80" * size, width, height))
    probe = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-f", "mjpeg", "-show_entries", "stream=width,height",
        "-of", "csv=p=0", "pipe:0",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
    )
    dimensions, _ = await probe.communicate(jpeg)
    assert probe.returncode == 0
    out_width, out_height = map(int, dimensions.strip().split(b","))
    assert 0 < out_width <= 640 and out_width % 2 == 0
    assert 0 < out_height <= 360 and out_height % 2 == 0


async def test_camera_relay_stops_idle_track_and_resumes_on_fresh_frame():
    frame = CameraFrame(b"data", 32, 24)
    frames = iter([frame, None, None, None, None, frame])
    sent = []

    async def sleep(_seconds):
        if len(sent) == 3:
            raise EOFError

    async def encode(value):
        assert value is frame
        return b"jpeg"

    async def send_video(data):
        sent.append(data)

    async def stop_video():
        sent.append("stop")

    session = SimpleNamespace(send_video=send_video, stop_video=stop_video)
    with pytest.raises(EOFError):
        await relay_camera(lambda: next(frames), session, sleep=sleep, encode=encode)
    assert sent == [b"jpeg", "stop", b"jpeg"]
