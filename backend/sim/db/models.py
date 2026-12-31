"""Database schema of SIM v2 (PostgreSQL only). Described in docs/database.md.

Every table has `id`, `created_at`, `updated_at` from Advanced Alchemy's `BigIntAuditBase`.
Enums are stored as plain strings with a CHECK constraint (`native_enum=False`), so adding a
value is a code change plus a small migration, never an ALTER TYPE."""
from __future__ import annotations

from datetime import date, datetime
from enum import StrEnum
from typing import Any

from advanced_alchemy.base import BigIntAuditBase
from advanced_alchemy.types import DateTimeUTC
from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    literal_column,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from sim.domain.enums import (
    ArcStatus,
    Author,
    CallDirection,
    CallStatus,
    CanonStatus,
    ChannelKind,
    ChannelStatus,
    ContactKind,
    ContactSource,
    ContactStatus,
    DaySource,
    Direction,
    EventKind,
    GenerationKind,
    GenerationStatus,
    LlmPurpose,
    MediaKind,
    MediaSource,
    MessageKind,
    MessageStatus,
    RunStatus,
    UnderstandingStatus,
)

Base = BigIntAuditBase


def enum_col(enum: type[StrEnum], **kw: Any) -> Any:
    """A string column limited to the enum's values (CHECK constraint, no native PG enum)."""
    return mapped_column(
        Enum(enum, native_enum=False, length=32, values_callable=lambda e: [m.value for m in e],
             validate_strings=True, create_constraint=True),
        **kw,
    )


def jsonb_list() -> Any:
    return mapped_column(JSONB, default=list, server_default=text("'[]'::jsonb"))


def jsonb_dict() -> Any:
    return mapped_column(JSONB, default=dict, server_default=text("'{}'::jsonb"))


# --- access ----------------------------------------------------------------------------------


class AdminUser(Base):
    """Who may open the dashboard. Login is Telegram-only (Login Widget)."""

    __tablename__ = "admin_user"

    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    name: Mapped[str] = mapped_column(String(200), default="")
    username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)


class AuthSession(Base):
    __tablename__ = "auth_session"

    admin_id: Mapped[int] = mapped_column(ForeignKey("admin_user.id", ondelete="CASCADE"),
                                          index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)   # sha256 of the cookie
    csrf_token: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTimeUTC)


# --- persona ---------------------------------------------------------------------------------


class Persona(Base):
    """An AI character. There may be many (docs/personas.md); every owned row carries
    `persona_id`, and a chat is always answered by the persona of its channel."""

    __tablename__ = "persona"

    name: Mapped[str] = mapped_column(String(120), unique=True)
    gender: Mapped[str] = mapped_column(String(32), default="female")
    language: Mapped[str] = mapped_column(String(16), default="ru")
    timezone: Mapped[str] = mapped_column(String(64), default="Europe/Kyiv")
    birth_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    avatar_media_id: Mapped[int | None] = mapped_column(
        ForeignKey("media_asset.id", ondelete="SET NULL", use_alter=True), nullable=True)
    # The owner's single prompt: who she is, character, style, prohibitions.
    prompt: Mapped[str] = mapped_column(Text, default="")
    voice_id: Mapped[str] = mapped_column(String(64), default="")       # Gemini prebuilt voice
    voice_style: Mapped[str] = mapped_column(Text, default="")          # TTS delivery hint
    # Short list of what the guard («Охранник») must never let through, one rule per line.
    guard_rules: Mapped[str] = mapped_column(Text, default="")
    ai_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    voice_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    photo_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    video_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    calls_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # Seconds to wait for a burst of client messages before answering.
    reply_delay_s: Mapped[int] = mapped_column(Integer, default=8)
    # Her static world: routine, people, hobbies, places (sim/domain/life.PersonaLife).
    life: Mapped[dict[str, Any]] = jsonb_dict()
    # Exact look in English for image models: eyes, hair, face, skin, build, make-up.
    appearance: Mapped[str] = mapped_column(Text, default="", server_default=text("''"))
    # Voice notes get the background sound of her current scene.
    voice_ambience_enabled: Mapped[bool] = mapped_column(Boolean, default=True,
                                                         server_default=text("true"))
    # How fast she speaks in voice notes (1.0 = as the model speaks; pitch stays).
    voice_speed: Mapped[float] = mapped_column(Float, default=1.0,
                                               server_default=text("1.0"))
    # The same in calls (migration 0017, docs/calls.md, «Скорость в звонках»).
    call_speed: Mapped[float] = mapped_column(Float, default=1.0,
                                              server_default=text("1.0"))
    # Calls are recorded and the recordings kept this many days (docs/calls.md).
    call_recording: Mapped[bool] = mapped_column(Boolean, default=True,
                                                 server_default=text("true"))
    # Her voice in a call sounds like a phone, not a studio (docs/calls.md, «Живой звук»).
    call_phone_sound: Mapped[bool] = mapped_column(Boolean, default=False,
                                                   server_default=text("false"))
    # In a call she speaks with her cloned voice: the live model's words re-spoken by
    # streaming TTS (migration 0023, docs/calls.md, «Клон в звонке»).
    call_clone_voice: Mapped[bool] = mapped_column(Boolean, default=False,
                                                   server_default=text("false"))
    call_recording_days: Mapped[int] = mapped_column(Integer, default=90,
                                                     server_default=text("90"))
    # Her internal agents (docs/agents.md): {agent_key: {model, key_tier, prompt, max_tokens}},
    # only what the owner changed; read through sim.domain.agents.agent_config.
    agents: Mapped[dict[str, Any]] = jsonb_dict()
    # «Внимание» (docs/attention.md): {mode, pace, may_leave_read, after_missed_call, night_dnd};
    # read through sim.domain.attention.attention_settings ({} = the defaults).
    attention: Mapped[dict[str, Any]] = jsonb_dict()
    # Her own manner counted on the real person's messages, numbers only (docs/writing.md,
    # «Своя манера»); read through sim.domain.writing.writing_profile ({} = none).
    writing: Mapped[dict[str, Any]] = jsonb_dict()
    # When she next looks at her phone (the one pending phone check); NULL = none pending.
    attention_check_at: Mapped[datetime | None] = mapped_column(DateTimeUTC, nullable=True)
    # Archived (False): never answers, plans no days, its Telegram accounts go offline.
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))


class Channel(Base):
    """A messenger account the persona speaks through."""

    __tablename__ = "channel"

    persona_id: Mapped[int] = mapped_column(ForeignKey("persona.id", ondelete="CASCADE"),
                                            index=True)
    kind: Mapped[ChannelKind] = enum_col(ChannelKind)
    title: Mapped[str] = mapped_column(String(120), default="")
    status: Mapped[ChannelStatus] = enum_col(ChannelStatus, default=ChannelStatus.NEW)
    account_id: Mapped[str | None] = mapped_column(String(64), nullable=True)   # own TG user id
    account_label: Mapped[str] = mapped_column(String(120), default="")         # @username
    credentials_enc: Mapped[str | None] = mapped_column(Text, nullable=True)    # Fernet token
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_activity_at: Mapped[datetime | None] = mapped_column(DateTimeUTC, nullable=True)


# --- the persona's life (docs/persona-life.md) -----------------------------------------------


class PersonaArc(Base):
    """A slow story of her life (a bathroom renovation, a daughter's exhibition)."""

    __tablename__ = "persona_arc"

    persona_id: Mapped[int] = mapped_column(ForeignKey("persona.id", ondelete="CASCADE"),
                                            index=True)
    title: Mapped[str] = mapped_column(String(200))
    summary: Mapped[str] = mapped_column(Text, default="")
    stage: Mapped[str] = mapped_column(Text, default="")        # where the story is now
    status: Mapped[ArcStatus] = enum_col(ArcStatus, default=ArcStatus.ACTIVE)
    started_on: Mapped[date] = mapped_column(Date)
    ends_on: Mapped[date | None] = mapped_column(Date, nullable=True)


class PersonaDay(Base):
    """One planned day of her life, in her local calendar. Planned once, never re-planned by
    itself; the owner's edits mark it `edited`."""

    __tablename__ = "persona_day"
    __table_args__ = (UniqueConstraint("persona_id", "day"),)

    persona_id: Mapped[int] = mapped_column(ForeignKey("persona.id", ondelete="CASCADE"))
    day: Mapped[date] = mapped_column(Date)
    # [DayEvent] (sim/domain/life.py), in time order.
    events: Mapped[list[dict[str, Any]]] = jsonb_list()
    summary: Mapped[str] = mapped_column(Text, default="")      # how the day went
    source: Mapped[DaySource] = enum_col(DaySource, default=DaySource.MODEL)
    model: Mapped[str] = mapped_column(String(160), default="")
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class PersonaCanon(Base):
    """A durable fact about herself she told in a chat (invented, or from Vera for a persona
    built on a real person); shown in every chat."""

    __tablename__ = "persona_canon"

    persona_id: Mapped[int] = mapped_column(ForeignKey("persona.id", ondelete="CASCADE"),
                                            index=True)
    fact: Mapped[str] = mapped_column(Text)
    chat_id: Mapped[int | None] = mapped_column(ForeignKey("chat.id", ondelete="SET NULL"),
                                                nullable=True)
    event_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    status: Mapped[CanonStatus] = enum_col(CanonStatus, default=CanonStatus.ACTIVE)
    # "invented" or "vera" (from the real person's own messages, migration 0018,
    # sim/services/life/canon.py) and those messages' Vera event ids.
    source: Mapped[str] = mapped_column(String(16), default="invented",
                                        server_default=text("'invented'"))
    vera_event_ids: Mapped[list[int]] = jsonb_list()


class PersonaFilm(Base):
    """A film she has seen (docs/persona-life.md, «Фильмотека»; migration 0021): many of them,
    so a table, not the prompt. `title_key` — the title lowercased, spaces squeezed; `year` 0
    when unknown; `source` — where it came from: "nas" (his film shelf), "vera", "owner"."""

    __tablename__ = "persona_film"
    __table_args__ = (UniqueConstraint("persona_id", "title_key", "year"),)

    persona_id: Mapped[int] = mapped_column(ForeignKey("persona.id", ondelete="CASCADE"),
                                            index=True)
    title: Mapped[str] = mapped_column(String(300))
    title_key: Mapped[str] = mapped_column(String(300))
    year: Mapped[int] = mapped_column(Integer, default=0)
    genres: Mapped[str] = mapped_column(String(200), default="")
    source: Mapped[str] = mapped_column(String(16), default="owner")
    favorite: Mapped[bool] = mapped_column(Boolean, default=False)


# --- people and chats ------------------------------------------------------------------------


class Client(Base):
    """A person the persona talks to (a lead). `passport` is what the agent knows about them
    (docs/leads.md, docs/context.md). Every persona has her own clients: the same person
    writing to two personas is two clients, so one persona's passport, notes and link never
    reach another (migration 0015). All chats of a client belong to its persona."""

    __tablename__ = "client"

    persona_id: Mapped[int] = mapped_column(ForeignKey("persona.id", ondelete="CASCADE"),
                                            index=True)
    name: Mapped[str] = mapped_column(String(200), default="")
    username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    phone: Mapped[str | None] = mapped_column(String(32), nullable=True)
    timezone: Mapped[str | None] = mapped_column(String(64), nullable=True)
    notes: Mapped[str] = mapped_column(Text, default="")            # operator's notes, agent sees
    # On by default (the owner, 2026-12-05): a new lead is answered at once; the switch turns
    # the AI off for one client.
    ai_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # The client's personal registration link (docs/follow-up.md); "" = not ready yet: she
    # gives no link and says she will send it a little later.
    registration_link: Mapped[str] = mapped_column(Text, default="", server_default=text("''"))
    # The living profile: {text, name, age, gender, city, country, timezone, occupation, stage,
    # temperature, next_step, updated_at, locked_fields} (sim/domain/passport.Passport). Written
    # by the passport task and the operator; fields the operator edited are locked for the model.
    passport: Mapped[dict[str, Any]] = jsonb_dict()
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTimeUTC, nullable=True)

    identities: Mapped[list[ClientIdentity]] = relationship(
        back_populates="client", cascade="all, delete-orphan", lazy="selectin")


class ClientIdentity(Base):
    """The client's id in one messenger, for one persona: the same person in two messengers of
    one persona = one client; the same person with two personas = two clients."""

    __tablename__ = "client_identity"
    __table_args__ = (UniqueConstraint("persona_id", "channel_kind", "external_id"),)

    client_id: Mapped[int] = mapped_column(ForeignKey("client.id", ondelete="CASCADE"),
                                           index=True)
    # The persona of `client` (kept here for the unique key).
    persona_id: Mapped[int] = mapped_column(ForeignKey("persona.id", ondelete="CASCADE"))
    channel_kind: Mapped[ChannelKind] = enum_col(ChannelKind)
    external_id: Mapped[str] = mapped_column(String(64))
    # Telegram needs the access hash to write first / call; kept per identity.
    access_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)

    client: Mapped[Client] = relationship(back_populates="identities")


class CustomerIdentity(Base):
    """Canonical, opaque ID for a verified cross-service identity, not a persona client merge."""

    __tablename__ = "customer_identity"
    __table_args__ = (UniqueConstraint("provider", "subject"),)

    provider: Mapped[str] = mapped_column(String(16))
    subject: Mapped[str] = mapped_column(String(64))
    customer_id: Mapped[str] = mapped_column(String(36), unique=True)


class ClientDistinct(Base):
    """Two clients the operator marked «это разные люди»: the «возможно, один человек» hint
    never offers this pair again (docs/leads.md). Stored once per pair, `client_id <
    other_id` (sim/services/client_match.py keeps the order)."""

    __tablename__ = "client_distinct"
    __table_args__ = (UniqueConstraint("client_id", "other_id"),)

    client_id: Mapped[int] = mapped_column(ForeignKey("client.id", ondelete="CASCADE"))
    other_id: Mapped[int] = mapped_column(ForeignKey("client.id", ondelete="CASCADE"),
                                          index=True)


class Chat(Base):
    __tablename__ = "chat"
    __table_args__ = (UniqueConstraint("channel_id", "client_id"),)

    persona_id: Mapped[int] = mapped_column(ForeignKey("persona.id", ondelete="CASCADE"),
                                            index=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("client.id", ondelete="CASCADE"),
                                           index=True)
    channel_id: Mapped[int] = mapped_column(ForeignKey("channel.id", ondelete="CASCADE"),
                                            index=True)
    # Telegram's access hash of the client as THIS chat's account sees it (it differs between
    # accounts, so with many personas it lives on the chat, not on the identity).
    peer_access_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # The conversation's address where a messenger addresses threads, not people: the
    # Instagram Direct thread id, the WhatsApp jid (docs/channels.md). Written by Inbox; null
    # for Telegram.
    external_thread_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    ai_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # «Отвечать сразу»: this chat skips the phone checks, as «Всегда сразу» (for tests).
    attention_instant: Mapped[bool] = mapped_column(Boolean, default=False,
                                                    server_default=text("false"))
    # «Без отказов»: she does what this client asks, later if she can not now (docs/writing.md).
    no_refusals: Mapped[bool] = mapped_column(Boolean, default=False,
                                              server_default=text("false"))
    # «Звонит сама»: she may call this client herself (docs/initiative.md). On by default: a
    # call is her own tool; the switch turns it off for one chat.
    calls_out: Mapped[bool] = mapped_column(Boolean, default=True,
                                            server_default=text("true"))
    needs_operator: Mapped[bool] = mapped_column(Boolean, default=False)
    unread_count: Mapped[int] = mapped_column(Integer, default=0)
    last_message_at: Mapped[datetime | None] = mapped_column(DateTimeUTC, nullable=True,
                                                             index=True)
    # Legacy rolling summary of the conversation before the day diary (migration 0007): shown
    # read-only as «Давняя переписка», never written any more (docs/memory.md).
    summary: Mapped[str] = mapped_column(Text, default="")
    summary_until_event_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # «Заметки дня» per persona-local day: {"YYYY-MM-DD": {"notes": [fact], "morning": text,
    # "morning_until": event id}} for the last few days (sim/domain/memory.py, docs/memory.md).
    day_notes: Mapped[dict[str, Any]] = jsonb_dict()
    # Her decision about the next touch (docs/follow-up.md, sim/domain/follow_up.py): when and
    # about what she writes first, or that she does not and why; {} = not decided yet.
    follow_up: Mapped[dict[str, Any]] = jsonb_dict()


class DiaryEntry:
    """The shared shape of a chat's day and week summaries (docs/memory.md)."""

    summary: Mapped[str] = mapped_column(Text, default="")
    # Durable facts of that period, one short line each.
    facts: Mapped[list[str]] = jsonb_list()
    first_event_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    last_event_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    model: Mapped[str] = mapped_column(String(160), default="")
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class ChatDay(DiaryEntry, Base):
    """The chronicler's detailed summary of one persona-local day of a chat, written at her
    midnight. The owner's edit marks it `edited`: the night job never overwrites it."""

    __tablename__ = "chat_day"
    __table_args__ = (UniqueConstraint("chat_id", "day"),)

    chat_id: Mapped[int] = mapped_column(ForeignKey("chat.id", ondelete="CASCADE"))
    day: Mapped[date] = mapped_column(Date)
    source: Mapped[DaySource] = enum_col(DaySource, default=DaySource.MODEL)


class ChatWeek(DiaryEntry, Base):
    """The week's rollup of a chat's day summaries (`week` = its Monday), written the night to
    Monday; it bounds the context to a month of weeks."""

    __tablename__ = "chat_week"
    __table_args__ = (UniqueConstraint("chat_id", "week"),)

    chat_id: Mapped[int] = mapped_column(ForeignKey("chat.id", ondelete="CASCADE"))
    week: Mapped[date] = mapped_column(Date)
    source: Mapped[DaySource] = enum_col(DaySource, default=DaySource.MODEL)


class Message(Base):
    """A deliverable message in either direction. Its life in the chat is told by `chat_event`."""

    __tablename__ = "message"
    __table_args__ = (
        Index("ix_message_chat", "chat_id", "id"),
        Index("uq_message_external", "chat_id", "direction", "external_id", unique=True,
              postgresql_where=text("external_id IS NOT NULL")),
    )

    chat_id: Mapped[int] = mapped_column(ForeignKey("chat.id", ondelete="CASCADE"))
    direction: Mapped[Direction] = enum_col(Direction)
    author: Mapped[Author] = enum_col(Author)
    kind: Mapped[MessageKind] = enum_col(MessageKind)
    text: Mapped[str] = mapped_column(Text, default="")             # text or media caption
    media_id: Mapped[int | None] = mapped_column(
        ForeignKey("media_asset.id", ondelete="SET NULL"), nullable=True)
    status: Mapped[MessageStatus] = enum_col(MessageStatus)
    external_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reply_to_external_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reply_run_id: Mapped[int | None] = mapped_column(
        ForeignKey("reply_run.id", ondelete="SET NULL"), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTimeUTC, nullable=True)
    # Her sticker (kind sticker, outgoing): which one of her account's (docs/stickers.md).
    sticker_id: Mapped[int | None] = mapped_column(
        ForeignKey("persona_sticker.id", ondelete="SET NULL", use_alter=True), nullable=True)


class PersonaSticker(Base):
    """A sticker her Telegram account has — an installed set or a favourite — that she may send
    (docs/stickers.md). Read from the account by the telegram process; `doc_id` and the set
    are enough to send it (the file reference is fetched fresh at sending)."""

    __tablename__ = "persona_sticker"
    __table_args__ = (UniqueConstraint("channel_id", "doc_id"),)

    persona_id: Mapped[int] = mapped_column(ForeignKey("persona.id", ondelete="CASCADE"),
                                            index=True)
    channel_id: Mapped[int] = mapped_column(ForeignKey("channel.id", ondelete="CASCADE"))
    doc_id: Mapped[int] = mapped_column(BigInteger)
    set_id: Mapped[int] = mapped_column(BigInteger)
    set_access_hash: Mapped[int] = mapped_column(BigInteger)
    set_name: Mapped[str] = mapped_column(String(100), default="")
    set_title: Mapped[str] = mapped_column(String(200), default="")
    emoji: Mapped[str] = mapped_column(String(32), default="")
    faved: Mapped[bool] = mapped_column(Boolean, default=False)
    position: Mapped[int] = mapped_column(Integer, default=0)


class MediaAsset(Base):
    """Every file: the persona's library, what models generated, what clients sent."""

    __tablename__ = "media_asset"
    __table_args__ = (Index("ix_media_persona_source", "persona_id", "source", "kind"),)

    persona_id: Mapped[int | None] = mapped_column(
        ForeignKey("persona.id", ondelete="CASCADE"), nullable=True)
    source: Mapped[MediaSource] = enum_col(MediaSource)
    kind: Mapped[MediaKind] = enum_col(MediaKind)
    # Library photo of the persona's own appearance: sent to generation as a face/body reference.
    is_reference: Mapped[bool] = mapped_column(Boolean, default=False)
    # Never offered to send, only a reference (the owner's wardrobe photos), migration 0019.
    private: Mapped[bool] = mapped_column(Boolean, default=False,
                                          server_default=text("false"))
    storage_key: Mapped[str] = mapped_column(String(255), unique=True)
    mime: Mapped[str] = mapped_column(String(100))
    file_name: Mapped[str] = mapped_column(String(255), default="")
    size_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duration_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    caption: Mapped[str] = mapped_column(Text, default="")          # what it shows, one line
    tags: Mapped[list[str]] = jsonb_list()
    # What a model understood from the file (photo description, voice transcript, PDF text).
    description: Mapped[str] = mapped_column(Text, default="")
    understanding: Mapped[UnderstandingStatus] = enum_col(
        UnderstandingStatus, default=UnderstandingStatus.SKIPPED)
    understanding_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Generated media: the generation that made it.
    generation_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


# --- agent work ------------------------------------------------------------------------------


class ReplyRun(Base):
    """One persona turn: what she knew (`context`), what she decided (`plan`), what the
    guard said."""

    __tablename__ = "reply_run"
    __table_args__ = (Index("ix_reply_run_chat", "chat_id", "id"),)

    chat_id: Mapped[int] = mapped_column(ForeignKey("chat.id", ondelete="CASCADE"))
    status: Mapped[RunStatus] = enum_col(RunStatus, default=RunStatus.RUNNING)
    trigger_event_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Snapshot of the rendered context (facts, memory, timeline window) sent to the model.
    context: Mapped[dict[str, Any]] = jsonb_dict()
    plan: Mapped[dict[str, Any]] = jsonb_dict()
    guard_verdicts: Mapped[list[dict[str, Any]]] = jsonb_list()
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTimeUTC, nullable=True)


class Generation(Base):
    """A photo / video / voice the persona asked a model to make."""

    __tablename__ = "generation"

    persona_id: Mapped[int] = mapped_column(ForeignKey("persona.id", ondelete="CASCADE"),
                                            index=True)
    chat_id: Mapped[int | None] = mapped_column(ForeignKey("chat.id", ondelete="SET NULL"),
                                                nullable=True)
    reply_run_id: Mapped[int | None] = mapped_column(
        ForeignKey("reply_run.id", ondelete="SET NULL"), nullable=True)
    kind: Mapped[GenerationKind] = enum_col(GenerationKind)
    prompt: Mapped[str] = mapped_column(Text)
    # Exact words she says on camera (video note, video with speech); empty = no speech.
    speech: Mapped[str] = mapped_column(Text, default="", server_default=text("''"))
    caption: Mapped[str] = mapped_column(Text, default="")
    tags: Mapped[list[str]] = jsonb_list()
    ref_media_ids: Mapped[list[int]] = jsonb_list()
    # The scene it was made in: {day, event_id, place, outfit, ambience, activity, light, shot,
    # room?, room_ref?} (sim/domain/scene.py; room_ref = the owner's reference of that room);
    # later photos of the same event use its photo as a continuity reference.
    scene: Mapped[dict[str, Any]] = jsonb_dict()
    status: Mapped[GenerationStatus] = enum_col(GenerationStatus, default=GenerationStatus.QUEUED)
    model: Mapped[str] = mapped_column(String(160), default="")
    result_media_id: Mapped[int | None] = mapped_column(
        ForeignKey("media_asset.id", ondelete="SET NULL"), nullable=True)
    broker_job_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTimeUTC, nullable=True)


class Call(Base):
    """A voice call with the persona (Telegram private call + Broker live)."""

    __tablename__ = "call"

    chat_id: Mapped[int] = mapped_column(ForeignKey("chat.id", ondelete="CASCADE"), index=True)
    direction: Mapped[CallDirection] = enum_col(CallDirection)
    status: Mapped[CallStatus] = enum_col(CallStatus, default=CallStatus.RINGING)
    external_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTimeUTC, nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTimeUTC, nullable=True)
    duration_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    # [{"who": "client"|"persona", "text": str, "t": seconds_from_start}]
    transcript: Mapped[list[dict[str, Any]]] = jsonb_list()
    model: Mapped[str] = mapped_column(String(160), default="")
    cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The audio of the talk in the media storage (stereo OGG: client left, persona right),
    # deleted after persona.call_recording_days (docs/calls.md, «Запись звонка»).
    recording_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    recording_s: Mapped[float | None] = mapped_column(Float, nullable=True)


class PlannedContact(Base):
    """She writes first or calls at `due_at` about `topic` (docs/initiative.md): planned by the
    manager in the dashboard, or by her in a reply turn («давай созвонимся» -> a call)."""

    __tablename__ = "planned_contact"
    __table_args__ = (Index("ix_planned_contact_due", "status", "due_at"),)

    chat_id: Mapped[int] = mapped_column(ForeignKey("chat.id", ondelete="CASCADE"), index=True)
    kind: Mapped[ContactKind] = enum_col(ContactKind)
    source: Mapped[ContactSource] = enum_col(ContactSource)
    status: Mapped[ContactStatus] = enum_col(ContactStatus, default=ContactStatus.PLANNED)
    topic: Mapped[str] = mapped_column(Text, default="")
    due_at: Mapped[datetime] = mapped_column(DateTimeUTC)
    # operator:<id> for the manager, persona for her own plan.
    created_by: Mapped[str] = mapped_column(String(64), default="")
    result: Mapped[str] = mapped_column(Text, default="")
    finished_at: Mapped[datetime | None] = mapped_column(DateTimeUTC, nullable=True)
    call_id: Mapped[int | None] = mapped_column(ForeignKey("call.id", ondelete="SET NULL"),
                                                nullable=True)
    event_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class ChatEvent(Base):
    """The chat's timeline: the dashboard journal AND the only input of the context builder.

    Append-only. `in_context` = the agent sees it (system steps such as a guard block are shown
    to the operator but may be hidden from the agent). Detailed rows live in their own tables and
    are referenced by id; `data` holds the small facts the renderer needs."""

    __tablename__ = "chat_event"
    __table_args__ = (Index("ix_chat_event_chat", "chat_id", "id"),)

    chat_id: Mapped[int] = mapped_column(ForeignKey("chat.id", ondelete="CASCADE"))
    kind: Mapped[EventKind] = enum_col(EventKind)
    in_context: Mapped[bool] = mapped_column(Boolean, default=True)
    message_id: Mapped[int | None] = mapped_column(
        ForeignKey("message.id", ondelete="SET NULL"), nullable=True)
    media_id: Mapped[int | None] = mapped_column(
        ForeignKey("media_asset.id", ondelete="SET NULL"), nullable=True)
    call_id: Mapped[int | None] = mapped_column(
        ForeignKey("call.id", ondelete="SET NULL"), nullable=True)
    generation_id: Mapped[int | None] = mapped_column(
        ForeignKey("generation.id", ondelete="SET NULL"), nullable=True)
    reply_run_id: Mapped[int | None] = mapped_column(
        ForeignKey("reply_run.id", ondelete="SET NULL"), nullable=True)
    # client | persona | operator:<id> | system
    actor: Mapped[str] = mapped_column(String(64), default="system")
    data: Mapped[dict[str, Any]] = jsonb_dict()


class LlmCall(Base):
    """Every Broker call: what went in, what came back, cost. Shown under each persona turn."""

    __tablename__ = "llm_call"
    __table_args__ = (Index("ix_llm_call_run", "reply_run_id"),)

    reply_run_id: Mapped[int | None] = mapped_column(
        ForeignKey("reply_run.id", ondelete="SET NULL"), nullable=True)
    chat_id: Mapped[int | None] = mapped_column(ForeignKey("chat.id", ondelete="SET NULL"),
                                                nullable=True, index=True)
    purpose: Mapped[LlmPurpose] = enum_col(LlmPurpose)
    model: Mapped[str] = mapped_column(String(160), default="")
    request: Mapped[dict[str, Any]] = jsonb_dict()
    response: Mapped[dict[str, Any]] = jsonb_dict()
    tokens_in: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tokens_out: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


# --- full-text search («А помнишь…?», docs/memory.md) ----------------------------------------

# Russian full-text search over message texts and day summaries. The index and the query
# (sim/services/memory/recall.py) use the same expression, so PostgreSQL uses the index.
# Autogenerate skips `ix_fts_*` (migrations/env.py: PostgreSQL prints the expression back in its
# own words); the CI migration gate checks these indexes by name instead.
FTS_CONFIG = literal_column("'russian'::regconfig")
FTS_INDEX_PREFIX = "ix_fts_"


def fts_vector(column: Any) -> Any:
    return func.to_tsvector(FTS_CONFIG, column)


def fts_index(name: str, table: Any, column: Any) -> Index:
    """A GIN index on the column's Russian tsvector, bound to its table explicitly: an index on
    an expression that starts with a literal is not attached to a table by itself."""
    index = Index(f"{FTS_INDEX_PREFIX}{name}", fts_vector(column), postgresql_using="gin")
    index._set_parent(table)
    return index


FTS_INDEXES = (
    fts_index("message_text", Message.__table__, Message.text),
    fts_index("chat_day_summary", ChatDay.__table__, ChatDay.summary),
)
