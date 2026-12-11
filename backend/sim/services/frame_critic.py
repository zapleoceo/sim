"""«Критик кадра» (`critic`, docs/persona-life.md «Критик кадра»): before her new picture is sent, a
vision model looks at it next to what he asked for, the task of the picture and the photos of
her room, and says whether it is what was asked, taken from where a person would take it, in her
own apartment. A failed check gives one more picture with the reason
(sim/services/generation.py); ordinary rooms allow the second one, strict sets do not. See
`generation.scene["critic"]`.

The owner, 2026-12-06: a film «shot» from across the room, a laptop for «кадр с телека», no actors
for «кадр где актёры», «Последнее фото вообще не из моей квартиры»."""
from __future__ import annotations

import json
import re
from collections.abc import Sequence

from pydantic import BaseModel, Field, StrictBool, ValidationError

from sim.domain.agents import AgentConfig
from sim.domain.enums import LlmPurpose
from sim.ports import ChatMessage, ChatPart
from sim.services.deps import Deps
from sim.services.llm_log import describe_messages, logged_call
from sim.services.plan_check import extract_json

# A broken critic stays advisory except in explicitly opted-in canonical interiors.
UNREADABLE = "критик ответил неразборчиво"
FIX_LINE = "Fix this in the new picture: {reason}"


class FrameVerdict(BaseModel):
    ok: bool
    reason: str = ""


class InteriorVerdict(FrameVerdict):
    """An explicit judgement of the fixed set, in addition to the ordinary shot check."""
    ok: StrictBool
    interior_ok: StrictBool
    anchors: list[str] = Field(max_length=12)


class VenueLightVerdict(InteriorVerdict):
    """Only a venue with documented lighting opts into this additional check."""
    light_ok: StrictBool
    light_evidence: str = Field(max_length=350)


# The typed flag is not enough when the critic explicitly disclaims its evidence.
_UNCONFIRMED_LIGHT = re.compile(
    r"\b(?:unknown|un(?:confirmed|verified|identified)|uncertain|maybe"
    r"|(?:not|cannot\s+be)\s+(?:known|confirmed|verified|identified|determined)"
    r"|(?:can(?:not|['’]t)|could\s+not)\s+(?:confirm|verify|identify|determine)"
    r"|(?:do\s+not|don['’]t)\s+know|не\s+зна(?:ю|ем|ємо)|не\s+уверен\w*"
    r"|не\s*подтвержден\w*|не\s*підтверджен\w*|неизвест\w*|невідом\w*"
    r"|не\s+(?:могу|удалось|можна|вдалося)\s+(?:подтвердить|підтвердити)"
    r"|возможно|можливо)\b",
)


LIGHT_CHECK = (
    "\nПроверь направление ключевого света по эталонам места и описанию. "
    "Глухая стена без окна или светильника не может быть источником прямого света; "
    "не приписывай ей свет или вспышку камеры. Рассеянный отражённый свет не равен "
    "направленному свету в лицо. Если геометрию источника нельзя подтвердить, "
    "ставь light_ok=false, даже если остальной кадр верен. "
    "Добавь в JSON light_ok (true/false) и light_evidence "
    "(конкретный источник, его положение и согласованность со светотенью; не догадка)."
)


INTERIOR_CHECK = (
    "\n\nДля этого кадра действует строгий эталон помещения. Сравни фото №1 с фото комнаты "
    "и её описанием. Проверь форму и материал видимой мебели, расстановку относительно стен, "
    "окна и дверей, тип и крепление ламп, постоянные ориентиры за окном. Не путай смену "
    "ракурса, освещения и перекрытие с перестановкой. Не требуй видеть всё сразу. "
    "Подмена комнаты, зеркальная расстановка, изменившийся предмет или вид — несоответствие. "
    "Если недостаточно видимых признаков для сверки, не подтверждай. В JSON с ok и reason "
    "добавь interior_ok (true/false) и anchors (массив конкретных видимых совпадений)."
)


def critic_messages(prompt: str, *, asked: str, task: str, frame: tuple[bytes, str],
                    rooms: Sequence[tuple[bytes, str]], film: str = "",
                    interior: str = "", venue: bool = False,
                    lighting: str = "") -> list[ChatMessage]:
    text = "\n\n".join([
        f"# Последнее сообщение собеседника\n{asked or '(нет)'}",
        f"# Задание кадра\n{task}",
        *([f"# Фильм, который персонаж сейчас смотрит\n{film}"] if film else []),
        *([f"# Постоянные детали комнаты\n{interior}"] if interior else []),
        *([f"# Подтверждённый свет места\n{lighting}"] if venue and lighting else []),
        f"# Изображения\n1 — кадр; эталоны комнаты: {len(rooms) or 'нет'}",
    ])
    parts = [ChatPart(text=text), ChatPart(data=frame[0], mime=frame[1])]
    parts += [ChatPart(data=data, mime=mime) for data, mime in rooms]
    system = prompt + INTERIOR_CHECK if interior else prompt
    if venue:
        system += ("\nСейчас место не квартира: вместо проверки квартиры проверь именно "
                   "указанное заведение или его зону по фотографиям этого места. Не принимай "
                   "фон фотографий лица или костюма за эталон места. Для уличной зоны сверяй "
                   "видимые ориентиры, мебель, покрытия и их расположение.")
    if venue and lighting:
        system += LIGHT_CHECK
    return [ChatMessage(role="system", parts=[ChatPart(text=system)]),
            ChatMessage(role="user", parts=parts)]


def parse_frame_verdict(text: str, *, strict: bool = False,
                        check_light: bool = False) -> FrameVerdict:
    try:
        data = json.loads(extract_json(text))
        if strict:
            checked = (VenueLightVerdict if check_light else InteriorVerdict).model_validate(data)
            if isinstance(checked, VenueLightVerdict) and (
                not checked.light_ok
                or not checked.light_evidence.strip()
                or _UNCONFIRMED_LIGHT.search(checked.light_evidence.casefold().replace("ё", "е"))
            ):
                checked.ok = False
                checked.reason = checked.reason or "не подтверждён источник света"
            if not checked.interior_ok or not any(anchor.strip() for anchor in checked.anchors):
                checked.ok = False
                checked.reason = checked.reason or "не подтверждены видимые ориентиры комнаты"
            return checked
        return FrameVerdict.model_validate(data)
    except (json.JSONDecodeError, ValidationError):
        return FrameVerdict(ok=not strict, reason=UNREADABLE)


async def check_frame(deps: Deps, *, agent: AgentConfig, asked: str, task: str,
                      frame: tuple[bytes, str], rooms: Sequence[tuple[bytes, str]],
                      chat_id: int | None, reply_run_id: int | None,
                      generation_id: int, film: str = "",
                      interior: str = "", venue: bool = False,
                      lighting: str = "") -> FrameVerdict | None:
    """None when the critic has no model; the caller applies the selected room policy."""
    if not agent.model:
        return None
    messages = critic_messages(agent.prompt, asked=asked, task=task, frame=frame, rooms=rooms,
                               film=film, interior=interior, venue=venue, lighting=lighting)
    result = await logged_call(
        deps.sessions, purpose=LlmPurpose.VISION, model=agent.model,
        request={"messages": describe_messages(messages), "task": "frame_critic",
                 "generation_id": generation_id},
        # No json_schema: the default critic is the vision model, on production a subscription
        # one, and the Broker fails a schema answer it can not parse (2026-12-07: «did not
        # return JSON»); the verdict is read from the text, an unreadable one lets it go.
        call=lambda: deps.llm.chat(model=agent.model, messages=messages,
                                   max_tokens=agent.max_tokens, label="critic",
                                   key_tier=agent.key_tier),
        chat_id=chat_id, reply_run_id=reply_run_id, key_tier=agent.key_tier,
    )
    verdict = parse_frame_verdict(result.text, strict=bool(interior),
                                  check_light=bool(venue and lighting))
    if not verdict.ok and not verdict.reason:
        return FrameVerdict(ok=False, reason="без объяснения причины")
    return verdict
