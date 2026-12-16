"""Build the shared reply frame for memory and replies, then render the two model messages."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from sim.db.models import Chat, Persona
from sim.domain.enums import EventKind, MediaKind
from sim.domain.grammar import gendered
from sim.domain.writing import DEFAULT_MODE, WritingMode
from sim.ports import ChatMessage, ChatPart
from sim.services.capabilities import Capabilities
from sim.services.context.budget import estimate_tokens
from sim.services.context.catalog import catalog_text
from sim.services.context.facts import Facts
from sim.services.context.instructions import FORMAT_RULES, REPLY_TURN
from sim.services.context.knowledge import ChatNotFound, Knowledge, KnowledgeLoader
from sim.services.media_library import catalog_for_chat
from sim.services.memory.life import FACT_RULE, LIFE_RULE, use_factual_life
from sim.services.stickers import chat_stickers, stickers_block
from sim.services.writing import style_block

GUARD_CLIENT_LINES = 6


@dataclass
class ReplyFrame:
    knowledge: Knowledge
    system: str                             # persona prompt + format rules
    catalog: str                            # rendered media catalog
    allowed: dict[int, MediaKind]           # catalog media ids -> kind
    stickers: str = ""                      # «Стикеры» block; "" = she has none here
    sticker_ids: frozenset[int] = frozenset()
    own: bool = False                       # the owner's own private dialog (`vera_scope`)


@dataclass
class ReplyContext:
    chat_id: int
    persona_id: int
    client_id: int
    messages: list[ChatMessage]
    snapshot: dict[str, Any]
    catalog: dict[int, MediaKind]           # media ids the plan may send, with their kind
    capabilities: Capabilities
    facts: Facts
    client_lines: list[str]                 # the latest client lines (for the guard)
    last_event_id: int | None
    needs_compression: bool
    event_ids: list[int] = field(default_factory=list)
    # The user message up to the end of today's timeline: the same bytes on the next turn
    # when only new events arrived (the cached prefix, docs/context.md §2).
    stable_prefix: str = ""
    today: date | None = None
    writing: WritingMode = DEFAULT_MODE     # for the «phone» of the text handler
    stickers: frozenset[int] = frozenset()  # her stickers the plan may send (docs/stickers.md)
    # A persona built on a real person, in the owner's own dialog: what it knows of itself
    # (canon, films) for the guard's evidence check (`guard_evidence`); None — no such check.
    self_known: str | None = None


def _text_message(role: str, text: str) -> ChatMessage:
    return ChatMessage(role=role, parts=[ChatPart(text=text)])


async def build_reply_frame(loader: KnowledgeLoader, session: AsyncSession,
                            chat_id: int) -> ReplyFrame:
    """Knowledge sized for the reply prompt (persona prompt + rules + catalog). The memory
    step uses the same frame, so "does not fit" means the same thing for both."""
    chat = await session.get(Chat, chat_id)
    if chat is None:
        raise ChatNotFound(f"chat {chat_id} not found")
    persona = await session.get(Persona, chat.persona_id)
    if persona is None:
        raise ChatNotFound(f"chat {chat_id} has no persona")
    available, sent = await catalog_for_chat(session, persona.id, chat.id)
    catalog = catalog_text(available, sent, persona.timezone, persona.gender)
    stickers = await chat_stickers(session, chat)
    sticker_text = stickers_block(stickers)
    # Vera only in the owner's own chat (docs/memory.md, «Звонок»; Dot #8341): elsewhere no
    # «вспомни» rule and no facts taken from her.
    real, own = await loader.vera_scope(session, persona.id, chat)
    rules = FORMAT_RULES + (LIFE_RULE if own else "")
    if use_factual_life(loader.settings, persona.id):
        rules += "\n" + FACT_RULE
    system = f"{persona.prompt.strip()}\n\n{gendered(rules, persona.gender)}".strip()
    know = await loader.knowledge(
        session, chat_id, fixed_tokens=estimate_tokens(system + catalog + sticker_text),
        source_facts=own or not real)
    return ReplyFrame(knowledge=know, system=system, catalog=catalog,
                      allowed={asset.id: asset.kind for asset in available},
                      stickers=sticker_text,
                      sticker_ids=frozenset(row.id for row in stickers), own=own)


def render_reply(frame: ReplyFrame) -> ReplyContext:
    """Render an already budgeted frame without loading the chat a second time."""
    know, system, catalog, allowed = (frame.knowledge, frame.system, frame.catalog,
                                      frame.allowed)
    chat, persona = know.chat, know.persona
    stable = "\n\n".join([*know.shared_blocks(), know.timeline_block()])
    style = style_block(know.writing, no_refusals=chat.no_refusals,
                        channel=know.channel_kind, gender=persona.gender, owner=frame.own)
    user = "\n\n".join([stable, *know.volatile_blocks(), style,
                        f"# Каталог медиа\n{catalog}",
                        *([frame.stickers] if frame.stickers else []), REPLY_TURN])
    event_ids = [line.event_id for line in know.lines]
    client_lines = [line.text for line in know.lines
                    if line.kind == EventKind.MESSAGE_IN][-GUARD_CLIENT_LINES:]
    snapshot = {**know.snapshot(), "catalog": catalog, "catalog_ids": sorted(allowed)}
    return ReplyContext(
        chat_id=chat.id, persona_id=persona.id, client_id=know.client.id,
        messages=[_text_message("system", system), _text_message("user", user)],
        snapshot=snapshot, catalog=allowed, capabilities=know.capabilities,
        facts=know.facts, client_lines=client_lines,
        last_event_id=know.all_lines[-1].event_id if know.all_lines else None,
        needs_compression=know.needs_compression, event_ids=event_ids,
        stable_prefix=stable, today=know.today, writing=know.writing,
        stickers=frame.sticker_ids,
        self_known=("\n".join(b for b in (know.life.canon, know.life.films) if b)
                    if frame.own else None),
    )
