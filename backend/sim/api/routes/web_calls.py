"""Guest WebSocket for the SIM pilot. Invitations are sent in the first frame."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
from time import monotonic
from typing import Any
from urllib.parse import urlsplit

from litestar import WebSocket, post, websocket
from litestar.exceptions import NotFoundException, WebSocketDisconnect
from sqlalchemy.ext.asyncio import AsyncSession

from sim.api.context import ApiContext
from sim.ports import VideoLiveSession
from sim.services.web_calls import (
    INVITE_TTL_S,
    call_setup,
    callable_persona,
    record_call,
    web_calls_enabled_for,
)

log = logging.getLogger(__name__)
FRAME_MAX_BYTES = 256 * 1024
PCM_MAX_BYTES = 3840
PCM_BYTES_PER_SECOND = 48000
PCM_BURST_BYTES = PCM_BYTES_PER_SECOND * 2
VIDEO_INTERVAL = 0.2
SEND_TIMEOUT = 3
START_TIMEOUT = 5
WS_PATH = "/api/web-call"


@post("/chats/{chat_id:int}/web-call-invite")
async def invite_web_call(chat_id: int, db: AsyncSession, ctx: ApiContext) -> dict[str, Any]:
    if not web_calls_enabled_for(ctx.deps, chat_id):
        raise NotFoundException()
    persona = await callable_persona(db, chat_id)
    if persona is None:
        raise NotFoundException()
    invite = ctx.web_invites.issue(chat_id, persona.id)
    return {"path": f"/video-call#{invite.token}", "expires_in_s": INVITE_TTL_S}


def origin_allowed(socket: WebSocket, public_url: str) -> bool:
    public = urlsplit(public_url)
    return socket.headers.get("origin") == f"{public.scheme}://{public.netloc}"


def parse_control(raw: str, limit: int = 128) -> dict[str, Any]:
    if len(raw) > limit:
        raise ValueError("control frame too large")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("invalid control frame")
    return data


async def browser_input(socket: WebSocket, live: VideoLiveSession) -> str | None:
    last_video = float("-inf")
    last_audio = monotonic()
    audio_budget = float(PCM_BURST_BYTES)
    while True:
        message = await socket.receive()
        if message["type"] == "websocket.disconnect":
            return None
        async with asyncio.timeout(SEND_TIMEOUT):
            if (raw := message.get("bytes")) is not None:
                if not 0 < len(raw) <= PCM_MAX_BYTES or len(raw) % 2:
                    return "invalid_pcm"
                now = monotonic()
                audio_budget = min(PCM_BURST_BYTES,
                                   audio_budget + (now - last_audio) * PCM_BYTES_PER_SECOND)
                last_audio = now
                if len(raw) > audio_budget:
                    return "audio_rate_limit"
                audio_budget -= len(raw)
                await live.send_audio(raw)
                continue
            try:
                data = parse_control(message.get("text") or "", limit=FRAME_MAX_BYTES * 4 // 3 + 64)
            except ValueError:
                return "invalid_control"
            kind = data.get("type")
            if kind == "end":
                return None
            if kind == "video_stop":
                await live.stop_video()
                continue
            payload = data.get("jpeg")
            if kind != "video_frame" or not isinstance(payload, str):
                return "invalid_control"
            now = monotonic()
            if now - last_video < VIDEO_INTERVAL:
                continue
            try:
                jpeg = base64.b64decode(payload, validate=True)
            except ValueError:
                return "invalid_jpeg"
            if (len(jpeg) > FRAME_MAX_BYTES or not jpeg.startswith(b"\xff\xd8\xff")
                    or not jpeg.endswith(b"\xff\xd9")):
                return "invalid_jpeg"
            await live.send_video(jpeg)
            last_video = now


async def browser_output(socket: WebSocket, live: VideoLiveSession) -> str | None:
    async for event in live.events():
        async with asyncio.timeout(SEND_TIMEOUT):
            if event.kind == "audio":
                await socket.send_bytes(event.audio)
            elif event.kind == "interrupted":
                await socket.send_json({"type": "clear"})
            elif event.kind == "done":
                return ("broker_error" if event.data.get("end_reason") in
                        {"upstream_error", "caller_error"} else None)
            elif event.kind == "error":
                return "broker_error"
    return "broker_disconnected"


async def relay(socket: WebSocket, live: VideoLiveSession, seconds: int) -> str | None:
    incoming = asyncio.create_task(browser_input(socket, live))
    outgoing = asyncio.create_task(browser_output(socket, live))
    try:
        done, _ = await asyncio.wait({incoming, outgoing}, timeout=seconds,
                                     return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            if result := task.result():
                return result
        return None
    finally:
        incoming.cancel()
        outgoing.cancel()
        await asyncio.gather(incoming, outgoing, return_exceptions=True)


@websocket(WS_PATH)
async def web_call(socket: WebSocket, ctx: ApiContext) -> None:
    live_port = ctx.deps.video_live
    if (live_port is None or not web_calls_enabled_for(ctx.deps, ctx.settings.web_call_chat_id)
            or not origin_allowed(socket, ctx.settings.public_url)):
        await socket.close(code=1008)
        return
    await socket.accept()
    try:
        raw = await asyncio.wait_for(socket.receive_text(), START_TIMEOUT)
        start = parse_control(raw)
    except (TimeoutError, ValueError, WebSocketDisconnect):
        with contextlib.suppress(WebSocketDisconnect):
            await socket.close(code=1008)
        return
    token = start.get("token")
    invite = (ctx.web_invites.take(token)
              if start.get("type") == "start" and isinstance(token, str) else None)
    if invite is None:
        await socket.send_json({"type": "error", "code": "invite_unavailable"})
        await socket.close(code=1008)
        return
    live = None
    started = ctx.deps.clock.now()
    error: str | None = None
    try:
        setup = await call_setup(ctx.deps, invite)
        if setup is None:
            error = "chat_unavailable"
        else:
            system, language, name, portrait = setup
            seconds = ctx.settings.web_call_max_seconds
            live = await live_port.open_video(system=system, language=language, max_seconds=seconds)
            started = ctx.deps.clock.now()
            await socket.send_json({"type": "ready", "name": name, "portrait": portrait})
            error = await relay(socket, live, seconds)
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        error = "call_failed"
        log.warning("web call failed for chat %d: %s", invite.chat_id, type(exc).__name__)
    finally:
        finished = ctx.deps.clock.now()
        try:
            await close_browser(socket, error)
        finally:
            try:
                summary = await live.finish() if live is not None else {}
                await record_call(ctx.deps, invite, started, finished, summary, error)
            except Exception as exc:
                log.warning("web call finalization failed for chat %d: %s",
                            invite.chat_id, type(exc).__name__)
            finally:
                ctx.web_invites.active = False


async def close_browser(socket: WebSocket, error: str | None) -> None:
    with contextlib.suppress(WebSocketDisconnect, OSError, RuntimeError, TimeoutError):
        async with asyncio.timeout(SEND_TIMEOUT):
            await socket.send_json({"type": "error", "code": error} if error else {"type": "ended"})
            await socket.close()
