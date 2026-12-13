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
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from sim.config import Settings
from sim.db.models import (
    Call,
    Channel,
    Chat,
    ChatEvent,
    Client,
    Generation,
    MediaAsset,
    Message,
    Persona,
)
from sim.domain.agents import AgentKey, agent_config
from sim.domain.channels import spec_of
from sim.domain.enums import (
    CallStatus,
    ChannelKind,
    EventKind,
    MediaKind,
)
from sim.domain.grammar import gendered
from sim.domain.memory import notes_of
from sim.domain.passport import passport_lines, passport_of
from sim.domain.writing import DEFAULT_MODE, WritingMode, writing_profile
from sim.ports import AUTO_TIER, ChatMessage, ChatPart, ClockPort
from sim.services.capabilities import (
    Capabilities,
    capabilities_of,
    with_call_out,
    with_camera,
)
from sim.services.context.budget import (
    CHARS_PER_TOKEN,
    estimate_tokens,
    fit_newest,
    lines_tokens,
)
from sim.services.context.diary import Diary, load_diary, usable
from sim.services.context.facts import Facts, FactsInput, compute_facts, stamp, to_local
from sim.services.context.instructions import (
    CALL_NUDGE,
    CALL_OUT_ANY,
    CALL_OUT_RULES,
    CALL_PICKUP,
    CALL_RULES,
    DEFAULT_NUDGE,
    DEFAULT_PICKUP,
    FORMAT_RULES,
    REPLY_TURN,
)
from sim.services.context.other_chats import load_other_chats, other_chats_block
from sim.services.context.render import (
    GENERATION_LABELS,
    Related,
    Speakers,
    TimelineLine,
    one_line,
    render_events,
)
from sim.services.context.window import day_start, local_day
from sim.services.follow_up import lead_block
from sim.services.generation_state import active_generations, recent_shots
from sim.services.initiative import her_call_block
from sim.services.life.canon import VERA as VERA_SOURCE
from sim.services.life.films import FilmShelf
from sim.services.life.render import LifeBlocks, life_blocks
from sim.services.life.store import load_life
from sim.services.media_library import catalog_for_chat
from sim.services.memory.life import (
    CALL_LIFE_RULE,
    CALL_OWNER_LIFE_RULE,
    FACT_RULE,
    LIFE_RULE,
    CallFactsAsk,
    life_author,
    owner_chat,
    use_factual_life,
)
from sim.services.stickers import chat_stickers, stickers_block
from sim.services.voices import call_clone, voice_for_calls
from sim.services.writing import style_block, writing_mode

log = logging.getLogger(__name__)

MIN_TIMELINE_TOKENS = 2_000
# The live model takes a system text of at most 60 000 characters (the Broker refuses a longer
# one, call 38). The facts found while it rings and the recall rule are added after the build.
CALL_SYSTEM_MAX_CHARS = 60_000
CALL_RESERVE_CHARS = 4_000
CALL_CONTEXT_MAX_CHARS = CALL_SYSTEM_MAX_CHARS - CALL_RESERVE_CHARS
CALL_CONTEXT_TOKENS = int(CALL_CONTEXT_MAX_CHARS / CHARS_PER_TOKEN)
GUARD_CLIENT_LINES = 6
KIND_WORDS = {MediaKind.PHOTO: "фото", MediaKind.VIDEO: "видео"}

# The verbatim window (docs/memory.md): her whole local day, plus the conversation that crossed
# midnight, plus yesterday while its summary is not written yet, plus unanswered messages.
CARRY_OVER = timedelta(hours=2)
UNANSWERED_LOOKBACK = timedelta(days=3)
TIMELINE_HEADING = "# Лента за сегодня (дословно, по порядку)"
MORNING_NOTE = "(раньше в этот день, кратко: {text})"
TRIMMED_NOTE = "(начало дня не поместилось)"
EMPTY_TIMELINE = "(сегодня сообщений пока нет)"


class ChatNotFound(LookupError):
    pass


@dataclass
class Knowledge:
    """Everything known about the chat now; shared by every consumer."""

    persona: Persona
    client: Client
    chat: Chat
    speakers: Speakers
    facts: Facts
    capabilities: Capabilities
    client_card: str
    life: LifeBlocks                        # routine, now, story arcs, canon
    diary: Diary                            # past days and weeks, notes of the day
    today: date                             # her local date now
    window_start: datetime                  # the verbatim window starts here (UTC)
    morning: str                            # today's oldest part, compressed ("" = none)
    all_lines: list[TimelineLine]           # the whole verbatim window after the morning
    lines: list[TimelineLine]               # the part that fits the budget (newest)
    timeline_budget: int
    writing: WritingMode = DEFAULT_MODE     # how she types right now (docs/writing.md)
    # The chat's messenger: what she can send and how people write there (docs/channels.md).
    channel_kind: ChannelKind = ChannelKind.TELEGRAM_USER
    # «Он же в других мессенджерах»: the same client's other chats with her ("" = none).
    other_chats: str = ""
    # «Как ты ведёшь этого человека»: link, messengers, next touch (docs/follow-up.md).
    lead: str = ""

    @property
    def summary(self) -> str:
        """The legacy summary of the time before the diary (read-only)."""
        return self.diary.legacy

    @property
    def trimmed(self) -> bool:
        return len(self.lines) < len(self.all_lines)

    @property
    def needs_compression(self) -> bool:
        return lines_tokens(self.all_lines) > self.timeline_budget

    def shared_blocks(self) -> list[str]:
        """The stable part, most stable first: her world, the client, the past."""
        return [*self.life.shared(), f"# Собеседник\n{self.client_card}",
                *self.diary.stable_blocks(), *([self.other_chats] if self.other_chats else [])]

    def timeline_block(self) -> str:
        """Today's verbatim timeline: lines are only appended during the day."""
        parts = [TIMELINE_HEADING]
        if self.morning:
            parts.append(MORNING_NOTE.format(text=one_line(self.morning)))
        if self.trimmed:
            parts.append(TRIMMED_NOTE)
        parts += [line.text for line in self.lines] or [EMPTY_TIMELINE]
        return "\n".join(parts)

    def volatile_blocks(self) -> list[str]:
        """What changes every turn: the notes of the day, the facts of «now», how she leads him,
        her scene."""
        return [block for block in (self.diary.notes_block(), f"# Факты\n{self.facts.text}",
                                    self.lead, self.life.now) if block]

    def snapshot(self) -> dict[str, Any]:
        return {
            "routine": self.life.routine, "arcs": self.life.arcs, "canon": self.life.canon,
            "client": self.client_card, "summary": self.summary, **self.diary.snapshot(),
            "window_start": self.window_start.isoformat(), "morning": self.morning,
            "timeline": [line.text for line in self.lines],
            "event_ids": [line.event_id for line in self.lines], "trimmed": self.trimmed,
            "facts": list(self.facts.lines), "facts_values": self.facts.values,
            "now": self.life.now, "writing": writing_snapshot(self.writing),
            "channel": self.channel_kind.value, "other_chats": self.other_chats, "lead": self.lead,
        }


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


def _text_message(role: str, text: str) -> ChatMessage:
    return ChatMessage(role=role, parts=[ChatPart(text=text)])


def client_card(client: Client) -> str:
    lines = [f"Имя: {client.name or 'неизвестно'}"]
    if client.username:
        lines.append(f"Username: @{client.username}")
    if client.phone:
        lines.append(f"Телефон: {client.phone}")
    if client.timezone:
        lines.append(f"Часовой пояс: {client.timezone}")
    if client.notes.strip():
        lines.append(f"Заметки оператора: {client.notes.strip()}")
    lines.extend(passport_lines(passport_of(client.passport)))
    return "\n".join(lines)


def client_timezone(client: Client) -> str | None:
    """The client's time zone: the passport's (the operator edits it there, the writer finds it
    out), else the old profile field `client.timezone`."""
    return passport_of(client.passport).timezone or client.timezone or None


def catalog_text(available: Iterable[MediaAsset], sent: Iterable[tuple[MediaAsset, datetime]],
                 tz: str, gender: str = "female") -> str:
    lines = [gendered("Можно отправить (ещё не ⟨отправляла|отправлял⟩ в этот чат):", gender)]
    offer = [
        f"- id {asset.id} · {KIND_WORDS.get(asset.kind, 'медиа')} · "
        f"{one_line(asset.caption or asset.description or asset.file_name) or 'без подписи'}"
        + (f" · теги: {', '.join(asset.tags)}" if asset.tags else "")
        for asset in available
    ]
    lines.extend(offer or ["- ничего"])
    sent_lines = [
        f"- {KIND_WORDS.get(asset.kind, 'медиа')} "
        f"«{one_line(asset.caption or asset.description) or 'без подписи'}» — {stamp(at, tz)}"
        for asset, at in sent
    ]
    if sent_lines:
        lines.append(gendered("Уже ⟨отправляла|отправлял⟩ в этот чат (повторно не отправлять):",
                              gender))
        lines.extend(sent_lines)
    return "\n".join(lines)


async def _by_id(
    session: AsyncSession, model: type[Any], ids: set[int],
) -> dict[int, Any]:
    if not ids:
        return {}
    rows = (await session.execute(select(model).where(model.id.in_(ids)))).scalars()
    return {row.id: row for row in rows}


async def load_related(session: AsyncSession, events: list[ChatEvent]) -> Related:
    messages = await _by_id(session, Message, {e.message_id for e in events if e.message_id})
    media_ids = {e.media_id for e in events if e.media_id}
    media_ids |= {m.media_id for m in messages.values() if m.media_id}
    return Related(
        messages=messages,
        media=await _by_id(session, MediaAsset, media_ids),
        calls=await _by_id(session, Call, {e.call_id for e in events if e.call_id}),
        generations=await _by_id(session, Generation,
                                 {e.generation_id for e in events if e.generation_id}),
    )


async def load_events(session: AsyncSession, chat_id: int, *, since: datetime | None = None,
                      until: datetime | None = None,
                      after_id: int | None = None) -> list[ChatEvent]:
    """The events the agent sees, in order: created in [since, until), with id > after_id."""
    query = (select(ChatEvent)
             .where(ChatEvent.chat_id == chat_id, ChatEvent.in_context.is_(True))
             .order_by(ChatEvent.id))
    if since is not None:
        query = query.where(ChatEvent.created_at >= since)
    if until is not None:
        query = query.where(ChatEvent.created_at < until)
    if after_id is not None:
        query = query.where(ChatEvent.id > after_id)
    return list((await session.execute(query)).scalars())


async def timeline_lines(session: AsyncSession, chat_id: int, speakers: Speakers, *,
                         since: datetime | None = None, until: datetime | None = None,
                         after_id: int | None = None) -> list[TimelineLine]:
    """The rendered timeline of a period (the window, a past day, a recalled day)."""
    events = await load_events(session, chat_id, since=since, until=until, after_id=after_id)
    return render_events(events, await load_related(session, events), speakers)


def speakers_of(persona: Persona, client: Client) -> Speakers:
    return Speakers(client=client.name or client.username or "Собеседник",
                    persona=persona.name, tz=persona.timezone)


async def first_unanswered_at(session: AsyncSession, chat_id: int) -> datetime | None:
    """When the oldest client message after her last message came (None: none waiting)."""
    last_out = (select(func.max(ChatEvent.id))
                .where(ChatEvent.chat_id == chat_id, ChatEvent.kind == EventKind.MESSAGE_OUT)
                .scalar_subquery())
    return await session.scalar(
        select(func.min(ChatEvent.created_at))
        .where(ChatEvent.chat_id == chat_id, ChatEvent.kind == EventKind.MESSAGE_IN,
               ChatEvent.id > func.coalesce(last_out, 0)))


def window_start(now: datetime, tz: str, *, yesterday_ready: bool,
                 unanswered_at: datetime | None) -> datetime:
    """Where today's verbatim timeline starts (docs/memory.md): her local midnight minus
    `CARRY_OVER` (a conversation that crossed midnight); yesterday's midnight while yesterday
    has no summary yet; the oldest unanswered client message (up to `UNANSWERED_LOOKBACK`)."""
    today = local_day(now, tz)
    start = day_start(today, tz) - CARRY_OVER
    if not yesterday_ready:
        start = min(start, day_start(today - timedelta(days=1), tz))
    if unanswered_at is not None:
        start = min(start, max(unanswered_at, now - UNANSWERED_LOOKBACK))
    return start


class ContextBuilder:
    def __init__(self, clock: ClockPort, settings: Settings) -> None:
        self.clock = clock
        self.settings = settings

    # --- shared knowledge ----------------------------------------------------------------

    async def knowledge(self, session: AsyncSession, chat_id: int, *,
                        fixed_tokens: int = 0, source_facts: bool = True,
                        budget_tokens: int | None = None) -> Knowledge:
        """`fixed_tokens`: what the caller adds around the knowledge (prompt, catalog); the
        timeline gets the rest of the budget (`budget_tokens`, the reply model's by default).
        `source_facts=False`: facts taken from a private source (canon and films from Vera)
        stay out — a call outside the owner's chat."""
        chat = await session.get(Chat, chat_id)
        if chat is None:
            raise ChatNotFound(f"chat {chat_id} not found")
        persona = await session.get(Persona, chat.persona_id)
        client = await session.get(Client, chat.client_id)
        if persona is None or client is None:
            raise ChatNotFound(f"chat {chat_id} has no persona or client")
        now = self.clock.now()
        speakers = speakers_of(persona, client)
        state = await load_life(session, persona, now, full=True)
        if not source_facts:
            state = replace(state, films=FilmShelf(),
                            canon=[c for c in state.canon if c.source != VERA_SOURCE])
        channel = await session.get(Channel, chat.channel_id)
        kind = ChannelKind(channel.kind) if channel is not None else ChannelKind.TELEGRAM_USER
        caps = with_camera(capabilities_of(persona, kind),
                           state.scene() if state.has_life else None)
        caps = with_call_out(caps, await her_call_block(
            session, chat, persona, now, channel_kind=kind,
            calls_enabled=self.settings.calls_enabled))
        facts = compute_facts(await self._facts_input(session, chat, persona, client, caps))
        card = client_card(client)
        lead = await lead_block(session, chat, client, persona, now)
        life = life_blocks(state)
        today = local_day(now, persona.timezone)
        notes = notes_of(chat.day_notes, today)
        diary, days = await load_diary(session, chat.id, today, chat.summary, notes)
        others = other_chats_block(spec_of(kind).label, await load_other_chats(
            session, chat,
            lambda chat_id, since: timeline_lines(session, chat_id, speakers, since=since),
            today=today, now=now))
        start = window_start(now, persona.timezone,
                             yesterday_ready=usable(days.get(today - timedelta(days=1))),
                             unanswered_at=await first_unanswered_at(session, chat.id))
        all_lines = await timeline_lines(session, chat.id, speakers, since=start,
                                         after_id=notes.morning_until)
        fixed = fixed_tokens + estimate_tokens(
            facts.text + card + lead + notes.morning + others + "\n\n".join(
                [*life.texts(), *diary.stable_blocks(), diary.notes_block()]))
        total = self.settings.context_budget_tokens if budget_tokens is None else budget_tokens
        budget = max(total - fixed, MIN_TIMELINE_TOKENS)
        return Knowledge(
            persona=persona, client=client, chat=chat, speakers=speakers, facts=facts,
            capabilities=caps, client_card=card, life=life, diary=diary, today=today,
            window_start=start, morning=notes.morning, all_lines=all_lines,
            lines=fit_newest(all_lines, budget), timeline_budget=budget,
            writing=writing_mode(state.scene() if state.has_life else None,
                                 to_local(now, persona.timezone),
                                 writing_profile(persona.writing)),
            channel_kind=kind, other_chats=others, lead=lead,
        )

    async def _facts_input(self, session: AsyncSession, chat: Chat, persona: Persona,
                           client: Client, caps: Capabilities) -> FactsInput:
        stats = (await session.execute(
            select(ChatEvent.kind, func.count(), func.min(ChatEvent.created_at),
                   func.max(ChatEvent.created_at))
            .where(ChatEvent.chat_id == chat.id,
                   ChatEvent.kind.in_((EventKind.MESSAGE_IN, EventKind.MESSAGE_OUT,
                                       EventKind.CALL)))
            .group_by(ChatEvent.kind)
        )).all()
        by_kind = {kind: (count, first, last) for kind, count, first, last in stats}
        incoming = by_kind.get(EventKind.MESSAGE_IN, (0, None, None))
        outgoing = by_kind.get(EventKind.MESSAGE_OUT, (0, None, None))
        calls = by_kind.get(EventKind.CALL, (0, None, None))
        active_call = (await session.execute(
            select(func.count()).select_from(Call)
            .where(Call.chat_id == chat.id,
                   Call.status.in_((CallStatus.RINGING, CallStatus.ACTIVE)))
        )).scalar_one() > 0
        now = self.clock.now()
        running = (await active_generations(session, [chat.id], now)).get(chat.id, [])
        return FactsInput(
            now=now, persona_tz=persona.timezone, birth_date=persona.birth_date,
            gender=persona.gender,
            client_tz=client_timezone(client), first_contact_at=incoming[1],
            last_client_at=incoming[2],
            last_persona_at=outgoing[2], messages_count=incoming[0] + outgoing[0],
            calls_count=calls[0], active_call=active_call,
            generations=tuple(f"{GENERATION_LABELS.get(g.kind, 'медиа')} «{one_line(g.caption)}»"
                              for g in running),
            recent_shots=await recent_shots(session, persona.id),
            capabilities=caps,
        )

    # --- reply ----------------------------------------------------------------------------

    async def vera_scope(self, session: AsyncSession, persona_id: int,
                         chat: Chat) -> tuple[bool, bool]:
        """(a persona built on a real person, this chat is the owner's own private Telegram
        dialog): Vera — her search and the facts taken from her — only when both hold (fail
        closed; `owner_chat`)."""
        real = life_author(self.settings, persona_id) is not None
        return real, real and await owner_chat(session, self.settings, persona_id, chat)

    async def reply_frame(self, session: AsyncSession, chat_id: int) -> ReplyFrame:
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
        real, own = await self.vera_scope(session, persona.id, chat)
        rules = FORMAT_RULES + (LIFE_RULE if own else "")
        if use_factual_life(self.settings, persona.id):
            rules += "\n" + FACT_RULE
        system = f"{persona.prompt.strip()}\n\n{gendered(rules, persona.gender)}".strip()
        know = await self.knowledge(
            session, chat_id, fixed_tokens=estimate_tokens(system + catalog + sticker_text),
            source_facts=own or not real)
        return ReplyFrame(knowledge=know, system=system, catalog=catalog,
                          allowed={asset.id: asset.kind for asset in available},
                          stickers=sticker_text,
                          sticker_ids=frozenset(row.id for row in stickers), own=own)

    async def for_reply(self, session: AsyncSession, chat_id: int) -> ReplyContext:
        frame = await self.reply_frame(session, chat_id)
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


def writing_snapshot(writing: WritingMode) -> dict[str, Any]:
    """The writing mode as JSON for the run's record: her own manner (a pydantic model) as a
    plain dict — `asdict` keeps the model as an object, and the reply run could not be saved
    (persona 2 got a profile, PR 264)."""
    data = asdict(replace(writing, profile=None))
    data["profile"] = writing.profile.model_dump() if writing.profile is not None else None
    return data


LINE_HEAD = re.compile(r"^\[[^\]]*\]\s*[^:]{1,60}:\s*")
TOPIC_LINES = 3


def talk_topic(lines: Sequence[TimelineLine]) -> str:
    """The latest lines without their «[time] Name:» heads — what a call's facts are about."""
    return " ".join(LINE_HEAD.sub("", line.text) for line in lines[-TOPIC_LINES:]).strip()
