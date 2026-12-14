"""Stage 3 (docs/agents-catalog.md): «Внимание» through `AgentRunner` sends the same request,
keeps the same time limit and gives the same answer (or fallback reason) as before the move.
`old_decide` is the body of `AttentionAgent.decide` as it was; `logged_call` is a stand-in.
No database, no Broker."""
from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from sim.db.models import Persona
from sim.domain.agents import AgentKey, agent_config
from sim.domain.attention import AttentionPlan
from sim.domain.enums import LlmPurpose
from sim.ports import PortError
from sim.services import agent_runner
from sim.services.attention import agent as attention
from sim.services.attention.agent import (
    NO_MODEL,
    UNREADABLE,
    AgentAnswer,
    AttentionAgent,
    attention_messages,
)
from sim.services.attention.decide import parse_plan
from sim.services.llm_log import describe_messages
from tests.fakes.ai import FakeLlm

PAYLOAD = {"now": "20:30", "chats": [{"chat_id": 5, "unread": ["привет"]}]}
GOOD = json.dumps({"decisions": [{"chat_id": 5, "action": "reply_now", "later": None}]})
ANSWERS = [GOOD, f"```json\n{GOOD}\n```", '{"decisions": [{"chat_id": 5, "action": "петь"}]}',
           "не знаю", PortError("broker down"), RuntimeError("boom")]


def persona(model: str = "attention-model") -> Persona:
    return Persona(id=1, name="Марина", gender="female", language="ru",
                   agents={AgentKey.ATTENTION: {"model": model, "key_tier": "free",
                                                "max_tokens": 700}})


class Journal:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    async def __call__(self, sessions: Any, *, call: Callable[[], Awaitable[Any]],
                       **kwargs: Any) -> Any:
        self.rows.append(kwargs)
        return await call()


async def old_decide(llm: Any, journal: Journal, who: Persona) -> AgentAnswer:
    cfg = agent_config(who, AgentKey.ATTENTION)
    if not cfg.model:
        return AgentAnswer(None, NO_MODEL)
    messages = attention_messages(who, PAYLOAD)
    try:
        result = await journal(
            None, purpose=LlmPurpose.ATTENTION, model=cfg.model,
            request={"messages": describe_messages(messages), "json_schema": "AttentionPlan"},
            call=lambda: asyncio.wait_for(
                llm.chat(model=cfg.model, messages=messages,
                         json_schema=AttentionPlan.model_json_schema(),
                         max_tokens=cfg.max_tokens, label="attention", key_tier=cfg.key_tier),
                attention.AGENT_TIMEOUT_S),
            chat_id=None, reply_run_id=None, key_tier=cfg.key_tier)
    except Exception as exc:
        return AgentAnswer(None, f"«Внимание» не ответило: {type(exc).__name__}")
    plan = parse_plan(result.text)
    return AgentAnswer(plan, "" if plan is not None else UNREADABLE)


@pytest.mark.parametrize("answer", ANSWERS, ids=["good", "fenced", "bad-action", "unreadable",
                                                 "broker", "crash"])
async def test_attention_through_the_runner_matches_the_old_path(
        monkeypatch: pytest.MonkeyPatch, answer: str | Exception) -> None:
    old_llm, old_journal = FakeLlm().always("attention-model", answer), Journal()
    new_llm, new_journal = FakeLlm().always("attention-model", answer), Journal()
    monkeypatch.setattr(agent_runner, "logged_call", new_journal)

    expected = await old_decide(old_llm, old_journal, persona())
    got = await AttentionAgent(new_llm, None).decide(persona(), PAYLOAD)   # type: ignore[arg-type]

    assert got == expected
    assert new_llm.calls == old_llm.calls
    assert new_journal.rows == old_journal.rows


async def test_no_model_no_call(monkeypatch: pytest.MonkeyPatch) -> None:
    llm, journal = FakeLlm(), Journal()
    monkeypatch.setattr(agent_runner, "logged_call", journal)
    who = persona("")
    got = await AttentionAgent(llm, None).decide(who, PAYLOAD)   # type: ignore[arg-type]
    assert got == await old_decide(llm, Journal(), who) and llm.calls == [] == journal.rows


class SlowLlm:
    def __init__(self) -> None:
        self.cancelled = False

    async def chat(self, **kwargs: Any) -> Any:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            self.cancelled = True
            raise


async def test_the_time_limit_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(attention, "AGENT_TIMEOUT_S", 0.05)
    old_llm, new_llm = SlowLlm(), SlowLlm()
    monkeypatch.setattr(agent_runner, "logged_call", Journal())

    expected = await old_decide(old_llm, Journal(), persona())
    got = await AttentionAgent(new_llm, None).decide(persona(), PAYLOAD)  # type: ignore[arg-type]

    assert got == expected == AgentAnswer(None, "«Внимание» не ответило: TimeoutError")
    assert new_llm.cancelled and old_llm.cancelled
