"""SIM's `OfficeAgentRunner` passes the shared Office `AgentRunner` contract suite (copied from
muai verbatim but for the `port-import` line; version and digest are pinned below and published
in muai `vera3/docs/office-agents.md`). No database, no Broker: `logged_call` is a stand-in."""
from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import pytest

from sim.domain.enums import LlmPurpose
from sim.domain.office_agent import CONTRACT_VERSION, AgentRunner
from sim.ports import ChatMessage, ChatResult, PortError, Usage
from sim.services import agent_runner
from sim.services.office_agent_runner import OfficeAgentRunner, is_quota
from tests.office.agent_runner_contract import (
    CASES,
    SUITE_VERSION,
    ModelCall,
    Reply,
    ScriptedModel,
    suite_digest,
)

#: muai vera3/docs/office-agents.md publishes the same pair; a change there is a change here.
MUAI_SUITE = ("e9-2", "8be0cb3cc578ec81d606085105fb831ff9222d4f738fcaaa63934442b5f8c5c0")


class ScriptedLlm:
    """`LlmPort` answering by the suite's script and recording every call as a `ModelCall`."""

    def __init__(self, scripted: ScriptedModel) -> None:
        self.scripted = scripted

    async def chat(self, *, model: str, messages: Sequence[ChatMessage],
                   json_schema: dict[str, Any] | None = None, max_tokens: int = 4096,
                   label: str = "", key_tier: str = "auto") -> ChatResult:
        self.scripted.calls.append(ModelCall(
            model=model, priority=None, deadline_s=None, json_schema=json_schema,
            messages=tuple({"role": m.role, "content": "".join(p.text or "" for p in m.parts)}
                           for m in messages)))
        reply = self.scripted.reply
        if reply.kind == "hang":
            await asyncio.sleep(30)
        if reply.kind == "quota":
            raise PortError("chat job j1 failed: quota_exhausted: weekly cap", retryable=True)
        if reply.kind == "fail":
            raise PortError("chat job j1 failed: provider_error: down", retryable=True)
        text = reply.value if reply.kind == "text" else json.dumps(reply.value)
        return ChatResult(text=text, usage=Usage(model=model))

    async def list_models(self) -> list[Any]:
        return []


async def _journal(sessions: Any, *, call: Callable[[], Awaitable[Any]], **_: Any) -> Any:
    return await call()


@pytest.fixture(autouse=True)
def _no_journal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_runner, "logged_call", _journal)


def make_sim(scripted: ScriptedModel) -> OfficeAgentRunner:
    core = agent_runner.AgentRunner(llm=ScriptedLlm(scripted),
                                    sessions=None)  # type: ignore[arg-type]
    return OfficeAgentRunner(runner=core, purpose=LlmPurpose.REPLY)


@pytest.mark.parametrize("case", CASES, ids=[c.__name__ for c in CASES])
async def test_sim_runner_passes_the_shared_suite(case: Any) -> None:
    await case(make_sim)


def test_sim_runner_is_the_port() -> None:
    assert CONTRACT_VERSION == "e0-1"
    assert isinstance(make_sim(ScriptedModel(Reply("fail"))), AgentRunner)


def test_suite_matches_muai() -> None:
    assert (SUITE_VERSION, suite_digest()) == MUAI_SUITE


def test_quota_detection() -> None:
    assert is_quota(PortError("job 1 failed: quota_exhausted"))
    http = PortError("HTTP 429")
    http.status = 429  # type: ignore[attr-defined]
    assert is_quota(http)
    assert not is_quota(PortError("HTTP 502"))
