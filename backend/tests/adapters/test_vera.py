"""Vera's brain-search adapter (docs/memory.md, «Память Веры»): retrieval only, only the
person's own messages, the secret in a header, Vera's preview header stripped, failures as
PortError. Fake transport, no network."""
from __future__ import annotations

import json

import httpx
import pytest

from sim.adapters.vera import VeraMemory, message_text
from sim.ports import OwnMessage, PortError

PREVIEW = ("Author: Я [self] From: Dima (@someone) Chat: Друзья (user) "
           "Date: 2026-06-28T12:24:56+00:00 Direction: sent --- вчера смотрели Дюну, огонь )")


def memory(handler) -> VeraMemory:
    return VeraMemory("http://vera:8000/", "synthetic-secret", timeout_s=2,
                      transport=httpx.MockTransport(handler))


def test_the_preview_header_is_dropped() -> None:
    assert message_text(PREVIEW) == "вчера смотрели Дюну, огонь )"
    assert message_text("Author: Я --- [voice] --- голосовое  про\nпиццу") == \
        "[voice] голосовое про пиццу"
    assert message_text("просто текст") == "просто текст"


async def test_asks_for_his_own_messages_only_without_an_llm_answer() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"answer": "", "results": [
            {"occurred_at": "2026-06-28 12:24:56+00:00", "content_preview": PREVIEW},
            {"occurred_at": None, "content_preview": "Author: Я --- "},
        ]})

    vera = memory(handler)
    found = await vera.own_messages("какой фильм смотрел", author_id=18, limit=8)
    await vera.aclose()

    assert found == [OwnMessage(day="2026-06-28", text="вчера смотрели Дюну, огонь )")]
    [request] = seen
    assert str(request.url) == "http://vera:8000/search"
    assert request.headers["X-Internal-Secret"] == "synthetic-secret"
    assert json.loads(request.content) == {
        "q": "какой фильм смотрел", "limit": 8, "use_agent": False, "retrieve_only": True,
        "filters": {"author_ids": [18]}}


@pytest.mark.parametrize("response", [
    httpx.Response(401, json={"detail": "bad secret"}),
    httpx.Response(200, text="not json"),
    httpx.Response(200, json={"answer": "x"}),
    httpx.Response(200, json={"results": ["oops"]}),
])
async def test_a_bad_answer_is_a_port_error(response: httpx.Response) -> None:
    vera = memory(lambda _request: response)
    with pytest.raises(PortError):
        await vera.own_messages("еда", author_id=18, limit=8)
    await vera.aclose()


async def test_an_unreachable_vera_is_a_port_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("slow", request=request)

    vera = memory(handler)
    with pytest.raises(PortError):
        await vera.own_messages("еда", author_id=18, limit=8)
    await vera.aclose()
