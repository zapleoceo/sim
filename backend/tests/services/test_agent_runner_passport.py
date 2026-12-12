"""Stage 3 (docs/agents-catalog.md): «Паспортистка» through `AgentRunner` sends the same request
and reads the answer the same way as before the move. `old_ask` is the model part of
`PassportService.update` as it was; `logged_call` is a stand-in. No database, no Broker."""
from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from datetime import date
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from sim.domain.agents import AgentConfig, KeyTier
from sim.domain.enums import LlmPurpose
from sim.domain.passport import Passport, PassportUpdate
from sim.ports import PortError
from sim.services import agent_runner
from sim.services.llm_log import describe_messages
from sim.services.passport import _Snapshot, ask_passport, passport_messages
from sim.services.plan_check import extract_json
from tests.fakes.ai import FakeLlm

ANSWERS = ['{"text": "Дима, 30 лет, любит кофе", "age": 30, "city": "Дананг"}',
           '```json\n{"text": "коротко"}\n```', '{"text": "   "}', "не знаю",
           '{"text": "ок", "age": 500}', '{"text": "ок", "extra": 1}']
SNAP = _Snapshot(client_id=7, persona_name="Марина",
                 agent=AgentConfig(model="passport-model", key_tier=KeyTier.AUTO,
                                   prompt="Ты паспортистка {name}.", max_tokens=900),
                 passport=Passport(), day=date(2026, 12, 11),
                 days=[{"date": "11.12", "summary": "гуляли", "facts": []}],
                 dialog=["[10:00] Дима: привет"], remember=["купить кофе"])
CHAT = 5


class Journal:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    async def __call__(self, sessions: Any, *, call: Callable[[], Awaitable[Any]],
                       **kwargs: Any) -> Any:
        self.rows.append(kwargs)
        return await call()


async def old_ask(llm: FakeLlm, journal: Journal) -> PassportUpdate | None:
    messages = passport_messages(SNAP)
    agent = SNAP.agent
    result = await journal(
        None, purpose=LlmPurpose.PASSPORT, model=agent.model,
        request={"messages": describe_messages(messages), "json_schema": "PassportUpdate",
                 "day": SNAP.day.isoformat()},
        call=lambda: llm.chat(model=agent.model, messages=messages,
                              json_schema=PassportUpdate.model_json_schema(),
                              max_tokens=agent.max_tokens, label="passport",
                              key_tier=agent.key_tier),
        chat_id=CHAT, reply_run_id=None, key_tier=agent.key_tier)
    try:
        update = PassportUpdate.model_validate(json.loads(extract_json(result.text)))
    except (json.JSONDecodeError, ValidationError):
        return None
    if not update.text.strip():
        return None
    return update


async def outcome(work: Awaitable[PassportUpdate | None]) -> tuple[str, Any]:
    try:
        return "ok", await work
    except PortError as exc:
        return "PortError", str(exc)


@pytest.mark.parametrize("answer", [*ANSWERS, PortError("broker down")])
async def test_the_passport_writer_through_the_runner_matches_the_old_path(
        monkeypatch: pytest.MonkeyPatch, answer: str | Exception) -> None:
    old_llm, old_journal = FakeLlm().always("passport-model", answer), Journal()
    new_llm, new_journal = FakeLlm().always("passport-model", answer), Journal()
    monkeypatch.setattr(agent_runner, "logged_call", new_journal)
    deps: Any = SimpleNamespace(llm=new_llm, sessions=None)

    expected = await outcome(old_ask(old_llm, old_journal))
    got = await outcome(ask_passport(deps, SNAP, CHAT))

    assert got == expected
    assert new_llm.calls == old_llm.calls
    assert new_journal.rows == old_journal.rows
    assert new_llm.calls[0]["json_schema"] == PassportUpdate.model_json_schema()
