"""Her next touch against the database (sim/services/follow_up.py, docs/follow-up.md): a
decision replaces the previous one and plans her message, the limit of touches without an
answer, the first review of chats nobody planned, what the reply model sees about leading the
client, and a reply turn whose plan carries `next`."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sim.clock import FixedClock
from sim.db.models import Channel, Chat, Client, Persona, PlannedContact, ReplyRun
from sim.domain.enums import (
    ChannelKind,
    ChannelStatus,
    ContactKind,
    ContactSource,
    ContactStatus,
    Direction,
    EventKind,
    RunStatus,
)
from sim.domain.follow_up import (
    BY_MANAGER,
    BY_SYSTEM,
    MAX_UNANSWERED,
    REVIEW_TOPIC,
    FollowUp,
    follow_up_of,
)
from sim.domain.plan import NextSpec
from sim.services.deps import Deps
from sim.services.follow_up import (
    NO_LINK,
    NOT_WRITING,
    REPLACED,
    apply_next,
    contact_cancelled,
    lead_block,
    plan_line,
    plan_reviews,
    unanswered_touches,
)
from sim.services.reply import ReplyService
from tests.services.conftest import Fakes
from tests.services.factories import (
    add_event,
    add_message,
    all_rows,
    make_chat,
    make_persona,
    ok_verdict,
)


def first(low: float, high: float) -> float:
    return low


def write(hours: float = 5, topic: str = "спросить про отпуск") -> NextSpec:
    return NextSpec(write=True, in_hours=hours, topic=topic, why="обещал рассказать")


async def contacts_of(db: AsyncSession, chat: Chat) -> list[PlannedContact]:
    return await all_rows(db, select(PlannedContact).where(PlannedContact.chat_id == chat.id)
                          .order_by(PlannedContact.id))


async def touch(db: AsyncSession, chat: Chat, clock: FixedClock, *, wrote: bool = True) -> None:
    """Her own touch: the `initiative` event and the turn it started; `wrote` — the turn sent
    something (else she looked and stayed silent)."""
    event = await add_event(db, chat, EventKind.INITIATIVE, at=clock.now(),
                            data={"contact_id": None, "kind": "message", "topic": "как дела",
                                  "source": "persona"})
    run = ReplyRun(chat_id=chat.id, trigger_event_id=event.id, status=RunStatus.SENT)
    db.add(run)
    await db.flush()
    if wrote:
        message, _ = await add_message(db, chat, "как дела?", at=clock.now(),
                                       direction=Direction.OUT)
        message.reply_run_id = run.id
        await db.flush()


async def test_a_decision_plans_her_message_and_replaces_the_previous(
        db: AsyncSession, clock: FixedClock) -> None:
    chat = await make_chat(db)
    now = clock.now()                               # 20:30 in Kyiv

    first_plan = await apply_next(db, chat, write(5), persona_tz="Europe/Kyiv", now=now,
                                  pick=first)
    # 20:30 + 5 h = 01:30, her night: tomorrow 09:00.
    assert first_plan.due_at is not None and first_plan.due_at.hour == 9
    [planned] = await contacts_of(db, chat)
    assert (planned.kind, planned.source, planned.status, planned.topic, planned.created_by) == (
        ContactKind.MESSAGE, ContactSource.PERSONA, ContactStatus.PLANNED,
        "спросить про отпуск", "persona")
    assert follow_up_of(chat.follow_up) == first_plan
    assert first_plan.contact_id == planned.id

    again = await apply_next(db, chat, NextSpec(write=False, why="попросил не писать"),
                             persona_tz="Europe/Kyiv", now=now)
    old, = await contacts_of(db, chat)
    assert (old.status, old.result) == (ContactStatus.CANCELLED, REPLACED)
    assert (again.write, again.why, again.contact_id) == (False, "попросил не писать", None)
    assert follow_up_of(chat.follow_up) == again


async def test_the_managers_contact_is_left_alone(db: AsyncSession, clock: FixedClock) -> None:
    chat = await make_chat(db)
    manager = PlannedContact(chat_id=chat.id, kind=ContactKind.MESSAGE,
                             source=ContactSource.MANAGER, status=ContactStatus.PLANNED,
                             topic="поздравить", due_at=clock.now() + timedelta(days=1),
                             created_by="operator:1", result="")
    db.add(manager)
    await db.flush()
    await apply_next(db, chat, write(), persona_tz="Europe/Kyiv", now=clock.now(), pick=first)
    statuses = [(c.source, c.status) for c in await contacts_of(db, chat)]
    assert statuses == [(ContactSource.MANAGER, ContactStatus.PLANNED),
                        (ContactSource.PERSONA, ContactStatus.PLANNED)]


async def test_touches_without_an_answer_are_counted_and_limited(
        db: AsyncSession, clock: FixedClock) -> None:
    chat = await make_chat(db)
    await touch(db, chat, clock)                    # before his message: not counted
    await add_message(db, chat, "привет", at=clock.now())
    assert await unanswered_touches(db, chat.id) == 0
    await touch(db, chat, clock, wrote=False)       # she looked and stayed silent: not one
    await touch(db, chat, clock, wrote=False)
    assert await unanswered_touches(db, chat.id) == 0
    for _ in range(MAX_UNANSWERED):
        await touch(db, chat, clock)
    assert await unanswered_touches(db, chat.id) == MAX_UNANSWERED

    decision = await apply_next(db, chat, write(), persona_tz="Europe/Kyiv", now=clock.now())

    assert not decision.write and await contacts_of(db, chat) == []
    assert f"{MAX_UNANSWERED} раз подряд" in decision.why


async def test_a_chat_nobody_planned_gets_a_first_review(db: AsyncSession,
                                                         clock: FixedClock) -> None:
    marina = await make_persona(db)
    talked = await make_chat(db, marina)
    talked.last_message_at = clock.now() - timedelta(days=3)
    silent = await make_chat(db, marina, name="Оля")             # never said anything
    off = await make_chat(db, marina, name="Петя", client_ai=False)
    off.last_message_at = clock.now()
    decided = await make_chat(db, marina, name="Аня")
    decided.last_message_at = clock.now()
    await apply_next(db, decided, NextSpec(write=False, why="не нужно"),
                     persona_tz="Europe/Kyiv", now=clock.now())
    await db.flush()

    assert await plan_reviews(db, clock.now(), pick=first) == 1

    [review] = await contacts_of(db, talked)
    assert (review.topic, review.source, review.status) == (
        REVIEW_TOPIC, ContactSource.PERSONA, ContactStatus.PLANNED)
    follow = follow_up_of(talked.follow_up)
    assert follow is not None and follow.by == BY_SYSTEM and follow.contact_id == review.id
    for chat in (silent, off, decided):
        assert await contacts_of(db, chat) == []
    assert await plan_reviews(db, clock.now(), pick=first) == 0     # planned once


async def test_what_she_sees_about_leading_him(db: AsyncSession, clock: FixedClock) -> None:
    chat = await make_chat(db)
    client = await db.get(Client, chat.client_id)
    persona_id = chat.persona_id
    assert client is not None
    channel = await db.get(Channel, chat.channel_id)
    assert channel is not None
    channel.account_label = "@SvetloMarina"
    db.add(Channel(persona_id=persona_id, kind=ChannelKind.WHATSAPP, title="WA",
                   status=ChannelStatus.CONNECTED, account_id="+84582187229",
                   account_label="+84582187229"))
    await db.flush()
    persona = await db.get(Persona, persona_id)
    assert persona is not None

    block = await lead_block(db, chat, client, persona, clock.now())
    assert NO_LINK in block
    assert "Telegram — https://t.me/SvetloMarina" in block
    assert "WhatsApp — https://wa.me/84582187229" in block
    assert "ещё не решено, когда ты напишешь ему" in block

    client.registration_link = "https://rcipm.com/r/dima"
    await apply_next(db, chat, write(26), persona_tz="Europe/Kyiv", now=clock.now(), pick=first)
    await touch(db, chat, clock)
    block = await lead_block(db, chat, client, persona, clock.now())
    assert "https://rcipm.com/r/dima" in block and NO_LINK not in block
    assert "напишешь ему по своей инициативе" in block and "«спросить про отпуск»" in block
    assert "Твоих сообщений ему по своей инициативе подряд без ответа: 1." in block


async def test_a_reply_turn_with_next_plans_her_touch(db: AsyncSession, deps: Deps,
                                                      fakes: Fakes, clock: FixedClock) -> None:
    chat = await make_chat(db, await make_persona(db))
    await add_message(db, chat, "завтра собеседование", at=clock.now() - timedelta(minutes=1))
    plan: dict[str, Any] = {
        "messages": [{"type": "text", "text": "удачи! расскажешь?"}],
        "next": {"write": True, "in_hours": 20, "topic": "как прошло собеседование",
                 "why": "обещал рассказать"}}
    fakes.llm.script("reply-model", json.dumps(plan, ensure_ascii=False))
    fakes.llm.script("guard-model", ok_verdict())

    assert (await ReplyService(deps).run(chat.id)).status == RunStatus.SENT

    [planned] = await all_rows(db, select(PlannedContact).where(
        PlannedContact.chat_id == chat.id))
    assert (planned.topic, planned.source) == ("как прошло собеседование",
                                               ContactSource.PERSONA)
    stored = (await db.scalars(select(Chat.follow_up).where(Chat.id == chat.id))).one()
    follow = follow_up_of(stored)
    assert follow is not None and follow.write and follow.why == "обещал рассказать"
    prompt = fakes.llm.calls_for("reply-model")[0]["messages"]
    text = "\n".join(part.text or "" for message in prompt for part in message.parts)
    assert "# Как ты ведёшь этого человека" in text and "## next" in text


async def test_a_reply_without_next_keeps_the_previous_decision(
        db: AsyncSession, deps: Deps, fakes: Fakes, clock: FixedClock) -> None:
    chat = await make_chat(db, await make_persona(db))
    previous = await apply_next(db, chat, write(30), persona_tz="Europe/Kyiv", now=clock.now(),
                                pick=first)
    await add_message(db, chat, "ок", at=clock.now() - timedelta(minutes=1))
    await add_message(db, chat, "до связи", at=clock.now() - timedelta(seconds=30),
                      direction=Direction.IN)
    fakes.llm.script("reply-model", json.dumps({"messages": []}))
    fakes.llm.script("guard-model", ok_verdict())      # «до связи»: silence is checked, it may go

    assert (await ReplyService(deps).run(chat.id)).status == RunStatus.SENT

    stored = (await db.scalars(select(Chat.follow_up).where(Chat.id == chat.id))).one()
    assert follow_up_of(stored) == previous


async def test_the_team_cancels_her_touch(db: AsyncSession, clock: FixedClock) -> None:
    chat = await make_chat(db)
    planned = await apply_next(db, chat, write(), persona_tz="Europe/Kyiv", now=clock.now(),
                               pick=first)
    [contact] = await contacts_of(db, chat)
    other = PlannedContact(chat_id=chat.id, kind=ContactKind.MESSAGE,
                           source=ContactSource.MANAGER, status=ContactStatus.CANCELLED,
                           topic="другое", due_at=clock.now(), created_by="operator:1",
                           result="")
    db.add(other)
    await db.flush()

    await contact_cancelled(db, other, clock.now())             # not her planned one
    assert follow_up_of(chat.follow_up) == planned
    await contact_cancelled(db, contact, clock.now())
    follow = follow_up_of(chat.follow_up)
    assert follow is not None and not follow.write and follow.by == BY_MANAGER


def test_her_past_reason_not_to_write_never_steers_the_next_answer() -> None:
    """2026-12-06: «пока не пишешь ему (Настаивает на кадре, пока не сменит тему)» kept the
    persona refusing a photo he asked for again; the reason is for the team only."""
    now = datetime(2026, 12, 6, 12, tzinfo=UTC)
    line = plan_line(FollowUp(write=False, why="Настаивает на кадре, пока не сменит тему",
                              decided_at=now), now, "Europe/Kyiv")
    assert line == NOT_WRITING and "кадре" not in line
