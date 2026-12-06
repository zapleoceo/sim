"""A request for a photo gets a photo (docs/reply.md, «Просьба прислать фото»). The owner,
2026-12-06: СимДима refused a TV frame eight times; a word list missed «всё ещё не хочешь кадр
прислать?» («Что за проверка по словарю?»). The guard — a model that reads his last message and
the answer every turn — blocks an answer without a photo; after a second refusal code sends the
photo of what she sees instead of a refusal."""
from __future__ import annotations

import json
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sim.clock import FixedClock
from sim.db.models import Generation, Message
from sim.domain.agent_prompts import CONCRETE_MARK, GUARD_PROMPT, PHOTO_ASKED_MARK
from sim.domain.enums import Direction, MessageKind, RunStatus
from sim.services.deps import Deps
from sim.services.reply import ASKED_PHOTO_CAPTION, ReplyService, asked_photo_plan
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


def test_the_guard_checks_any_wording_of_a_photo_request() -> None:
    assert "6. ПОСЛЕДНЕЕ сообщение собеседника просит прислать или показать фото" in GUARD_PROMPT
    assert "«всё ещё не хочешь прислать?»" in GUARD_PROMPT and PHOTO_ASKED_MARK in GUARD_PROMPT


def test_the_code_photo_is_what_he_asks_to_see() -> None:
    plan = asked_photo_plan("[06.12 23:17] Дима: Все еще не хочешь кадр прислать?")
    photo, text = plan.messages
    assert photo.generate.shot == "view"
    assert "(Все еще не хочешь кадр прислать?)" in photo.generate.prompt
    assert text.text == ASKED_PHOTO_CAPTION


async def test_after_a_second_refusal_the_photo_goes(db: AsyncSession, deps: Deps,
                                                     fakes: Fakes, clock: FixedClock) -> None:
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
    assert line.kind == MessageKind.TEXT and sorted(line.text) == sorted(ASKED_PHOTO_CAPTION)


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


async def test_a_dodged_question_is_sent_back_once_then_answered(
        db: AsyncSession, deps: Deps, fakes: Fakes, clock: FixedClock) -> None:
    """Rule 7 (2026-12-06: «название не запоминал» about the film he watches): the guard sends
    the dodge back once; a second vague answer still goes — silence would be worse."""
    chat = await make_chat(db)
    await add_message(db, chat, "какой фильм последний смотрел?",
                      at=clock.now() - timedelta(minutes=1))
    vague = json.dumps({"messages": [{"type": "text", "text": "название не запоминал)"}]},
                       ensure_ascii=False)
    dodge = f"{CONCRETE_MARK}: назови конкретное"
    fakes.llm.script("reply-model", vague, vague)
    fakes.llm.script("guard-model", block_verdict(dodge), block_verdict(dodge))

    result = await ReplyService(deps).run(chat.id)

    assert result.status == RunStatus.SENT
    assert "7. Собеседник прямо спрашивает о жизни персонажа" in GUARD_PROMPT
