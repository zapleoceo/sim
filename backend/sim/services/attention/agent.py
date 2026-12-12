"""The attention agent («Внимание», docs/agents.md, docs/attention.md): one cheap, fast call per
phone check for the chats the rules could not settle. Its prompt is the owner's (or the
default) system message; the chats go as one JSON user message; the answer must be
`AttentionPlan`. It never raises: an agent that is off, fails or answers nonsense gives no plan
and a reason, and the caller falls back."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from sim.db.models import Persona
from sim.domain.agent_prompts import render_prompt
from sim.domain.agents import AgentKey, agent_config
from sim.domain.attention import AttentionPlan
from sim.domain.enums import LlmPurpose
from sim.ports import ChatMessage, ChatPart, LlmPort
from sim.services.agent_runner import AgentRunner
from sim.services.attention.decide import parse_plan
from sim.services.prompt_json import prompt_json

log = logging.getLogger(__name__)

AGENT_TIMEOUT_S = 25.0            # the attention decision is fast or not at all
NO_MODEL = "«Внимание» выключено"
UNREADABLE = "«Внимание» ответило неразборчиво"


@dataclass(frozen=True)
class AgentAnswer:
    plan: AttentionPlan | None
    error: str = ""                 # why there is no plan (the fallback's reason)


def attention_messages(persona: Persona, payload: dict[str, Any]) -> list[ChatMessage]:
    system = render_prompt(agent_config(persona, AgentKey.ATTENTION).prompt, name=persona.name,
                           gender=persona.gender)
    user = prompt_json(payload)
    return [ChatMessage(role="system", parts=[ChatPart(text=system)]),
            ChatMessage(role="user", parts=[ChatPart(text=user)])]


class AttentionAgent:
    def __init__(self, llm: LlmPort, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.runner = AgentRunner(llm, sessions)

    async def decide(self, persona: Persona, payload: dict[str, Any]) -> AgentAnswer:
        cfg = agent_config(persona, AgentKey.ATTENTION)
        if not cfg.model:
            return AgentAnswer(None, NO_MODEL)
        messages = attention_messages(persona, payload)
        try:
            # A check needs an answer in seconds: past the limit the fallback answers at the
            # end of what she is busy with (never lost).
            answer = await self.runner.ask(
                cfg, messages, purpose=LlmPurpose.ATTENTION, label="attention",
                schema=AttentionPlan, note={"json_schema": "AttentionPlan"},
                timeout_s=AGENT_TIMEOUT_S)
        except Exception as exc:        # a check must never be lost to the agent
            log.warning("persona %s: attention agent failed: %s", persona.id,
                        str(exc) or type(exc).__name__)
            return AgentAnswer(None, f"«Внимание» не ответило: {type(exc).__name__}")
        plan = parse_plan(answer)
        return AgentAnswer(plan, "" if plan is not None else UNREADABLE)
