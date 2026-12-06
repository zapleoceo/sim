"""Parse and validate the reply model's JSON plan (docs/reply.md). Pydantic checks the shape
(sim/domain/plan.py); this module adds what only the chat knows: media must come from this
chat's catalog, nothing may be sent twice, and only what the persona is allowed to do."""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass

from pydantic import ValidationError

from sim.domain.enums import MediaKind
from sim.domain.plan import (
    MediaAction,
    PhotoAction,
    ReactionAction,
    ReplyPlan,
    StickerAction,
    VideoAction,
    VideoNoteAction,
    VoiceAction,
    media_choice_errors,
    speech_errors,
)
from sim.domain.requests import asks_for_photo
from sim.services.capabilities import Capabilities

MAX_GENERATIONS_PER_TURN = 1
_FENCE = re.compile(r"^```[a-zA-Z]*\s*|\s*```$")
KIND_WORDS = {MediaKind.PHOTO: "фото", MediaKind.VIDEO: "видео"}


@dataclass(frozen=True)
class MediaRule:
    """What a media action needs: its catalog kind and the switches that allow it."""

    word: str                                   # «фото сейчас отправлять нельзя»
    plural: str                                 # «новые фото сейчас делать нельзя»
    kind: MediaKind                             # media_id must point at this kind
    allowed: Callable[[Capabilities], bool]
    generate: Callable[[Capabilities], bool]


# A video note is a video cut to a circle: the video switches allow it (persona.video_enabled),
# and only where the messenger shows round videos (Telegram, sim/domain/channels.py).
MEDIA_RULES: Mapping[type[MediaAction], MediaRule] = {
    PhotoAction: MediaRule("фото", "фото", MediaKind.PHOTO, lambda c: c.photo,
                           lambda c: c.photo_generate),
    VideoAction: MediaRule("видео", "видео", MediaKind.VIDEO, lambda c: c.video,
                           lambda c: c.video_generate),
    VideoNoteAction: MediaRule("кружок", "кружки", MediaKind.VIDEO,
                               lambda c: c.video and c.video_note,
                               lambda c: c.video_generate),
}


class PlanError(ValueError):
    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors


def extract_json(text: str) -> str:
    """The JSON object inside the model's text (tolerates code fences and stray words)."""
    clean = _FENCE.sub("", text.strip())
    start, end = clean.find("{"), clean.rfind("}")
    if start == -1 or end < start:
        return clean
    return clean[start:end + 1]


def parse_plan(text: str) -> ReplyPlan:
    try:
        data = json.loads(extract_json(text))
    except json.JSONDecodeError as exc:
        raise PlanError([f"это не JSON: {exc.msg}"]) from exc
    try:
        return ReplyPlan.model_validate(data)
    except ValidationError as exc:
        errors = [f"{'.'.join(str(p) for p in err['loc']) or 'plan'}: {err['msg']}"
                  for err in exc.errors()]
        raise PlanError(errors) from exc


def plan_errors(plan: ReplyPlan, *, catalog: Mapping[int, MediaKind],
                caps: Capabilities, stickers: AbstractSet[int] = frozenset()) -> list[str]:
    errors = (media_choice_errors(plan) + speech_errors(plan) + sticker_errors(plan, stickers)
              + reaction_errors(plan, caps))
    seen: set[int] = set()
    generations = 0
    for i, action in enumerate(plan.messages):
        where = f"messages[{i}]"
        if isinstance(action, VoiceAction) and not caps.voice:
            errors.append(f"{where}: голосовые сейчас нельзя, напиши текстом")
        rule = MEDIA_RULES.get(type(action))
        if rule is None or not isinstance(action, MediaAction):
            continue
        if not rule.allowed(caps):
            errors.append(f"{where}: {rule.word} сейчас отправлять нельзя")
            continue
        if action.generate is not None:
            generations += 1
            filmed_by_her = isinstance(action, VideoNoteAction) or bool(action.generate.speech)
            if filmed_by_her and caps.camera_block:
                errors.append(f"{where}: {caps.camera_block}; ответь текстом (можно пообещать "
                              "записать позже)")
                continue
            if not rule.generate(caps):
                errors.append(f"{where}: новые {rule.plural} сейчас делать нельзя, выбери из "
                              "каталога")
        if action.media_id is not None:
            kind = catalog.get(action.media_id)
            if kind is None:
                errors.append(f"{where}: media_id {action.media_id} нет в списке «Можно "
                              "отправить» (или уже отправлено в этот чат)")
            elif kind != rule.kind:
                errors.append(f"{where}: media_id {action.media_id} — это не "
                              f"{KIND_WORDS[rule.kind]}")
            if action.media_id in seen:
                errors.append(f"{where}: media_id {action.media_id} уже есть в этом ответе")
            seen.add(action.media_id)
    if plan.call is not None and not caps.call_out:
        errors.append(f"call: звонить сейчас нельзя ({caps.call_block or 'нельзя'}); верни "
                      "call: null и ответь сообщением")
    if generations > MAX_GENERATIONS_PER_TURN:
        errors.append(f"не больше {MAX_GENERATIONS_PER_TURN} генерации за ход")
    return errors


def sticker_errors(plan: ReplyPlan, stickers: AbstractSet[int]) -> list[str]:
    """A sticker only from «Стикеры», at most one per turn (a human sends one)."""
    errors = []
    sent = [action for action in plan.messages if isinstance(action, StickerAction)]
    if len(sent) > 1:
        errors.append("не больше одного стикера за ход")
    for action in sent:
        if action.sticker_id not in stickers:
            errors.append(f"стикера {action.sticker_id} нет в списке «Стикеры»"
                          if stickers else "стикеров у тебя нет, ответь текстом")
    return errors


PHOTO_ASKED = ("он прямо просит фото — пришли фото в этом ходе: то, что видишь "
               "(generate.shot \"view\"), или себя; занятость и прошлые отказы в переписке — "
               "не причина, не увиливай")


def photo_request_errors(plan: ReplyPlan, asked: str, caps: Capabilities) -> list[str]:
    """His newest message asks for a photo in so many words (sim/domain/requests.py) and she
    may send one: the plan must have a photo or a video (docs/reply.md, «Просьбы»)."""
    if plan.wants_recall or not asked or not (caps.photo or caps.photo_generate):
        return []
    if not asks_for_photo(asked):
        return []
    if any(isinstance(action, MediaAction) for action in plan.messages):
        return []
    return [PHOTO_ASKED]


def reaction_errors(plan: ReplyPlan, caps: Capabilities) -> list[str]:
    """An emoji on his message: only where the messenger has them, at most one per turn."""
    reactions = [action for action in plan.messages if isinstance(action, ReactionAction)]
    if reactions and not caps.reaction:
        return ["реакций в этом мессенджере нет, ответь текстом или стикером"]
    if len(reactions) > 1:
        return ["не больше одной реакции за ход"]
    return []


def validated_plan(text: str, *, catalog: Mapping[int, MediaKind],
                   caps: Capabilities, stickers: AbstractSet[int] = frozenset(),
                   asked: str = "") -> ReplyPlan:
    """Parse + check; raises PlanError with every problem found. `asked` — his newest
    message (a direct request for a photo must be answered with one)."""
    plan = parse_plan(text)
    errors = (plan_errors(plan, catalog=catalog, caps=caps, stickers=stickers)
              + photo_request_errors(plan, asked, caps))
    if errors:
        raise PlanError(errors)
    return plan
