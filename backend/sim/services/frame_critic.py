"""«Критик кадра» (`critic`, docs/persona-life.md «Критик кадра»): before her new picture is sent, a
vision model looks at it next to what he asked for, the task of the picture and the photos of
her room, and says whether it is what was asked, taken from where a person would take it, in her
own apartment. A failed check gives one more picture with the reason
(sim/services/generation.py); the second one goes either way, the verdicts stay in
`generation.scene["critic"]`.

The owner, 2026-12-06: a film «shot» from across the room, a laptop for «кадр с телека», no actors
for «кадр где актёры», «Последнее фото вообще не из моей квартиры»."""
from __future__ import annotations

import json
from collections.abc import Sequence

from pydantic import BaseModel, ValidationError

from sim.domain.agents import AgentConfig
from sim.domain.enums import LlmPurpose
from sim.ports import ChatMessage, ChatPart
from sim.services.deps import Deps
from sim.services.llm_log import describe_messages, logged_call
from sim.services.plan_check import extract_json

# A broken answer of the critic never holds a picture back: it is a check, not a gate.
UNREADABLE = "критик ответил неразборчиво"
FIX_LINE = "Fix this in the new picture: {reason}"


class FrameVerdict(BaseModel):
    ok: bool
    reason: str = ""


def critic_messages(prompt: str, *, asked: str, task: str, frame: tuple[bytes, str],
                    rooms: Sequence[tuple[bytes, str]], film: str = "") -> list[ChatMessage]:
    text = "\n\n".join([
        f"# Последнее сообщение собеседника\n{asked or '(нет)'}",
        f"# Задание кадра\n{task}",
        *([f"# Фильм, который персонаж сейчас смотрит\n{film}"] if film else []),
        f"# Изображения\n1 — кадр; эталоны комнаты: {len(rooms) or 'нет'}",
    ])
    parts = [ChatPart(text=text), ChatPart(data=frame[0], mime=frame[1])]
    parts += [ChatPart(data=data, mime=mime) for data, mime in rooms]
    return [ChatMessage(role="system", parts=[ChatPart(text=prompt)]),
            ChatMessage(role="user", parts=parts)]


def parse_frame_verdict(text: str) -> FrameVerdict:
    try:
        return FrameVerdict.model_validate(json.loads(extract_json(text)))
    except (json.JSONDecodeError, ValidationError):
        return FrameVerdict(ok=True, reason=UNREADABLE)


async def check_frame(deps: Deps, *, agent: AgentConfig, asked: str, task: str,
                      frame: tuple[bytes, str], rooms: Sequence[tuple[bytes, str]],
                      chat_id: int | None, reply_run_id: int | None,
                      generation_id: int, film: str = "") -> FrameVerdict | None:
    """None when the critic has no model (the owner turned it off) — the picture just goes."""
    if not agent.model:
        return None
    messages = critic_messages(agent.prompt, asked=asked, task=task, frame=frame, rooms=rooms,
                               film=film)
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
    verdict = parse_frame_verdict(result.text)
    if not verdict.ok and not verdict.reason:
        return FrameVerdict(ok=False, reason="без объяснения причины")
    return verdict
