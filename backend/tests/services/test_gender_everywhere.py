"""Every text the models get speaks of the persona in its grammatical gender (docs/context.md,
«Род персонажа»). An audit (2026-12-06) found СимДима read «ты свободна», «ещё не отправляла»,
«она взяла телефон», «это она сама» — the rules, the agents' prompts and the photo check were
written for Marina. Marina's texts stay as they were."""
from __future__ import annotations

import re
from dataclasses import replace
from datetime import date

from sqlalchemy.ext.asyncio import AsyncSession

from sim.clock import FixedClock
from sim.config import Settings
from sim.domain.agent_prompts import (
    ATTENTION_PROMPT,
    MEMORY_PROMPT,
    PASSPORT_PROMPT,
    render_prompt,
)
from sim.domain.grammar import gendered
from sim.domain.initiative import NO_ANSWER_TOPIC
from sim.domain.writing import DEFAULT_MODE, Pace
from sim.services.context.builder import ContextBuilder
from sim.services.understanding import SELF_NOTE, with_self
from sim.services.writing import MOOD_RULES, PACE_RULES, style_block
from tests.services.factories import make_chat, make_persona
from tests.services.test_context_builder import context_text

# Feminine self-references that must never reach a male persona.
FEMININE = re.compile(r"\b(?:ты|Ты) (?:свободна|занята|сонная|устала|расстроена|звонила)\b|"
                      r"отправляла|можешь сама|вежливой не обязана|она взяла телефон|"
                      r"это она сама|пообещала|Дима рассказал|прочитала — значит")


def test_the_agents_prompts_speak_of_him_as_a_man() -> None:
    for prompt in (ATTENTION_PROMPT, MEMORY_PROMPT, PASSPORT_PROMPT):
        his = render_prompt(prompt, name="СимДима", gender="male")
        hers = render_prompt(prompt, name="Марина")
        assert "⟨" not in his and "⟨" not in hers
        assert FEMININE.search(his) is None, FEMININE.search(his)
    assert "он взял телефон" in render_prompt(ATTENTION_PROMPT, name="Д", gender="male")
    assert "она взяла телефон" in render_prompt(ATTENTION_PROMPT, name="М")
    assert "Собеседник рассказал" in render_prompt(MEMORY_PROMPT, name="М")


def test_his_writing_style_is_masculine() -> None:
    for pace in Pace:
        mode = replace(DEFAULT_MODE, pace=pace)
        assert FEMININE.search(style_block(mode, gender="male")) is None
    assert "Ты свободен" in style_block(DEFAULT_MODE, gender="male")
    assert "Ты свободна" in style_block(DEFAULT_MODE)
    for rule in [*PACE_RULES.values(), *MOOD_RULES.values()]:
        assert FEMININE.search(gendered(rule, "male")) is None


def test_the_photo_check_and_the_missed_call_are_his_too() -> None:
    note = gendered(SELF_NOTE.format(n=2, name="СимДима"), "male")
    assert "это он сам" in note and "«Это он: да»" in note and "⟨" not in note
    assert with_self("Мужчина у машины.\nЭто он: да.", "СимДима").startswith("На фото — ты")
    assert with_self("Кот.\nЭто он: нет", "СимДима") == "Кот."
    assert FEMININE.search(NO_ANSWER_TOPIC.format(topic="поговорить")) is None


async def test_his_reply_context_has_no_feminine_forms(db: AsyncSession, clock: FixedClock,
                                                      settings: Settings) -> None:
    him = await make_chat(db, await make_persona(db, name="Дмитрий", gender="male",
                                                 birth_date=date(1990, 3, 3)))
    her = await make_chat(db)
    builder = ContextBuilder(clock, settings)

    his = context_text(await builder.for_reply(db, him.id))
    hers = context_text(await builder.for_reply(db, her.id))

    assert FEMININE.search(his) is None, FEMININE.search(his)
    assert "ещё не отправлял в этот чат" in his and "ещё не отправляла в этот чат" in hers
