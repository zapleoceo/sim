"""Stage 3 (docs/agents-catalog.md): «Портретист» through `AgentRunner` sends the same request
(free text, no JSON schema; the references as files, logged by size) and returns the same
description as before the move. `old_describe` is the body of `describe_appearance` as it was;
`logged_call` is a stand-in. No database, no Broker."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest

from sim.domain.agents import AgentConfig, KeyTier
from sim.domain.enums import LlmPurpose
from sim.ports import PortError
from sim.services import agent_runner
from sim.services.appearance import appearance_messages, describe_appearance
from sim.services.llm_log import describe_messages
from tests.fakes.ai import FakeLlm

AGENT = AgentConfig(model="vision-model", key_tier=KeyTier.AUTO, prompt="Describe her.",
                    max_tokens=800)
REFERENCES = [(b"\xff\xd8one", "image/jpeg"), (b"\x89PNGtwo", "image/png")]


class Journal:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    async def __call__(self, sessions: Any, *, call: Callable[[], Awaitable[Any]],
                       **kwargs: Any) -> Any:
        self.rows.append(kwargs)
        return await call()


async def old_describe(llm: FakeLlm, journal: Journal) -> str:
    messages = appearance_messages(AGENT.prompt, REFERENCES)
    result = await journal(
        None, purpose=LlmPurpose.VISION, model=AGENT.model,
        request={"messages": describe_messages(messages), "task": "appearance"},
        call=lambda: llm.chat(model=AGENT.model, messages=messages,
                              max_tokens=AGENT.max_tokens, label="appearance",
                              key_tier=AGENT.key_tier),
        chat_id=None, reply_run_id=None, key_tier=AGENT.key_tier)
    return " ".join(result.text.split())


async def outcome(work: Awaitable[str]) -> tuple[str, str]:
    try:
        return "ok", await work
    except PortError as exc:
        return "PortError", str(exc)


@pytest.mark.parametrize("answer", ["Green eyes,\n  dark hair. ", "", PortError("broker down")],
                         ids=["text", "empty", "broker"])
async def test_the_portraitist_through_the_runner_matches_the_old_path(
        monkeypatch: pytest.MonkeyPatch, answer: str | Exception) -> None:
    old_llm, old_journal = FakeLlm().always("vision-model", answer), Journal()
    new_llm, new_journal = FakeLlm().always("vision-model", answer), Journal()
    monkeypatch.setattr(agent_runner, "logged_call", new_journal)
    deps: Any = SimpleNamespace(llm=new_llm, sessions=None)

    expected = await outcome(old_describe(old_llm, old_journal))
    got = await outcome(describe_appearance(deps, agent=AGENT, references=REFERENCES))

    assert got == expected
    assert new_llm.calls == old_llm.calls
    assert new_llm.calls[0]["json_schema"] is None              # free text, as before
    assert new_journal.rows == old_journal.rows
