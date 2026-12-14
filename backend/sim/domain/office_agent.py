"""The Office v2 `AgentRunner` port (muai `vera_shared/office/ports/agent_runner.py`, contract
`e0-1`): one run/result contract shared by Vera and SIM, two implementations, one contract suite
(`tests/office/agent_runner_contract.py`, docs/office-agent-runner.md). A contract of the run and
its result, not a shared scope: an agent sees only its own connectors.

Same shape as muai on purpose; a shared package comes once the contract has settled (baseline v1
§3). Change it only together with muai."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

CONTRACT_VERSION = "e0-1"

RunStatus = Literal["ok", "invalid_output", "quota_wait", "failed"]


@dataclass(frozen=True)
class AgentDef:
    agent_def_id: str
    version: int
    model: str
    connectors: tuple[str, ...]
    persona: str | None = None


@dataclass(frozen=True)
class Assignment:
    assignment_id: str
    agent_def_id: str
    prompt: str
    output_schema: dict[str, Any]
    priority: Literal["interactive", "batch"] = "batch"
    deadline_s: int = 600


@dataclass(frozen=True)
class RunResult:
    status: RunStatus
    output: dict[str, Any] | None
    model: str | None
    details: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class AgentRunner(Protocol):
    """status=ok only with an output that passed the assignment's output_schema."""

    async def run(self, agent_def: AgentDef, assignment: Assignment,
                  payload: dict[str, Any]) -> RunResult: ...
