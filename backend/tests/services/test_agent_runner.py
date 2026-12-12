"""Stage 3 of the agent catalog (docs/agents-catalog.md): «Охранник» through `AgentRunner` sends
the same request and reads the answer the same way as before the move. `old_check` is the body
of `Guard.check` as it was, kept here as the reference; `logged_call` is a stand-in that records
what the journal would get. No database, no Broker."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from sim.db.models import Persona
from sim.domain.agents import AgentKey, agent_config
from sim.domain.enums import LlmPurpose
from sim.domain.plan import GuardVerdict, ReplyPlan
from sim.ports import PortError
from sim.services import agent_runner
from sim.services.context.facts import Facts
from sim.services.guard import Guard, evidence_route, guard_messages, parse_verdict
from sim.services.llm_log import describe_messages
from tests.fakes.ai import FakeLlm

ANSWERS = ['{"ok": true, "reason": ""}', '{"ok": false, "reason": "назвала фамилию"}',
           '```json\n{"ok": false}\n```', "не знаю", '{"ok": "может"}']
PLAN = ReplyPlan.model_validate({"messages": [{"type": "text", "text": "привет!"}]})
FACTS = Facts(lines=("Сейчас вечер.",))
CLIENT = ["[21.11 20:29] Дима: привет"]


def persona() -> Persona:
    return Persona(id=1, name="Марина", gender="female", language="ru", guard_rules="Без фамилии.",
                   agents={AgentKey.REPLY: {"model": "reply-model", "key_tier": "free"},
                           AgentKey.GUARD: {"model": "guard-model", "max_tokens": 300}})


class Journal:
    """In place of `logged_call`: records its arguments and runs the call."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    async def __call__(self, sessions: Any, *, call: Callable[[], Awaitable[Any]],
                       **kwargs: Any) -> Any:
        self.rows.append(kwargs)
        return await call()


async def old_check(llm: FakeLlm, journal: Journal, memory: str) -> GuardVerdict:
    who = persona()
    cfg = evidence_route(who) if memory else agent_config(who, AgentKey.GUARD)
    messages = guard_messages(who, FACTS, CLIENT, PLAN, memory)
    result = await journal(
        None, purpose=LlmPurpose.GUARD, model=cfg.model,
        request={"messages": describe_messages(messages)},
        call=lambda: llm.chat(model=cfg.model, messages=messages,
                              json_schema=GuardVerdict.model_json_schema(),
                              max_tokens=cfg.max_tokens, label="guard", key_tier=cfg.key_tier),
        chat_id=5, reply_run_id=9, key_tier=cfg.key_tier)
    verdict = parse_verdict(result.text)
    if not verdict.ok and not verdict.reason:
        return GuardVerdict(ok=False, reason="без объяснения причины")
    return verdict


def scripted(answer: str | Exception) -> FakeLlm:
    return FakeLlm().always("guard-model", answer).always("reply-model", answer)


async def new_check(llm: FakeLlm, memory: str) -> GuardVerdict:
    return await Guard(llm, None).check(     # type: ignore[arg-type]
        persona=persona(), facts=FACTS, client_lines=CLIENT, plan=PLAN, chat_id=5,
        reply_run_id=9, memory=memory)


@pytest.mark.parametrize("memory", ["", "# Из его памяти\n- пил кофе"], ids=["plain", "evidence"])
@pytest.mark.parametrize("answer", ANSWERS)
async def test_the_guard_through_the_runner_matches_the_old_path(
        monkeypatch: pytest.MonkeyPatch, answer: str, memory: str) -> None:
    old_llm, old_journal = scripted(answer), Journal()
    new_llm, new_journal = scripted(answer), Journal()
    monkeypatch.setattr(agent_runner, "logged_call", new_journal)

    expected = await old_check(old_llm, old_journal, memory)
    verdict = await new_check(new_llm, memory)

    assert verdict == expected
    assert new_llm.calls == old_llm.calls            # model, messages, schema, limits, tier
    assert new_journal.rows == old_journal.rows      # what `llm_call` gets
    [call] = new_llm.calls
    assert call["json_schema"] == GuardVerdict.model_json_schema()
    assert call["model"] == ("reply-model" if memory else "guard-model")


async def test_a_broker_error_still_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_runner, "logged_call", Journal())
    with pytest.raises(PortError):
        await new_check(scripted(PortError("broker down")), "")
