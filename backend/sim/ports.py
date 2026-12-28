"""Interfaces between services and the outside world. Services depend only on these; adapters
implement them (sim/adapters/*); tests replace them with fakes (tests/fakes.py).

Errors: every port raises `PortError` (or a subclass) with a short human text; `retryable`
tells the task runner whether to try again."""
from __future__ import annotations

from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol


class PortError(Exception):
    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


# --- models (AI Broker) ----------------------------------------------------------------------


@dataclass(frozen=True)
class ModelInfo:
    id: str
    available: bool
    input_modalities: tuple[str, ...]       # text, image, audio, video, pdf
    output_modalities: tuple[str, ...]      # text, image, audio, video
    capabilities: tuple[str, ...]           # Broker capability names
    price: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Usage:
    model: str
    cost_usd: float | None = None
    tokens_in: int | None = None
    tokens_out: int | None = None
    latency_ms: int | None = None
    job_id: str | None = None
    cache_read_tokens: int | None = None     # reported only, not an estimate
    cache_write_tokens: int | None = None


@dataclass(frozen=True)
class ChatPart:
    """One block of a user message: text, or an inline file (image/video/pdf) as bytes."""

    text: str | None = None
    data: bytes | None = None
    mime: str | None = None


@dataclass(frozen=True)
class ChatMessage:
    role: str                       # system | user | assistant
    parts: Sequence[ChatPart]


@dataclass(frozen=True)
class ChatResult:
    text: str
    usage: Usage
    raw: dict[str, Any] = field(default_factory=dict)


# `key_tier` of every model call: "auto" (the Broker decides; not sent), "paid" or "free" keys
# (sim.domain.agents.KeyTier, docs/agents.md). Subscription models ignore it.
AUTO_TIER = "auto"


class LlmPort(Protocol):
    async def chat(self, *, model: str, messages: Sequence[ChatMessage],
                   json_schema: dict[str, Any] | None = None, max_tokens: int = 4096,
                   label: str = "", key_tier: str = AUTO_TIER) -> ChatResult: ...

    async def list_models(self) -> list[ModelInfo]: ...


class TranscriberPort(Protocol):
    async def transcribe(self, *, audio: bytes, filename: str, model: str = "",
                         key_tier: str = AUTO_TIER) -> ChatResult: ...


@dataclass(frozen=True)
class AudioResult:
    data: bytes                     # WAV from the Broker
    mime: str
    duration_s: float | None
    usage: Usage


class SpeechPort(Protocol):
    async def synthesize(self, *, text: str, voice: str, style: str, model: str,
                         key_tier: str = AUTO_TIER) -> AudioResult: ...


class VoiceReplyPort(Protocol):
    async def reply(self, *, system: str, turns: Sequence[tuple[str, str]], model: str,
                    max_tokens: int = 200) -> str:
        """The text of her next spoken reply; `turns` are (user | model, text)."""
        ...


class SpeechStreamPort(Protocol):
    def stream(self, *, text: str, voice: str, model: str,
               key_tier: str = AUTO_TIER) -> AsyncIterator[bytes]:
        """24 kHz mono s16le PCM of `text`, part by part while it is generated."""
        ...


@dataclass(frozen=True)
class MediaResult:
    data: bytes
    mime: str
    usage: Usage


class ImageGenPort(Protocol):
    async def generate_image(self, *, prompt: str, references: Sequence[tuple[bytes, str]],
                             model: str, key_tier: str = AUTO_TIER) -> MediaResult: ...


class VideoGenPort(Protocol):
    async def generate_video(self, *, prompt: str, first_frame: tuple[bytes, str] | None,
                             model: str, duration_s: int = 5,
                             key_tier: str = AUTO_TIER) -> MediaResult: ...


# --- live voice (calls) ----------------------------------------------------------------------


@dataclass(frozen=True)
class LiveEvent:
    # audio | transcript_in | transcript_out | interrupted (caller talked over: drop queued
    # audio) | tool_call (data: id, name, args — the model waits for send_tool_result) |
    # tool_cancel (data: id) | done | error
    kind: str
    audio: bytes = b""              # 24 kHz mono s16le PCM from the model
    text: str = ""
    data: dict[str, Any] = field(default_factory=dict)


class LiveSession(Protocol):
    async def send_audio(self, pcm16k: bytes) -> None: ...
    async def send_text(self, text: str) -> None: ...      # a typed turn (the «алло» nudge)
    async def send_tool_result(self, call_id: str, result: str) -> None: ...
    def events(self) -> AsyncIterator[LiveEvent]: ...
    async def finish(self) -> dict[str, Any]: ...


class LivePort(Protocol):
    async def open(self, *, model: str, system: str, voice: str, language: str,
                   greeting: str, max_seconds: int, key_tier: str = AUTO_TIER,
                   tools: Sequence[Mapping[str, Any]] = (),
                   turn_ends: bool = False) -> LiveSession: ...


class VideoLiveSession(Protocol):
    async def send_audio(self, pcm: bytes) -> None: ...
    async def send_video(self, jpeg: bytes) -> None: ...
    async def stop_video(self) -> None: ...
    def events(self) -> AsyncIterator[LiveEvent]: ...
    async def finish(self) -> dict[str, Any]: ...


class VideoLivePort(Protocol):
    async def open_video(self, *, system: str, language: str,
                         max_seconds: int) -> VideoLiveSession: ...


# --- messenger -------------------------------------------------------------------------------


@dataclass(frozen=True)
class Peer:
    external_id: str
    access_hash: str | None = None
    name: str = ""
    username: str | None = None
    phone: str | None = None
    # The conversation id where the messenger addresses threads, not people: the Instagram
    # Direct thread id, the WhatsApp jid. None for Telegram (user id + access hash address it).
    thread_id: str | None = None


@dataclass(frozen=True)
class InboundAttachment:
    kind: str                       # photo | video | voice | video_note | file | sticker | audio
    data: bytes
    mime: str
    file_name: str = ""
    duration_s: float | None = None
    width: int | None = None
    height: int | None = None


@dataclass(frozen=True)
class InboundMessage:
    channel_id: int
    peer: Peer
    external_id: str
    text: str
    sent_at: datetime
    attachment: InboundAttachment | None = None
    reply_to_external_id: str | None = None


@dataclass(frozen=True)
class StickerRef:
    """A sticker of her Telegram account to send: the document and its set (the set is re-read
    for a fresh file reference, which Telegram expires; docs/stickers.md)."""

    doc_id: int
    set_id: int
    set_access_hash: int


@dataclass(frozen=True)
class OutboundMessage:
    peer: Peer
    # text | photo | video | voice | video_note | file | sticker | reaction
    kind: str
    text: str = ""
    data: bytes | None = None
    mime: str | None = None
    file_name: str = ""
    duration_s: float | None = None
    key: int | None = None          # our message id: a retry of it is not delivered twice
    sticker: StickerRef | None = None   # kind sticker
    target: str = ""                    # kind reaction: the messenger id of his message


class MessengerPort(Protocol):
    # The messenger's message id; None when it is unknown (an earlier attempt delivered it).
    async def send(self, channel_id: int, message: OutboundMessage) -> str | None: ...
    async def set_typing(self, channel_id: int, peer: Peer, action: str) -> None: ...
    async def mark_read(self, channel_id: int, peer: Peer, external_id: str) -> None: ...


# --- storage and media tools -----------------------------------------------------------------


class MediaStoragePort(Protocol):
    async def put(self, data: bytes, *, mime: str, prefix: str) -> str: ...
    async def get(self, key: str) -> bytes: ...
    async def delete(self, key: str) -> None: ...


@dataclass(frozen=True)
class Probe:
    mime: str
    width: int | None = None
    height: int | None = None
    duration_s: float | None = None


class MediaToolsPort(Protocol):
    async def probe(self, data: bytes, mime: str) -> Probe: ...
    async def wav_to_ogg_opus(self, wav: bytes, speed: float = 1.0) -> tuple[bytes, float]:
        """A clean voice note, `speed` times faster than the TTS (pitch kept)."""
        ...
    async def voice_note(self, wav: bytes, ambience: str, seed: int,
                         speed: float = 1.0) -> tuple[bytes, float]:
        """A voice note recorded «on a phone» with the background of `ambience`
        (sim.domain.life.Ambience); the same seed gives the same background; the voice is
        `speed` times faster than the TTS. (bytes, seconds)"""
        ...
    async def call_recording(self, stereo_pcm: bytes, rate_hz: int) -> tuple[bytes, float]:
        """A call's recording: interleaved s16le stereo -> OGG/Opus stereo. (bytes, seconds)"""
        ...
    async def to_pcm16k(self, data: bytes, mime: str) -> bytes: ...
    async def document_text(self, data: bytes, mime: str, file_name: str) -> str | None: ...
    async def image_for_model(self, data: bytes, mime: str) -> tuple[bytes, str]: ...
    async def video_frames(self, data: bytes, mime: str, count: int) -> list[tuple[bytes, str]]:
        """`count` JPEG frames spread over the video, in order. [(bytes, mime)]"""
        ...
    async def to_video_note(self, mp4: bytes) -> tuple[bytes, float]:
        """A round video message: square 640x640, H.264 + AAC, at most 60 s. (bytes, seconds)"""
        ...
    async def to_m4a(self, data: bytes, mime: str) -> bytes:
        """Any audio -> mono AAC in .m4a (the voice Instagram Direct takes)."""
        ...


@dataclass(frozen=True)
class FetchedVideo:
    """A short clip downloaded by its link (docs/reply.md, «Ролик по ссылке»)."""

    data: bytes
    mime: str
    title: str = ""
    duration_s: float | None = None


class LinkVideoPort(Protocol):
    async def fetch(self, url: str) -> FetchedVideo:
        """Download the clip a TikTok / Instagram / YouTube link points to; PortError with a
        short Russian reason when it can not (private, too long, blocked)."""
        ...


@dataclass(frozen=True)
class OwnMessage:
    """A message the real person wrote himself (docs/memory.md, «Память Веры»)."""

    day: str            # ISO date, "" when unknown
    text: str
    event_id: int | None = None     # Vera's event: the canon cites it (docs/memory.md)


@dataclass(frozen=True)
class LifeAnswer:
    """The memory's thought over his own messages: its summary and the messages it used."""

    summary: str
    messages: list[OwnMessage]


class LifeMemoryPort(Protocol):
    async def own_messages(self, query: str, *, author_id: int,
                           limit: int) -> list[OwnMessage]:
        """`author_id`'s own messages that match `query` best, only what he wrote himself;
        PortError when the memory can not answer."""
        ...

    async def live_messages(self, query: str, *, author_id: int,
                            limit: int) -> list[OwnMessage]:
        """The same within a live budget (a call that is ringing): fewer, but in seconds."""
        ...

    async def think(self, query: str, *, author_id: int, limit: int) -> LifeAnswer:
        """The same, and the memory thinks it over (slow): a summary of what it found."""
        ...


class ClockPort(Protocol):
    def now(self) -> datetime: ...
