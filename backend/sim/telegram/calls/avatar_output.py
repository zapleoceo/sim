"""Opt-in Telegram I420 output from preloaded poses or a neutral meter."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from functools import lru_cache
from time import monotonic, time_ns
from typing import Any

from sim.telegram.calls.avatar_clock import AvatarClock

log = logging.getLogger(__name__)

WIDTH, HEIGHT, FPS = 320, 180, 25
SEND_TIMEOUT_S = 0.25
REST_AFTER_S = 0.06


@lru_cache(maxsize=9)
def pattern(level: int) -> bytes:
    """I420, a dark field and a symmetric meter. Only nine possible frames."""
    pixels = WIDTH * HEIGHT
    y = bytearray([28]) * pixels
    for index in range(-4, 5):
        half = 3 + max(0, level - abs(index)) * 7
        x = WIDTH // 2 + index * 22 - 7
        for row in range(HEIGHT // 2 - half, HEIGHT // 2 + half):
            start = row * WIDTH + x
            y[start:start + 14] = bytes([205]) * 14
    return bytes(y) + bytes([128]) * (pixels // 2)


class AvatarOutput:
    """Keep only the latest pose. The microphone never waits for the camera."""

    def __init__(self, rate: int, send: Callable[[bytes], Awaitable[None]],
                 render: Callable[[int], bytes] = pattern) -> None:
        self.clock = AvatarClock(rate)
        self.render = render
        self.send = send
        self.level = 0
        self.last_pcm = 0.0
        self.worker: asyncio.Task[None] | None = None

    def start(self, *, enabled: Callable[[], bool] | None = None) -> None:
        self.worker = asyncio.create_task(self._pump(enabled))

    def stop(self) -> None:
        if self.worker is not None:
            self.worker.cancel()

    def interrupt(self) -> None:
        self.clock.interrupt()
        self.level = 0
        self.last_pcm = 0.0

    def played(self, pcm: bytes) -> None:
        if self.worker is None or self.worker.done():
            return
        try:
            now = monotonic()
            if now - self.last_pcm > REST_AFTER_S:
                self.interrupt()
            self.last_pcm = now
            pose = self.clock.played(pcm)
            if pose is not None:
                self.level = round(pose.openness * 8)
        except ValueError:
            self.stop()
            log.warning("avatar disabled: invalid playback frame")

    async def _pump(self, enabled: Callable[[], bool] | None) -> None:
        try:
            while True:
                start = monotonic()
                if enabled is not None and not enabled():
                    self.interrupt()
                    await asyncio.sleep(1 / FPS)
                    continue
                if start - self.last_pcm > REST_AFTER_S:
                    self.interrupt()
                async with asyncio.timeout(SEND_TIMEOUT_S):
                    await self.send(self.render(self.level))
                await asyncio.sleep(max(0, 1 / FPS - (monotonic() - start)))
        except Exception as exc:
            log.warning("avatar disabled: camera send failed (%s)", type(exc).__name__)


def camera_stream(lib: Any, calls: Any, chat_id: int, params: Any, rate: int,
                  render: Callable[[int], bytes] = pattern) -> tuple[Any, AvatarOutput]:
    """Prepare both devices before answering. Never call play again to recover."""
    stream = lib.MediaStream(lib.ExternalMedia.AUDIO | lib.ExternalMedia.VIDEO,
                             params, lib.VideoParameters(WIDTH, HEIGHT, FPS))
    frame_info = lib.Frame.Info
    device = lib.Device.CAMERA

    async def send(frame: bytes) -> None:
        info = frame_info(capture_time=time_ns() // 1_000_000, width=WIDTH, height=HEIGHT)
        await calls.send_frame(chat_id, device, frame, info)

    return stream, AvatarOutput(rate, send, render)
