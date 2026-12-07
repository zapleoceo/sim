"""The guard checks a claim about his past against the evidence (Главный 2026-12-08, Dot #8361).
A dry run of «где ты отдыхал летом?» answered «толком и не отдыхал» with nothing about summer
found. A word that came up is only a hint («летом было много работы» is not «не отдыхал»): in
the owner's own dialog the guard gets the rule, what the persona knows of itself and up to five
redacted excerpts of what his memory gave — or the flag that it was not asked — and sends an
unconfirmed claim back once; twice — one honest line goes. The excerpts never reach a log, and
nobody outside the owner's dialog gets the section. Synthetic data only."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sim.clock import FixedClock
from sim.db.models import LlmCall, ReplyRun
from sim.domain.enums import LlmPurpose, RunStatus
from sim.domain.plan import ReplyPlan, TextAction
from sim.ports import OwnMessage
from sim.services.deps import Deps
from sim.services.guard import guard_messages
from sim.services.memory.life import (
    EVIDENCE_HEADING,
    LIFE_HEADING,
    NOT_ASKED,
    NOT_REMEMBER_MARK,
    LifeRecall,
    covered,
    guard_evidence,
)
from sim.services.reply import NOT_REMEMBER_LINE, ReplyService
from tests.services.conftest import Fakes
from tests.services.factories import (
    add_message,
    all_rows,
    block_verdict,
    make_chat,
    make_persona,
    ok_verdict,
    plan_json,
)
from tests.services.test_life_memory import OWNER_TG, FakeLifeMemory, vera_settings

WORK = OwnMessage(day="2026-07-02", text="летом было много работы", event_id=901)
DREAM = OwnMessage(day="2026-06-10", text="мечтал летом отдохнуть где-нибудь", event_id=902)
DALAT = OwnMessage(day="2026-07-20", text="в июле был в Далате, холодно)", event_id=903)
RECALL = json.dumps({"messages": [], "recall": {"query": "где отдыхал летом"}})
HONEST = plan_json({"type": "text", "text": "не помню точно, а что?"})
BACK = f"{NOT_REMEMBER_MARK}: уточни, вспомни через recall или скажи, что не помнишь точно"


def said(text: str) -> str:
    return plan_json({"type": "text", "text": text})


def test_a_shared_word_is_a_hint_only() -> None:
    assert covered("где отдыхал летом", [WORK]) and covered("где отдыхал летом", [DREAM])
    assert not covered("где отдыхал летом", [])


def test_the_section_holds_the_rule_what_he_knows_and_the_excerpts() -> None:
    life = LifeRecall(text="x", request={"query": "где отдыхал летом"},
                      lines=tuple(f"- строка {i}" for i in range(8)))
    section = guard_evidence("- Дима пьёт кофе без сахара", life)
    assert section.startswith(EVIDENCE_HEADING) and "Тема всплыла — ещё не подтверждение" in section
    assert "Что он знает о себе (канон, фильмотека):\n- Дима пьёт кофе без сахара" in section
    assert "Его память спросили о «где отдыхал летом»: вот что нашлось." in section
    assert section.endswith(f"{LIFE_HEADING}\n" + "\n".join(f"- строка {i}" for i in range(5)))
    assert NOT_ASKED in guard_evidence("", None) and "(ничего)" in guard_evidence("", None)
    assert guard_evidence(None, life) == ""                  # not the owner's dialog


async def test_marinas_guard_prompt_is_unchanged(db: AsyncSession) -> None:
    marina = await make_persona(db)
    plan = ReplyPlan(messages=[TextAction(type="text", text="привет")])
    facts = type("F", (), {"text": "факты"})()
    plain = guard_messages(marina, facts, ["Петя: привет"], plan)
    flagged = guard_messages(marina, facts, ["Петя: привет"], plan, guard_evidence("", None))
    assert plain[0].parts[0].text == flagged[0].parts[0].text      # the system prompt
    assert EVIDENCE_HEADING not in (plain[1].parts[0].text or "")


async def dima_turn(db: AsyncSession, deps: Deps, clock: FixedClock, found: list[OwnMessage], *,
                    owner: bool = True, question: str = "где ты отдыхал летом?"):
    dima = await make_persona(db, name="Дима", gender="male", prompt="Ты Дима.")
    chat = await make_chat(db, dima, name="Дима", external_id=OWNER_TG if owner else None)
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


async def test_a_topic_that_came_up_does_not_confirm_a_generalisation(
        db: AsyncSession, deps: Deps, fakes: Fakes, clock: FixedClock) -> None:
    """Dot: «летом было много работы» — covered, but «толком не отдыхал» is not confirmed."""
    service, chat = await dima_turn(db, deps, clock, [WORK])
    fakes.llm.script("reply-model", RECALL, said("толком и не отдыхал, всё в работе"), HONEST)
    fakes.llm.script("guard-model", block_verdict(BACK), ok_verdict())

    assert (await service.run(chat.id)).status == RunStatus.SENT

    first, retry = guard_inputs(fakes)
    assert EVIDENCE_HEADING in first and "- 2026-07-02 [событие 901]: летом было много работы" \
        in first
    assert "Тема всплыла — ещё не подтверждение" in first and EVIDENCE_HEADING in retry
    assert await sent_plan(db, chat.id) == ["не помню точно, а что?"]


async def test_a_dream_of_a_trip_does_not_confirm_a_place(
        db: AsyncSession, deps: Deps, fakes: Fakes, clock: FixedClock) -> None:
    """Dot: «мечтал летом отдохнуть» — no place may be named."""
    service, chat = await dima_turn(db, deps, clock, [DREAM])
    fakes.llm.script("reply-model", RECALL, said("в Далате отдыхал"), HONEST)
    fakes.llm.script("guard-model", block_verdict(BACK), ok_verdict())

    await service.run(chat.id)

    first, _ = guard_inputs(fakes)
    assert "мечтал летом отдохнуть" in first
    assert await sent_plan(db, chat.id) == ["не помню точно, а что?"]


async def test_a_claim_without_asking_memory_is_sent_back(
        db: AsyncSession, deps: Deps, fakes: Fakes, clock: FixedClock) -> None:
    """Dot: the planner skipped recall — the flag «память не спрашивали», the same return."""
    service, chat = await dima_turn(db, deps, clock, [DALAT])
    fakes.llm.script("reply-model", said("в Далате был, холодно"), HONEST)
    fakes.llm.script("guard-model", block_verdict(BACK), ok_verdict())

    await service.run(chat.id)

    first, _ = guard_inputs(fakes)
    assert NOT_ASKED in first and LIFE_HEADING not in first
    assert await sent_plan(db, chat.id) == ["не помню точно, а что?"]


async def test_a_claim_the_excerpts_confirm_goes(
        db: AsyncSession, deps: Deps, fakes: Fakes, clock: FixedClock) -> None:
    """Dot: «в июле был в Далате» found and «в Далате был» said — ok."""
    service, chat = await dima_turn(db, deps, clock, [DALAT])
    fakes.llm.script("reply-model", RECALL, said("в Далате был, холодно)"))
    fakes.llm.script("guard-model", ok_verdict())

    await service.run(chat.id)

    [guard] = guard_inputs(fakes)
    assert "- 2026-07-20 [событие 903]: в июле был в Далате, холодно)" in guard
    assert await sent_plan(db, chat.id) == ["в Далате был, холодно)"]
    logged = [json.dumps(c.request, ensure_ascii=False) for c in await all_rows(
        db, select(LlmCall).where(LlmCall.purpose == LlmPurpose.GUARD))]
    assert logged and all("в июле был в Далате" not in r for r in logged)   # size only
    assert "[источник vera: 1 сообщение" in logged[-1]


async def test_a_claim_twice_sends_one_honest_line(
        db: AsyncSession, deps: Deps, fakes: Fakes, clock: FixedClock) -> None:
    service, chat = await dima_turn(db, deps, clock, [])
    fakes.llm.script("reply-model", RECALL, said("нигде не был"), said("нигде не был"))
    fakes.llm.script("guard-model", block_verdict(BACK), block_verdict(BACK))

    assert (await service.run(chat.id)).status == RunStatus.SENT
    assert await sent_plan(db, chat.id) == [NOT_REMEMBER_LINE]


async def test_no_section_outside_the_owners_dialog(
        db: AsyncSession, deps: Deps, fakes: Fakes, clock: FixedClock) -> None:
    service, chat = await dima_turn(db, deps, clock, [DALAT], owner=False,
                                    question="как настроение?")
    fakes.llm.script("reply-model", said("норм, спать собираюсь"))
    fakes.llm.script("guard-model", ok_verdict())

    await service.run(chat.id)

    [guard] = guard_inputs(fakes)
    assert EVIDENCE_HEADING not in guard and "в июле был в Далате" not in guard
