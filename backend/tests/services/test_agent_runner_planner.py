"""Stage 3 (docs/agents-catalog.md): «Планировщик» through `AgentRunner` sends the same requests
(the first one and the repair after a rejected plan) and reads them the same way as before the
move. `OldPlanner._call` is the body of `LifePlanner._call` as it was; `logged_call` is a
stand-in. No database, no Broker."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import date
from types import SimpleNamespace
from typing import Any

import pytest

from sim.domain.agents import AgentConfig, KeyTier
from sim.domain.enums import LlmPurpose
from sim.domain.life import DayPlan
from sim.ports import ChatMessage, ChatPart, PortError
from sim.services import agent_runner
from sim.services.life.planner import LifePlanner, PlanRejected, _Input
from sim.services.llm_log import describe_messages

GOOD = ('{"events": [' + ",".join(
    f'{{"start": "{h:02d}:00", "end": "{h:02d}:30", "title": "дела", "place": "дома", '
    f'"outfit": "футболка"}}'
    for h in range(8, 14)) + "]}")
SHORT = '{"events": [{"start": "08:00", "end": "09:00", "title": "дела"}]}'
CASES = [[GOOD], ["не план", GOOD], [SHORT, SHORT], ["не план", "опять не план"],
         [PortError("broker down")], ["не план", PortError("broker down")]]
PREPARED = _Input(persona_id=1, arc_ids=frozenset(), summary_day=date(2026, 12, 11),
                  agent=AgentConfig(model="life-model", key_tier=KeyTier.AUTO,
                                    prompt="Ты планировщик.", max_tokens=6000),
                  messages=[ChatMessage(role="system", parts=[ChatPart(text="Ты планировщик.")]),
                            ChatMessage(role="user", parts=[ChatPart(text="{\"day\": 1}")])])


class Journal:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    async def __call__(self, sessions: Any, *, call: Callable[[], Awaitable[Any]],
                       **kwargs: Any) -> Any:
        self.rows.append(kwargs)
        return await call()


class OldPlanner(LifePlanner):
    def __init__(self, deps: Any, journal: Journal) -> None:
        super().__init__(deps)
        self.journal = journal

    async def _call(self, prepared: _Input, messages: list[ChatMessage]) -> str:
        agent = prepared.agent
        result = await self.journal(
            None, purpose=LlmPurpose.LIFE, model=agent.model,
            request={"messages": describe_messages(messages), "json_schema": "DayPlan"},
            call=lambda: self.deps.llm.chat(model=agent.model, messages=messages,
                                            json_schema=DayPlan.model_json_schema(),
                                            max_tokens=agent.max_tokens, label="life",
                                            key_tier=agent.key_tier),
            chat_id=None, reply_run_id=None, key_tier=agent.key_tier)
        return result.text


class Llm:
    """Answers in order; records every call."""

    def __init__(self, answers: list[str | Exception]) -> None:
        self.answers = list(answers)
        self.calls: list[dict[str, Any]] = []

    async def chat(self, **kwargs: Any) -> Any:
        self.calls.append({**kwargs, "messages": list(kwargs["messages"])})
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(text=answer)


async def outcome(work: Awaitable[DayPlan]) -> tuple[str, Any]:
    try:
        return "ok", await work
    except PlanRejected as exc:
        return "PlanRejected", exc.errors
    except PortError as exc:
        return "PortError", str(exc)


@pytest.mark.parametrize("answers", CASES, ids=["good", "repaired", "short-twice",
                                                 "unreadable-twice", "broker", "repair-broker"])
async def test_the_planner_through_the_runner_matches_the_old_path(
        monkeypatch: pytest.MonkeyPatch, answers: list[str | Exception]) -> None:
    old_llm, old_journal = Llm(answers), Journal()
    new_llm, new_journal = Llm(answers), Journal()
    monkeypatch.setattr(agent_runner, "logged_call", new_journal)

    old = OldPlanner(SimpleNamespace(llm=old_llm, sessions=None), old_journal)
    new = LifePlanner(SimpleNamespace(llm=new_llm, sessions=None))   # type: ignore[arg-type]
    expected = await outcome(old._ask(PREPARED))
    got = await outcome(new._ask(PREPARED))

    assert got == expected
    assert new_llm.calls == old_llm.calls            # including the repair turn
    assert new_journal.rows == old_journal.rows
    assert all(call["json_schema"] == DayPlan.model_json_schema() for call in new_llm.calls)
