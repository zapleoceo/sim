"""«Реакция» (docs/reply.md): her emoji on his last message, like a person taps one — only
where the messenger has reactions (Telegram, WhatsApp), at most one per turn, and it goes on his
message, it is not a message of its own."""
from __future__ import annotations

import json
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sim.clock import FixedClock
from sim.db.models import Message
from sim.domain.enums import ChannelKind, Direction, MessageKind
from sim.services.capabilities import capabilities_of
from sim.services.context.render import MEDIA_LABELS
from sim.services.deps import Deps
from sim.services.plan_check import PlanError, validated_plan
from sim.services.reply import ReplyService
from tests.services.conftest import Fakes
from tests.services.factories import add_message, all_rows, make_chat, make_persona, ok_verdict

TAP = {"type": "reaction", "emoji": "👍"}


def plan(*messages: dict) -> str:
    return json.dumps({"messages": list(messages)}, ensure_ascii=False)


async def test_only_where_the_messenger_has_them_and_one_per_turn(db: AsyncSession) -> None:
    persona = await make_persona(db)
    telegram = capabilities_of(persona, ChannelKind.TELEGRAM_USER)
    instagram = capabilities_of(persona, ChannelKind.INSTAGRAM)
    assert telegram.reaction and capabilities_of(persona, ChannelKind.WHATSAPP).reaction
    assert not instagram.reaction

    assert validated_plan(plan(TAP), catalog={}, caps=telegram).messages[0].emoji == "👍"
    with pytest.raises(PlanError, match="реакций в этом мессенджере нет"):
        validated_plan(plan(TAP), catalog={}, caps=instagram)
    with pytest.raises(PlanError, match="не больше одной реакции"):
        validated_plan(plan(TAP, {"type": "reaction", "emoji": "🔥"}), catalog={}, caps=telegram)
    with pytest.raises(PlanError):
        validated_plan(plan({"type": "reaction", "emoji": "🍌"}), catalog={}, caps=telegram)
    assert MEDIA_LABELS[MessageKind.REACTION] == "реакция"


async def test_the_reaction_goes_on_his_last_message(db: AsyncSession, deps: Deps,
                                                     fakes: Fakes, clock: FixedClock,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    # The «phone» types with a randomness seeded by the run id, which depends on the order of
    # tests: here only the reaction matters, so the text goes as written.
    monkeypatch.setattr("sim.services.actions.text.humanize", lambda text, writing, rng: text)
    chat = await make_chat(db)
    old, _ = await add_message(db, chat, "привет", at=clock.now() - timedelta(minutes=5))
    last, _ = await add_message(db, chat, "смотри какой закат!",
                                at=clock.now() - timedelta(minutes=1))
    old.external_id, last.external_id = "100", "101"
    await db.flush()
    fakes.llm.script("reply-model", plan({"type": "text", "text": "красота)"}, TAP))
    fakes.llm.script("guard-model", ok_verdict())

    await ReplyService(deps).run(chat.id)

    sent = await all_rows(db, select(Message).where(Message.chat_id == chat.id,
                                                    Message.direction == Direction.OUT)
                          .order_by(Message.id))
    assert [(m.kind, m.text) for m in sent] == [(MessageKind.TEXT, "красота)"),
                                                (MessageKind.REACTION, "👍")]
    assert sent[1].reply_to_external_id == "101"
