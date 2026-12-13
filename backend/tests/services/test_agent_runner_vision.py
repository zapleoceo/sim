"""Stage 3 (docs/agents-catalog.md): «Зрение» through `AgentRunner` sends the same request (free
text, no JSON schema; the files logged by size, the media id) and returns the same text as
before the move. `old_look` is the body of `Understanding._look` as it was; `logged_call` is a
stand-in. No database, no Broker. The strategies around it are pinned by
test_understanding.py."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest

from sim.domain.agent_prompts import VISION_PDF, VISION_PHOTO
from sim.domain.agents import AgentConfig, KeyTier
from sim.domain.enums import LlmPurpose, MediaKind, MessageKind
from sim.ports import ChatMessage, ChatPart, PortError
from sim.services import agent_runner
from sim.services.llm_log import describe_messages
from sim.services.understanding import Attachment, Understanding, UnderstandingError
from tests.fakes.ai import FakeLlm

MEDIA = [(b"\xff\xd8client", "image/jpeg"), (b"\x89PNGself", "image/png")]


def attachment(model: str) -> Attachment:
    vision = AgentConfig(model=model, key_tier=KeyTier.PAID,
                         prompt="[Фото]\nОпиши фото.\n\n[PDF]\nПерескажи.", max_tokens=800)
    hearing = AgentConfig(model="stt", key_tier=KeyTier.AUTO, prompt="", max_tokens=0)
    return Attachment(media_id=3, chat_id=5, message_id=8, message_kind=MessageKind.PHOTO,
                      kind=MediaKind.PHOTO, mime="image/jpeg", file_name="", data=MEDIA[0][0],
                      vision=vision, hearing=hearing)


class Journal:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    async def __call__(self, sessions: Any, *, call: Callable[[], Awaitable[Any]],
                       **kwargs: Any) -> Any:
        # `reply_run_id=None` is the default of `logged_call`: the old path left it out.
        self.rows.append({"reply_run_id": None, **kwargs})
        return await call()


async def old_look(llm: FakeLlm, journal: Journal, att: Attachment, section: str,
                   purpose: LlmPurpose, note: str) -> str:
    vision = att.vision
    if not vision.model:
        raise UnderstandingError("не выбрана модель распознавания")
    prompt = att.prompt(section) + (f"\n\n{note}" if note else "")
    messages = [ChatMessage(role="user", parts=[
        ChatPart(text=prompt), *(ChatPart(data=data, mime=mime) for data, mime in MEDIA)])]
    result = await journal(
        None, purpose=purpose, model=vision.model,
        request={"messages": describe_messages(messages), "media_id": att.media_id},
        call=lambda: llm.chat(model=vision.model, messages=messages,
                              max_tokens=vision.max_tokens, label="understand",
                              key_tier=vision.key_tier),
        chat_id=att.chat_id, key_tier=vision.key_tier)
    return result.text


async def outcome(work: Awaitable[str]) -> tuple[str, str, bool]:
    try:
        return "ok", await work, False
    except PortError as exc:
        return "PortError", str(exc), exc.retryable
    except UnderstandingError as exc:
        return "UnderstandingError", str(exc), False


async def both(monkeypatch: pytest.MonkeyPatch, model: str, answer: str | Exception,
               section: str, purpose: LlmPurpose, note: str) -> tuple[FakeLlm, Journal]:
    old_llm, old_journal = FakeLlm().always("vision-model", answer), Journal()
    new_llm, new_journal = FakeLlm().always("vision-model", answer), Journal()
    monkeypatch.setattr(agent_runner, "logged_call", new_journal)
    deps: Any = SimpleNamespace(llm=new_llm, sessions=None)
    att = attachment(model)

    expected = await outcome(old_look(old_llm, old_journal, att, section, purpose, note))
    got = await outcome(Understanding(deps)._look(att, section, MEDIA, purpose=purpose,
                                                  note=note))

    assert got == expected
    assert new_llm.calls == old_llm.calls
    assert new_journal.rows == old_journal.rows
    return new_llm, new_journal


@pytest.mark.parametrize(
    ("section", "purpose", "note"),
    [(VISION_PHOTO, LlmPurpose.VISION, ""),
     (VISION_PHOTO, LlmPurpose.VISION, "Это она или нет."),
     (VISION_PDF, LlmPurpose.DOCUMENT, "")],
    ids=["photo", "photo-with-note", "pdf"])
@pytest.mark.parametrize(
    "answer",
    ["Кот на окне.\n", "", PortError("broker down", retryable=True),
     PortError("no video", retryable=False)],
    ids=["text", "empty", "retryable", "refused"])
async def test_vision_through_the_runner_matches_the_old_path(
        monkeypatch: pytest.MonkeyPatch, answer: str | Exception, section: str,
        purpose: LlmPurpose, note: str) -> None:
    llm, _ = await both(monkeypatch, "vision-model", answer, section, purpose, note)

    assert llm.calls[0]["json_schema"] is None      # free text, as before
    assert llm.calls[0]["label"] == "understand"


async def test_vision_without_a_model_still_calls_nothing(
        monkeypatch: pytest.MonkeyPatch) -> None:
    llm, journal = await both(monkeypatch, "", "unused", VISION_PHOTO, LlmPurpose.VISION, "")

    assert llm.calls == [] and journal.rows == []
