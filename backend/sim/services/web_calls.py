"""Process-local invitations for the single-worker, single-chat browser pilot."""
from __future__ import annotations

import base64
import secrets
from dataclasses import dataclass
from datetime import datetime
from time import monotonic
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from sim.adapters.storage import MediaNotFound
from sim.db.models import Call, Chat, Client, MediaAsset, Persona
from sim.domain.ai_gate import ai_block
from sim.domain.enums import CallDirection, CallStatus, EventKind
from sim.events import append_event
from sim.services.context.builder import ContextBuilder
from sim.services.deps import Deps

INVITE_TTL_S = 300
MAX_PORTRAIT_BYTES = 512 * 1024
PORTRAIT_TYPES = {"image/jpeg", "image/png", "image/webp"}


@dataclass(frozen=True)
class Invitation:
    token: str
    chat_id: int
    persona_id: int
    expires_at: float


class WebInvites:
    def __init__(self) -> None:
        self.pending: Invitation | None = None
        self.active = False

    def issue(self, chat_id: int, persona_id: int) -> Invitation:
        invite = Invitation(secrets.token_urlsafe(32), chat_id, persona_id,
                            monotonic() + INVITE_TTL_S)
        self.pending = invite
        return invite

    def take(self, token: str) -> Invitation | None:
        invite = self.pending
        if (self.active or invite is None or invite.expires_at <= monotonic()
                or not token.isascii() or len(token) != len(invite.token)
                or not secrets.compare_digest(token, invite.token)):
            return None
        self.pending = None
        self.active = True
        return invite


def web_calls_enabled_for(deps: Deps, chat_id: int) -> bool:
    return (deps.settings.web_calls_enabled and chat_id > 0
            and deps.settings.web_call_chat_id == chat_id and deps.video_live is not None)


async def callable_persona(db: AsyncSession, chat_id: int) -> Persona | None:
    chat = await db.get(Chat, chat_id)
    if chat is None:
        return None
    persona = await db.get(Persona, chat.persona_id)
    client = await db.get(Client, chat.client_id)
    if persona is None or not persona.calls_enabled or ai_block(persona, client, chat):
        return None
    return persona


async def call_setup(deps: Deps, invite: Invitation) -> tuple[str, str, str, str] | None:
    async with deps.sessions() as db, db.begin():
        persona = await callable_persona(db, invite.chat_id)
        if persona is None or persona.id != invite.persona_id:
            return None
        context = await ContextBuilder(deps.clock, deps.settings).for_call(db, invite.chat_id)
        name = persona.name
        asset = (await db.get(MediaAsset, persona.avatar_media_id)
                 if persona.avatar_media_id else None)
        portrait = await portrait_url(deps, asset, persona.id)
    return context.system, context.language, name, portrait


async def portrait_url(deps: Deps, asset: MediaAsset | None, persona_id: int) -> str:
    if (asset is None or asset.private or asset.persona_id != persona_id
            or asset.mime not in PORTRAIT_TYPES or not 0 < asset.size_bytes <= MAX_PORTRAIT_BYTES):
        return ""
    try:
        picture = await deps.storage.get(asset.storage_key)
    except (MediaNotFound, FileNotFoundError, KeyError):
        return ""
    if len(picture) > MAX_PORTRAIT_BYTES:
        return ""
    return f"data:{asset.mime};base64,{base64.b64encode(picture).decode('ascii')}"


async def record_call(deps: Deps, invite: Invitation, started: datetime, finished: datetime,
                      summary: dict[str, Any], error: str | None) -> None:
    status = CallStatus.FAILED if error else CallStatus.ENDED
    try:
        cost = float(summary["cost_usd"])
    except (KeyError, ValueError, TypeError):
        cost = None
    async with deps.sessions() as db, db.begin():
        row = Call(chat_id=invite.chat_id, direction=CallDirection.IN, status=status,
                   started_at=started, ended_at=finished, error=error, transcript=[],
                   duration_s=(finished - started).total_seconds(),
                   model=str(summary.get("model") or "gpt-live-1.2")[:160], cost_usd=cost)
        db.add(row)
        await db.flush()
        await append_event(db, chat_id=invite.chat_id, kind=EventKind.CALL, actor="client",
                           call_id=row.id, in_context=False,
                           data={"transport": "web", "direction": "in", "status": status.value,
                                 "duration_s": row.duration_s, "lines": 0, "error": error,
                                 "end_reason": summary.get("end_reason"),
                                 "request_id": summary.get("request_id"),
                                 "usage_finalized": summary.get("usage_finalized", False)})
