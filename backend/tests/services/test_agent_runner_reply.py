"""Stage 3 (docs/agents-catalog.md): «Собеседник» through `AgentRunner` sends the same request
(the compact reply schema, the turn's ids, the «Из памяти» record on the second call) as before
the move. `old_call` is the body of `ReplyService._call_model` as it was; `logged_call` is a
stand-in. No database, no Broker. The reply context itself is pinned by the context snapshots
(test_context_snapshots.py)."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from sim.clock import FixedClock
from sim.config import Settings
from sim.db.models import Persona
from sim.domain.agents import AgentKey, agent_config
from sim.domain.enums import LlmPurpose
from sim.ports import ChatMessage, ChatPart, PortError
from sim.services import agent_runner
from sim.services.llm_log import describe_messages
from sim.services.reply import PLAN_SCHEMA, ReplyService, _Turn
from tests.fakes.ai import FakeLlm

MESSAGES = [ChatMessage(role="system", parts=[ChatPart(text="Ты Марина.")]),
            ChatMessage(role="user", parts=[ChatPart(text="[20:29] Дима: привет")])]
RECALL = SimpleNamespace(request={"query": "отпуск", "found": 2, "life": {"found": 1}})


def turn(recall: Any) -> _Turn:
    persona = Persona(id=1, name="Марина", gender="female", language="ru",
                      agents={AgentKey.REPLY: {"model": "reply-model", "key_tier": "paid",
                                               "max_tokens": 3000}})
    return _Turn(run_id=9, chat_id=5, persona=persona, ctx=None,   # type: ignore[arg-type]
                 recall=recall)


class Journal:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    async def __call__(self, sessions: Any, *, call: Callable[[], Awaitable[Any]],
                       **kwargs: Any) -> Any:
        self.rows.append(kwargs)
        return await call()


async def old_call(llm: FakeLlm, journal: Journal, now: _Turn) -> str:
    cfg = agent_config(now.persona, AgentKey.REPLY)
    request: dict[str, Any] = {"messages": describe_messages(MESSAGES),
                               "json_schema": "ReplyPlan"}
    if now.recall is not None:
        request["recall"] = now.recall.request
    result = await journal(
        None, purpose=LlmPurpose.REPLY, model=cfg.model, request=request,
        call=lambda: llm.chat(model=cfg.model, messages=MESSAGES, json_schema=PLAN_SCHEMA,
                              max_tokens=cfg.max_tokens, label="reply", key_tier=cfg.key_tier),
        chat_id=now.chat_id, reply_run_id=now.run_id, key_tier=cfg.key_tier)
    return result.text


async def outcome(work: Awaitable[str]) -> tuple[str, str]:
    try:
        return "ok", await work
    except PortError as exc:
        return "PortError", str(exc)


@pytest.mark.parametrize("recall", [None, RECALL], ids=["first", "after-recall"])
@pytest.mark.parametrize("answer", ['{"messages": []}', "не план", PortError("broker down")],
                         ids=["plan", "text", "broker"])
async def test_the_reply_call_through_the_runner_matches_the_old_path(
        monkeypatch: pytest.MonkeyPatch, recall: Any, answer: str | Exception) -> None:
    old_llm, old_journal = FakeLlm().always("reply-model", answer), Journal()
    new_llm, new_journal = FakeLlm().always("reply-model", answer), Journal()
    monkeypatch.setattr(agent_runner, "logged_call", new_journal)
    deps: Any = SimpleNamespace(llm=new_llm, sessions=None, settings=Settings(),
                                clock=FixedClock(datetime(2026, 12, 12, tzinfo=UTC)))

    expected = await outcome(old_call(old_llm, old_journal, turn(recall)))
    got = await outcome(ReplyService(deps)._call_model(turn(recall), MESSAGES))

    assert got == expected
    assert new_llm.calls == old_llm.calls
    assert new_llm.calls[0]["json_schema"] == PLAN_SCHEMA       # the compact schema, not ReplyPlan's
    assert new_journal.rows == old_journal.rows
