"""Stage 3 (docs/agents-catalog.md): «Летописец» through `AgentRunner` sends the same request
and reads the answer the same way as before the move. `old_ask` is the body of `ask_chronicler`
as it was; `logged_call` is a stand-in. No database, no Broker."""
from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from sim.domain.agents import AgentConfig, KeyTier
from sim.domain.enums import LlmPurpose
from sim.domain.memory import Digest, clean_facts
from sim.ports import PortError
from sim.services import agent_runner
from sim.services.llm_log import describe_messages
from sim.services.memory.chronicler import (
    DigestRejected,
    Writer,
    ask_chronicler,
    chronicler_messages,
)
from sim.services.plan_check import extract_json
from tests.fakes.ai import FakeLlm

ANSWERS = ['{"summary": " гуляли ", "facts": [" был дождь ", ""]}',
           '```json\n{"summary": "ок", "facts": []}\n```', '{"summary": "   ", "facts": []}',
           "не знаю", '{"facts": []}']
WRITER = Writer(5, "Марина", AgentConfig(model="memory-model", key_tier=KeyTier.FREE,
                                         prompt="Ты летописец {name}.", max_tokens=700), "female")
PAYLOAD = {"task": "day", "lines": ["[10:00] Дима: привет"]}


class Journal:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    async def __call__(self, sessions: Any, *, call: Callable[[], Awaitable[Any]],
                       **kwargs: Any) -> Any:
        self.rows.append(kwargs)
        return await call()


async def old_ask(llm: FakeLlm, journal: Journal) -> Digest:
    messages = chronicler_messages(WRITER, PAYLOAD)
    agent = WRITER.agent
    result = await journal(
        None, purpose=LlmPurpose.MEMORY, model=agent.model,
        request={"messages": describe_messages(messages), "json_schema": "Digest",
                 "task": PAYLOAD.get("task")},
        call=lambda: llm.chat(model=agent.model, messages=messages,
                              json_schema=Digest.model_json_schema(), max_tokens=agent.max_tokens,
                              label="memory", key_tier=agent.key_tier),
        chat_id=WRITER.chat_id, reply_run_id=None, key_tier=agent.key_tier)
    try:
        digest = Digest.model_validate(json.loads(extract_json(result.text)))
    except (json.JSONDecodeError, ValidationError) as exc:
        raise DigestRejected(f"нечитаемый ответ: {type(exc).__name__}") from exc
    if not digest.summary.strip():
        raise DigestRejected("пустой итог")
    return Digest(summary=digest.summary.strip(), facts=clean_facts(digest.facts))


async def outcome(work: Awaitable[Digest]) -> tuple[str, Any]:
    try:
        return "ok", await work
    except (DigestRejected, PortError) as exc:
        return type(exc).__name__, str(exc)


@pytest.mark.parametrize("answer", [*ANSWERS, PortError("broker down")])
async def test_the_chronicler_through_the_runner_matches_the_old_path(
        monkeypatch: pytest.MonkeyPatch, answer: str | Exception) -> None:
    old_llm, old_journal = FakeLlm().always("memory-model", answer), Journal()
    new_llm, new_journal = FakeLlm().always("memory-model", answer), Journal()
    monkeypatch.setattr(agent_runner, "logged_call", new_journal)
    deps: Any = SimpleNamespace(llm=new_llm, sessions=None)

    expected = await outcome(old_ask(old_llm, old_journal))
    got = await outcome(ask_chronicler(deps, WRITER, PAYLOAD))

    assert got == expected
    assert new_llm.calls == old_llm.calls
    assert new_journal.rows == old_journal.rows
    assert new_llm.calls[0]["json_schema"] == Digest.model_json_schema()
