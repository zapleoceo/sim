"""ContextBuilder remains the public entry point for memory, replies and calls."""
from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from sim.clock import FixedClock
from sim.config import Settings
from sim.services.context import builder, call_context, knowledge, reply_context
from sim.services.context.budget import estimate_tokens
from sim.services.context.instructions import CALL_OUT_ANY
from tests.services.factories import add_message, make_chat, make_media, make_sticker
from tests.services.test_call_facts import configured, dima_with_facts
from tests.services.test_context_builder import user_text


def test_existing_consumers_share_the_same_types_and_timeline() -> None:
    assert builder.CallContext is call_context.CallContext
    assert builder.call_system is call_context.call_system
    assert builder.talk_topic is call_context.talk_topic
    assert builder.CALL_CONTEXT_MAX_CHARS == call_context.CALL_CONTEXT_MAX_CHARS
    assert builder.CALL_CONTEXT_TOKENS == call_context.CALL_CONTEXT_TOKENS
    assert builder.ChatNotFound is knowledge.ChatNotFound
    assert builder.Knowledge is knowledge.Knowledge
    assert builder.load_events is knowledge.load_events
    assert builder.speakers_of is knowledge.speakers_of
    assert builder.timeline_lines is knowledge.timeline_lines
    assert builder.window_start is knowledge.window_start
    assert builder.ReplyFrame is reply_context.ReplyFrame
    assert builder.ReplyContext is reply_context.ReplyContext
    assert builder.chat_stickers is reply_context.chat_stickers
    assert builder.stickers_block is reply_context.stickers_block
    assert builder.style_block is reply_context.style_block
    assert builder.writing_mode is knowledge.writing_mode


async def test_memory_and_reply_budget_the_same_frame(
    db: AsyncSession, clock: FixedClock, settings: Settings,
) -> None:
    chat = await make_chat(db)
    media = await make_media(db, chat.persona_id, caption="летний вечер")
    sticker = await make_sticker(db, chat)
    for n in range(8):
        await add_message(db, chat, f"строка {n}", at=clock.now())
    loader = knowledge.KnowledgeLoader(clock, settings)
    raw = await loader.knowledge(db, chat.id)
    frame = await reply_context.build_reply_frame(loader, db, chat.id)
    reserved = estimate_tokens(frame.system + frame.catalog + frame.stickers)
    assert frame.knowledge.timeline_budget == raw.timeline_budget - reserved

    facade = builder.ContextBuilder(clock, settings)
    expected = await facade.for_reply(db, chat.id)
    db.expunge_all()
    # Everything needed by the renderer must be available after the session lets the rows go.
    reply = reply_context.render_reply(frame)
    assert reply == expected
    assert reply.catalog == {media.id: media.kind} and reply.stickers == {sticker.id}
    assert user_text(reply).startswith(reply.stable_prefix)
    assert reply.client_lines == [line.text for line in raw.lines[-6:]]
    assert reply.last_event_id == raw.all_lines[-1].event_id
    assert reply.snapshot["event_ids"] == reply.event_ids


async def test_source_scope_is_applied_before_rendering_each_chat(
    db: AsyncSession, clock: FixedClock, settings: Settings,
) -> None:
    _, dima, stranger, owner, _ = await dima_with_facts(db)
    loader = knowledge.KnowledgeLoader(clock, configured(settings, dima.id))
    private = await reply_context.build_reply_frame(loader, db, owner.id)
    other = await reply_context.build_reply_frame(loader, db, stranger.id)
    assert private.own and not other.own
    evidence = reply_context.render_reply(private).self_known
    assert evidence and "Дюну" in evidence and "Джентльмены" in evidence
    assert "кофе без сахара" in other.knowledge.life.canon
    assert "Дюну" not in other.knowledge.life.canon
    assert "Джентльмены" not in other.knowledge.life.films
    assert reply_context.render_reply(other).self_known is None


async def test_missing_chat_raises_the_same_error(
    db: AsyncSession, clock: FixedClock, settings: Settings,
) -> None:
    facade = builder.ContextBuilder(clock, settings)
    for build in (facade.knowledge, facade.reply_frame, facade.for_reply, facade.for_call):
        with pytest.raises(builder.ChatNotFound, match="chat -1 not found"):
            await build(db, -1)


async def test_blank_outgoing_topic_is_still_an_outgoing_call(
    db: AsyncSession, clock: FixedClock, settings: Settings,
) -> None:
    chat = await make_chat(db)
    loader = knowledge.KnowledgeLoader(clock, settings)
    facade = builder.ContextBuilder(clock, settings)
    incoming = await facade.for_call(db, chat.id)
    outgoing = await facade.for_call(db, chat.id, outgoing_topic="   ")
    assert incoming.greeting and CALL_OUT_ANY not in incoming.system
    assert not outgoing.greeting and CALL_OUT_ANY in outgoing.system
    assert outgoing == await call_context.build_call_context(loader, db, chat.id, outgoing_topic="")


@pytest.mark.parametrize("owner", [False, True])
async def test_outgoing_call_applies_the_same_memory_scope_as_the_reply(
    db: AsyncSession, clock: FixedClock, settings: Settings, owner: bool,
) -> None:
    _, dima, stranger, own_chat, _ = await dima_with_facts(db)
    chat = own_chat if owner else stranger
    await add_message(db, chat, "обсудим кино?", at=clock.now())
    loader = knowledge.KnowledgeLoader(clock, configured(settings, dima.id))
    ctx = await call_context.build_call_context(loader, db, chat.id, outgoing_topic="фильм")
    assert "кофе без сахара" in ctx.system
    assert ("Дюну" in ctx.system) is owner
    assert ("Джентльмены" in ctx.system) is owner
    if owner:
        assert ctx.facts is not None and ctx.facts.persona_id == dima.id
        assert "обсудим кино?" in ctx.facts.query
    else:
        assert ctx.facts is None
