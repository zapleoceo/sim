"""SIM's implementation of the Office v2 `AgentRunner` port (sim/domain/office_agent.py,
docs/office-agent-runner.md): an agent definition + an assignment → one call through SIM's own
`AgentRunner.ask` (journal, key tier) → an output checked against the assignment's JSON schema.

The prompt is minimal (owner's decision, room #8616): the persona as the system message, the
assignment and its input as the user message, nothing else. Capabilities are explicit: no Broker
lanes here, so an interactive assignment is refused rather than run as batch; the runner itself
enforces the assignment's deadline (same as Vera's runner)."""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

from jsonschema import Draft202012Validator

from sim.domain.agents import DEFAULT_MAX_TOKENS, AgentConfig, KeyTier
from sim.domain.enums import LlmPurpose
from sim.domain.office_agent import AgentDef, Assignment, RunResult
from sim.ports import ChatMessage, ChatPart, PortError
from sim.services.agent_runner import AgentRunner
from sim.services.plan_check import extract_json

QUOTA_HTTP_STATUS = 429
#: SIM's `LlmPort` has no Broker lanes yet (plan step S1): only batch assignments run.
SUPPORTED_PRIORITIES = frozenset({"batch"})


def office_messages(agent_def: AgentDef, assignment: Assignment,
                    payload: dict[str, Any]) -> list[ChatMessage]:
    body = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    user = ChatMessage(role="user", parts=(ChatPart(text=f"{assignment.prompt}\n\n{body}"),))
    if not agent_def.persona:
        return [user]
    return [ChatMessage(role="system", parts=(ChatPart(text=agent_def.persona),)), user]


def is_quota(exc: PortError) -> bool:
    """The Broker has no separate quota error for SIM yet: HTTP 429 or a quota code/text."""
    return getattr(exc, "status", None) == QUOTA_HTTP_STATUS or "quota" in str(exc).lower()


def parse_output(text: str) -> dict[str, Any] | None:
    try:
        value = json.loads(extract_json(text))
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


@dataclass(frozen=True)
class OfficeAgentRunner:
    """`purpose` — the journal purpose of the SIM role this agent stands for."""

    runner: AgentRunner
    purpose: LlmPurpose
    key_tier: KeyTier = KeyTier.AUTO
    max_tokens: int = DEFAULT_MAX_TOKENS
    capabilities: frozenset[str] = field(default=frozenset())

    async def run(self, agent_def: AgentDef, assignment: Assignment,
                  payload: dict[str, Any]) -> RunResult:
        if assignment.agent_def_id != agent_def.agent_def_id:
            raise ValueError(f"assignment {assignment.assignment_id} belongs to "
                             f"{assignment.agent_def_id}, not {agent_def.agent_def_id}")
        if assignment.priority not in SUPPORTED_PRIORITIES:
            return RunResult("failed", None, agent_def.model,
                             {"reason": "unsupported_priority", "retryable": False})
        cfg = AgentConfig(model=agent_def.model, key_tier=self.key_tier, prompt="",
                          max_tokens=self.max_tokens)
        ask = self.runner.ask(
            cfg, office_messages(agent_def, assignment, payload), purpose=self.purpose,
            label=f"agent:{agent_def.agent_def_id}:{assignment.assignment_id}",
            schema=assignment.output_schema)
        try:
            text = await asyncio.wait_for(ask, timeout=assignment.deadline_s)
        except TimeoutError:
            return RunResult("failed", None, agent_def.model,
                             {"reason": "deadline", "retryable": True})
        except PortError as exc:
            status = "quota_wait" if is_quota(exc) else "failed"
            return RunResult(status, None, agent_def.model,
                             {"reason": str(exc)[:500], "retryable": exc.retryable})
        output = parse_output(text)
        if output is None:
            return RunResult("invalid_output", None, agent_def.model,
                             {"errors": ["answer is not a JSON object"]})
        errors = [e.message for e in
                  Draft202012Validator(assignment.output_schema).iter_errors(output)][:5]
        if errors:
            return RunResult("invalid_output", None, agent_def.model, {"errors": errors})
        return RunResult("ok", output, agent_def.model, {})
