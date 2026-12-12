"""Vera's brain-search (docs/memory.md, «Память Веры»): the real person's own messages for a
question. Retrieval only (`retrieve_only`: no LLM answer, seconds instead of tens of seconds)
and only what he wrote himself (`filters.author_ids`), so other people's letters and chats
never reach a persona's chat. Inside the server; the internal secret goes in a header and is
never logged."""
from __future__ import annotations

import re

import httpx

from sim.ports import LifeAnswer, OwnMessage, PortError

# Vera's preview: header lines («Author: Я [self]», «From: …», «Chat: …», «Date: …»,
# «Direction: sent»), a «---» line, then the text; a voice note adds «[voice]» and one more «---».
SEPARATOR = re.compile(r"\s---(?:\s|$)")


def message_text(preview: str) -> str:
    """The words of a preview without Vera's header (author, chat, date)."""
    parts = SEPARATOR.split(preview, maxsplit=1)
    text = parts[1] if len(parts) == 2 else preview
    return " ".join(SEPARATOR.sub(" ", text).split())


def _event_id(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


class VeraMemory:
    def __init__(self, url: str, secret: str, *, timeout_s: float,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._client = httpx.AsyncClient(base_url=url.rstrip("/"), timeout=timeout_s,
                                         headers={"X-Internal-Secret": secret},
                                         transport=transport)

    async def own_messages(self, query: str, *, author_id: int,
                           limit: int) -> list[OwnMessage]:
        """Retrieval only: his messages, no answer of Vera's (seconds)."""
        return (await self._search(query, author_id, limit, think=False)).messages

    async def live_messages(self, query: str, *, author_id: int,
                            limit: int) -> list[OwnMessage]:
        """Retrieval within Vera's live budget (`budget: "live"`, muai #124): a ringing call
        waits about three seconds, not ten."""
        return (await self._search(query, author_id, limit, think=False, live=True)).messages

    async def think(self, query: str, *, author_id: int, limit: int) -> LifeAnswer:
        """Vera's full mode (the owner, 2026-12-06: «Дай Вере думать в переписках без
        лимита»): search, her answer and agent steps over his own messages; may take a minute."""
        return await self._search(query, author_id, limit, think=True)

    async def _search(self, query: str, author_id: int, limit: int, *,
                      think: bool, live: bool = False) -> LifeAnswer:
        body: dict[str, object] = {"q": query, "limit": limit, "use_agent": think,
                                   "filters": {"author_ids": [author_id]}}
        if not think:
            body["retrieve_only"] = True
        if live:
            body["budget"] = "live"
        try:
            response = await self._client.post("/search", json=body)
            response.raise_for_status()
            data = response.json()
            found = [OwnMessage(day=str(item.get("occurred_at") or "")[:10],
                                text=message_text(str(item.get("content_preview") or "")),
                                event_id=_event_id(item.get("event_id")))
                     for item in data["results"]]
            summary = " ".join(str(data.get("answer") or "").split()) if think else ""
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise PortError(f"Вера не ответила: {type(exc).__name__}") from exc
        return LifeAnswer(summary=summary, messages=[item for item in found if item.text])

    async def aclose(self) -> None:
        await self._client.aclose()
