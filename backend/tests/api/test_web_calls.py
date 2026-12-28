from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest
from litestar.exceptions import WebSocketDisconnect
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sim.db.models import Call, Chat, ChatEvent
from sim.ports import LiveEvent, PortError
from tests.api.fakes import FakeDeps
from tests.api.helpers import ApiClient, World

ORIGIN = "http://localhost:8000"


class FakeVideoLive:
    def __init__(self) -> None:
        self.opened = 0
        self.finished = 0
        self.refuse = False
        self.media: list[bytes | str] = []
        self.output: asyncio.Queue[LiveEvent] = asyncio.Queue()

    async def open_video(self, **kwargs: Any) -> FakeVideoLive:
        assert kwargs["max_seconds"] == 120
        self.opened += 1
        if self.refuse:
            raise PortError("budget exhausted")
        return self

    async def send_audio(self, pcm: bytes) -> None:
        self.media.append(pcm)
        self.output.put_nowait(LiveEvent("audio", audio=pcm))

    async def send_video(self, jpeg: bytes) -> None:
        self.media.append(jpeg)

    async def stop_video(self) -> None:
        self.media.append("stop")

    async def events(self) -> AsyncIterator[LiveEvent]:
        while True:
            yield await self.output.get()

    async def finish(self) -> dict[str, Any]:
        self.finished += 1
        return {"model": "gpt-live-1.2", "request_id": 4, "cost_usd": 0.08,
                "usage_finalized": True, "end_reason": "caller_ended"}


def invite_url(world: World) -> str:
    return f"/api/chats/{world.chat_id}/web-call-invite"


async def test_invite_is_disabled_by_default(api: ApiClient, world: World) -> None:
    assert (await api.post(invite_url(world))).status_code == 404


async def prepare_call(api: ApiClient, db: AsyncSession, deps: FakeDeps, world: World,
                       live: FakeVideoLive) -> str:
    deps.video_live = live
    deps.settings.web_calls_enabled = True
    deps.settings.web_call_chat_id = world.chat_id
    assert (await api.post(invite_url(world))).status_code == 404  # waiting for an operator
    chat = await db.get(Chat, world.chat_id)
    assert chat is not None
    chat.needs_operator = False
    await db.commit()
    invitation = await api.post(invite_url(world))
    assert invitation.status_code == 201
    token = invitation.json()["path"].split("#", 1)[1]
    assert live.opened == 0
    api.cookies.clear()
    return token


async def test_guest_call_relays_and_records_once(api: ApiClient, db: AsyncSession,
                                                  deps: FakeDeps, world: World) -> None:
    live = FakeVideoLive()
    token = await prepare_call(api, db, deps, world, live)
    with pytest.raises(WebSocketDisconnect):
        async with await api.websocket_connect("/api/web-call",
                                               headers={"origin": "https://other.test"}):
            pass
    async with await api.websocket_connect("/api/web-call", headers={"origin": ORIGIN}) as socket:
        await socket.send_json({"type": "start", "token": token})
        assert (await socket.receive_json(timeout=3))["type"] == "ready"
        await socket.send_json({"type": "video_frame", "jpeg": "/9j/AP/Z"})
        await socket.send_json({"type": "video_stop"})
        await socket.send_bytes(b"\x00\x00")
        assert await socket.receive_bytes(timeout=3) == b"\x00\x00"
        live.output.put_nowait(LiveEvent("interrupted"))
        assert await socket.receive_json(timeout=3) == {"type": "clear"}
        await socket.send_json({"type": "end"})
        assert await socket.receive_json(timeout=3) == {"type": "ended"}
    async with await api.websocket_connect("/api/web-call", headers={"origin": ORIGIN}) as socket:
        await socket.send_json({"type": "start", "token": token})
        assert (await socket.receive_json(timeout=3))["code"] == "invite_unavailable"
    assert live.media == [b"\xff\xd8\xff\x00\xff\xd9", "stop", b"\x00\x00"]
    assert live.opened == live.finished == 1
    call = (await db.scalars(select(Call).where(Call.chat_id == world.chat_id))).one()
    assert call.transcript == []
    event = (await db.scalars(select(ChatEvent).where(ChatEvent.call_id == call.id))).one()
    assert event.data["request_id"] == 4
    assert not event.in_context


async def test_broker_refusal_does_not_retry_or_report_cost(api: ApiClient, db: AsyncSession,
                                                            deps: FakeDeps, world: World) -> None:
    live = FakeVideoLive()
    live.refuse = True
    token = await prepare_call(api, db, deps, world, live)
    async with await api.websocket_connect("/api/web-call", headers={"origin": ORIGIN}) as socket:
        await socket.send_json({"type": "start", "token": token})
        assert await socket.receive_json(timeout=3) == {"type": "error", "code": "call_failed"}
    assert live.opened == 1
    assert live.finished == 0
    call = (await db.scalars(select(Call).where(Call.chat_id == world.chat_id))).one()
    assert call.status == "failed"
    assert call.cost_usd is None
