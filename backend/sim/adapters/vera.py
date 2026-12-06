"""Vera's brain-search (docs/memory.md, «Память Веры»): the real person's own messages for a
question. Retrieval only (`retrieve_only`: no LLM answer, seconds instead of tens of seconds)
and only what he wrote himself (`filters.author_ids`), so other people's letters and chats
never reach a persona's chat. Inside the server; the internal secret goes in a header and is
never logged."""
from __future__ import annotations

import httpx

from sim.ports import OwnMessage, PortError

# Vera's preview: «Author: Я [self] From: … Chat: … Date: … Direction: sent --- the text».
SEPARATOR = " --- "


def message_text(preview: str) -> str:
    """The words of a preview without Vera's header (author, chat, date)."""
    _head, found, body = preview.partition(SEPARATOR)
    text = body if found else preview
    return " ".join(text.replace(SEPARATOR, " ").split())


class VeraMemory:
    def __init__(self, url: str, secret: str, *, timeout_s: float,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._client = httpx.AsyncClient(base_url=url.rstrip("/"), timeout=timeout_s,
                                         headers={"X-Internal-Secret": secret},
                                         transport=transport)

    async def own_messages(self, query: str, *, author_id: int,
                           limit: int) -> list[OwnMessage]:
        body = {"q": query, "limit": limit, "use_agent": False, "retrieve_only": True,
                "filters": {"author_ids": [author_id]}}
        try:
            response = await self._client.post("/search", json=body)
            response.raise_for_status()
            results = response.json()["results"]
            found = [OwnMessage(day=str(item.get("occurred_at") or "")[:10],
                                text=message_text(str(item.get("content_preview") or "")))
                     for item in results]
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise PortError(f"Вера не ответила: {type(exc).__name__}") from exc
        return [item for item in found if item.text]

    async def aclose(self) -> None:
        await self._client.aclose()
