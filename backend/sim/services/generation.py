"""Photo / video / video note the persona asked for (docs/reply.md, «Генерация»).

`start_generation` (inside the reply turn) creates the `generation` row with the persona's
appearance references and writes `generation_started`; the `agent.run_generation` task then
calls `GenerationService.run`. When it starts, the scene of this moment is fixed on the row
(`generation.scene`, sim/services/life/scene.py) and the prompt is built by ONE function
(`sim.services.visual.media_prompt`): appearance + scene + shot type + the model's pose line;
the photo of her wardrobe look (`life.wardrobe[].media_id`) and the latest photos of the same
event are added as references, her constant details
(`persona.life.look`) go into every prompt, and a picture at home names the room of her one
apartment with that room's earlier photos as references (docs/persona-life.md, «Облик и дом»).
- photo: image model with the references -> media library (generated, caption, tags) -> send;
- video: first a photo by the references (also kept in the library), then the video model
  animates that photo (selfie framing and her exact words when she speaks, the sound of the
  scene) -> media library -> send;
- video note: like a video (always a spoken selfie, at most `VIDEO_NOTE_GEN_S`), then
  `tools.to_video_note` cuts it to a 640x640 circle -> media library (video) -> `video_note`.
While it runs the client sees «отправляет фото / видео», «записывает кружок»; a failure (a Broker
error, or any other error up to storing the result) marks the generation failed, writes
`generation_failed` and clears that status; the client gets nothing. The task runs in its own
queue `media` (sim/tasks/queue.py); a generation whose worker died is failed by the reaper
(sim/services/reaper.py) after its budget (sim/services/generation_state.py)."""
from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from sim.db.models import Chat, Generation, MediaAsset, Message, Persona
from sim.db.session import transaction
from sim.domain.agent_prompts import render_prompt
from sim.domain.agents import AgentConfig, AgentKey, agent_config
from sim.domain.enums import (
    Author,
    Direction,
    EventKind,
    GenerationKind,
    GenerationStatus,
    LlmPurpose,
    MediaKind,
    MediaSource,
    MessageKind,
)
from sim.domain.life import Outfit, outfit_photo
from sim.domain.plan import GenerateSpec
from sim.domain.presence import busy_with
from sim.domain.scene import Camera, CameraHold, SceneCard, ShotType, shot_words
from sim.events import append_event
from sim.ports import MediaResult, PortError
from sim.services.deps import Deps
from sim.services.frame_critic import FIX_LINE, UNREADABLE, check_frame
from sim.services.generation_state import IN_PROGRESS
from sim.services.life.films import film_shelf, film_words
from sim.services.life.home import at_home, home_room
from sim.services.life.store import load_life
from sim.services.llm_log import logged_call
from sim.services.media_library import ROOM_REF, add_media, normalize_tags
from sim.services.outbox import enqueue_message
from sim.services.presence import show_busy, stop_busy
from sim.services.queue import after_commit
from sim.services.visual import (
    APPEARANCE_REFS,
    CONTINUITY_REFS,
    ROOM_REFS,
    camera_for,
    choose_shot,
    fit_framing,
    media_prompt,
)

log = logging.getLogger(__name__)

VIDEO_GEN_S = 5                 # a plain video clip
VIDEO_NOTE_GEN_S = 8            # a round video message: one or two spoken sentences
VIDEO_NOTE_MIME = "video/mp4"
FILE_EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp",
                   "video/mp4": "mp4"}
# Generations made by the video model (photo first, then the clip).
VIDEO_KINDS = (GenerationKind.VIDEO, GenerationKind.VIDEO_NOTE)
# Where her face references come from: the library and her generated photos (owner's pick).
REFERENCE_SOURCES = (MediaSource.LIBRARY, MediaSource.GENERATED)
# What the result is sent as.
MESSAGE_KINDS = {GenerationKind.PHOTO: MessageKind.PHOTO, GenerationKind.VIDEO: MessageKind.VIDEO,
                 GenerationKind.VIDEO_NOTE: MessageKind.VIDEO_NOTE}


async def reference_ids(session: AsyncSession, persona_id: int) -> list[int]:
    """The persona's appearance references: photos flagged `is_reference` — uploaded ones
    first, then generated ones the owner picked as her best face."""
    rows = await session.execute(
        select(MediaAsset.id)
        .where(MediaAsset.persona_id == persona_id, MediaAsset.source.in_(REFERENCE_SOURCES),
               MediaAsset.kind == MediaKind.PHOTO, MediaAsset.is_reference.is_(True))
        .order_by(MediaAsset.source != MediaSource.LIBRARY, MediaAsset.id)
        .limit(APPEARANCE_REFS)
    )
    return list(rows.scalars())


async def outfit_ids(session: AsyncSession, persona_id: int, wardrobe: list[Outfit],
                     scene: SceneCard | None, skip: list[int]) -> list[int]:
    """The photo of the wardrobe look she wears in this scene (docs/persona-life.md,
    «Гардероб»): one of her own library photos, not already a reference."""
    media_id = outfit_photo(wardrobe, scene.outfit) if scene is not None else None
    if media_id is None or media_id in skip:
        return []
    asset = await session.get(MediaAsset, media_id)
    if asset is None or asset.persona_id != persona_id or asset.kind != MediaKind.PHOTO:
        return []
    return [media_id]


async def continuity_ids(session: AsyncSession, persona_id: int, scene: SceneCard) -> list[int]:
    """The latest generated photos of the same day in the SAME OUTFIT, oldest first — clothes
    stay the same across events until the plan changes them (another place still shares the
    clothes; `same_place` tells the prompt whether the room is the same too)."""
    rows = await session.scalars(
        select(MediaAsset.id)
        .join(Generation, Generation.id == MediaAsset.generation_id)
        .where(Generation.persona_id == persona_id,
               Generation.status == GenerationStatus.DONE,
               MediaAsset.kind == MediaKind.PHOTO,
               Generation.scene["day"].astext == scene.day.isoformat(),
               Generation.scene["outfit"].astext == scene.outfit)
        .order_by(MediaAsset.id.desc())
        .limit(CONTINUITY_REFS))
    return list(reversed(list(rows)))


async def same_place(session: AsyncSession, media_ids: list[int], scene: SceneCard,
                     room: str | None = None) -> bool:
    """True when every continuity photo was taken in the scene's place (at home: in the same
    room of her apartment)."""
    if not media_ids:
        return False
    key, value = ("room", room) if room is not None else ("place", scene.place)
    places = set(await session.scalars(
        select(Generation.scene[key].astext)
        .join(MediaAsset, MediaAsset.generation_id == Generation.id)
        .where(MediaAsset.id.in_(media_ids))))
    return places == {value}


def _room_photos(persona_id: int, room: str, skip: list[int]) -> Select[tuple[int]]:
    return (select(MediaAsset.id)
            .join(Generation, Generation.id == MediaAsset.generation_id)
            .where(Generation.persona_id == persona_id,
                   Generation.status == GenerationStatus.DONE,
                   MediaAsset.kind == MediaKind.PHOTO,
                   Generation.scene["room"].astext == room,
                   MediaAsset.id.not_in(skip or [0])))


WORD = re.compile(r"\w+")
STEM = 4            # «телевизор» ~ «телевизора», «ноутбук» ~ «ноутбуком»


def stems(text: str) -> set[str]:
    return {word[:STEM] for word in WORD.findall(text.lower()) if len(word) >= STEM}


async def by_task(session: AsyncSession, ids: Sequence[int], task: str) -> list[int]:
    """The owner's room photos ordered by how much of the task their caption shows (stable:
    ties keep his order). The owner, 2026-12-07: a picture «с телека» is taken by the photos
    that show the TV, not by the first three of the room."""
    if not task or len(ids) < 2:
        return list(ids)
    captions = dict((await session.execute(
        select(MediaAsset.id, MediaAsset.caption).where(MediaAsset.id.in_(ids)))).tuples().all())
    wanted = stems(task)

    def score(media_id: int) -> int:
        return len(wanted & stems(captions.get(media_id) or ""))

    return sorted(ids, key=score, reverse=True)


async def canonical_room_ids(session: AsyncSession, persona_id: int, own: Sequence[int],
                             task: str) -> list[int]:
    """All IDs must be distinct from face refs and be private library photos of this persona.
    No generated/pinned fallback when a configured anchor goes missing."""
    wanted = list(dict.fromkeys(own))
    if not wanted:
        return []
    valid = set(await session.scalars(
        select(MediaAsset.id).where(
            MediaAsset.id.in_(wanted), MediaAsset.persona_id == persona_id,
            MediaAsset.kind == MediaKind.PHOTO, MediaAsset.source == MediaSource.LIBRARY,
            MediaAsset.private.is_(True), MediaAsset.is_reference.is_(False))))
    if valid != set(wanted):
        return []
    return (await by_task(session, wanted, task))[:ROOM_REFS]


async def room_ids(session: AsyncSession, persona_id: int, room: str,
                   skip: list[int], own: Sequence[int] = (), task: str = "") -> list[int]:
    """The owner's own photos of the room (`Room.media_ids`) first, those whose caption fits
    the task (`by_task`) ahead; then earlier generated
    photos of this room of her apartment, not already among `skip`: the ones the owner pinned
    as the room's reference (`scene.room_ref`, newest first), then the latest one; with
    nothing pinned, the FIRST one (it fixed how the room looks) and the latest.
    A pin replaces the first photo: on production the first photos of a room were the ones
    that disagreed with its description."""
    photos = _room_photos(persona_id, room, skip)
    pinned = list(await session.scalars(
        photos.where(Generation.scene[ROOM_REF].astext == "true")
        .order_by(MediaAsset.id.desc()).limit(ROOM_REFS)))
    latest = await session.scalar(photos.order_by(MediaAsset.id.desc()).limit(1))
    first = None if pinned else await session.scalar(photos.order_by(MediaAsset.id).limit(1))
    mine = await by_task(session, [i for i in own if i not in skip], task)
    found = [*mine, *pinned, first, latest]
    return list(dict.fromkeys(i for i in found if i is not None))[:ROOM_REFS]


async def last_asked(session: AsyncSession, generation: Generation) -> str:
    """His last message before the generation was planned: what the picture answers."""
    if generation.chat_id is None:
        return ""
    text = await session.scalar(
        select(Message.text).where(Message.chat_id == generation.chat_id,
                                   Message.direction == Direction.IN,
                                   Message.created_at <= generation.created_at)
        .order_by(Message.id.desc()).limit(1))
    return text or ""


async def start_generation(session: AsyncSession, *, persona: Persona, chat_id: int | None,
                           reply_run_id: int | None, kind: GenerationKind,
                           spec: GenerateSpec) -> Generation:
    model = agent_config(persona, AgentKey.VIDEO if kind in VIDEO_KINDS else AgentKey.IMAGE).model
    generation = Generation(
        persona_id=persona.id, chat_id=chat_id, reply_run_id=reply_run_id, kind=kind,
        prompt=spec.prompt, speech=spec.speech.strip() if kind in VIDEO_KINDS else "",
        caption=spec.caption.strip(), tags=normalize_tags(spec.tags),
        ref_media_ids=await reference_ids(session, persona.id),
        scene={**({"shot_hint": spec.shot} if spec.shot else {}),
               **({"framing_hint": spec.framing} if spec.framing else {})},
        status=GenerationStatus.QUEUED, model=model,
    )
    session.add(generation)
    await session.flush()
    if chat_id is not None:
        await append_event(
            session, chat_id=chat_id, kind=EventKind.GENERATION_STARTED, actor="persona",
            generation_id=generation.id, reply_run_id=reply_run_id,
            data={"kind": kind.value, "caption": generation.caption},
        )
    return generation


@dataclass(frozen=True)
class _Job:
    """What the slow part needs, read before any model call."""

    id: int
    kind: GenerationKind
    persona_id: int
    chat_id: int | None
    reply_run_id: int | None
    image_prompt: str
    video_prompt: str
    caption: str
    tags: list[str]
    image_agent: AgentConfig        # «Фотограф»
    video_agent: AgentConfig        # «Видеограф»
    references: list[tuple[bytes, str]]
    critic_agent: AgentConfig       # «Критик кадра», prompt rendered
    asked: str                      # his last message before the generation
    task: str                       # what the picture must show, in words
    room_refs: int                  # the last references are the photos of her room
    film: str = ""                  # the film she saw the other day: what a screen shows

    lighting_reference: str = ""    # optional, scoped to the canonical venue zone
    venue_refs: bool = False        # the canonical set is not the persona’s home
    interior: str = ""              # selected strict set description; otherwise ordinary QA
    reference_error: bool = False  # strict anchor unavailable/read error; no model call

    def rooms(self) -> list[tuple[bytes, str]]:
        return self.references[len(self.references) - self.room_refs:]


@dataclass
class _Spent:
    """The cost of the model calls so far, kept when a later step fails."""

    usd: float = 0.0


def _file_name(prefix: str, generation_id: int, mime: str) -> str:
    return f"{prefix}-{generation_id}.{FILE_EXTENSIONS.get(mime, 'bin')}"


class GenerationService:
    def __init__(self, deps: Deps) -> None:
        self.deps = deps

    async def run(self, generation_id: int) -> GenerationStatus | None:
        """Claims and makes the generation. A Broker error fails it (status FAILED); any other
        error, storing the result included, fails it too and is raised to the job list —
        a claimed generation never stays `running`."""
        job = await self._claim(generation_id)
        if job is None:
            return None
        spent = _Spent()
        try:
            message_id = await self._make(job, spent)
        except PortError as exc:
            await self._fail(job, str(exc) or type(exc).__name__, spent.usd)
            return GenerationStatus.FAILED
        except Exception as exc:
            await self._fail(job, f"внутренняя ошибка: {exc!r}", spent.usd)
            raise
        if message_id is not None and job.chat_id is not None:
            await after_commit(f"generation {job.id}: send {message_id}",
                               self.deps.tasks.send(message_id, job.chat_id))
        return GenerationStatus.DONE

    async def _make(self, job: _Job, spent: _Spent) -> int | None:
        """The slow part: the media, stored, the generation DONE and its message enqueued (one
        transaction). Returns the message id; `spent` counts the cost as it goes."""
        if job.interior:
            if not job.room_refs or job.reference_error:
                raise PortError("нет доступных эталонов строгого интерьера")
            if not job.critic_agent.model:
                raise PortError("не настроен критик строгого интерьера")
        duration: float | None = None
        await self._busy(job)
        photo = await self._image(job)
        spent.usd += photo.usage.cost_usd or 0.0
        photo, verdicts = await self._checked(job, photo, spent)
        async with transaction(self.deps.sessions) as session:
            photo_asset = await self._store(session, job, photo, MediaKind.PHOTO)
            photo_id = photo_asset.id
        final, final_kind, broker_job = photo, MediaKind.PHOTO, photo.usage.job_id
        if job.kind in VIDEO_KINDS:
            await self._busy(job)           # the clip takes minutes: refresh the status
            video = await self._video(job, photo)
            spent.usd += video.usage.cost_usd or 0.0
            final, final_kind, broker_job = video, MediaKind.VIDEO, video.usage.job_id
        if job.kind == GenerationKind.VIDEO_NOTE:
            note, duration = await self.deps.tools.to_video_note(final.data)
            final = replace(final, data=note, mime=VIDEO_NOTE_MIME)
        return await self._finish(job, final, final_kind, photo_id, broker_job, spent.usd,
                                  duration, verdicts)

    async def _checked(self, job: _Job, photo: MediaResult,
                       spent: _Spent) -> tuple[MediaResult, list[dict[str, object]]]:
        """«Критик кадра»: a picture that is not what he asked for, not taken from where a
        person would take it or not in her apartment is made once more with the reason; the
        second one goes either way for ordinary rooms, but canonical interiors require a pass."""
        verdicts: list[dict[str, object]] = []
        for attempt in (1, 2):
            try:
                verdict = await check_frame(
                    self.deps, agent=job.critic_agent, asked=job.asked, task=job.task,
                    film=job.film, interior=job.interior, venue=job.venue_refs,
                    lighting=job.lighting_reference,
                    frame=await self.deps.tools.image_for_model(photo.data, photo.mime),
                    rooms=job.rooms(), chat_id=job.chat_id, reply_run_id=job.reply_run_id,
                    generation_id=job.id)
            except PortError as exc:
                if job.interior:
                    raise PortError("критик не проверил строгий интерьер") from exc
                log.warning("generation %s: the critic failed: %s", job.id, exc)
                return photo, verdicts
            if verdict is None:
                if job.interior:
                    raise PortError("нет вердикта для строгого интерьера")
                return photo, verdicts
            verdicts.append({**verdict.model_dump(), "attempt": attempt})
            if job.interior and not verdict.ok and (attempt == 2 or verdict.reason == UNREADABLE):
                raise PortError(f"строгий интерьер не прошёл проверку: {verdict.reason[:200]}")
            if verdict.ok or attempt == 2:
                return photo, verdicts
            await self._busy(job)
            photo = await self._image(job, fix=verdict.reason)
            spent.usd += photo.usage.cost_usd or 0.0
        return photo, verdicts

    async def _busy(self, job: _Job) -> None:
        if job.chat_id is not None:
            await show_busy(self.deps.tasks, job.chat_id, busy_with(job.kind.value))

    async def _claim(self, generation_id: int) -> _Job | None:
        """QUEUED -> RUNNING (idempotent: a retried task does not generate twice)."""
        async with transaction(self.deps.sessions) as session:
            generation = await session.get(Generation, generation_id, with_for_update=True)
            if generation is None or generation.status != GenerationStatus.QUEUED:
                return None
            persona = await session.get(Persona, generation.persona_id)
            if persona is None:
                return None
            generation.status = GenerationStatus.RUNNING
            life = await load_life(session, persona, self.deps.clock.now())
            shelf = await film_shelf(session, persona.id, life.today)
            film = film_words(shelf.last) if shelf.last is not None else ""
            scene = life.scene() if life.has_life else None
            identity = list(generation.ref_media_ids or [])
            room = home_room(life.life.home, scene, generation.prompt)
            venue = (life.life.reference_place(scene.place)
                     if scene is not None and room is None
                     and not at_home(life.life.home, scene.place) else None)
            interior = ""
            if venue is not None:
                interior = f"{venue.name}\n{venue.details}"
                rooms = await canonical_room_ids(session, persona.id, venue.media_ids,
                                                 generation.prompt)
            elif room is not None and room.strict_reference:
                interior = "\n".join([room.name, room.details,
                                      *(f"{k}: {v}" for k, v in room.fixed())])
                rooms = await canonical_room_ids(session, persona.id, room.media_ids,
                                                 generation.prompt)
            else:
                rooms = (await room_ids(session, persona.id, room.name, identity, room.media_ids,
                                        generation.prompt)
                         if room is not None else [])
            outfit = await outfit_ids(session, persona.id, life.life.wardrobe, scene, identity)
            if interior:
                outfit = [asset for asset in outfit if asset not in rooms]
            continuity = [media_id for media_id in (
                await continuity_ids(session, persona.id, scene)
                if scene is not None and not interior else [])
                if media_id not in rooms and media_id not in identity and media_id not in outfit]
            here = scene is not None and await same_place(
                session, continuity, scene, room.name if room is not None else None)
            spoken = generation.kind == GenerationKind.VIDEO_NOTE or bool(generation.speech)
            hint = str((generation.scene or {}).get("shot_hint", ""))
            asked = str((generation.scene or {}).get("framing_hint", ""))
            shot = choose_shot(scene, hint, spoken=spoken, framing=asked)
            framing = fit_framing(shot, asked)
            if shot == ShotType.VIEW:      # she is not in it: no face, look or earlier photos
                identity, outfit, continuity = [], [], []
            camera = camera_for(scene)
            if camera.hold == CameraHold.IMPOSSIBLE:     # the scene moved on since the plan
                camera = Camera(CameraHold.PROPPED, f"телефон прислонён ({camera.reason})")
            generation.scene = {**(scene.as_json() if scene is not None else {}),
                                "shot": shot.value, **({"shot_hint": hint} if hint else {}),
                                **({"framing": framing.value} if framing else {}),
                                **({"framing_hint": asked} if asked else {}),
                                **({"camera": camera.hold.value, "camera_reason": camera.reason}
                                   if spoken else {}),
                                **({"room": room.name} if room is not None else {}),
                                **({"canonical_room_ids": rooms} if interior and not venue else {}),
                                **({"canonical_place": venue.name, "canonical_place_ids": rooms}
                                   if venue else {})}
            generation.ref_media_ids = identity + outfit + continuity + rooms
            reference_error = False
            try:
                refs = await self._references(session, generation.ref_media_ids)
            except (PortError, OSError, KeyError):
                if not interior:
                    raise
                # Commit the claim then fail it normally, rather than rolling back to queued.
                refs = []
                reference_error = True
            if interior and len(refs) != len(generation.ref_media_ids):
                reference_error = True
            prompt_args = {"action": generation.prompt, "scene": scene, "shot": shot,
                           "look": life.life.look, "room": room, "home": life.life.home,
                           "gender": persona.gender, "framing": framing, "film": film}
            video_agent = agent_config(persona, AgentKey.VIDEO)
            critic = agent_config(persona, AgentKey.CRITIC)
            if generation.kind in VIDEO_KINDS:
                # A provider switch affects new jobs, not already queued video jobs.
                video_agent = replace(video_agent, model=generation.model)
            venue_note = ""
            lighting = venue.lighting_reference.strip() if venue is not None else ""
            if venue is not None:
                first = 1 + len(identity) + len(outfit) + len(continuity)
                venue_note = (
                    f"\nVenue: {venue.name}. Approved location photos are reference images "
                    f"{first}–{first + len(rooms) - 1}; copy their fixed setting only, not "
                    "people, outfits, or any assumed event. This is the named venue, not home. "
                    "Keep the furniture, placement, fixtures, openings and visible surroundings "
                    "consistent. Crop to documented surroundings if necessary.")
            if lighting:
                venue_note += ("\nMatch the direction of light and shadows to the reference "
                               "photos and documented light sources: " + lighting)
            return _Job(
                id=generation.id, kind=generation.kind, persona_id=generation.persona_id,
                chat_id=generation.chat_id, reply_run_id=generation.reply_run_id,
                image_prompt=media_prompt(
                    stage="image", appearance=persona.appearance, identity_refs=len(identity),
                    outfit_refs=len(outfit), continuity_refs=len(continuity),
                    continuity_same_place=here, room_refs=len(rooms), **prompt_args) + venue_note,
                video_prompt=media_prompt(
                    stage="video", speech=generation.speech or "",
                    language=persona.language or "",
                    round_note=generation.kind == GenerationKind.VIDEO_NOTE, camera=camera,
                    **prompt_args) + (
                        "\nKeep the named venue and its fixed details exactly as in the first "
                        "frame." if venue else ""),
                caption=generation.caption, tags=list(generation.tags or []),
                image_agent=agent_config(persona, AgentKey.IMAGE),
                video_agent=video_agent,
                references=refs,
                venue_refs=venue is not None, lighting_reference=lighting,
                critic_agent=replace(critic, prompt=render_prompt(
                    critic.prompt, name=persona.name, gender=persona.gender)),
                asked=await last_asked(session, generation),
                task=f"{generation.prompt} (кадр: {shot_words(shot.value, framing or '')})",
                room_refs=len(rooms), film=film, interior=interior, reference_error=reference_error,
            )

    async def _references(self, session: AsyncSession,
                          media_ids: list[int]) -> list[tuple[bytes, str]]:
        refs = []
        for media_id in media_ids:
            asset = await session.get(MediaAsset, media_id)
            if asset is None:
                continue
            data = await self.deps.storage.get(asset.storage_key)
            refs.append(await self.deps.tools.image_for_model(data, asset.mime))
        return refs

    async def _image(self, job: _Job, *, fix: str = "") -> MediaResult:
        agent = job.image_agent
        prompt = job.image_prompt + ("\n" + FIX_LINE.format(reason=fix) if fix else "")
        return await logged_call(
            self.deps.sessions, purpose=LlmPurpose.IMAGE, model=agent.model,
            request={"prompt": prompt, "references": len(job.references),
                     "generation_id": job.id},
            call=lambda: self.deps.image_gen.generate_image(
                prompt=prompt, references=job.references, model=agent.model,
                key_tier=agent.key_tier),
            chat_id=job.chat_id, reply_run_id=job.reply_run_id, key_tier=agent.key_tier,
        )

    async def _video(self, job: _Job, first_frame: MediaResult) -> MediaResult:
        round_note = job.kind == GenerationKind.VIDEO_NOTE
        prompt = job.video_prompt
        duration = VIDEO_NOTE_GEN_S if round_note else VIDEO_GEN_S
        agent = job.video_agent
        return await logged_call(
            self.deps.sessions, purpose=LlmPurpose.VIDEO, model=agent.model,
            request={"prompt": prompt, "first_frame": first_frame.mime, "duration_s": duration,
                     "generation_id": job.id},
            call=lambda: self.deps.video_gen.generate_video(
                prompt=prompt, first_frame=(first_frame.data, first_frame.mime),
                model=agent.model, duration_s=duration, key_tier=agent.key_tier),
            chat_id=job.chat_id, reply_run_id=job.reply_run_id, key_tier=agent.key_tier,
        )

    async def _store(self, session: AsyncSession, job: _Job, result: MediaResult,
                     kind: MediaKind, *, prefix: str | None = None) -> MediaAsset:
        return await add_media(
            session, self.deps.storage, self.deps.tools, persona_id=job.persona_id,
            data=result.data, mime=result.mime,
            file_name=_file_name(prefix or kind.value, job.id, result.mime),
            source=MediaSource.GENERATED, kind=kind, caption=job.caption, tags=job.tags,
            generation_id=job.id,
        )

    async def _finish(self, job: _Job, final: MediaResult, kind: MediaKind, photo_id: int,
                      broker_job: str | None, cost: float, duration: float | None,
                      verdicts: list[dict[str, object]]) -> int | None:
        async with transaction(self.deps.sessions) as session:
            generation = await session.get(Generation, job.id)
            if generation is None:
                return None
            result_id = photo_id
            if kind == MediaKind.VIDEO:
                asset = await self._store(session, job, final, MediaKind.VIDEO,
                                          prefix=job.kind.value)
                if asset.duration_s is None:
                    asset.duration_s = duration
                result_id = asset.id
            if verdicts:
                generation.scene = {**(generation.scene or {}), "critic": verdicts}
            generation.status = GenerationStatus.DONE
            generation.result_media_id = result_id
            generation.broker_job_id = broker_job
            generation.cost_usd = cost or None
            generation.finished_at = self.deps.clock.now()
            if job.chat_id is None or await session.get(Chat, job.chat_id) is None:
                return None
            message = await enqueue_message(
                session, chat_id=job.chat_id, author=Author.PERSONA,
                kind=MESSAGE_KINDS.get(job.kind, MessageKind.PHOTO), media_id=result_id,
                reply_run_id=job.reply_run_id,
            )
            return message.id

    async def _fail(self, job: _Job, error: str, cost: float) -> None:
        log.warning("generation %s failed: %s", job.id, error)
        async with transaction(self.deps.sessions) as session:
            generation = await session.get(Generation, job.id, with_for_update=True)
            if generation is None:
                return
            if cost:
                generation.cost_usd = cost
            await fail_generation(session, generation, error, self.deps.clock.now())
        if job.chat_id is not None:
            await stop_busy(self.deps.tasks, job.chat_id)


async def fail_generation(session: AsyncSession, generation: Generation, error: str,
                          now: datetime) -> bool:
    """Marks an unfinished generation FAILED and writes `generation_failed` (the operator sees
    it; the client gets nothing). False when it has already finished. The caller stops the
    chat's live status after its commit (`stop_busy`)."""
    if generation.status not in IN_PROGRESS:
        return False
    generation.status = GenerationStatus.FAILED
    generation.error = error
    generation.finished_at = now
    if generation.chat_id is not None:
        await append_event(
            session, chat_id=generation.chat_id, kind=EventKind.GENERATION_FAILED,
            actor="system", generation_id=generation.id, reply_run_id=generation.reply_run_id,
            data={"kind": generation.kind.value, "caption": generation.caption,
                  "error": error[:300]},
        )
    return True
