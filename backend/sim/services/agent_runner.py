"""`AgentRunner` (docs/agents-catalog.md §4, stage 3): the common core of a role's model call —
its settings → the messages → `logged_call` → text answering the role's JSON schema. What the
messages say and how the answer is read stays with the role. Roles move here one by one; the
first is «Охранник» (sim/services/guard.py)."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from sim.domain.agents import AgentConfig
from sim.domain.enums import LlmPurpose
from sim.ports import ChatMessage, LlmPort
from sim.services.llm_log import describe_messages, logged_call


@dataclass(frozen=True)
class AgentRunner:
    llm: LlmPort
    sessions: async_sessionmaker[AsyncSession]

    async def ask(self, cfg: AgentConfig, messages: list[ChatMessage], *, purpose: LlmPurpose,
                  label: str, schema: type[BaseModel] | Mapping[str, Any],
                  chat_id: int | None = None, reply_run_id: int | None = None) -> str:
        """One logged call of the role; a Broker error propagates. `schema` is a role's pydantic
        model or a ready JSON Schema (an Office assignment, sim/services/office_agent_runner.py)."""
        json_schema = dict(schema) if isinstance(schema, Mapping) else schema.model_json_schema()
        result = await logged_call(
            self.sessions, purpose=purpose, model=cfg.model,
            request={"messages": describe_messages(messages)},
            call=lambda: self.llm.chat(model=cfg.model, messages=messages,
                                       json_schema=json_schema,
                                       max_tokens=cfg.max_tokens, label=label,
                                       key_tier=cfg.key_tier),
            chat_id=chat_id, reply_run_id=reply_run_id, key_tier=cfg.key_tier,
        )
        return result.text
