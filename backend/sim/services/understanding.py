"""Turn a client's attachment into text the agent can read (docs/reply.md, «Распознавание»).

| attachment                 | how                                                      |
|----------------------------|----------------------------------------------------------|
| photo, sticker             | «Зрение», section [Фото]: 1-3 sentences in Russian       |
| video                      | «Зрение», section [Видео], the video inline              |
| voice, audio               | «Слух» (transcriber)                                     |
| video note («кружок»)      | «Слух» + «Зрение», section [Кружок]                      |
| PDF                        | «Зрение», section [PDF], fallback: plain text            |
| other files (docx, txt...) | plain text extracted by MediaToolsPort                   |
| a TikTok / Reels / Shorts link | downloaded first (LinkVideoPort), then «Слух» + «Зрение» |

The agents (docs/agents.md) come from `agent_config`: model, key tier, max_tokens and the
vision prompt (one text, four sections; a missing section is its default).

Is it her? A client's photo goes to «Зрение» together with `SELF_REFS` of her own reference
photos, and the model ends with «Это она: да / нет / не видно»; «да» becomes «На фото — ты
(Марина).» in front of the description (the owner, 2026-11-28: he sent her own photo from
her library and she said «Ну точно не я»). Without reference photos nothing changes.

The result goes to `media_asset.description` (`understanding=done`) or the error to
`understanding_error` (`failed`); a `media_understood` event is written either way. Every
Broker call is logged in `llm_call`. Model calls run outside any database transaction."""
from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import ClassVar

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sim.db.models import Chat, MediaAsset, Message, Persona
from sim.db.session import transaction
from sim.domain.agent_prompts import (
    VISION_PDF,
    VISION_PHOTO,
    VISION_VIDEO,
    VISION_VIDEO_NOTE,
    vision_sections,
)
from sim.domain.agents import AgentConfig, AgentKey, agent_config
from sim.domain.enums import (
    EventKind,
    LlmPurpose,
    MediaKind,
    MediaSource,
    MessageKind,
    UnderstandingStatus,
)
from sim.domain.grammar import gendered
from sim.domain.links import is_link_key
from sim.events import append_event
from sim.ports import ChatMessage, ChatPart, PortError
from sim.services.deps import Deps
from sim.services.generation import reference_ids
from sim.services.llm_log import describe_messages, logged_call

log = logging.getLogger(__name__)

PDF_MIME = "application/pdf"
VIDEO_FRAMES = 4          # the Broker's subscription models take at most 5 attachments
NOT_SEEN = "картинку разглядеть не получилось"
FRAMES_NOTE = ("Это {n} кадров видео по порядку, через равные промежутки (модель не принимает "
               "видео целиком). Опиши видео по ним; звука нет.")
DOCUMENT_TEXT_LIMIT = 6_000
SELF_REFS = 2             # her own reference photos shown with a client's photo
# In the persona's grammatical gender (an audit, 2026-12-06: СимДима read «это она сама»).
SELF_NOTE = ("После присланного изображения — {n} фото {name}: это ⟨она сама, та|он сам, тот⟩, "
             "кому прислали изображение. Если на присланном изображении есть человек, сравни "
             "его лицо, волосы и фигуру с ⟨ней|ним⟩ и последней отдельной строкой напиши ровно "
             "одно: «Это ⟨она|он⟩: да», «Это ⟨она|он⟩: нет» или «Это ⟨она|он⟩: не видно» (людей "
             "нет или лица не разобрать). ⟨Её|Его⟩ фото не описывай.")
SELF_MARK = re.compile(r"\s*Это (?:она|он):\s*(да|нет|не видно)\W*$", re.IGNORECASE)
SELF_SEEN = "На фото — ты ({name})."   # no gendered «сама»: the persona may be a man


def with_self(text: str, name: str) -> str:
    """The model's last line «Это она: …» -> «На фото — ты (имя)» in front, or nothing."""
    match = SELF_MARK.search(text)
    if match is None:
        return text
    body = text[:match.start()].rstrip()
    if match.group(1).lower() != "да":
        return body
    return f"{SELF_SEEN.format(name=name)} {body}".strip()


class UnderstandingError(Exception):
    pass


@dataclass(frozen=True)
class Attachment:
    media_id: int
    chat_id: int
    message_id: int
    message_kind: MessageKind
    kind: MediaKind
    mime: str
    file_name: str
    data: bytes
    vision: AgentConfig             # «Зрение»: its prompt holds one section per kind
    hearing: AgentConfig            # «Слух»
    link: str = ""                  # a clip by its link, downloaded before it is understood
    persona_name: str = ""
    persona_gender: str = "female"
    self_refs: tuple[tuple[bytes, str], ...] = ()   # her reference photos (a client's photo)

    def prompt(self, section: str) -> str:
        return vision_sections(self.vision.prompt)[section]


Strategy = Callable[["Understanding", Attachment], Awaitable[str]]


def pick_strategy(message_kind: MessageKind, kind: MediaKind, mime: str) -> str:
    """Name of the way to understand an attachment (keys of `Understanding.STRATEGIES`)."""
    if kind == MediaKind.PHOTO:
        return "image"
    if kind == MediaKind.AUDIO:
        return "transcribe"
    if kind == MediaKind.VIDEO:
        return "video_note" if message_kind == MessageKind.VIDEO_NOTE else "video"
    if mime.lower() == PDF_MIME:
        return "pdf"
    return "document"


class Understanding:
    def __init__(self, deps: Deps) -> None:
        self.deps = deps

    async def understand(self, media_id: int) -> UnderstandingStatus | None:
        attachment = await self._load(media_id)
        if attachment is None:
            return None
        name = ("link" if attachment.link
                else pick_strategy(attachment.message_kind, attachment.kind, attachment.mime))
        strategy = self.STRATEGIES[name]
        try:
            if attachment.link:
                attachment = await self._fetch(attachment)
            text = (await strategy(self, attachment)).strip()
            if not text:
                raise UnderstandingError("модель вернула пустой ответ")
        except (PortError, UnderstandingError) as exc:
            log.warning("media %s not understood: %s", media_id, exc)
            await self._save(attachment, None, str(exc) or type(exc).__name__)
            return UnderstandingStatus.FAILED
        await self._save(attachment, text, None)
        return UnderstandingStatus.DONE

    async def _load(self, media_id: int) -> Attachment | None:
        async with transaction(self.deps.sessions) as session:
            media = await session.get(MediaAsset, media_id)
            if media is None or media.understanding != UnderstandingStatus.PENDING:
                return None
            message = (await session.execute(
                select(Message).where(Message.media_id == media_id).order_by(Message.id).limit(1)
            )).scalar_one_or_none()
            if message is None:
                return None
            chat = await session.get(Chat, message.chat_id)
            persona = await session.get(Persona, chat.persona_id) if chat else None
            if persona is None:
                return None
            link = media.file_name if is_link_key(media.storage_key) else ""
            data = b"" if link else await self.deps.storage.get(media.storage_key)
            return Attachment(
                media_id=media.id, chat_id=message.chat_id, message_id=message.id,
                message_kind=message.kind, kind=media.kind, mime=media.mime,
                file_name=media.file_name, data=data,
                vision=agent_config(persona, AgentKey.VISION),
                hearing=agent_config(persona, AgentKey.TRANSCRIBE), link=link,
                persona_name=persona.name, persona_gender=persona.gender,
                self_refs=await self._self_refs(session, persona.id)
                if message.kind == MessageKind.PHOTO else (),
            )

    async def _self_refs(self, session: AsyncSession,
                         persona_id: int) -> tuple[tuple[bytes, str], ...]:
        refs: list[tuple[bytes, str]] = []
        for media_id in (await reference_ids(session, persona_id))[:SELF_REFS]:
            ref = await session.get(MediaAsset, media_id)
            if ref is not None:
                refs.append((await self.deps.storage.get(ref.storage_key), ref.mime))
        return tuple(refs)

    async def _fetch(self, att: Attachment) -> Attachment:
        """Download the clip of a link and keep it in the library like a sent video; the
        placeholder row gets the bytes (docs/reply.md, «Ролик по ссылке»)."""
        if self.deps.links is None:
            raise UnderstandingError("ссылки на ролики не открываются")
        clip = await self.deps.links.fetch(att.link)
        key = await self.deps.storage.put(clip.data, mime=clip.mime,
                                          prefix=MediaSource.INCOMING.value)
        async with transaction(self.deps.sessions) as session:
            media = await session.get(MediaAsset, att.media_id, with_for_update=True)
            if media is not None:
                media.storage_key, media.mime = key, clip.mime
                media.size_bytes = len(clip.data)
                media.sha256 = hashlib.sha256(clip.data).hexdigest()
                media.duration_s = clip.duration_s
                media.caption = clip.title
        return replace(att, data=clip.data, mime=clip.mime)

    async def _save(self, attachment: Attachment, text: str | None, error: str | None) -> None:
        async with transaction(self.deps.sessions) as session:
            media = await session.get(MediaAsset, attachment.media_id, with_for_update=True)
            if media is None:
                return
            if text is not None:
                media.description = text
                media.understanding = UnderstandingStatus.DONE
                media.understanding_error = None
            else:
                media.understanding = UnderstandingStatus.FAILED
                media.understanding_error = error
            await append_event(
                session, chat_id=attachment.chat_id, kind=EventKind.MEDIA_UNDERSTOOD,
                message_id=attachment.message_id, media_id=attachment.media_id,
                data={"status": str(media.understanding), "error": error or ""},
            )

    # --- strategies -----------------------------------------------------------------------

    async def _vision(self, att: Attachment, section: str, data: bytes, mime: str,
                      purpose: LlmPurpose = LlmPurpose.VISION) -> str:
        return await self._look(att, section, [(data, mime)], purpose=purpose)

    async def _look(self, att: Attachment, section: str, media: list[tuple[bytes, str]], *,
                    purpose: LlmPurpose = LlmPurpose.VISION, note: str = "") -> str:
        vision = att.vision
        if not vision.model:
            raise UnderstandingError("не выбрана модель распознавания")
        prompt = att.prompt(section) + (f"\n\n{note}" if note else "")
        messages = [ChatMessage(role="user", parts=[
            ChatPart(text=prompt), *(ChatPart(data=data, mime=mime) for data, mime in media)])]
        result = await logged_call(
            self.deps.sessions, purpose=purpose, model=vision.model,
            request={"messages": describe_messages(messages), "media_id": att.media_id},
            call=lambda: self.deps.llm.chat(model=vision.model, messages=messages,
                                            max_tokens=vision.max_tokens, label="understand",
                                            key_tier=vision.key_tier),
            chat_id=att.chat_id, key_tier=vision.key_tier,
        )
        return result.text

    async def _transcribe(self, att: Attachment) -> str:
        hearing = att.hearing
        if not hearing.model:
            raise UnderstandingError("не выбрана модель расшифровки")
        name = att.file_name or ("voice.ogg" if att.kind == MediaKind.AUDIO else "video.mp4")
        result = await logged_call(
            self.deps.sessions, purpose=LlmPurpose.TRANSCRIBE, model=hearing.model,
            request={"file_name": name, "mime": att.mime, "size_bytes": len(att.data),
                     "media_id": att.media_id},
            call=lambda: self.deps.transcriber.transcribe(audio=att.data, filename=name,
                                                          model=hearing.model,
                                                          key_tier=hearing.key_tier),
            chat_id=att.chat_id, key_tier=hearing.key_tier,
        )
        return result.text

    async def _image(self, att: Attachment) -> str:
        data, mime = await self.deps.tools.image_for_model(att.data, att.mime)
        if not att.self_refs:
            return await self._vision(att, VISION_PHOTO, data, mime)
        refs = [await self.deps.tools.image_for_model(d, m) for d, m in att.self_refs]
        text = await self._look(att, VISION_PHOTO, [(data, mime), *refs],
                                note=gendered(SELF_NOTE.format(n=len(refs), name=att.persona_name),
                                             att.persona_gender))
        return with_self(text, att.persona_name)

    async def _video(self, att: Attachment) -> str:
        return await self._see_video(att, VISION_VIDEO)

    async def _see_video(self, att: Attachment, section: str) -> str:
        """The video inline; a model that refuses video (Claude takes only images: the owner's
        video notes were not seen, 2026-11-22) gets `VIDEO_FRAMES` frames in order instead."""
        mime = att.mime or "video/mp4"
        try:
            return await self._vision(att, section, att.data, mime)
        except PortError as exc:
            if exc.retryable:
                raise
            log.info("media %s: the vision model refused the video (%s), frames instead",
                     att.media_id, str(exc)[:120])
        frames = await self.deps.tools.video_frames(att.data, mime, VIDEO_FRAMES)
        return await self._look(att, section, frames, note=FRAMES_NOTE.format(n=len(frames)))

    async def _link(self, att: Attachment) -> str:
        """A clip by a link: what is seen and what is said in it, like a video note."""
        return await self._seen_and_heard(att, VISION_VIDEO)

    async def _video_note(self, att: Attachment) -> str:
        return await self._seen_and_heard(att, VISION_VIDEO_NOTE)

    async def _seen_and_heard(self, att: Attachment, section: str) -> str:
        speech = ""
        seen = ""
        errors = []
        try:
            speech = (await self._transcribe(att)).strip()
        except (PortError, UnderstandingError) as exc:
            errors.append(str(exc))
        try:
            seen = (await self._see_video(att, section)).strip()
        except (PortError, UnderstandingError) as exc:
            errors.append(str(exc))
        if speech and "Говорит:" in seen:      # the transcript is the more exact copy of speech
            seen = seen.split("Говорит:", 1)[0].strip()
        # Heard but not seen: say so, or the reply invents the picture (2026-11-22: she
        # «described» a video note from an earlier photo).
        parts = [f"Видно: {seen or NOT_SEEN}" if seen or speech else "",
                 f"Говорит: {speech}" if speech else ""]
        text = " ".join(part for part in parts if part)
        if not text:
            raise UnderstandingError("; ".join(errors) or "пустой кружок")
        return text

    async def _pdf(self, att: Attachment) -> str:
        try:
            text = await self._vision(att, VISION_PDF, att.data, PDF_MIME,
                                      purpose=LlmPurpose.DOCUMENT)
            if text.strip():
                return text
        except (PortError, UnderstandingError) as exc:
            log.info("media %s: PDF via model failed (%s), reading text", att.media_id, exc)
        return await self._document(att)

    async def _document(self, att: Attachment) -> str:
        text = await self.deps.tools.document_text(att.data, att.mime, att.file_name)
        if not text or not text.strip():
            raise UnderstandingError("не удалось прочитать файл")
        text = " ".join(text.split())
        if len(text) > DOCUMENT_TEXT_LIMIT:
            text = text[:DOCUMENT_TEXT_LIMIT] + " …(дальше обрезано)"
        return text

    STRATEGIES: ClassVar[dict[str, Strategy]] = {
        "image": _image,
        "video": _video,
        "video_note": _video_note,
        "link": _link,
        "transcribe": _transcribe,
        "pdf": _pdf,
        "document": _document,
    }
