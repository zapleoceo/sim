"""Only generated meter frames, temporary storage and synthetic IDs."""
import asyncio
import hashlib
from types import SimpleNamespace

import pytest

from sim.telegram.calls import avatar_portrait as poses
from sim.telegram.calls.avatar_output import pattern

PACK = pattern(1) + pattern(3) + pattern(7)
DIGEST = hashlib.sha256(PACK).hexdigest()


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setattr(poses, "ROOT", tmp_path)
    (tmp_path / f"{DIGEST}.i420").write_bytes(PACK)
    return SimpleNamespace(
        telegram_avatar_fictional_enabled=True,
        telegram_avatar_test_pattern=False,
        telegram_avatar_persona_id=4,
        telegram_avatar_chat_id=11,
        telegram_avatar_sha256=DIGEST,
    )


async def test_three_poses_are_scoped_to_one_chat_and_persona(config):
    portrait = await poses.approved_portrait(config, 4, 11)
    assert [portrait(n) for n in (0, 1, 4, 5, 8)] == [
        pattern(1), pattern(3), pattern(3), pattern(7), pattern(7)]
    assert await poses.approved_portrait(config, 5, 11) is None
    assert await poses.approved_portrait(config, 4, 12) is None
    assert await poses.approved_portrait(config, None, 11) is None
    config.telegram_avatar_test_pattern = True
    assert await poses.approved_portrait(config, 4, 11) is None
    config.telegram_avatar_test_pattern = False
    config.telegram_avatar_fictional_enabled = False
    assert await poses.approved_portrait(config, 4, 11) is None


@pytest.mark.parametrize("variant", ["missing", "truncated", "long", "tampered", "path"])
async def test_unapproved_or_malformed_pack_disables_image(config, tmp_path, variant):
    if variant == "missing":
        config.telegram_avatar_sha256 = "0" * 64
    elif variant == "path":
        config.telegram_avatar_sha256 = "../avatar"
    else:
        data = {"truncated": PACK[:-1], "long": PACK + b"x", "tampered": PACK[::-1]}[variant]
        if variant != "tampered":
            config.telegram_avatar_sha256 = hashlib.sha256(data).hexdigest()
        path = tmp_path / f"{config.telegram_avatar_sha256}.i420"
        await asyncio.to_thread(path.write_bytes, data)
    assert await poses.approved_portrait(config, 4, 11) is None
