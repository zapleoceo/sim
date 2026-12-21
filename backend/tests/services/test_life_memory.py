"""«Память Веры» (docs/memory.md): a persona in SIM_VERA_MEMORY remembers its life by the real
person's own messages, through the same `recall` as «а помнишь…?»; every other persona never
reaches Vera and its rules do not mention it."""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field, replace
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sim.clock import FixedClock
from sim.config import Settings
from sim.db.models import LlmCall
from sim.domain.enums import LlmPurpose, RunStatus
from sim.domain.grammar import gendered
from sim.ports import LifeAnswer, OwnMessage, PortError
from sim.services.context.builder import ContextBuilder
from sim.services.deps import Deps
from sim.services.memory.life import (
    LIFE_HEADING,
    LIFE_NOTE,
    LIFE_NOTHING,
    LIFE_RULE,
    life_author,
    mask_life,
    recall_life,
    redact,
)
from sim.services.memory.recall import ANSWER_LIFE, ANSWER_NOW
from sim.services.reply import ReplyService
from tests.services.conftest import Fakes
from tests.services.factories import (
    add_message,
    all_rows,
    make_chat,
    make_persona,
    ok_verdict,
    plan_json,
)

DUNE = OwnMessage(day="2026-06-28", text="вчера смотрели Дюну, огонь )")


@dataclass
class FakeLifeMemory:
    found: list[OwnMessage] = field(default_factory=lambda: [DUNE])
    error: Exception | None = None
    delay_s: float = 0.0
    asked: list[tuple[str, int, int]] = field(default_factory=list)
    summary: str = ""
    thought: list[str] = field(default_factory=list)       # queries of the full mode

    async def own_messages(self, query: str, *, author_id: int,
                           limit: int) -> list[OwnMessage]:
        self.asked.append((query, author_id, limit))
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        if self.error is not None:
            raise self.error
        return self.found

    async def think(self, query: str, *, author_id: int, limit: int) -> LifeAnswer:
        self.thought.append(query)
        return LifeAnswer(summary=self.summary,
                          messages=await self.own_messages(query, author_id=author_id,
                                                           limit=limit))


OWNER_TG = "555000"          # the owner's own Telegram id: Vera only in his chat (Dot #8341)


def vera_settings(settings: Settings, persona_id: int, **extra: object) -> Settings:
    return settings.model_copy(update={"vera_memory": {persona_id: 18},
                                       "vera_owners": {persona_id: OWNER_TG}, **extra})


async def test_only_a_persona_in_the_config_reaches_vera(settings: Settings) -> None:
    memory = FakeLifeMemory()
    configured = vera_settings(settings, 2)

    assert life_author(configured, 2) == 18 and life_author(configured, 1) is None
    other = await recall_life(memory, configured, 1, "фильм", "female")
    no_query = await recall_life(memory, configured, 2, "  ", "male")
    no_vera = await recall_life(None, configured, 2, "фильм", "male")

    assert other.text == no_query.text == no_vera.text == ""
    assert memory.asked == []


async def test_his_own_messages_and_how_to_answer(settings: Settings) -> None:
    memory = FakeLifeMemory()

    life = await recall_life(memory, vera_settings(settings, 2), 2, " фильм ", "male")

    assert memory.asked == [("фильм", 18, 8)]
    assert life.text.startswith(LIFE_HEADING)
    assert "- 2026-06-28: вчера смотрели Дюну, огонь )" in life.text
    assert "Это ты сам писал" in life.text and "⟨" not in life.text
    assert "Предложил фильм — не значит посмотрел" in life.text
    assert "запиши придуманное в canon" not in life.text
    assert life.request == {"query": "фильм", "think": False, "found": 1, "events": [],
                            "covered": False}         # «фильм» is not in «смотрели Дюну»


async def test_vera_down_or_slow_dima_does_not_invent(settings: Settings) -> None:
    down = await recall_life(FakeLifeMemory(error=PortError("Вера не ответила")),
                             vera_settings(settings, 2), 2, "еда", "male")
    slow = await recall_life(FakeLifeMemory(delay_s=1.0),
                             vera_settings(settings, 2, vera_timeout_s=0.05), 2, "еда", "male")

    for life in (down, slow):
        assert LIFE_NOTHING in life.text and "не помню точно" in life.text
        assert "уверенно и правдоподобно додумай" not in life.text
        assert life.request["found"] == 0 and life.request["error"]


async def test_the_rule_is_only_in_the_rules_of_a_vera_persona(
        db: AsyncSession, settings: Settings, clock: FixedClock) -> None:
    marina = await make_persona(db)
    dima = await make_persona(db, name="Дима", gender="male", prompt="Ты Дима.")
    marina_chat = await make_chat(db, marina)
    dima_chat = await make_chat(db, dima, name="Дима", external_id=OWNER_TG)
    stranger = await make_chat(db, dima, name="Олег")
    builder = ContextBuilder(clock, vera_settings(settings, dima.id))

    dima_frame = await builder.reply_frame(db, dima_chat.id)
    marina_frame = await builder.reply_frame(db, marina_chat.id)
    stranger_frame = await builder.reply_frame(db, stranger.id)

    assert "## Твоя настоящая жизнь" in dima_frame.system
    assert "## Твоя настоящая жизнь" not in stranger_frame.system      # not the owner's chat
    assert "## Твоя настоящая жизнь" not in marina_frame.system
    assert LIFE_RULE.strip().splitlines()[0] == "## Твоя настоящая жизнь"


async def test_the_reply_recalls_his_life_and_answers(db: AsyncSession, deps: Deps,
                                                      fakes: Fakes, clock: FixedClock) -> None:
    dima = await make_persona(db, name="Дима", gender="male", prompt="Ты Дима.")
    chat = await make_chat(db, dima, name="Дима", external_id=OWNER_TG)
    await add_message(db, chat, "какой фильм последний смотрел?",
                      at=clock.now() - timedelta(minutes=1))
    memory = FakeLifeMemory()
    vera_deps = replace(deps, settings=vera_settings(deps.settings, dima.id),
                        life_memory=memory)
    fakes.llm.script("reply-model",
                     json.dumps({"messages": [], "recall": {"query": "фильм"}}),
                     plan_json({"type": "text", "text": "Дюну пересматривал, огонь )"}))
    fakes.llm.script("reply-model", ok_verdict())     # the guard: the reply's route (owner)

    result = await ReplyService(vera_deps).run(chat.id)

    assert result.status == RunStatus.SENT
    assert memory.asked == [("фильм", 18, 8)]
    second = fakes.llm.calls_for("reply-model")[1]["messages"][-1].parts[0].text or ""
    assert "Ты вспоминал, когда речь шла о «фильм»." in second
    assert "- 2026-06-28: вчера смотрели Дюну, огонь )" in second
    assert second.endswith(ANSWER_LIFE) and ANSWER_NOW not in second
    assert "Ничего не вспомнилось" not in second


async def test_owner_prompt_grounded_before_first_draft(
    db: AsyncSession, deps: Deps, fakes: Fakes, clock: FixedClock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    dima = await make_persona(db, name="Дима", gender="male", prompt="Ты Дима.")
    monkeypatch.setattr("sim.services.memory.life.FACTUAL_PERSONA_IDS", {dima.id})
    chat = await make_chat(db, dima, name="Дима", external_id=OWNER_TG)
    await add_message(db, chat, "какой фильм?", at=clock.now() - timedelta(minutes=1))
    memory = FakeLifeMemory()
    configured = vera_settings(deps.settings, dima.id, vera_think=True)
    service = ReplyService(replace(deps, settings=configured, life_memory=memory))
    fakes.llm.script("reply-model", plan_json({"type": "text", "text": "Дюну"}), ok_verdict())
    await service.run(chat.id)
    assert len(memory.thought) == 1 and "какой фильм?" in memory.thought[0]
    first = fakes.llm.calls_for("reply-model")[0]["messages"]
    assert LIFE_HEADING in first[-1].parts[0].text


async def test_another_persona_recalls_without_vera(db: AsyncSession, deps: Deps,
                                                    fakes: Fakes, clock: FixedClock) -> None:
    marina = await make_persona(db)
    chat = await make_chat(db, marina)
    await add_message(db, chat, "какой фильм последний смотрела?",
                      at=clock.now() - timedelta(minutes=1))
    memory = FakeLifeMemory()
    # Vera is wired and configured, but for another persona.
    vera_deps = replace(deps, settings=vera_settings(deps.settings, marina.id + 1000),
                        life_memory=memory)
    fakes.llm.script("reply-model",
                     json.dumps({"messages": [], "recall": {"query": "фильм"}}),
                     plan_json({"type": "text", "text": "не помню уже"}))
    fakes.llm.script("guard-model", ok_verdict())

    await ReplyService(vera_deps).run(chat.id)

    assert memory.asked == []
    second = fakes.llm.calls_for("reply-model")[1]["messages"][-1].parts[0].text or ""
    assert LIFE_HEADING not in second and second.endswith(ANSWER_NOW)
    assert "Ты вспоминала" in second


async def test_vera_thinks_when_the_server_says_so(settings: Settings) -> None:
    """The owner (2026-12-06): «Дай Вере думать в переписках без лимита» — SIM_VERA_THINK asks
    Vera's full mode (search, her answer, agent steps); her summary is data, not his words."""
    memory = FakeLifeMemory(summary="Дима часто пересматривает старые боевики со Сталлоне.")
    thinking = vera_settings(settings, 2, vera_think=True, vera_timeout_s=90)

    life = await recall_life(memory, thinking, 2, "фильм", "male")

    assert memory.thought == ["фильм"]
    assert "Что подсказывает твоя память (сводка, не твои слова): Дима часто" in life.text
    assert "- 2026-06-28: вчера смотрели Дюну, огонь )" in life.text
    assert life.request["think"] is True and life.request["found"] == 1
    quick = await recall_life(FakeLifeMemory(), vera_settings(settings, 2), 2, "фильм", "male")
    assert "Что подсказывает" not in quick.text and quick.request["think"] is False


def test_what_he_picked_is_his_and_is_named() -> None:
    """The owner, 2026-12-07: «Фильмы брать из памяти, там должны быть» — the films he chose for
    the open-air screenings are films he watched; Vera's «the announcement does not confirm a
    viewing» must not end in «не знаю»."""
    note = gendered(LIFE_NOTE, "male")
    assert "Что ты сам выбирал, ставил, ждал, советовал или хвалил, — твоё" in note
    assert "называй прямо, по названию" in note and "не повод отвечать «не знаю»" in note
    rule = gendered(LIFE_RULE, "female")
    assert "В query спрашивай о своих выборах и вкусах" in rule
    assert "«фильмы, которые выбирала и хвалила»" in rule


@pytest.mark.parametrize(("text", "kept"), [
    ("карта 4276 3800 1234 5678, скинь сюда", "карта [скрыто], скинь сюда"),
    ("звони +84 90 123 45 67 после обеда", "звони [скрыто] после обеда"),
    ("паспорт 4510 123456", "паспорт [скрыто]"),
    ("счёт 40817810099910004312", "счёт [скрыто]"),
    ("IBAN DE89 3704 0044 0532 0130 00 пришлю", "IBAN [скрыто] пришлю"),
    ("пиши на dima.test@example.com", "пиши на [скрыто]"),
    ("пароль: Qwerty123!, логин тот же", "пароль: [скрыто] логин тот же"),
    ("ключ sk-proj-abcDEF1234567890xyz в конфиге", "ключ [скрыто] в конфиге"),
    ("токен = ghp_16C7e42F292c6912E7710c838347Ae178B4a", "токен = [скрыто]"),
    # His ordinary life stays as it is: dates, prices, years, film titles.
    ("2026-06-28 смотрели Дюну, билет 150 000 донгов", None),
    ("код ревью — огонь, «Миссия невыполнима 7» тоже", None),
])
def test_his_details_are_hidden_before_the_context(text: str, kept: str | None) -> None:
    """Audit К3: card, account and phone numbers, passports, IBAN, e-mail, passwords and keys
    from his messages never reach the reply model."""
    assert redact(text) == (kept if kept is not None else text)


async def test_vera_hides_his_details_in_the_section(settings: Settings) -> None:
    memory = FakeLifeMemory(found=[OwnMessage(day="2026-06-28", text="кидай на 4276380012345678")],
                            summary="его почта dima.test@example.com")
    life = await recall_life(memory, vera_settings(settings, 2, vera_think=True), 2, "деньги",
                             "male")
    assert "4276" not in life.text and "@" not in life.text and "[скрыто]" in life.text


def test_the_log_keeps_only_the_size_of_his_messages() -> None:
    section = "\n".join([LIFE_HEADING, "- 2026-06-28: вчера смотрели Дюну", "- кофе с Олегом",
                         "Это ты сам писал…"])
    logged = mask_life(f"# Из памяти\nо фильмах\n\n{section}\n## Из фильмотеки\n- «Дюна»")
    assert "Дюну" not in logged and "Олегом" not in logged
    assert "[источник vera: 2 сообщения, " in logged
    assert logged.startswith("# Из памяти\nо фильмах")
    assert logged.endswith("\n## Из фильмотеки\n- «Дюна»")
    assert mask_life("обычный текст без Веры") == "обычный текст без Веры"


async def test_the_reply_log_has_no_text_from_vera(db: AsyncSession, deps: Deps, fakes: Fakes,
                                                   clock: FixedClock) -> None:
    """Audit К3: the model sees his messages, `llm_call.request` only their count and size."""
    dima = await make_persona(db, name="Дима", gender="male", prompt="Ты Дима.")
    chat = await make_chat(db, dima, name="Дима", external_id=OWNER_TG)
    await add_message(db, chat, "какой фильм последний смотрел?",
                      at=clock.now() - timedelta(minutes=1))
    vera_deps = replace(deps, settings=vera_settings(deps.settings, dima.id),
                        life_memory=FakeLifeMemory())
    fakes.llm.script("reply-model",
                     json.dumps({"messages": [], "recall": {"query": "фильм"}}),
                     plan_json({"type": "text", "text": "Дюну пересматривал, огонь )"}))
    fakes.llm.script("reply-model", ok_verdict())     # the guard: the reply's route (owner)

    await ReplyService(vera_deps).run(chat.id)

    sent = fakes.llm.calls_for("reply-model")[1]["messages"][-1].parts[0].text or ""
    assert "вчера смотрели Дюну" in sent
    logged = [json.dumps(c.request, ensure_ascii=False) for c in await all_rows(
        db, select(LlmCall).where(LlmCall.purpose == LlmPurpose.REPLY).order_by(LlmCall.id))]
    assert len(logged) == 2 and all("вчера смотрели Дюну" not in r for r in logged)
    assert "[источник vera: 1 сообщение, " in logged[1]


async def test_marina_never_sees_anything_of_vera(db: AsyncSession, deps: Deps, fakes: Fakes,
                                                  clock: FixedClock) -> None:
    """Isolation (audit К3): Vera wired and on for СимДима — Marina's every model call has no
    «Из твоей жизни», no Vera rule, no event marks, and Vera is never asked."""
    marina = await make_persona(db)
    dima = await make_persona(db, name="Дима", gender="male", prompt="Ты Дима.")
    chat = await make_chat(db, marina)
    await add_message(db, chat, "что любишь смотреть? помнишь, что я советовал?",
                      at=clock.now() - timedelta(minutes=1))
    memory = FakeLifeMemory()
    vera_deps = replace(deps, settings=vera_settings(deps.settings, dima.id), life_memory=memory)
    fakes.llm.script("reply-model",
                     json.dumps({"messages": [], "recall": {"query": "фильмы"}}),
                     plan_json({"type": "text", "text": "сериалы в основном)"}))
    fakes.llm.script("guard-model", ok_verdict())

    await ReplyService(vera_deps).run(chat.id)

    assert memory.asked == [] and memory.thought == []
    texts = [p.text or "" for c in fakes.llm.calls for m in c["messages"] for p in m.parts]
    for text in texts:
        assert LIFE_HEADING not in text and "Твоя настоящая жизнь" not in text
        assert "[событие" not in text and "vera_events" not in text

async def test_strict_memory_is_not_inherited_by_other_personas(settings: Settings) -> None:
    life = await recall_life(FakeLifeMemory(), vera_settings(settings, 42), 42, "фильм", "male")
    assert "запиши придуманное в canon" in life.text
    assert "Предложил фильм — не значит посмотрел" not in life.text
