"""`AgentRunner` (docs/agents-catalog.md §4, stage 3): the common core of a role's model call —
its settings → the messages → `logged_call` → text answering the role's JSON schema. What the
messages say and how the answer is read stays with the role. Roles move here one by one;
moved: «Охранник» (sim/services/guard.py), «Летописец» (sim/services/memory/chronicler.py),
«Паспортистка» (sim/services/passport.py), «Планировщик» (sim/services/life/planner.py),
«Внимание» (sim/services/attention/agent.py), «Собеседник» (sim/services/reply.py),
«Портретист» (sim/services/appearance.py), «Критик кадра» (sim/services/frame_critic.py),
«Зрение» (sim/services/understanding.py)."""
from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from sim.domain.agents import AgentConfig
from sim.domain.enums import LlmPurpose
from sim.ports import ChatMessage, LlmPort
from sim.services.llm_log import describe_messages, logged_call

# The answer's JSON schema: a model, a ready schema (the reply's compact one) or None (free text).
type Schema = type[BaseModel] | Mapping[str, Any] | None


def json_schema(schema: Schema) -> dict[str, Any] | None:
    if schema is None:
        return None
    if isinstance(schema, Mapping):
        return dict(schema)
    return schema.model_json_schema()


@dataclass(frozen=True)
class AgentRunner:
    llm: LlmPort
    sessions: async_sessionmaker[AsyncSession]

    async def ask(self, cfg: AgentConfig, messages: list[ChatMessage], *, purpose: LlmPurpose,
                  label: str, schema: Schema, chat_id: int | None = None,
                  reply_run_id: int | None = None,
                  note: Mapping[str, Any] | None = None,
                  timeout_s: float | None = None) -> str:
        """One logged call of the role; a Broker error propagates. `note`: what the role adds
        to the journal's request next to the messages. `timeout_s`: the call is cut there
        (TimeoutError, logged like any failure)."""
        result = await logged_call(
            self.sessions, purpose=purpose, model=cfg.model,
            request={"messages": describe_messages(messages), **(note or {})},
            call=lambda: self._chat(cfg, messages, label, schema, timeout_s),
            chat_id=chat_id, reply_run_id=reply_run_id, key_tier=cfg.key_tier,
        )
        return result.text

    def _chat(self, cfg: AgentConfig, messages: list[ChatMessage], label: str,
              schema: Schema, timeout_s: float | None) -> Any:
        chat = self.llm.chat(model=cfg.model, messages=messages, json_schema=json_schema(schema),
                             max_tokens=cfg.max_tokens, label=label, key_tier=cfg.key_tier)
        return chat if timeout_s is None else asyncio.wait_for(chat, timeout_s)
