"""«Память Веры» (docs/memory.md): a persona in SIM_VERA_MEMORY remembers its life by the real
person's own messages, through the same `recall` as «а помнишь…?»; every other persona never
reaches Vera and its rules do not mention it."""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field, replace
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from sim.clock import FixedClock
from sim.config import Settings
from sim.domain.enums import RunStatus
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
    recall_life,
)
from sim.services.memory.recall import ANSWER_LIFE, ANSWER_NOW
from sim.services.reply import ReplyService
from tests.services.conftest import Fakes
from tests.services.factories import add_message, make_chat, make_persona, ok_verdict, plan_json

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


def vera_settings(settings: Settings, persona_id: int, **extra: object) -> Settings:
    return settings.model_copy(update={"vera_memory": {persona_id: 18}, **extra})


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
    assert "не говори, что не помнишь" in life.text and "запиши придуманное в canon" in life.text
    assert life.request == {"query": "фильм", "think": False, "found": 1, "events": []}


async def test_vera_down_or_slow_still_answers_from_his_life(settings: Settings) -> None:
    down = await recall_life(FakeLifeMemory(error=PortError("Вера не ответила")),
                             vera_settings(settings, 2), 2, "еда", "male")
    slow = await recall_life(FakeLifeMemory(delay_s=1.0),
                             vera_settings(settings, 2, vera_timeout_s=0.05), 2, "еда", "male")

    for life in (down, slow):
        assert LIFE_NOTHING in life.text and "уверенно и правдоподобно додумай" in life.text
        assert life.request["found"] == 0 and life.request["error"]


async def test_the_rule_is_only_in_the_rules_of_a_vera_persona(
        db: AsyncSession, settings: Settings, clock: FixedClock) -> None:
    marina = await make_persona(db)
    dima = await make_persona(db, name="Дима", gender="male", prompt="Ты Дима.")
    marina_chat = await make_chat(db, marina)
    dima_chat = await make_chat(db, dima, name="Олег")
    builder = ContextBuilder(clock, vera_settings(settings, dima.id))

    dima_frame = await builder.reply_frame(db, dima_chat.id)
    marina_frame = await builder.reply_frame(db, marina_chat.id)

    assert "## Твоя настоящая жизнь" in dima_frame.system
    assert "## Твоя настоящая жизнь" not in marina_frame.system
    assert LIFE_RULE.strip().splitlines()[0] == "## Твоя настоящая жизнь"


async def test_the_reply_recalls_his_life_and_answers(db: AsyncSession, deps: Deps,
                                                      fakes: Fakes, clock: FixedClock) -> None:
    dima = await make_persona(db, name="Дима", gender="male", prompt="Ты Дима.")
    chat = await make_chat(db, dima, name="Олег")
    await add_message(db, chat, "какой фильм последний смотрел?",
                      at=clock.now() - timedelta(minutes=1))
    memory = FakeLifeMemory()
    vera_deps = replace(deps, settings=vera_settings(deps.settings, dima.id),
                        life_memory=memory)
    fakes.llm.script("reply-model",
                     json.dumps({"messages": [], "recall": {"query": "фильм"}}),
                     plan_json({"type": "text", "text": "Дюну пересматривал, огонь )"}))
    fakes.llm.script("guard-model", ok_verdict())

    result = await ReplyService(vera_deps).run(chat.id)

    assert result.status == RunStatus.SENT
    assert memory.asked == [("фильм", 18, 8)]
    second = fakes.llm.calls_for("reply-model")[1]["messages"][-1].parts[0].text or ""
    assert "Ты вспоминал, когда речь шла о «фильм»." in second
    assert "- 2026-06-28: вчера смотрели Дюну, огонь )" in second
    assert second.endswith(ANSWER_LIFE) and ANSWER_NOW not in second
    assert "Ничего не вспомнилось" not in second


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
