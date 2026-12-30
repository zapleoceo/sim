"""A preapproved fictional character drawn in three mouth poses. No image discovery."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from dataclasses import dataclass
from pathlib import Path

from sim.config import Settings
from sim.telegram.calls.avatar_output import HEIGHT, WIDTH

log = logging.getLogger(__name__)
ROOT = Path("/run/sim/avatars")
FRAME_SIZE = WIDTH * HEIGHT * 3 // 2


@dataclass(frozen=True, slots=True)
class Portrait:
    closed: bytes
    speaking: bytes
    wide: bytes

    def __call__(self, level: int) -> bytes:
        if level <= 0:
            return self.closed
        return self.speaking if level < 5 else self.wide


def load_poses(digest: str) -> Portrait:
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("missing approved digest")
    path = ROOT / f"{digest}.i420"
    if path.is_symlink() or not path.is_file():
        raise ValueError("expected a regular pose pack")
    with path.open("rb") as source:
        data = source.read(3 * FRAME_SIZE + 1)
    if len(data) != 3 * FRAME_SIZE or hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("incorrect pose pack")
    return Portrait(data[:FRAME_SIZE], data[FRAME_SIZE:2 * FRAME_SIZE], data[2 * FRAME_SIZE:])


async def approved_portrait(
    settings: Settings, persona_id: int | None, chat_id: int,
) -> Portrait | None:
    if not getattr(settings, "telegram_avatar_fictional_enabled", False):
        return None
    if (settings.telegram_avatar_test_pattern or not persona_id
            or persona_id <= 0 or chat_id <= 0
            or settings.telegram_avatar_persona_id != persona_id
            or settings.telegram_avatar_chat_id != chat_id):
        return None
    try:
        async with asyncio.timeout(0.25):
            return await asyncio.to_thread(load_poses, settings.telegram_avatar_sha256)
    except (ValueError, OSError, RuntimeError) as exc:
        log.warning("local avatar unavailable (%s)", type(exc).__name__)
        return None
