"""Vera's brain-search adapter (docs/memory.md, «Память Веры»): retrieval only, only the
person's own messages, the secret in a header, Vera's preview header stripped, failures as
PortError. Fake transport, no network."""
from __future__ import annotations

import json

import httpx
import pytest

from sim.adapters.vera import VeraMemory, message_text
from sim.ports import OwnMessage, PortError

# Vera's real preview shape (checked on prod 2026-12-06): header lines, «---», the text.
PREVIEW = ("Author: Я [self]\nFrom: Dima (@someone)\nChat: Друзья (user)\n"
           "Date: 2026-06-28T12:24:56+00:00\nDirection: sent\n---\nвчера смотрели Дюну,\nогонь )")


def memory(handler) -> VeraMemory:
    return VeraMemory("http://vera:8000/", "synthetic-secret", timeout_s=2,
                      transport=httpx.MockTransport(handler))


def test_the_preview_header_is_dropped() -> None:
    assert message_text(PREVIEW) == "вчера смотрели Дюну, огонь )"
    assert message_text("Author: Я\nDirection: sent\n---\n[voice]\n---\nголосовое  про\nпиццу") \
        == "[voice] голосовое про пиццу"
    assert message_text("Author: Я --- в одну строку") == "в одну строку"
    assert message_text("Author: Я\n---") == ""
    assert message_text("просто текст, без---разделителя") == "просто текст, без---разделителя"


async def test_asks_for_his_own_messages_only_without_an_llm_answer() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"answer": "", "results": [
            {"event_id": 476468, "occurred_at": "2026-06-28 12:24:56+00:00",
             "content_preview": PREVIEW},
            {"occurred_at": None, "content_preview": "Author: Я --- "},
        ]})

    vera = memory(handler)
    found = await vera.own_messages("какой фильм смотрел", author_id=18, limit=8)
    await vera.aclose()

    assert found == [OwnMessage(day="2026-06-28", text="вчера смотрели Дюну, огонь )",
                                event_id=476468)]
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


async def test_the_full_mode_lets_vera_think_and_keeps_his_messages_only() -> None:
    """SIM_VERA_THINK (the owner, 2026-12-06): search, her answer and agent steps — still only
    over what he wrote himself."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"answer": "  Чаще всего — старые боевики.  ",
                                         "results": [{"event_id": 5, "occurred_at": "2026-06-28",
                                                      "content_preview": PREVIEW}]})

    vera = memory(handler)
    answer = await vera.think("какой фильм смотрел", author_id=18, limit=8)
    await vera.aclose()

    assert answer.summary == "Чаще всего — старые боевики."
    assert [m.event_id for m in answer.messages] == [5]
    assert json.loads(seen[0].content) == {"q": "какой фильм смотрел", "limit": 8,
                                           "use_agent": True,
                                           "filters": {"author_ids": [18]}}


async def test_a_ringing_call_asks_within_veras_live_budget() -> None:
    """muai #124: `budget: "live"` with retrieval only — a call waits seconds, not ten."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"answer": "", "results": [
            {"event_id": 900, "occurred_at": "2026-07-01 10:00:00+00:00",
             "content_preview": PREVIEW}]})

    vera = memory(handler)
    found = await vera.live_messages("где отдыхал летом", author_id=18, limit=5)
    await vera.aclose()

    assert [item.event_id for item in found] == [900]
    assert json.loads(seen[0].content) == {
        "q": "где отдыхал летом", "limit": 5, "use_agent": False, "retrieve_only": True,
        "budget": "live", "filters": {"author_ids": [18]}}
