"""Stage 3 (docs/agents-catalog.md): «Критик кадра» through `AgentRunner` sends the same request
(the frame and the room photos as files, no JSON schema, the generation's ids) and reads the
same verdict as before the move. `old_check` is the body of `check_frame` as it was;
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
from sim.services.frame_critic import (
    FrameVerdict,
    check_frame,
    critic_messages,
    parse_frame_verdict,
)
from sim.services.llm_log import describe_messages
from tests.fakes.ai import FakeLlm

AGENT = AgentConfig(model="critic-model", key_tier=KeyTier.AUTO, prompt="Check the frame.",
                    max_tokens=600)
NO_MODEL = AgentConfig(model="", key_tier=KeyTier.AUTO, prompt="Check the frame.",
                       max_tokens=600)
FRAME = (b"\xff\xd8frame", "image/jpeg")
ROOMS = [(b"\xff\xd8room", "image/jpeg")]


class Journal:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    async def __call__(self, sessions: Any, *, call: Callable[[], Awaitable[Any]],
                       **kwargs: Any) -> Any:
        self.rows.append(kwargs)
        return await call()


async def old_check(llm: FakeLlm, journal: Journal, agent: AgentConfig,
                    interior: str) -> FrameVerdict | None:
    if not agent.model:
        return None
    messages = critic_messages(agent.prompt, asked="покажи кадр", task="a film frame",
                               frame=FRAME, rooms=ROOMS, interior=interior)
    result = await journal(
        None, purpose=LlmPurpose.VISION, model=agent.model,
        request={"messages": describe_messages(messages), "task": "frame_critic",
                 "generation_id": 7},
        call=lambda: llm.chat(model=agent.model, messages=messages,
                              max_tokens=agent.max_tokens, label="critic",
                              key_tier=agent.key_tier),
        chat_id=5, reply_run_id=9, key_tier=agent.key_tier)
    verdict = parse_frame_verdict(result.text, strict=bool(interior))
    if not verdict.ok and not verdict.reason:
        return FrameVerdict(ok=False, reason="без объяснения причины")
    return verdict


async def outcome(work: Awaitable[FrameVerdict | None]) -> tuple[str, Any]:
    try:
        return "ok", await work
    except PortError as exc:
        return "PortError", str(exc)


async def both(monkeypatch: pytest.MonkeyPatch, agent: AgentConfig, answer: str | Exception,
               interior: str) -> tuple[FakeLlm, Journal]:
    old_llm, old_journal = FakeLlm().always("critic-model", answer), Journal()
    new_llm, new_journal = FakeLlm().always("critic-model", answer), Journal()
    monkeypatch.setattr(agent_runner, "logged_call", new_journal)
    deps: Any = SimpleNamespace(llm=new_llm, sessions=None)

    expected = await outcome(old_check(old_llm, old_journal, agent, interior))
    got = await outcome(check_frame(
        deps, agent=agent, asked="покажи кадр", task="a film frame", frame=FRAME, rooms=ROOMS,
        chat_id=5, reply_run_id=9, generation_id=7, interior=interior))

    assert got == expected
    assert new_llm.calls == old_llm.calls
    assert new_journal.rows == old_journal.rows
    return new_llm, new_journal


@pytest.mark.parametrize("interior", ["", "Диван у окна."], ids=["ordinary", "strict"])
@pytest.mark.parametrize(
    "answer",
    ['{"ok": true}', '{"ok": false}', "неразборчиво", PortError("broker down")],
    ids=["ok", "no-reason", "unreadable", "broker"])
async def test_the_critic_through_the_runner_matches_the_old_path(
        monkeypatch: pytest.MonkeyPatch, answer: str | Exception, interior: str) -> None:
    llm, _ = await both(monkeypatch, AGENT, answer, interior)

    assert llm.calls[0]["json_schema"] is None      # read from the text, as before
    assert llm.calls[0]["label"] == "critic"


async def test_a_critic_without_a_model_still_calls_nothing(
        monkeypatch: pytest.MonkeyPatch) -> None:
    llm, journal = await both(monkeypatch, NO_MODEL, '{"ok": true}', "")

    assert llm.calls == [] and journal.rows == []
