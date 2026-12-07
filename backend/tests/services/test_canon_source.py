"""Where a canon fact comes from (docs/memory.md, «Память Веры»). A review (2026-12-06): a fact
the persona made up must never look confirmed by Vera. "vera" only for a fact that cites the
Vera events shown in this very turn; everything else is "invented". Synthetic data only."""
from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from typing import cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sim.clock import FixedClock
from sim.db.models import PersonaCanon
from sim.domain.plan import SelfFact
from sim.ports import OwnMessage
from sim.services.deps import Deps
from sim.services.life.canon import INVENTED, VERA, fact_source
from sim.services.life.render import CANON_HEADING, canon_block
from sim.services.life.store import LifeState
from sim.services.memory.life import LIFE_NOTHING, recall_life
from sim.services.reply import ReplyService
from tests.services.conftest import Fakes
from tests.services.factories import (
    add_message,
    all_rows,
    make_chat,
    make_persona,
    ok_verdict,
)
from tests.services.test_life_memory import OWNER_TG, FakeLifeMemory, vera_settings

SHOWN = frozenset({501, 502})


def test_vera_only_for_the_events_shown_in_this_turn() -> None:
    assert fact_source(SelfFact(fact="смотрел Дюну", source="vera", vera_events=[501, 501]),
                       SHOWN) == (VERA, [501])
    # Cites an event nobody showed it: made up, whatever the model says.
    assert fact_source(SelfFact(fact="любит Интерстеллар", source="vera", vera_events=[501, 9]),
                       SHOWN) == (INVENTED, [])
    assert fact_source(SelfFact(fact="без ссылки", source="vera"), SHOWN) == (INVENTED, [])
    assert fact_source(SelfFact(fact="придумал", vera_events=[501]), SHOWN) == (INVENTED, [])
    assert fact_source(SelfFact(fact="смотрел Дюну", source="vera", vera_events=[501]),
                       ()) == (INVENTED, [])


async def test_the_life_section_numbers_his_messages(settings) -> None:
    memory = FakeLifeMemory(found=[
        OwnMessage(day="2026-06-28", text="вчера смотрели Дюну, огонь )", event_id=501),
        OwnMessage(day="", text="бургер на вынос, некогда", event_id=None)])

    life = await recall_life(memory, vera_settings(settings, 2), 2, "фильм", "male")

    assert "- 2026-06-28 [событие 501]: вчера смотрели Дюну, огонь )" in life.text
    assert "- бургер на вынос, некогда" in life.text
    assert 'source "vera"' in life.text and 'vera_events' in life.text
    assert 'source "invented"' not in life.text
    assert life.request["events"] == [501]


async def test_empty_vera_answer_shows_nothing_and_cites_nothing(settings) -> None:
    life = await recall_life(FakeLifeMemory(found=[]), vera_settings(settings, 2), 2, "фильм",
                             "male")

    assert LIFE_NOTHING in life.text and re.search(r"\[событие \d", life.text) is None
    assert life.request == {"query": "фильм", "think": False, "found": 0, "events": [],
                            "covered": False}


def test_the_canon_block_never_shows_the_source() -> None:
    """The owner, 2026-12-06: «Пометки не должны мешать диалогу» — the source stays in the
    database; the persona tells a made-up fact as surely as one from Vera."""
    # canon_block reads only the canon of the state.
    state = cast(LifeState, SimpleNamespace(canon=[
        PersonaCanon(fact="Смотрел Дюну", source=VERA),
        PersonaCanon(fact="Любит пиццу", source=INVENTED)]))

    block = canon_block(state)

    assert block.startswith(f"{CANON_HEADING} (это уже рассказано")
    assert block.endswith("- Смотрел Дюну\n- Любит пиццу")
    for leak in ("vera", "invented", "из твоих сообщений", "Вер", "придума"):
        assert leak not in block, leak


async def test_the_reply_stores_each_fact_with_its_source(db: AsyncSession, deps: Deps,
                                                          fakes: Fakes,
                                                          clock: FixedClock) -> None:
    dima = await make_persona(db, name="Дима", gender="male", prompt="Ты Дима.")
    chat = await make_chat(db, dima, name="Олег", external_id=OWNER_TG)   # the owner's chat
    await add_message(db, chat, "какой фильм последний смотрел?",
                      at=clock.now() - timedelta(minutes=1))
    memory = FakeLifeMemory(found=[OwnMessage(day="2026-06-28", text="пересмотрел Дюну",
                                              event_id=501)])
    vera_deps = replace(deps, settings=vera_settings(deps.settings, dima.id),
                        life_memory=memory)
    answer = {"messages": [{"type": "text", "text": "Дюну пересматривал )"}], "remember": [],
              "canon": [
                  {"fact": "Недавно пересматривал Дюну", "source": "vera", "vera_events": [501]},
                  {"fact": "Любимый фильм — Интерстеллар", "source": "vera",
                   "vera_events": [777]},
                  {"fact": "Смотрит кино по выходным", "source": "invented",
                   "vera_events": []}]}
    fakes.llm.script("reply-model",
                     json.dumps({"messages": [], "recall": {"query": "фильм"}}),
                     json.dumps(answer, ensure_ascii=False))
    fakes.llm.script("reply-model", ok_verdict())     # the guard: the reply's route (owner)

    await ReplyService(vera_deps).run(chat.id)

    rows = await all_rows(db, select(PersonaCanon).where(PersonaCanon.persona_id == dima.id)
                          .order_by(PersonaCanon.id))
    assert [(row.fact, row.source, row.vera_event_ids) for row in rows] == [
        ("Недавно пересматривал Дюну", VERA, [501]),
        ("Любимый фильм — Интерстеллар", INVENTED, []),
        ("Смотрит кино по выходным", INVENTED, [])]


async def test_without_vera_every_fact_is_invented(db: AsyncSession, deps: Deps,
                                                   fakes: Fakes, clock: FixedClock) -> None:
    marina = await make_persona(db)
    chat = await make_chat(db, marina)
    await add_message(db, chat, "как собаку зовут?", at=clock.now() - timedelta(minutes=1))
    answer = {"messages": [{"type": "text", "text": "Бублик!"}], "remember": [],
              "canon": [{"fact": "Собаку зовут Бублик", "source": "vera",
                         "vera_events": [501]}]}
    fakes.llm.script("reply-model", json.dumps(answer, ensure_ascii=False))
    fakes.llm.script("guard-model", ok_verdict())

    await ReplyService(deps).run(chat.id)

    [row] = await all_rows(db, select(PersonaCanon).where(PersonaCanon.persona_id == marina.id))
    assert (row.source, row.vera_event_ids) == (INVENTED, [])
