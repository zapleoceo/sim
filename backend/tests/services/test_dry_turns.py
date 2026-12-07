"""Dry turns (docs/reply.md, «Вхолостую»; docs/agents-catalog.md §6): a request goes into the real
context of the chat as his new message and runs the same plan and guard path as a turn; nothing
is sent, no «печатает», no message lands in the chat."""
from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from sim.clock import FixedClock
from sim.db.models import Message
from sim.services.context.instructions import REPLY_TURN
from sim.services.deps import Deps
from sim.tools.dry_turns import (
    QUESTION_SETS,
    DryResult,
    NoTasks,
    dry_turns,
    parse_args,
    table,
)
from tests.services.conftest import Fakes
from tests.services.factories import (
    add_message,
    block_verdict,
    make_chat,
    make_persona,
    ok_verdict,
    plan_json,
)


async def test_a_dry_turn_answers_and_leaves_the_chat_as_it_was(
        db: AsyncSession, deps: Deps, fakes: Fakes, clock: FixedClock) -> None:
    dima = await make_persona(db, name="Дима", gender="male", prompt="Ты Дима.")
    chat = await make_chat(db, dima, name="Олег")
    await add_message(db, chat, "привет", at=clock.now() - timedelta(minutes=5))
    fakes.llm.script("reply-model", plan_json({"type": "text", "text": "«Джентльмены», конечно)"}))
    fakes.llm.script("guard-model", ok_verdict())

    results = await dry_turns(replace(deps, tasks=NoTasks()), [chat.id],
                              ["какой твой любимый фильм?"])

    assert [(r.plan, r.verdicts, r.blocked) for r in results] == [
        (["текст: «Джентльмены», конечно)"], ["ok"], False)]
    sent = fakes.llm.calls_for("reply-model")[0]["messages"][-1].parts[0].text or ""
    assert sent.endswith(f"[новое сообщение] Олег: какой твой любимый фильм?\n\n{REPLY_TURN}")
    guard = fakes.llm.calls_for("guard-model")[0]["messages"][-1].parts[0].text or ""
    assert "Олег: какой твой любимый фильм?" in guard
    count = await db.scalar(select(func.count()).select_from(Message)
                            .where(Message.chat_id == chat.id))
    assert count == 1 and fakes.tasks.calls == []


async def test_the_guard_sends_it_back_as_in_a_real_turn(
        db: AsyncSession, deps: Deps, fakes: Fakes, clock: FixedClock) -> None:
    dima = await make_persona(db, name="Дима", gender="male", prompt="Ты Дима.")
    chat = await make_chat(db, dima, name="Олег")
    fakes.llm.script("reply-model", plan_json({"type": "text", "text": "не скажу"}),
                     plan_json({"type": "text", "text": "«Аватар»"}))
    fakes.llm.script("guard-model", block_verdict("увиливает от вопроса"), ok_verdict())

    [result] = await dry_turns(replace(deps, tasks=NoTasks()), [chat.id], ["любимый фильм?"])

    assert result.plan == ["текст: «Аватар»"]
    assert result.verdicts == ["увиливает от вопроса", "ok"] and not result.blocked


def test_the_table_and_the_arguments() -> None:
    text = table([DryResult(chat_id=11, question="где ты?", plan=["текст: дома)"],
                            verdicts=["ok"], blocked=False, seconds=2.4)])
    assert text == "[чат 11] где ты?\n    текст: дома)\n    охранник: ok\n    время: 2.4 с"
    args = parse_args(["--chat", "4", "--chat", "11"])
    assert args.chat == [4, 11] and args.set == "default" and args.question == []
    assert "какой фильм последний смотрел?" in QUESTION_SETS["default"]
