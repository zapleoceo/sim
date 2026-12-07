"""Coverage of a recall (Главный, 2026-12-08): after a dry run SIM Dima answered «где отдыхал
летом?» with «толком и не отдыхал», and nothing Vera found was about summer. The recall now tells
whether what it found touches the topic (word stems, no model); with nothing on the topic the
guard gets the flag — the topic only, never his messages — and holds a claim about his past
once; twice — one honest line goes. Synthetic data only."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sim.clock import FixedClock
from sim.db.models import ReplyRun
from sim.domain.enums import RunStatus
from sim.domain.plan import ReplyPlan, TextAction
from sim.ports import OwnMessage
from sim.services.deps import Deps
from sim.services.guard import guard_messages
from sim.services.memory.life import (
    NOT_REMEMBER_MARK,
    coverage_note,
    covered,
)
from sim.services.reply import NOT_REMEMBER_LINE, ReplyService
from tests.services.conftest import Fakes
from tests.services.factories import (
    add_message,
    block_verdict,
    make_chat,
    make_persona,
    ok_verdict,
    plan_json,
)
from tests.services.test_life_memory import OWNER_TG, FakeLifeMemory, vera_settings

SUMMER = OwnMessage(day="2026-07-01", text="летом были в Далате, холодно)", event_id=900)
WORK = OwnMessage(day="2026-07-02", text="кассу сверяю, работы куча", event_id=901)
RECALL = json.dumps({"messages": [], "recall": {"query": "где отдыхал летом"}})
GUESS = plan_json({"type": "text", "text": "толком и не отдыхал, всё в работе"})
HONEST = plan_json({"type": "text", "text": "не помню точно, а что?"})
EMPTY = f"{NOT_REMEMBER_MARK}: уточни или скажи, что не помнишь точно"


def test_coverage_is_a_shared_word_stem_with_the_topic() -> None:
    assert covered("где отдыхал летом", [WORK, SUMMER])
    assert not covered("где отдыхал летом", [WORK])
    assert not covered("где отдыхал летом", [])
    assert not covered("а что было?", [SUMMER])                  # question words only


def test_the_guard_gets_the_topic_and_the_flag_never_his_messages() -> None:
    note = coverage_note({"query": "где отдыхал летом", "found": 1, "covered": False})
    assert note.startswith("# Память по теме\nПо теме «где отдыхал летом»")
    assert f"«{NOT_REMEMBER_MARK}:»" in note and "толком не отдыхал" in note
    assert coverage_note({"query": "x", "covered": True}) == ""
    assert coverage_note({}) == "" and coverage_note(None) == ""


async def test_marinas_guard_prompt_is_unchanged(db: AsyncSession) -> None:
    marina = await make_persona(db)
    plan = ReplyPlan(messages=[TextAction(type="text", text="привет")])
    facts = type("F", (), {"text": "факты"})()
    plain = guard_messages(marina, facts, ["Петя: привет"], plan)
    flagged = guard_messages(marina, facts, ["Петя: привет"], plan,
                             coverage_note({"query": "отпуск", "covered": False}))
    assert plain[0].parts[0].text == flagged[0].parts[0].text      # the system prompt
    assert "# Память по теме" not in (plain[1].parts[0].text or "")


async def dima_turn(db: AsyncSession, deps: Deps, clock: FixedClock, found: list[OwnMessage],
                    question: str = "где ты отдыхал летом?"):
    dima = await make_persona(db, name="Дима", gender="male", prompt="Ты Дима.")
    chat = await make_chat(db, dima, name="Дима", external_id=OWNER_TG)
    await add_message(db, chat, question, at=clock.now() - timedelta(minutes=1))
    vera = replace(deps, settings=vera_settings(deps.settings, dima.id),
                   life_memory=FakeLifeMemory(found=found))
    return ReplyService(vera), chat


async def sent_plan(db: AsyncSession, chat_id: int) -> list[str]:
    run = await db.scalar(select(ReplyRun).where(ReplyRun.chat_id == chat_id)
                          .order_by(ReplyRun.id.desc()).limit(1))
    assert run is not None
    return [m.get("text", "") for m in run.plan["messages"]]


def guard_inputs(fakes: Fakes) -> list[str]:
    return [call["messages"][-1].parts[0].text or "" for call in fakes.llm.calls_for("guard-model")]


async def test_empty_memory_and_a_claim_about_his_past_is_sent_back_once(
        db: AsyncSession, deps: Deps, fakes: Fakes, clock: FixedClock) -> None:
    service, chat = await dima_turn(db, deps, clock, [WORK])
    fakes.llm.script("reply-model", RECALL, GUESS, HONEST)
    fakes.llm.script("guard-model", block_verdict(EMPTY), ok_verdict())

    result = await service.run(chat.id)

    assert result.status == RunStatus.SENT
    first, second = guard_inputs(fakes)
    assert "# Память по теме" in second                         # the flag stays for the retry
    assert "# Память по теме" in first and "По теме «где отдыхал летом»" in first
    assert "кассу сверяю" not in first                              # never his messages
    assert await sent_plan(db, chat.id) == ["не помню точно, а что?"]


async def test_a_claim_twice_with_empty_memory_sends_one_honest_line(
        db: AsyncSession, deps: Deps, fakes: Fakes, clock: FixedClock) -> None:
    service, chat = await dima_turn(db, deps, clock, [])
    fakes.llm.script("reply-model", RECALL, GUESS, GUESS)
    fakes.llm.script("guard-model", block_verdict(EMPTY), block_verdict(EMPTY))

    result = await service.run(chat.id)

    assert result.status == RunStatus.SENT
    assert await sent_plan(db, chat.id) == [NOT_REMEMBER_LINE]


async def test_a_fact_on_the_topic_goes_without_the_flag(
        db: AsyncSession, deps: Deps, fakes: Fakes, clock: FixedClock) -> None:
    service, chat = await dima_turn(db, deps, clock, [SUMMER, WORK])
    fakes.llm.script("reply-model", RECALL,
                     plan_json({"type": "text", "text": "в Далате были, холодно)"}))
    fakes.llm.script("guard-model", ok_verdict())

    await service.run(chat.id)

    [guard] = guard_inputs(fakes)
    assert "# Память по теме" not in guard
    assert await sent_plan(db, chat.id) == ["в Далате были, холодно)"]


async def test_free_talk_needs_no_recall_and_no_flag(
        db: AsyncSession, deps: Deps, fakes: Fakes, clock: FixedClock) -> None:
    service, chat = await dima_turn(db, deps, clock, [], question="как настроение?")
    fakes.llm.script("reply-model", plan_json({"type": "text", "text": "норм, спать собираюсь"}))
    fakes.llm.script("guard-model", ok_verdict())

    await service.run(chat.id)

    [guard] = guard_inputs(fakes)
    assert "# Память по теме" not in guard
    assert await sent_plan(db, chat.id) == ["норм, спать собираюсь"]
