"""A request for a photo gets a photo (docs/reply.md, «Просьба прислать фото»). The owner,
2026-12-06: СимДима refused a TV frame eight times; a word list missed «всё ещё не хочешь кадр
прислать?» («Что за проверка по словарю?»). The guard — a model that reads his last message and
the answer every turn — blocks an answer without a photo; after a second refusal code sends the
photo of what she sees instead of a refusal."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sim.clock import FixedClock
from sim.db.models import Generation, Message
from sim.domain.agent_prompts import (
    GUARD_PROMPT,
    NOTE_ASKED_MARK,
    PHOTO_ASKED_MARK,
    VIDEO_ASKED_MARK,
)
from sim.domain.enums import Direction, MessageKind, RunStatus
from sim.domain.plan import PhotoAction, ReplyPlan, VideoAction, VideoNoteAction
from sim.services.capabilities import Capabilities
from sim.services.deps import Deps
from sim.services.reply import ASKED_PHOTO_CAPTION, ReplyService, asked_kind, asked_media_plan
from tests.services.conftest import Fakes
from tests.services.factories import (
    add_message,
    all_rows,
    block_verdict,
    make_chat,
)

REFUSAL = json.dumps({"messages": [{"type": "text", "text": "Та не, давай по подсказкам)"}]},
                     ensure_ascii=False)
ASKS = f"{PHOTO_ASKED_MARK}: пришли в этом ходе фото того, что видишь; отказы были ошибкой"
ALL = Capabilities(voice=True, photo=True, photo_generate=True, video=True, video_generate=True)


def test_the_guard_checks_any_wording_of_a_photo_request() -> None:
    assert "6. ПОСЛЕДНЕЕ сообщение собеседника просит прислать или показать фото" in GUARD_PROMPT
    assert "«всё ещё не хочешь прислать?»" in GUARD_PROMPT and PHOTO_ASKED_MARK in GUARD_PROMPT


def test_the_code_photo_is_what_he_asks_to_see() -> None:
    plan = asked_media_plan("[06.12 23:17] Дима: Все еще не хочешь кадр прислать?", PhotoAction,
                            ALL)
    assert plan is not None
    photo, text = plan.messages
    assert photo.generate.shot == "view"
    assert "(Все еще не хочешь кадр прислать?)" in photo.generate.prompt
    assert text.text == ASKED_PHOTO_CAPTION


async def test_after_a_second_refusal_the_photo_goes(db: AsyncSession, deps: Deps,
                                                     fakes: Fakes, clock: FixedClock,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    # The «phone» may drop a letter with dice seeded by the run id (test order): the caption
    # goes as written here.
    monkeypatch.setattr("sim.services.actions.text.humanize", lambda text, writing, rng: text)
    chat = await make_chat(db)
    await add_message(db, chat, "Все еще не хочешь кадр прислать?",
                      at=clock.now() - timedelta(minutes=1))
    fakes.llm.script("reply-model", REFUSAL, REFUSAL)
    fakes.llm.script("guard-model", block_verdict(ASKS), block_verdict(ASKS))

    result = await ReplyService(deps).run(chat.id)

    assert result.status == RunStatus.SENT
    second = fakes.llm.calls_for("reply-model")[1]["messages"][-1].parts[0].text or ""
    assert "отказы были ошибкой" in second
    [generation] = await all_rows(db, select(Generation).where(Generation.chat_id == chat.id))
    assert generation.scene.get("shot_hint") == "view"
    out = await all_rows(db, select(Message).where(Message.chat_id == chat.id,
                                                   Message.direction == Direction.OUT))
    # The phone may put a typo in it (sim/services/writing.py): the kind and the letters.
    [line] = out
    assert line.kind == MessageKind.TEXT and line.text == ASKED_PHOTO_CAPTION


async def test_another_block_still_holds_the_answer(db: AsyncSession, deps: Deps, fakes: Fakes,
                                                    clock: FixedClock) -> None:
    chat = await make_chat(db)
    await add_message(db, chat, "как дела?", at=clock.now() - timedelta(minutes=1))
    fakes.llm.script("reply-model", REFUSAL, REFUSAL)
    fakes.llm.script("guard-model", block_verdict("признался, что бот"),
                     block_verdict("признался, что бот"))

    result = await ReplyService(deps).run(chat.id)

    assert result.status != RunStatus.SENT
    assert await all_rows(db, select(Generation).where(Generation.chat_id == chat.id)) == []


def test_the_guard_has_no_rule_on_dodged_questions() -> None:
    """The owner (2026-12-06): the guard rules are the same core for every persona; no rule on
    «не помню» answers (its rule 7 is now «слова и действие», test_frame_critic.py)."""
    assert "НЕ УВИЛИВАЙ" not in GUARD_PROMPT and "не помню" not in GUARD_PROMPT


def test_the_kind_he_asks_for_counts() -> None:
    """2026-12-06: «скинь видео комнаты» got a photo and the guard said ok; a photo does not
    answer a request for a video or a video note."""
    assert "[фото] не засчитывается" in GUARD_PROMPT
    assert VIDEO_ASKED_MARK in GUARD_PROMPT and NOTE_ASKED_MARK in GUARD_PROMPT
    assert asked_kind(f"{VIDEO_ASKED_MARK}: пришли видео") is VideoAction
    assert asked_kind(f"{NOTE_ASKED_MARK}: пришли кружок") is VideoNoteAction
    assert asked_kind(f"{PHOTO_ASKED_MARK}: пришли фото") is PhotoAction
    assert asked_kind("признался, что бот") is None


def test_code_sends_the_kind_he_asked_for_or_a_photo() -> None:
    video = asked_media_plan("Дима: скинь видео комнаты", VideoAction, ALL)
    assert video is not None and isinstance(video.messages[0], VideoAction)
    assert video.messages[0].generate is not None and video.messages[0].generate.shot == "view"
    note = asked_media_plan("Дима: кружок?", VideoNoteAction, ALL)
    assert note is not None and isinstance(note.messages[0], VideoNoteAction)
    # Driving: no video note now; no new videos: a photo instead; nothing at all: no plan.
    driving = replace(ALL, camera_block="за рулём")
    assert isinstance(first(asked_media_plan("кружок?", VideoNoteAction, driving)), PhotoAction)
    no_video = replace(ALL, video_generate=False)
    assert isinstance(first(asked_media_plan("скинь видео", VideoAction, no_video)), PhotoAction)
    nothing = replace(no_video, photo_generate=False)
    assert asked_media_plan("скинь видео", VideoAction, nothing) is None


def first(plan: ReplyPlan | None) -> object:
    assert plan is not None
    return plan.messages[0]
