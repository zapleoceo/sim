"""Audit 2026-12-06, SSRF: a URL from outside (Instagram's CDN link of a DM file and every
redirect after it) only reaches the public internet — never localhost, private networks, the
Docker network or the cloud metadata address."""
from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from sim.adapters.link_video import ydl_options
from sim.channels.public_url import BlockedUrl, check_public, is_public, public_only

HOSTS = {"scontent.cdninstagram.com": ["157.240.1.63"], "inside.example": ["10.0.0.5"],
         "both.example": ["157.240.1.63", "127.0.0.1"], "metadata.example": ["169.254.169.254"]}


async def fake_resolve(host: str, port: int) -> list[str]:
    if host not in HOSTS:
        raise OSError("no such host")
    return HOSTS[host]


@pytest.mark.parametrize(("address", "public"), [
    ("157.240.1.63", True), ("2a03:2880:f12f:83:face:b00c:0:25de", True),
    ("127.0.0.1", False), ("10.1.2.3", False), ("172.18.0.4", False), ("192.168.1.1", False),
    ("169.254.169.254", False), ("::1", False), ("fd00::1", False), ("::ffff:127.0.0.1", False),
    ("0.0.0.0", False),  # noqa: S104 - an address to refuse, not a bind
    ("100.64.0.1", False), ("224.0.0.1", False),
])
def test_only_global_addresses_are_public(address: str, public: bool) -> None:
    assert is_public(address) is public


async def test_a_cdn_link_passes() -> None:
    await check_public("https://scontent.cdninstagram.com/v/t51/1.jpg?x=1", fake_resolve)


@pytest.mark.parametrize("url", [
    "http://scontent.cdninstagram.com/1.jpg",       # not https
    "https://127.0.0.1/admin",                       # an address, not public
    "https://inside.example/x",                      # resolves into a private network
    "https://both.example/x",                        # one of its addresses is loopback
    "https://metadata.example/latest/meta-data/",    # cloud metadata
    "https://nowhere.example/x",                     # not resolved
    "file:///etc/passwd",
])
async def test_anything_else_is_blocked(url: str) -> None:
    async def resolve(host: str, port: int) -> list[str]:
        return [host] if host[0].isdigit() else await fake_resolve(host, port)

    with pytest.raises(BlockedUrl):
        await check_public(url, resolve)


async def test_a_redirect_to_an_internal_address_is_blocked() -> None:
    """The check runs on every request of the client: a CDN link that redirects inside fails."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.host == "scontent.cdninstagram.com":
            return httpx.Response(302, headers={"location": "https://inside.example/secret"})
        return httpx.Response(200, content=b"secret")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True,
                                 event_hooks=public_only(fake_resolve)) as client:
        with pytest.raises(BlockedUrl):
            await client.get("https://scontent.cdninstagram.com/1.jpg")
    assert seen == ["https://scontent.cdninstagram.com/1.jpg"]


def test_yt_dlp_never_uses_the_generic_extractor() -> None:
    """The link matched TikTok, Instagram or YouTube; the generic extractor fetches any URL."""
    assert ydl_options(Path("/tmp/x"), "")["allowed_extractors"] == ["default", "-generic"]
