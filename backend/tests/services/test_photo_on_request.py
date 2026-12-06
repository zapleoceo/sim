"""A direct request for a photo gets a photo (docs/reply.md, «Просьбы «пришли / покажи»»). The
owner, 2026-12-06: asked five times «пришли кадр с телека», СимДима answered «забей», «я уже
умываюсь» — the prompt rule did not help, so code sends a plan without a photo back once."""
from __future__ import annotations

import json
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sim.clock import FixedClock
from sim.db.models import Generation, LlmCall
from sim.domain.enums import LlmPurpose, RunStatus
from sim.domain.requests import asks_for_photo
from sim.services.capabilities import Capabilities
from sim.services.deps import Deps
from sim.services.plan_check import PHOTO_ASKED, PlanError, validated_plan
from sim.services.reply import ReplyService
from tests.services.conftest import Fakes
from tests.services.factories import add_message, all_rows, make_chat, ok_verdict

ALL = Capabilities(voice=True, photo=True, photo_generate=True, video=True, video_generate=True)
NO_PHOTO = Capabilities(voice=True, photo=False, photo_generate=False, video=False,
                        video_generate=False)
TEXT = json.dumps({"messages": [{"type": "text", "text": "ну жди) я спать"}]},
                  ensure_ascii=False)
VIEW = json.dumps({"messages": [{"type": "photo", "generate": {
    "prompt": "экран телевизора с размытой погоней в горах", "caption": "кадр с телека",
    "shot": "view"}}, {"type": "text", "text": "держи, угадывай)"}]}, ensure_ascii=False)


@pytest.mark.parametrize(("text", "asks"), [
    ("Пришли кадр с телека я угадаю", True), ("Та не, жду кадр", True),
    ("Не знаю, нужен кадр", True), ("скинь фотку?", True), ("покажи селфи", True),
    ("красивое фото", False), ("я скинул фото", False), ("как дела?", False),
])
def test_what_counts_as_asking_for_a_photo(text: str, asks: bool) -> None:
    assert asks_for_photo(text) is asks


def test_a_plan_without_a_photo_is_sent_back_once() -> None:
    with pytest.raises(PlanError) as exc:
        validated_plan(TEXT, catalog={}, caps=ALL, asked="[06.12 22:21] Дима: Та не, жду кадр")
    assert exc.value.errors == [PHOTO_ASKED]
    assert validated_plan(VIEW, catalog={}, caps=ALL, asked="жду кадр").messages
    assert validated_plan(TEXT, catalog={}, caps=NO_PHOTO, asked="жду кадр").messages
    assert validated_plan(TEXT, catalog={}, caps=ALL, asked="как дела?").messages


async def test_the_turn_sends_the_photo_he_asks_for(db: AsyncSession, deps: Deps, fakes: Fakes,
                                                    clock: FixedClock) -> None:
    chat = await make_chat(db)
    await add_message(db, chat, "Та не, жду кадр", at=clock.now() - timedelta(minutes=1))
    fakes.llm.script("reply-model", TEXT, VIEW)
    fakes.llm.script("guard-model", ok_verdict())

    result = await ReplyService(deps).run(chat.id)

    assert result.status == RunStatus.SENT
    repair = fakes.llm.calls_for("reply-model")[1]["messages"][-1].parts[0].text or ""
    assert PHOTO_ASKED in repair
    [generation] = await all_rows(db, select(Generation).where(Generation.chat_id == chat.id))
    assert generation.scene.get("shot_hint") == "view"


async def test_a_second_refusal_still_answers_him(db: AsyncSession, deps: Deps, fakes: Fakes,
                                                  clock: FixedClock) -> None:
    chat = await make_chat(db)
    await add_message(db, chat, "жду кадр", at=clock.now() - timedelta(minutes=1))
    fakes.llm.script("reply-model", TEXT, TEXT)
    fakes.llm.script("guard-model", ok_verdict())

    result = await ReplyService(deps).run(chat.id)

    assert result.status == RunStatus.SENT
    calls = await all_rows(db, select(LlmCall).where(LlmCall.purpose == LlmPurpose.REPLY))
    assert len(calls) == 2
