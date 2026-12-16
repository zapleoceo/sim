"""ContextBuilder: one place that turns the database state of a chat into what the model sees
(docs/context.md §2). The reply, the guard, calls and the memory steps all read it from here,
so a text answer and a call never disagree. Deterministic: time comes only from the Clock.

The blocks go from the most stable to the most volatile, so consecutive turns of a chat share a
byte-identical prefix and the provider's prompt cache hits (docs/context.md §2): the persona
prompt and format rules (system, shared by all her chats) → her routine, story arcs, canon
(shared by her chats) → this client's card and passport, the week and day summaries (change at
night) → today's verbatim timeline (append-only) → the notes of the day, the facts of «now»,
her current scene, the media catalog and the turn instruction (change every turn). When the same
person writes to her in other messengers too, what he wrote there follows the diary
(«Он же в других мессенджерах», sim/services/context/other_chats.py)."""
from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from sim.services.context.call_context import (
    CALL_CONTEXT_MAX_CHARS,
    CALL_CONTEXT_TOKENS,
    CALL_RESERVE_CHARS,
    CALL_SYSTEM_MAX_CHARS,
    LINE_HEAD,
    TOPIC_LINES,
    CallContext,
    build_call_context,
    call_system,
    talk_topic,
)
from sim.services.context.catalog import KIND_WORDS, catalog_text
from sim.services.context.knowledge import (
    CARRY_OVER,
    EMPTY_TIMELINE,
    MIN_TIMELINE_TOKENS,
    MORNING_NOTE,
    TIMELINE_HEADING,
    TRIMMED_NOTE,
    UNANSWERED_LOOKBACK,
    ChatNotFound,
    Knowledge,
    KnowledgeLoader,
    client_card,
    client_timezone,
    first_unanswered_at,
    load_events,
    load_related,
    speakers_of,
    timeline_lines,
    window_start,
    writing_snapshot,
)
from sim.services.context.reply_context import (
    GUARD_CLIENT_LINES,
    ReplyContext,
    ReplyFrame,
    build_reply_frame,
    render_reply,
)
from sim.services.stickers import chat_stickers, stickers_block
from sim.services.writing import style_block, writing_mode

# Keep the existing import path for consumers of the builder and its helpers.
__all__ = [
    "CALL_CONTEXT_MAX_CHARS",
    "CALL_CONTEXT_TOKENS",
    "CALL_RESERVE_CHARS",
    "CALL_SYSTEM_MAX_CHARS",
    "CARRY_OVER",
    "EMPTY_TIMELINE",
    "GUARD_CLIENT_LINES",
    "KIND_WORDS",
    "LINE_HEAD",
    "MIN_TIMELINE_TOKENS",
    "MORNING_NOTE",
    "TIMELINE_HEADING",
    "TOPIC_LINES",
    "TRIMMED_NOTE",
    "UNANSWERED_LOOKBACK",
    "CallContext",
    "ChatNotFound",
    "ContextBuilder",
    "Knowledge",
    "ReplyContext",
    "ReplyFrame",
    "call_system",
    "catalog_text",
    "chat_stickers",
    "client_card",
    "client_timezone",
    "first_unanswered_at",
    "load_events",
    "load_related",
    "speakers_of",
    "stickers_block",
    "style_block",
    "talk_topic",
    "timeline_lines",
    "window_start",
    "writing_mode",
    "writing_snapshot",
]


class ContextBuilder(KnowledgeLoader):
    """Public interface used by the reply, memory and call services."""

    async def reply_frame(self, session: AsyncSession, chat_id: int) -> ReplyFrame:
        return await build_reply_frame(self, session, chat_id)

    async def for_reply(self, session: AsyncSession, chat_id: int) -> ReplyContext:
        return render_reply(await self.reply_frame(session, chat_id))

    async def for_call(self, session: AsyncSession, chat_id: int, *,
                       outgoing_topic: str | None = None) -> CallContext:
        return await build_call_context(self, session, chat_id, outgoing_topic=outgoing_topic)
