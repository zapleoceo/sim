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

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace

from sqlalchemy.ext.asyncio import AsyncSession

from sim.db.models import Chat, Persona
from sim.domain.agents import AgentKey, agent_config
from sim.domain.grammar import gendered
from sim.ports import AUTO_TIER
from sim.services.context.budget import CHARS_PER_TOKEN, estimate_tokens
from sim.services.context.catalog import KIND_WORDS, catalog_text
from sim.services.context.instructions import (
    CALL_NUDGE,
    CALL_OUT_ANY,
    CALL_OUT_RULES,
    CALL_PICKUP,
    CALL_RULES,
    DEFAULT_NUDGE,
    DEFAULT_PICKUP,
)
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
from sim.services.context.render import TimelineLine
from sim.services.context.reply_context import (
    GUARD_CLIENT_LINES,
    ReplyContext,
    ReplyFrame,
    build_reply_frame,
    render_reply,
)
from sim.services.memory.life import (
    CALL_LIFE_RULE,
    CALL_OWNER_LIFE_RULE,
    CallFactsAsk,
    use_factual_life,
)
from sim.services.stickers import chat_stickers, stickers_block
from sim.services.voices import call_clone, voice_for_calls
from sim.services.writing import style_block, writing_mode

log = logging.getLogger(__name__)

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

# The live model takes a system text of at most 60 000 characters (the Broker refuses a longer
# one, call 38). The facts found while it rings and the recall rule are added after the build.
CALL_SYSTEM_MAX_CHARS = 60_000
CALL_RESERVE_CHARS = 4_000
CALL_CONTEXT_MAX_CHARS = CALL_SYSTEM_MAX_CHARS - CALL_RESERVE_CHARS
CALL_CONTEXT_TOKENS = int(CALL_CONTEXT_MAX_CHARS / CHARS_PER_TOKEN)


@dataclass
class CallContext:
    system: str
    greeting: str
    language: str
    voice: str
    model: str
    max_seconds: int
    key_tier: str = AUTO_TIER       # «Звонок» (docs/agents.md)
    speed: float = 1.0              # persona.call_speed: her speech is stretched in the call
    record: bool = False            # persona.call_recording: the talk is recorded
    phone_sound: bool = False       # persona.call_phone_sound: her voice sounds like a phone
    # persona.call_clone_voice: her cloned voice re-speaks the live model's words ("" = off)
    clone_voice: str = ""
    nudge: str = ""                 # one more short «алло» when he is silent at the start
    # The owner's own chat of a Vera persona: what to look up while the phone rings
    # (docs/memory.md, «Звонок»); None — no facts from Vera in this call.
    facts: CallFactsAsk | None = None


class ContextBuilder(KnowledgeLoader):
    """Public interface used by the reply, memory and call services."""

    async def reply_frame(self, session: AsyncSession, chat_id: int) -> ReplyFrame:
        return await build_reply_frame(self, session, chat_id)

    async def for_reply(self, session: AsyncSession, chat_id: int) -> ReplyContext:
        return render_reply(await self.reply_frame(session, chat_id))

    # --- calls ----------------------------------------------------------------------------

    async def for_call(self, session: AsyncSession, chat_id: int, *,
                       outgoing_topic: str | None = None) -> CallContext:
        """The live model's context. `outgoing_topic` = she is the one calling
        (docs/initiative.md): she knows why, waits for his «алло» and says it, so there is no
        typed greeting."""
        chat = await session.get(Chat, chat_id)
        if chat is None:
            raise ChatNotFound(f"chat {chat_id} not found")
        persona = await session.get(Persona, chat.persona_id)
        if persona is None:
            raise ChatNotFound(f"chat {chat_id} has no persona")
        rules = CALL_RULES if outgoing_topic is None else (
            CALL_RULES + "\n" + CALL_OUT_RULES.format(topic=outgoing_topic.strip()
                                                      or CALL_OUT_ANY))
        # A persona built on a real person (docs/memory.md, «Звонок»): facts from Vera only in
        # the owner's own chat; SIM Dima also gets the factual rule in the call.
        real, own = await self.vera_scope(session, persona.id, chat)
        if use_factual_life(self.settings, persona.id):
            rules += CALL_OWNER_LIFE_RULE if own else CALL_LIFE_RULE
        head = f"{persona.prompt.strip()}\n\n{gendered(rules, persona.gender)}".strip()
        know = await self.knowledge(session, chat_id, fixed_tokens=estimate_tokens(head),
                                    source_facts=own or not real,
                                    budget_tokens=CALL_CONTEXT_TOKENS)
        live = agent_config(persona, AgentKey.LIVE)
        return CallContext(
            system=call_system(head, know),
            greeting=("" if outgoing_topic is not None
                      else gendered(CALL_PICKUP.get(persona.language, DEFAULT_PICKUP),
                                    persona.gender)),
            nudge=CALL_NUDGE.get(persona.language, DEFAULT_NUDGE),
            language=persona.language, voice=voice_for_calls(persona.voice_id), model=live.model,
            max_seconds=self.settings.call_max_seconds, key_tier=live.key_tier,
            speed=float(persona.call_speed or 1.0), record=bool(persona.call_recording),
            phone_sound=bool(persona.call_phone_sound),
            clone_voice=call_clone(persona.voice_id, bool(persona.call_clone_voice)),
            facts=CallFactsAsk(persona.id, talk_topic(know.lines)) if own else None,
        )


def call_system(head: str, know: Knowledge, limit: int = CALL_CONTEXT_MAX_CHARS) -> str:
    """The call's system text within the live model's limit: the oldest lines of today go
    first; past the limit with no line left, the text is cut (logged, never a failed call)."""
    def joined(k: Knowledge) -> str:
        return "\n\n".join([head, *k.shared_blocks(), k.timeline_block(), *k.volatile_blocks()])

    system = joined(know)
    while len(system) > limit and know.lines:
        excess, drop = len(system) - limit, 0
        while drop < len(know.lines) and excess > 0:
            excess -= len(know.lines[drop].text) + 1
            drop += 1
        know = replace(know, lines=know.lines[drop:])
        system = joined(know)
    if len(system) > limit:
        log.warning("call system over %s characters without a timeline: cut", limit)
        system = system[:limit]
    return system


LINE_HEAD = re.compile(r"^\[[^\]]*\]\s*[^:]{1,60}:\s*")
TOPIC_LINES = 3


def talk_topic(lines: Sequence[TimelineLine]) -> str:
    """The latest lines without their «[time] Name:» heads — what a call's facts are about."""
    return " ".join(LINE_HEAD.sub("", line.text) for line in lines[-TOPIC_LINES:]).strip()
