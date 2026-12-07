"""A server-side fetch only goes to the public internet (audit 2026-12-06, SSRF; docs/channels.md,
«Приём»). A URL that came from outside — Instagram's CDN link of a DM file, every redirect after
it — must be https and resolve to global addresses only: never localhost, the server's private
networks, the Docker network (Postgres, Broker, Vera) or the cloud metadata address. The check
runs on every request of the client, so a redirect to an internal address fails too."""
from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit

import httpx

Resolve = Callable[[str, int], Awaitable[list[str]]]


class BlockedUrl(ValueError):
    """The URL would reach something that is not the public internet."""


async def resolve_host(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


def is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


async def check_public(url: str, resolve: Resolve = resolve_host) -> None:
    """Raises `BlockedUrl` unless `url` is https and every address of its host is public."""
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise BlockedUrl("only https URLs with a host")
    try:
        addresses = await resolve(parts.hostname, parts.port or 443)
    except OSError as exc:
        raise BlockedUrl(f"host not resolved: {type(exc).__name__}") from exc
    if not addresses or not all(is_public(a) for a in addresses):
        raise BlockedUrl("host is not on the public internet")


Hooks = dict[str, list[Callable[[httpx.Request], Awaitable[None]]]]


def public_only(resolve: Resolve = resolve_host) -> Hooks:
    """httpx `event_hooks`: every request, redirects included, is checked first."""
    async def guard(request: httpx.Request) -> None:
        await check_public(str(request.url), resolve)

    return {"request": [guard]}
