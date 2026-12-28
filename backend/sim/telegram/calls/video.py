"""Sample the Telegram camera and encode only the latest frame for GPT-Live."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from sim.ports import VideoLiveSession

FRAME_INTERVAL_S = 0.5
STALE_AFTER_TICKS = 3
MAX_JPEG_BYTES = 256 * 1024
ROTATION_FILTERS = {90: "transpose=clock,", 180: "hflip,vflip,", 270: "transpose=cclock,"}


@dataclass(frozen=True)
class CameraFrame:
    data: bytes
    width: int
    height: int
    rotation: int = 0


@runtime_checkable
class CameraCall(Protocol):
    video_requested: bool

    def take_camera_frame(self) -> CameraFrame | None: ...


async def encode_jpeg(frame: CameraFrame) -> bytes:
    width, height = frame.width, frame.height
    if not (0 < width <= 1920 and 0 < height <= 1920):
        return b""
    if len(frame.data) != width * height + 2 * ((width + 1) // 2) * ((height + 1) // 2):
        return b""
    filters = ROTATION_FILTERS.get(frame.rotation, "")
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-threads", "1",
        "-filter_threads", "1", "-f", "rawvideo", "-pix_fmt", "yuv420p",
        "-video_size", f"{width}x{height}", "-i", "pipe:0",
        "-vf", filters + "scale=640:360:force_original_aspect_ratio=decrease",
        "-frames:v", "1", "-f", "image2pipe", "-c:v", "mjpeg", "-q:v", "5", "pipe:1",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(2):
            jpeg, _ = await proc.communicate(frame.data)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    return jpeg if proc.returncode == 0 and len(jpeg) <= MAX_JPEG_BYTES else b""


async def relay_camera(
    latest: Callable[[], CameraFrame | None], session: VideoLiveSession, *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    encode: Callable[[CameraFrame], Awaitable[bytes]] = encode_jpeg,
) -> None:
    stale = STALE_AFTER_TICKS
    while True:
        await sleep(FRAME_INTERVAL_S)
        frame = latest()
        jpeg = await encode(frame) if frame is not None else b""
        if jpeg:
            await session.send_video(jpeg)
            stale = 0
        else:
            stale += 1
            if stale == STALE_AFTER_TICKS:
                await session.stop_video()
