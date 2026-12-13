"""Facts of his life in a call (docs/memory.md, «Звонок»). The owner, 2026-12-08 (Dot #8328): a
reliable current source beats general memory — a call never makes up a fact of his life, and
facts taken from Vera (canon, films) are only for the owner's own chat. Synthetic data only."""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from sim.clock import FixedClock
from sim.config import Settings
from sim.db.models import Channel, Chat, ClientIdentity, Persona, PersonaCanon
from sim.domain.enums import CanonStatus, ChannelKind, ChannelStatus
from sim.domain.grammar import gendered
from sim.ports import LifeAnswer, OwnMessage, PortError
from sim.services.context.builder import CALL_RESERVE_CHARS, ContextBuilder, talk_topic
from sim.services.deps import Deps
from sim.services.life.films import FilmItem, import_films
from sim.services.memory.life import (
    CALL_FACTS_HEADING,
    CALL_FACTS_LIMIT,
    CALL_LIFE_RULE,
    CALL_OWNER_LIFE_RULE,
    LIFE_HEADING,
    CallFactsAsk,
    call_facts,
    owner_chat,
)
from sim.services.reply import ReplyService
from sim.telegram.calls.recall import RECALL_RULE
from tests.services.conftest import Fakes
from tests.services.factories import add_message, make_chat, make_persona, ok_verdict
from tests.services.test_context_builder import context_text
from tests.services.test_life_memory import FakeLifeMemory

OWNER_TG = "555000"


async def dima_with_facts(db: AsyncSession):
    marina = await make_persona(db)
    dima = await make_persona(db, name="Дима", gender="male", prompt="Ты Дима.")
    db.add_all([
        PersonaCanon(persona_id=dima.id, fact="Дима пересматривал Дюну", source="vera",
                     vera_event_ids=[501], status=CanonStatus.ACTIVE),
        PersonaCanon(persona_id=dima.id, fact="Дима пьёт кофе без сахара", source="invented",
                     status=CanonStatus.ACTIVE)])
    await import_films(db, dima.id, [FilmItem(title="Джентльмены", year=2019, favorite=True)],
                       "vera")
    await db.flush()
    stranger = await make_chat(db, dima, name="Олег", external_id="777000")
    owner = await make_chat(db, dima, name="Дима", external_id=OWNER_TG)
    hers = await make_chat(db, marina, name="Петя")
    return marina, dima, stranger, owner, hers


def sim_dima(monkeypatch: pytest.MonkeyPatch, persona_id: int) -> None:
    """The factual rule is for SIM Dima (persona 2 in production); a test persona has its own id."""
    monkeypatch.setattr("sim.services.memory.life.FACTUAL_PERSONA_IDS", frozenset({persona_id}))


def configured(settings: Settings, dima_id: int, *, owners: bool = True) -> Settings:
    return settings.model_copy(update={"vera_memory": {dima_id: 18},
                                       "vera_owners": {dima_id: OWNER_TG} if owners else {}})


async def test_a_call_never_makes_up_his_life(db: AsyncSession, clock: FixedClock,
                                              settings: Settings,
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    _, dima, stranger, _, hers = await dima_with_facts(db)
    sim_dima(monkeypatch, dima.id)
    builder = ContextBuilder(clock, configured(settings, dima.id))

    his = (await builder.for_call(db, stranger.id)).system
    her = (await builder.for_call(db, hers.id)).system

    assert gendered(CALL_LIFE_RULE, "male") in his and "## Проверяемые факты" in his
    assert "«не помню точно»" in his and "Не называй наугад имена" in his
    assert "Твоя настоящая жизнь" not in her and "Проверяемые факты" not in her   # Marina


async def test_in_his_own_call_her_planned_day_is_not_his_day(
        db: AsyncSession, clock: FixedClock, settings: Settings,
        monkeypatch: pytest.MonkeyPatch) -> None:
    """Call 39: «with Igor at the menu» came from the planner. When the owner calls, the plan
    shows only whether he is free; what he did comes from his memory or «не помню точно»."""
    _, dima, stranger, owner, _ = await dima_with_facts(db)
    sim_dima(monkeypatch, dima.id)
    builder = ContextBuilder(clock, configured(settings, dima.id))

    own = (await builder.for_call(db, owner.id)).system
    other = (await builder.for_call(db, stranger.id)).system

    assert gendered(CALL_OWNER_LIFE_RULE, "male") in own and "## Проверяемые факты" in own
    assert "придуманный набросок" in own and "инструмент recall" in own
    assert gendered(CALL_LIFE_RULE, "male") not in own
    assert "придуманный набросок" not in other and gendered(CALL_LIFE_RULE, "male") in other


async def test_vera_facts_only_in_the_owners_own_call(db: AsyncSession, clock: FixedClock,
                                                      settings: Settings) -> None:
    """Dot #8328: canon with source=vera only within the scope of the person on the line; the
    invented canon is his persona and goes everywhere."""
    _, dima, stranger, owner, _ = await dima_with_facts(db)
    builder = ContextBuilder(clock, configured(settings, dima.id))

    to_stranger = (await builder.for_call(db, stranger.id)).system
    to_owner = (await builder.for_call(db, owner.id)).system

    assert "пересматривал Дюну" not in to_stranger and "Джентльмены" not in to_stranger
    assert "кофе без сахара" in to_stranger
    assert "пересматривал Дюну" in to_owner and "Джентльмены" in to_owner
    assert "кофе без сахара" in to_owner


async def test_no_owner_configured_means_no_vera_facts_in_any_call(
        db: AsyncSession, clock: FixedClock, settings: Settings,
        monkeypatch: pytest.MonkeyPatch) -> None:
    """The owner's chat is known from the server config only; without it — fail closed."""
    _, dima, stranger, owner, _ = await dima_with_facts(db)
    sim_dima(monkeypatch, dima.id)
    builder = ContextBuilder(clock, configured(settings, dima.id, owners=False))

    for chat in (stranger, owner):
        system = (await builder.for_call(db, chat.id)).system
        assert "пересматривал Дюну" not in system and "Джентльмены" not in system
        assert "кофе без сахара" in system and "## Проверяемые факты" in system



async def test_a_stranger_chat_gets_nothing_private_from_vera(
        db: AsyncSession, clock: FixedClock, settings: Settings) -> None:
    """Dot #8341: a person who is not the owner gets nothing private — no «вспомни» rule, no
    canon or films taken from Vera — in the chat as in the call; the owner's chat keeps them."""
    _, dima, stranger, owner, _ = await dima_with_facts(db)
    builder = ContextBuilder(clock, configured(settings, dima.id))

    to_stranger = context_text(await builder.for_reply(db, stranger.id))
    to_owner = context_text(await builder.for_reply(db, owner.id))

    assert "## Твоя настоящая жизнь" not in to_stranger
    assert "пересматривал Дюну" not in to_stranger and "Джентльмены" not in to_stranger
    assert "кофе без сахара" in to_stranger
    assert "## Твоя настоящая жизнь" in to_owner
    assert "пересматривал Дюну" in to_owner and "Джентльмены" in to_owner


async def test_a_stranger_turn_never_asks_vera(db: AsyncSession, deps: Deps, fakes: Fakes,
                                               clock: FixedClock) -> None:
    _, dima, stranger, owner, _ = await dima_with_facts(db)
    memory = FakeLifeMemory()
    vera = replace(deps, settings=configured(deps.settings, dima.id), life_memory=memory)
    for chat in (stranger, owner):
        await add_message(db, chat, "какой фильм последний смотрел?",
                          at=clock.now() - timedelta(minutes=1))
    recall = json.dumps({"messages": [], "recall": {"query": "фильм"}})
    answer = json.dumps({"messages": [{"type": "text", "text": "не помню точно"}]},
                        ensure_ascii=False)
    fakes.llm.script("reply-model", recall, answer, recall, answer,
                     ok_verdict())                 # the owner's guard: the reply's route
    fakes.llm.script("guard-model", ok_verdict())

    await ReplyService(vera).run(stranger.id)
    assert memory.asked == []
    await ReplyService(vera).run(owner.id)
    assert memory.asked == [("фильм", 18, 8)]
    recalled = [call["messages"][-1].parts[0].text or ""
                for call in fakes.llm.calls_for("reply-model")]
    assert LIFE_HEADING not in recalled[1] and "Джентльмены" not in recalled[1]
    assert LIFE_HEADING in recalled[3]


async def messenger_chat(db: AsyncSession, persona: Persona, client_id: int, kind: ChannelKind,
                         external_id: str) -> Chat:
    """A chat of the same client in another messenger (one client over many messengers)."""
    channel = Channel(persona_id=persona.id, kind=kind, title=kind.value,
                      status=ChannelStatus.CONNECTED)
    db.add(channel)
    await db.flush()
    db.add(ClientIdentity(client_id=client_id, persona_id=persona.id, channel_kind=kind,
                          external_id=external_id))
    chat = Chat(persona_id=persona.id, client_id=client_id, channel_id=channel.id,
                ai_enabled=True, needs_operator=False, unread_count=0, summary="")
    db.add(chat)
    await db.flush()
    return chat


@pytest.mark.parametrize("kind", [ChannelKind.WHATSAPP, ChannelKind.INSTAGRAM])
async def test_the_owners_other_messengers_get_nothing_from_vera(
        db: AsyncSession, clock: FixedClock, settings: Settings, kind: ChannelKind) -> None:
    """Dot #8346: not by client — the same client (the owner) in WhatsApp or Instagram is
    another chat: no Vera rule, no Vera canon or films, in the chat and in the call."""
    _, dima, _, owner, _ = await dima_with_facts(db)
    other = await messenger_chat(db, dima, owner.client_id, kind, "84900000000")
    config = configured(settings, dima.id)
    builder = ContextBuilder(clock, config)

    assert await owner_chat(db, config, dima.id, owner)
    assert not await owner_chat(db, config, dima.id, other)
    text = context_text(await builder.for_reply(db, other.id))
    call = (await builder.for_call(db, other.id)).system
    for seen in (text, call):
        assert "пересматривал Дюну" not in seen and "Джентльмены" not in seen
        assert "кофе без сахара" in seen
    assert "## Твоя настоящая жизнь" not in text


async def test_a_merged_client_is_the_owner_only_by_this_dialogs_peer(
        db: AsyncSession, settings: Settings) -> None:
    """A client merged from two Telegram accounts: the chat talks to its first identity (as
    delivery addresses it); the owner's id as a second identity does not open Vera. (Within one
    persona the owner's id belongs to one client only: a unique constraint.)"""
    dima = await make_persona(db, name="Дима", gender="male", prompt="Ты Дима.")
    merged = await make_chat(db, dima, name="Олег", external_id="777123")
    db.add(ClientIdentity(client_id=merged.client_id, persona_id=dima.id,
                          channel_kind=ChannelKind.TELEGRAM_USER, external_id=OWNER_TG))
    await db.flush()
    assert not await owner_chat(db, configured(settings, dima.id), dima.id, merged)


async def test_another_personas_chat_with_the_owner_gets_nothing(
        db: AsyncSession, settings: Settings) -> None:
    marina, dima, _, _, _ = await dima_with_facts(db)
    hers = await make_chat(db, marina, name="Дима", external_id=OWNER_TG)
    config = configured(settings, dima.id)
    assert not await owner_chat(db, config, marina.id, hers)       # not in SIM_VERA_OWNERS
    assert not await owner_chat(db, config, dima.id, hers)         # not Dima's chat


class SlowVera:
    """Vera's retrieval: answers `found`, or holds (and sees the cancel), or fails."""

    def __init__(self, found: list[OwnMessage] | None = None, *, hold: bool = False,
                 error: Exception | None = None) -> None:
        self.found, self.hold, self.error = found or [], hold, error
        self.asked: list[tuple[str, int, int]] = []
        self.cancelled = False

    async def live_messages(self, query: str, *, author_id: int,
                            limit: int) -> list[OwnMessage]:
        self.asked.append((query, author_id, limit))
        if self.hold:
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        if self.error is not None:
            raise self.error
        return self.found

    async def think(self, query: str, *, author_id: int, limit: int) -> LifeAnswer:
        raise AssertionError("a call never asks Vera to think")


async def test_a_fresh_fact_goes_into_the_call(settings: Settings) -> None:
    vera = SlowVera([OwnMessage(day="2026-07-01", text="летом были в Далате, холодно)",
                                event_id=900),
                     OwnMessage(day="2026-07-02", text="карта 4276 3800 1234 5678")])
    pack = await call_facts(vera, configured(settings, 2), CallFactsAsk(2, "где отдыхал летом"))
    assert pack.startswith(CALL_FACTS_HEADING)
    assert "- 2026-07-01 [событие 900]: летом были в Далате, холодно)" in pack
    assert "4276" not in pack and "[скрыто]" in pack                     # redacted (PR 260)
    assert vera.asked == [("где отдыхал летом", 18, CALL_FACTS_LIMIT)]


async def test_the_largest_facts_and_the_recall_rule_fit_the_calls_reserve(
        settings: Settings) -> None:
    """Call 38: what is added after the build never pushes the call over the live limit."""
    long = [OwnMessage(day="2026-07-01", text="слово " * 200, event_id=900000 + n)
            for n in range(CALL_FACTS_LIMIT * 2)]
    config = configured(settings, 2)
    biggest = max([await call_facts(SlowVera(long), config, CallFactsAsk(2, "x", spoken=spoken))
                   for spoken in (False, True)], key=len)
    assert len(f"\n\n{biggest}") + len(RECALL_RULE) < CALL_RESERVE_CHARS


async def test_a_slow_vera_is_cut_and_cancelled_in_a_call(settings: Settings,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    """Timeout: no section (the call rule then says «не помню / уточни»), and the request does
    not hang on."""
    monkeypatch.setattr("sim.services.memory.life.CALL_FACTS_TIMEOUT_S", 0.05)
    vera = SlowVera(hold=True)
    started = asyncio.get_running_loop().time()
    pack = await call_facts(vera, configured(settings, 2), CallFactsAsk(2, "кто такой Вадим"))
    assert pack == "" and vera.cancelled
    assert asyncio.get_running_loop().time() - started < 1.0


async def test_nothing_found_vera_down_or_no_vera_persona_give_no_section(
        settings: Settings) -> None:
    config = configured(settings, 2)
    assert await call_facts(SlowVera([]), config, CallFactsAsk(2, "отпуск")) == ""
    assert await call_facts(SlowVera(error=PortError("Вера не ответила")), config,
                            CallFactsAsk(2, "отпуск")) == ""
    other = SlowVera([OwnMessage(day="2026-07-01", text="что-то")])
    assert await call_facts(other, config, CallFactsAsk(1, "отпуск")) == ""     # not a Vera one
    assert await call_facts(other, config, CallFactsAsk(2, "   ")) == ""        # nothing to ask
    assert other.asked == []


async def test_a_similar_record_without_the_answer_is_marked_as_no_answer(
        settings: Settings) -> None:
    """Dot #8375: found by the words of the chat, but it does not answer the question — the
    section says so and tells to say «не помню» or ask, and states only what the line says."""
    vera = SlowVera([OwnMessage(day="2025-08-01", text="Далат красивый, надо как-нибудь")])
    pack = await call_facts(vera, configured(settings, 2), CallFactsAsk(2, "Далат"))
    assert "ответа на вопрос в них может не быть" in pack
    assert "не помнишь, или уточни" in pack
    assert pack.endswith("- 2025-08-01: Далат красивый, надо как-нибудь")


async def test_only_the_owners_call_asks_for_facts(db: AsyncSession, clock: FixedClock,
                                                   settings: Settings) -> None:
    _, dima, stranger, owner, hers = await dima_with_facts(db)
    await add_message(db, owner, "[ага] а где ты летом отдыхал?", at=clock.now())
    builder = ContextBuilder(clock, configured(settings, dima.id))

    own = await builder.for_call(db, owner.id)
    assert own.facts == CallFactsAsk(dima.id, "[ага] а где ты летом отдыхал?")
    for chat in (stranger, hers):
        assert (await builder.for_call(db, chat.id)).facts is None
    no_owner = ContextBuilder(clock, configured(settings, dima.id, owners=False))
    assert (await no_owner.for_call(db, owner.id)).facts is None


def test_the_talk_topic_drops_the_line_heads() -> None:
    lines = [SimpleNamespace(text=f"[08.12 10:0{i}] Дима: строка {i}") for i in range(5)]
    assert talk_topic(lines) == "строка 2 строка 3 строка 4"
    assert talk_topic([]) == ""
