"""Response shapes of docs/api.md, built from ORM rows. One function per shape (DRY): every
route that returns a `ChatRow`, `Media`, `TimelineItem`… goes through the same builder."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sim.api.schemas import PERSONA_FIELDS
from sim.db.models import (
    AdminUser,
    Call,
    Channel,
    Chat,
    ChatDay,
    ChatEvent,
    ChatWeek,
    Client,
    Generation,
    LlmCall,
    MediaAsset,
    Message,
    Persona,
    PersonaArc,
    PersonaCanon,
    PersonaDay,
    PersonaFilm,
    ReplyRun,
)
from sim.domain.enums import EventKind
from sim.domain.follow_up import follow_up_view
from sim.domain.passport import passport_of, stored

Json = dict[str, Any]


def media_url(media_id: int) -> str:
    return f"/api/media/{media_id}/file"


def admin_view(admin: AdminUser) -> Json:
    return {"id": admin.id, "name": admin.name, "username": admin.username}


def media_view(media: MediaAsset) -> Json:
    return {
        "id": media.id, "kind": media.kind, "mime": media.mime, "url": media_url(media.id),
        "caption": media.caption, "tags": list(media.tags or []),
        "description": media.description, "source": media.source,
        "is_reference": media.is_reference, "private": media.private, "width": media.width,
        "height": media.height,
        "duration_s": media.duration_s, "file_name": media.file_name,
        "created_at": media.created_at,
    }


def library_media_view(media: MediaAsset, scene: Json | None) -> Json:
    """`Media` of the library page: also the scene its generation was made in (place, room,
    outfit, light, shot…; `room_ref` = the owner pinned it as the room's reference)."""
    return {**media_view(media), "scene": scene or None}


def message_view(message: Message, media: MediaAsset | None) -> Json:
    view: Json = {
        "id": message.id, "direction": message.direction, "author": message.author,
        "kind": message.kind, "text": message.text, "status": message.status,
        "error": message.error, "sent_at": message.sent_at,
    }
    if media is not None:
        view["media"] = media_view(media)
    return view


def call_view(call: Call) -> Json:
    return {"id": call.id, "direction": call.direction, "status": call.status,
            "duration_s": call.duration_s, "transcript": list(call.transcript or []),
            "recording_url": recording_url(call.id) if call.recording_key else None,
            "recording_s": call.recording_s if call.recording_key else None}


def recording_url(call_id: int) -> str:
    return f"/api/calls/{call_id}/recording"


def generation_view(generation: Generation) -> Json:
    return {"id": generation.id, "kind": generation.kind, "status": generation.status,
            "caption": generation.caption, "error": generation.error}


def timeline_item(event: ChatEvent, *, message: Message | None = None,
                  media: MediaAsset | None = None, call: Call | None = None,
                  generation: Generation | None = None) -> Json:
    item: Json = {
        "id": event.id, "kind": event.kind, "actor": event.actor,
        "created_at": event.created_at, "in_context": event.in_context,
        "reply_run_id": event.reply_run_id, "data": dict(event.data or {}),
    }
    if message is not None:
        item["message"] = message_view(message, media)
    if call is not None:
        item["call"] = call_view(call)
    if generation is not None:
        item["generation"] = generation_view(generation)
    return item


def pending_message_item(message: Message, media: MediaAsset | None, actor: str) -> Json:
    """An outgoing message the outbox has not handed to Telegram yet, so it has no journal
    event (`id` is null); the `message_out` event replaces it in the timeline once sent."""
    return {
        "id": None, "kind": EventKind.MESSAGE_OUT, "actor": actor,
        "created_at": message.created_at, "in_context": True,
        "reply_run_id": message.reply_run_id, "data": {},
        "message": message_view(message, media),
    }


def client_brief(client: Client) -> Json:
    return {"id": client.id, "name": client.name, "username": client.username,
            "ai_enabled": client.ai_enabled}


def persona_brief(persona: Persona | None) -> Json | None:
    return None if persona is None else {"id": persona.id, "name": persona.name,
                                         "avatar_media_id": persona.avatar_media_id}


def client_view(client: Client) -> Json:
    """`passport` is always the full shape (defaults for what is unknown)."""
    return {
        "id": client.id, "persona_id": client.persona_id, "name": client.name,
        "username": client.username, "phone": client.phone, "timezone": client.timezone,
        "notes": client.notes, "ai_enabled": client.ai_enabled,
        "registration_link": client.registration_link,
        "passport": stored(passport_of(client.passport)),
        "created_at": client.created_at, "last_seen_at": client.last_seen_at,
    }


def messengers(client: Client) -> list[str]:
    """The messengers the client has an identity in, sorted (one identity per messenger)."""
    return sorted({str(identity.channel_kind) for identity in client.identities})


def match_brief(client: Client, persona: Persona | None) -> Json:
    """One side of a «возможно, один человек» pair: who it is and where they write."""
    return {**client_brief(client), "phone": client.phone, "messengers": messengers(client),
            "persona": persona_brief(persona), "last_seen_at": client.last_seen_at}


def channel_brief(channel: Channel | None) -> Json | None:
    """Which messenger a chat is in (the dashboard shows its icon)."""
    return None if channel is None else {"id": channel.id, "kind": channel.kind,
                                         "title": channel.title}


def person_chat(chat: Chat, channel: Channel | None, last_client_at: datetime | None) -> Json:
    """One of the client's chats with a persona, as the chat row lists them (`chats`)."""
    return {"id": chat.id, "channel": channel_brief(channel), "unread_count": chat.unread_count,
            "last_message_at": chat.last_message_at, "last_client_at": last_client_at,
            "ai_enabled": chat.ai_enabled, "needs_operator": chat.needs_operator,
            "follow_up": follow_up_view(chat.follow_up)}


def chat_row(chat: Chat, client: Client, last: Message | None,
             persona: Persona | None = None, *, status: Json | None = None,
             channel: Channel | None = None, chats: list[Json] | None = None) -> Json:
    """`persona_status` — what she is doing about this chat now, for the team only
    (sim/services/persona_status.py); `channel` — the messenger of the chat; `chats` — every
    chat of this client with this persona (itself included), most recent first, and
    `unread_total` over them (docs/frontend.md, «Одна лента на клиента»)."""
    chats = chats or []
    return {
        "id": chat.id, "client": client_brief(client), "persona": persona_brief(persona),
        "channel": channel_brief(channel),
        "ai_enabled": chat.ai_enabled, "attention_instant": chat.attention_instant,
        "no_refusals": chat.no_refusals,
        "calls_out": chat.calls_out,
        "needs_operator": chat.needs_operator, "unread_count": chat.unread_count,
        "persona_status": status,
        "follow_up": follow_up_view(chat.follow_up),
        "chats": chats,
        "unread_total": sum(c["unread_count"] for c in chats) if chats else chat.unread_count,
        "last_message_at": chat.last_message_at,
        "last_message": None if last is None else {
            "kind": last.kind, "direction": last.direction, "author": last.author,
            "text": last.text,
        },
    }


def llm_call_view(call: LlmCall) -> Json:
    return {
        "id": call.id, "purpose": call.purpose, "model": call.model, "request": call.request,
        "response": call.response, "tokens_in": call.tokens_in, "tokens_out": call.tokens_out,
        "cost_usd": call.cost_usd, "latency_ms": call.latency_ms, "error": call.error,
        "created_at": call.created_at,
    }


def reply_run_view(run: ReplyRun, llm_calls: list[LlmCall]) -> Json:
    return {
        "id": run.id, "status": run.status, "context": run.context, "plan": run.plan,
        "guard_verdicts": run.guard_verdicts, "error": run.error,
        "llm_calls": [llm_call_view(c) for c in llm_calls],
    }


def persona_view(persona: Persona) -> Json:
    """All columns of `persona` except the audit timestamps and `life` (its own path)."""
    return {"id": persona.id, "is_active": persona.is_active,
            **{f: getattr(persona, f) for f in PERSONA_FIELDS}}


def persona_row(persona: Persona, *, leads: int, channels: list[Channel]) -> Json:
    """One row of «Персонажи»: who, AI on/off, how many leads, the channels' state."""
    return {
        "id": persona.id, "name": persona.name, "avatar_media_id": persona.avatar_media_id,
        "is_active": persona.is_active, "ai_enabled": persona.ai_enabled, "leads_count": leads,
        "channels": [channel_view(c) for c in channels],
    }


def arc_view(arc: PersonaArc) -> Json:
    return {"id": arc.id, "title": arc.title, "summary": arc.summary, "stage": arc.stage,
            "status": arc.status, "started_on": arc.started_on, "ends_on": arc.ends_on,
            "updated_at": arc.updated_at}


def day_view(row: PersonaDay) -> Json:
    return {"day": row.day, "events": list(row.events or []), "summary": row.summary,
            "source": row.source, "model": row.model, "error": row.error,
            "updated_at": row.updated_at}


def diary_view(row: ChatDay | ChatWeek) -> Json:
    """A chat's day (`day`) or week (`week`, its Monday) summary (docs/memory.md)."""
    period = {"day": row.day} if isinstance(row, ChatDay) else {"week": row.week}
    return {**period, "summary": row.summary, "facts": list(row.facts or []),
            "source": row.source, "model": row.model, "error": row.error,
            "first_event_id": row.first_event_id, "last_event_id": row.last_event_id,
            "updated_at": row.updated_at}


def film_view(film: PersonaFilm) -> Json:
    return {"id": film.id, "title": film.title, "year": film.year or None,
            "genres": film.genres, "source": film.source, "favorite": film.favorite}


def canon_view(item: PersonaCanon) -> Json:
    return {"id": item.id, "fact": item.fact, "status": item.status, "chat_id": item.chat_id,
            "event_id": item.event_id, "source": item.source,
            "vera_event_ids": list(item.vera_event_ids or []), "created_at": item.created_at}


def channel_view(channel: Channel) -> Json:
    """Never includes `credentials_enc`."""
    return {
        "id": channel.id, "persona_id": channel.persona_id, "kind": channel.kind,
        "title": channel.title, "status": channel.status,
        "account_label": channel.account_label,
        "last_error": channel.last_error, "last_activity_at": channel.last_activity_at,
    }
