from __future__ import annotations

import random
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from sim.call_scope import current_scope
from sim.clock import FixedClock
from sim.db.models import (
    Chat,
    ChatEvent,
    Client,
    Generation,
    LlmCall,
    MediaAsset,
    Message,
    Persona,
    ReplyRun,
)
from sim.db.session import transaction
from sim.domain.agent_prompts import SILENT_MARK
from sim.domain.enums import (
    Author,
    Direction,
    EventKind,
    LlmPurpose,
    MediaKind,
    MediaSource,
    MessageKind,
    MessageStatus,
    RunStatus,
    UnderstandingStatus,
)
from sim.domain.plan import reply_plan_schema
from sim.events import append_event
from sim.ports import PortError
from sim.services.deps import Deps
from sim.services.guard import SILENCE_LINE
from sim.services.reply import ReplyService, turn_scope_name
from tests.services.conftest import Fakes
from tests.services.factories import (
    add_message,
    all_rows,
    block_verdict,
    fresh,
    make_chat,
    make_media,
    make_persona,
    make_sticker,
    ok_verdict,
    olya_chat,
    plan_json,
)

TEXT = {"type": "text", "text": "привет!"}


class SteadyHand(random.Random):
    """A «phone» that never makes a typo nor lower-cases the first letter."""

    def random(self) -> float:
        return 0.999


@pytest.fixture(autouse=True)
def steady_hand(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests compare her exact words. Her «phone» is seeded by the run id
    (sim/services/writing.py `message_rng`), and other modules' turns move the id sequence, so a
    typo would come and go with the test order; typing itself is tested in test_writing.py."""
    monkeypatch.setattr("sim.services.actions.text.message_rng",
                        lambda reply_run_id, index: SteadyHand())


async def setup_chat(db: AsyncSession, clock: FixedClock, *, ago_s: float = 60,
                     **persona: Any) -> Chat:
    chat = await make_chat(db, await make_persona(db, **persona))
    await add_message(db, chat, "привет, как дела?", at=clock.now() - timedelta(seconds=ago_s))
    return chat


async def outgoing(db: AsyncSession, chat: Chat) -> list[Message]:
    return await all_rows(db, select(Message).where(Message.chat_id == chat.id,
                                                    Message.direction == Direction.OUT)
                          .order_by(Message.id))


async def events_of(db: AsyncSession, chat: Chat) -> list[EventKind]:
    rows = await all_rows(db, select(ChatEvent).where(ChatEvent.chat_id == chat.id)
                          .order_by(ChatEvent.id))
    return [row.kind for row in rows]


async def runs(db: AsyncSession, chat: Chat) -> list[ReplyRun]:
    return await all_rows(db, select(ReplyRun).where(ReplyRun.chat_id == chat.id))


async def test_text_reply_passes_the_guard_and_is_queued(db: AsyncSession, deps: Deps,
                                                         fakes: Fakes, clock: FixedClock) -> None:
    chat = await setup_chat(db, clock)
    fakes.llm.script("reply-model", plan_json(TEXT)).script("guard-model", ok_verdict())

    result = await ReplyService(deps).run(chat.id)

    assert result.status == RunStatus.SENT
    run = (await runs(db, chat))[0]
    assert run.status == RunStatus.SENT and run.attempts == 1
    assert run.guard_verdicts == [{"ok": True, "reason": "", "attempt": 1}]
    assert run.plan["messages"][0]["text"] == "привет!"
    assert run.context["timeline"][-1].endswith("Дима: привет, как дела?")
    sent = await outgoing(db, chat)
    assert [(m.text, m.kind, m.status, m.author) for m in sent] == [
        ("привет!", MessageKind.TEXT, MessageStatus.PENDING, Author.PERSONA)]
    assert fakes.tasks.of("send") == [("send", sent[0].id, chat.id)]
    calls = await all_rows(db, select(LlmCall).where(LlmCall.reply_run_id == run.id)
                           .order_by(LlmCall.id))
    assert [c.purpose for c in calls] == [LlmPurpose.REPLY, LlmPurpose.GUARD]
    # Both agents of the answer run on paid keys by default; the tier is in the journal.
    assert [c.request["key_tier"] for c in calls] == ["paid", "paid"]
    first = fakes.llm.calls_for("reply-model")[0]
    assert (first["key_tier"], first["max_tokens"]) == ("paid", 4096)
    assert fakes.llm.calls_for("guard-model")[0]["max_tokens"] == 400
    assert "Ты Марина" in (first["messages"][0].parts[0].text or "")
    assert first["json_schema"] == reply_plan_schema()
    assert "Твой ход" in (first["messages"][1].parts[0].text or "")


async def test_guard_block_then_retry_ok(db: AsyncSession, deps: Deps, fakes: Fakes,
                                         clock: FixedClock) -> None:
    chat = await setup_chat(db, clock)
    fakes.llm.script("reply-model", plan_json({"type": "text", "text": "я бот"}),
                     plan_json({"type": "text", "text": "я Марина"}))
    fakes.llm.script("guard-model", block_verdict("признаётся, что бот"), ok_verdict())

    result = await ReplyService(deps).run(chat.id)

    assert result.status == RunStatus.SENT
    assert [m.text for m in await outgoing(db, chat)] == ["я Марина"]
    second = fakes.llm.calls_for("reply-model")[1]["messages"]
    assert "признаётся, что бот" in (second[-1].parts[0].text or "")
    assert second[-2].role == "assistant"
    run = (await runs(db, chat))[0]
    assert run.attempts == 2 and [v["ok"] for v in run.guard_verdicts] == [False, True]
    assert (await events_of(db, chat)).count(EventKind.GUARD_BLOCKED) == 1
    assert not (await fresh(db, chat)).needs_operator


async def test_turn_calls_share_one_sequential_scope(db: AsyncSession, deps: Deps,
                                                     fakes: Fakes, clock: FixedClock) -> None:
    """The model and guard calls of a turn are keyed by position (docs/broker.md §2b), so a
    retried turn re-attaches to the Broker jobs of its first attempt."""
    chat = await make_chat(db, await make_persona(db))
    message, _ = await add_message(db, chat, "привет", at=clock.now() - timedelta(seconds=60))
    seen: list[tuple[str, bool]] = []

    def answering(text: str) -> Callable[[dict[str, Any]], str]:
        def answer(record: dict[str, Any]) -> str:
            scope = current_scope()
            assert scope is not None
            seen.append((scope.name, scope.sequential))
            return text
        return answer

    fakes.llm.script("reply-model", answering(plan_json(TEXT)))
    fakes.llm.script("guard-model", answering(ok_verdict()))

    assert (await ReplyService(deps).run(chat.id)).status == RunStatus.SENT
    assert seen == [(turn_scope_name(chat.id, message.id), True)] * 2
    assert turn_scope_name(chat.id, message.id) == f"reply-{chat.id}-{message.id}"
    assert current_scope() is None


async def test_second_block_needs_an_operator(db: AsyncSession, deps: Deps, fakes: Fakes,
                                              clock: FixedClock) -> None:
    chat = await setup_chat(db, clock)
    fakes.llm.always("reply-model", plan_json(TEXT))
    fakes.llm.script("guard-model", block_verdict("не тот язык"), block_verdict("опять"))

    result = await ReplyService(deps).run(chat.id)

    assert result.status == RunStatus.BLOCKED
    assert await outgoing(db, chat) == []
    assert fakes.tasks.of("send") == []
    assert (await fresh(db, chat)).needs_operator
    kinds = await events_of(db, chat)
    assert kinds.count(EventKind.GUARD_BLOCKED) == 2 and EventKind.OPERATOR_NEEDED in kinds
    run = (await runs(db, chat))[0]
    assert run.status == RunStatus.BLOCKED and "опять" in (run.error or "")
    # While the chat waits for an operator the persona stays silent.
    assert (await ReplyService(deps).run(chat.id)).reason == "waiting for an operator"


async def test_invalid_json_is_repaired_once(db: AsyncSession, deps: Deps, fakes: Fakes,
                                             clock: FixedClock) -> None:
    chat = await setup_chat(db, clock)
    fakes.llm.script("reply-model", "привет, я не JSON", plan_json(TEXT))
    fakes.llm.always("guard-model", ok_verdict())

    assert (await ReplyService(deps).run(chat.id)).status == RunStatus.SENT
    repair = fakes.llm.calls_for("reply-model")[1]["messages"]
    assert "Ответ не подошёл" in (repair[-1].parts[0].text or "")


async def test_plan_still_invalid_after_repair_fails_the_run(db: AsyncSession, deps: Deps,
                                                             fakes: Fakes,
                                                             clock: FixedClock) -> None:
    chat = await setup_chat(db, clock)
    fakes.llm.script("reply-model", "не JSON", plan_json({"type": "photo", "media_id": 999}))

    result = await ReplyService(deps).run(chat.id)

    assert result.status == RunStatus.FAILED
    run = (await runs(db, chat))[0]
    assert run.status == RunStatus.FAILED and "media_id 999" in (run.error or "")
    assert await outgoing(db, chat) == []


@pytest.mark.parametrize("switch", ["persona", "client", "chat"])
async def test_ai_off_anywhere_skips_without_a_run(db: AsyncSession, deps: Deps, fakes: Fakes,
                                                   clock: FixedClock, switch: str) -> None:
    chat = await setup_chat(db, clock)
    if switch == "persona":
        persona = await db.get(Persona, chat.persona_id)
        assert persona is not None
        persona.ai_enabled = False
    elif switch == "client":
        client = await db.get(Client, chat.client_id)
        assert client is not None
        client.ai_enabled = False
    else:
        chat.ai_enabled = False
    await db.flush()

    result = await ReplyService(deps).run(chat.id)

    assert result.status is None and result.reason == "AI is off"
    assert await runs(db, chat) == []
    assert fakes.llm.calls == []


async def test_nothing_to_answer_after_an_outgoing_message(db: AsyncSession, deps: Deps,
                                                           clock: FixedClock) -> None:
    chat = await setup_chat(db, clock)
    await add_message(db, chat, "я тут", at=clock.now(), direction=Direction.OUT,
                      author=Author.OPERATOR)
    result = await ReplyService(deps).run(chat.id)
    assert result.status is None and result.reason == "nothing to answer"


async def test_waits_for_a_burst_of_messages(db: AsyncSession, deps: Deps, fakes: Fakes,
                                             clock: FixedClock) -> None:
    chat = await setup_chat(db, clock, ago_s=2)
    result = await ReplyService(deps).run(chat.id)
    assert result.status is None and result.requeue_s == pytest.approx(6.0)
    assert fakes.tasks.of("reply") == [("reply", chat.id, pytest.approx(6.0))]
    assert await runs(db, chat) == []


async def test_waits_for_understanding_then_answers_anyway(db: AsyncSession, deps: Deps,
                                                           fakes: Fakes,
                                                           clock: FixedClock) -> None:
    chat = await make_chat(db, await make_persona(db))
    photo = await make_media(db, None, source=MediaSource.INCOMING,
                             understanding=UnderstandingStatus.PENDING)
    await add_message(db, chat, "", kind=MessageKind.PHOTO, media=photo,
                      at=clock.now() - timedelta(seconds=30))

    first = await ReplyService(deps).run(chat.id)
    assert first.reason == "attachments are being understood" and first.requeue_s == 5.0

    clock.advance(seconds=120)
    fakes.llm.script("reply-model", plan_json(TEXT)).script("guard-model", ok_verdict())
    second = await ReplyService(deps).run(chat.id)
    assert second.status == RunStatus.SENT
    user = fakes.llm.calls_for("reply-model")[0]["messages"][1].parts[0].text or ""
    assert "[фото, ещё не успела посмотреть]" in user


async def test_newer_client_message_discards_the_stale_answer(
    db: AsyncSession, deps: Deps, fakes: Fakes, clock: FixedClock,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    chat = await setup_chat(db, clock)

    async def answer_while_client_writes(record: dict[str, Any]) -> str:
        async with transaction(sessions) as session:
            message = Message(chat_id=chat.id, direction=Direction.IN, author=Author.CLIENT,
                              kind=MessageKind.TEXT, text="ты тут?",
                              status=MessageStatus.RECEIVED, external_id="late-1",
                              sent_at=clock.now())
            session.add(message)
            await session.flush()
            await append_event(session, chat_id=chat.id, kind=EventKind.MESSAGE_IN,
                               actor="client", message_id=message.id)
        return plan_json(TEXT)

    fakes.llm.script("reply-model", answer_while_client_writes)
    fakes.llm.script("guard-model", ok_verdict())

    result = await ReplyService(deps).run(chat.id)

    assert result.status == RunStatus.SKIPPED
    assert await outgoing(db, chat) == []
    assert fakes.tasks.of("reply") == [("reply", chat.id, 8.0)]
    assert (await runs(db, chat))[0].status == RunStatus.SKIPPED


async def test_remember_goes_to_the_notes_of_the_day_without_a_passport_task(
        db: AsyncSession, deps: Deps, fakes: Fakes, clock: FixedClock) -> None:
    """docs/memory.md: `remember` facts become «заметки дня» at once (no model call); the
    passport is updated at night, not after the turn."""
    chat = await setup_chat(db, clock)
    fakes.llm.script("reply-model", plan_json(TEXT, remember=["Работает врачом"]),
                     plan_json(TEXT, remember=["работает  врачом.", "Есть дочь Аня"]))
    fakes.llm.always("guard-model", ok_verdict())

    assert (await ReplyService(deps).run(chat.id)).status == RunStatus.SENT
    await add_message(db, chat, "а у тебя?", at=clock.now())
    clock.advance(seconds=30)
    second = await ReplyService(deps).run(chat.id)

    assert second.status == RunStatus.SENT
    assert fakes.tasks.of("update_passport") == []
    chat = await fresh(db, chat)
    # Saturday 21.11 in Kyiv; a repeat by meaning is not added twice.
    assert chat.day_notes["2026-11-21"]["notes"] == ["Работает врачом", "Есть дочь Аня"]
    prompt = fakes.llm.calls_for("reply-model")[1]["messages"][1].parts[0].text or ""
    assert "# Заметки дня (что ты сегодня узнала о собеседнике)\n- Работает врачом" in prompt
    run = min(await runs(db, chat), key=lambda row: row.id)
    assert run.plan["remember"] == [{"fact": "Работает врачом"}]
    client = await db.get(Client, chat.client_id)
    assert client is not None and (await fresh(db, client)).passport == {}


async def test_each_chat_is_answered_by_its_own_persona(db: AsyncSession, deps: Deps,
                                                        fakes: Fakes,
                                                        clock: FixedClock) -> None:
    marina = await make_persona(db)
    olya = await make_persona(db, name="Оля", prompt="Ты Оля.",
                              models={"reply": "olya-model"})
    first = await make_chat(db, marina)
    second = await make_chat(db, olya, name="Петя")
    for chat in (first, second):
        await add_message(db, chat, "привет", at=clock.now() - timedelta(seconds=60))
    fakes.llm.script("reply-model", plan_json(TEXT)).script("olya-model", plan_json(TEXT))
    fakes.llm.always("guard-model", ok_verdict())

    assert (await ReplyService(deps).run(second.id)).status == RunStatus.SENT
    assert (await ReplyService(deps).run(first.id)).status == RunStatus.SENT

    [olya_call] = fakes.llm.calls_for("olya-model")
    assert (olya_call["messages"][0].parts[0].text or "").startswith("Ты Оля.")
    [marina_call] = fakes.llm.calls_for("reply-model")
    assert (marina_call["messages"][0].parts[0].text or "").startswith("Ты Марина")


async def test_an_archived_persona_does_not_answer(db: AsyncSession, deps: Deps, fakes: Fakes,
                                                   clock: FixedClock) -> None:
    chat = await setup_chat(db, clock, is_active=False)
    result = await ReplyService(deps).run(chat.id)
    assert result.status is None and result.reason == "AI is off"
    assert fakes.llm.calls == [] and fakes.tasks.calls == []


async def test_silence_on_his_message_is_checked_by_the_guard(db: AsyncSession, deps: Deps,
                                                              fakes: Fakes,
                                                              clock: FixedClock) -> None:
    """2026-12-07: «кадр с телека» got an empty answer that no one checked (rule 4)."""
    chat = await setup_chat(db, clock)
    fakes.llm.script("reply-model", plan_json())
    fakes.llm.script("guard-model", ok_verdict())
    result = await ReplyService(deps).run(chat.id)
    assert result.status == RunStatus.SENT
    [guard] = fakes.llm.calls_for("guard-model")
    assert SILENCE_LINE in (guard["messages"][1].parts[0].text or "")
    assert await outgoing(db, chat) == []


async def test_silence_on_a_question_is_sent_back_once(db: AsyncSession, deps: Deps,
                                                       fakes: Fakes, clock: FixedClock) -> None:
    chat = await setup_chat(db, clock)
    fakes.llm.script("reply-model", plan_json(), plan_json(TEXT))
    fakes.llm.script("guard-model", block_verdict(f"{SILENT_MARK}: ответь на вопрос"),
                     ok_verdict())
    result = await ReplyService(deps).run(chat.id)
    assert result.status == RunStatus.SENT
    second = fakes.llm.calls_for("reply-model")[1]["messages"][-1].parts[0].text or ""
    assert SILENT_MARK in second
    assert len(await outgoing(db, chat)) == 1


async def test_silent_twice_stays_silent_not_blocked(db: AsyncSession, deps: Deps,
                                                     fakes: Fakes, clock: FixedClock) -> None:
    chat = await setup_chat(db, clock)
    fakes.llm.script("reply-model", plan_json(), plan_json())
    fakes.llm.script("guard-model", block_verdict(f"{SILENT_MARK}: ответь"),
                     block_verdict(f"{SILENT_MARK}: ответь"))
    result = await ReplyService(deps).run(chat.id)
    assert result.status == RunStatus.SENT and await outgoing(db, chat) == []


async def test_retryable_broker_error_fails_the_run_and_raises(db: AsyncSession, deps: Deps,
                                                               fakes: Fakes,
                                                               clock: FixedClock) -> None:
    chat = await setup_chat(db, clock)
    fakes.llm.script("reply-model", PortError("timeout", retryable=True))
    with pytest.raises(PortError):
        await ReplyService(deps).run(chat.id)
    run = (await runs(db, chat))[0]
    assert run.status == RunStatus.FAILED and run.error == "timeout"
    errors = await all_rows(db, select(LlmCall).where(LlmCall.reply_run_id == run.id))
    assert [e.error for e in errors] == ["timeout"]


async def test_full_plan_photo_voice_and_generation(db: AsyncSession, deps: Deps, fakes: Fakes,
                                                    clock: FixedClock) -> None:
    chat = await setup_chat(db, clock)
    persona_id = chat.persona_id
    photo = await make_media(db, persona_id, caption="селфи у окна", tags=["селфи"])
    await make_media(db, persona_id, is_reference=True, storage=fakes.storage)
    fakes.llm.script("reply-model", plan_json(
        TEXT,
        {"type": "photo", "media_id": photo.id, "caption": "это я"},
        {"type": "voice", "text": "приветик"},
        {"type": "video", "caption": "сейчас сниму",
         "generate": {"prompt": "танцую дома", "caption": "танец дома", "tags": ["танец"]}},
    ))
    fakes.llm.script("guard-model", ok_verdict())

    assert (await ReplyService(deps).run(chat.id)).status == RunStatus.SENT

    sent = await outgoing(db, chat)
    assert [(m.kind, m.text) for m in sent] == [
        (MessageKind.TEXT, "привет!"), (MessageKind.PHOTO, "это я"), (MessageKind.VOICE, ""),
        (MessageKind.TEXT, "сейчас сниму")]
    assert sent[1].media_id == photo.id
    voice = await db.get(MediaAsset, sent[2].media_id)
    assert voice is not None and voice.kind == MediaKind.AUDIO
    assert voice.source == MediaSource.GENERATED and voice.description == "приветик"
    assert [c[1] for c in fakes.tasks.of("send")] == [m.id for m in sent]
    generations = await all_rows(db, select(Generation).where(Generation.chat_id == chat.id))
    assert len(generations) == 1 and generations[0].caption == "танец дома"
    assert fakes.tasks.of("generate") == [("generate", generations[0].id)]
    assert fakes.speech.calls[0]["voice"] == "Vindemiatrix"


# --- read receipts and live statuses ---------------------------------------------------------


async def test_turn_reads_the_chat_then_types(db: AsyncSession, deps: Deps, fakes: Fakes,
                                              clock: FixedClock) -> None:
    chat = await make_chat(db, await make_persona(db))
    await add_message(db, chat, "ты тут?", at=clock.now() - timedelta(seconds=90))
    last, _ = await add_message(db, chat, "ау", at=clock.now() - timedelta(seconds=60))
    fakes.llm.script("reply-model", plan_json(TEXT)).script("guard-model", ok_verdict())

    assert (await ReplyService(deps).run(chat.id)).status == RunStatus.SENT

    kinds = [call[0] for call in fakes.tasks.calls]
    assert kinds[:2] == ["mark_read", "chat_action"]
    assert fakes.tasks.of("mark_read") == [("mark_read", last.id)]
    assert fakes.tasks.of("chat_action") == [("chat_action", chat.id, "typing", 40.0)]
    assert kinds[-1] == "send"                      # the send ends «печатает»; no cancel


async def test_silence_cancels_the_status(db: AsyncSession, deps: Deps, fakes: Fakes,
                                          clock: FixedClock) -> None:
    chat = await setup_chat(db, clock)
    fakes.llm.script("reply-model", plan_json())
    fakes.llm.script("guard-model", ok_verdict())
    await ReplyService(deps).run(chat.id)
    assert fakes.tasks.actions() == ["typing", "cancel"]


async def test_a_blocked_turn_cancels_the_status(db: AsyncSession, deps: Deps, fakes: Fakes,
                                                 clock: FixedClock) -> None:
    blocked = await setup_chat(db, clock)
    fakes.llm.always("reply-model", plan_json(TEXT))
    fakes.llm.script("guard-model", block_verdict("нет"), block_verdict("нет"))
    assert (await ReplyService(deps).run(blocked.id)).status == RunStatus.BLOCKED
    assert fakes.tasks.actions() == ["typing", "cancel"]


async def test_a_failed_turn_cancels_the_status(db: AsyncSession, deps: Deps, fakes: Fakes,
                                                clock: FixedClock) -> None:
    failing = await setup_chat(db, clock)
    fakes.llm.script("reply-model", PortError("timeout", retryable=True))
    with pytest.raises(PortError):
        await ReplyService(deps).run(failing.id)
    assert fakes.tasks.actions() == ["typing", "cancel"]


async def test_ai_off_is_neither_read_nor_typed(db: AsyncSession, deps: Deps, fakes: Fakes,
                                                clock: FixedClock) -> None:
    chat = await setup_chat(db, clock)
    chat.ai_enabled = False
    await db.flush()
    await ReplyService(deps).run(chat.id)
    assert fakes.tasks.calls == []


async def test_each_slow_action_shows_its_status_before_the_work(
    db: AsyncSession, deps: Deps, fakes: Fakes, clock: FixedClock,
) -> None:
    chat = await setup_chat(db, clock)
    fakes.llm.script("reply-model", plan_json(
        {"type": "voice", "text": "приветик"},
        {"type": "video_note", "generate": {"prompt": "машу рукой на кухне",
                                            "caption": "привет с кухни", "tags": [],
                                            "speech": "Дима, привет! Вот я на кухне."}},
    ))
    fakes.llm.script("guard-model", ok_verdict())
    seen_by_tts: list[list[str]] = []
    synthesize = fakes.speech.synthesize

    async def tts_after_status(**kwargs: Any) -> Any:
        seen_by_tts.append(fakes.tasks.actions())
        return await synthesize(**kwargs)

    fakes.speech.synthesize = tts_after_status  # type: ignore[method-assign]

    assert (await ReplyService(deps).run(chat.id)).status == RunStatus.SENT

    assert fakes.tasks.actions() == ["typing", "record_audio", "record_round"]
    statuses = fakes.tasks.of("chat_action")
    assert statuses[1][3] == 30.0 and statuses[2][3] == 400.0
    # «записывает голосовое» is asked for before the TTS call is made.
    assert seen_by_tts == [["typing", "record_audio"]]
    assert len(fakes.tasks.of("send")) == 1
    [generation] = await all_rows(db, select(Generation).where(Generation.chat_id == chat.id))
    assert generation.speech == "Дима, привет! Вот я на кухне."
    assert fakes.tasks.of("generate") == [("generate", generation.id)]


async def test_a_video_note_without_speech_is_repaired(db: AsyncSession, deps: Deps,
                                                       fakes: Fakes, clock: FixedClock) -> None:
    chat = await setup_chat(db, clock)
    spec = {"prompt": "машу рукой", "caption": "привет", "tags": []}
    fakes.llm.script("reply-model",
                     plan_json({"type": "video_note", "generate": spec}),
                     plan_json({"type": "video_note",
                                "generate": {**spec, "speech": "Привет, Дима!"}}))
    fakes.llm.script("guard-model", ok_verdict())

    assert (await ReplyService(deps).run(chat.id)).status == RunStatus.SENT
    repair = fakes.llm.calls_for("reply-model")[1]["messages"][-1].parts[0].text or ""
    assert "generate.speech" in repair


async def test_a_failing_defer_after_the_commit_keeps_the_run_sent(
        db: AsyncSession, deps: Deps, fakes: Fakes, clock: FixedClock,
        monkeypatch: pytest.MonkeyPatch) -> None:
    chat = await setup_chat(db, clock)
    more = {"type": "text", "text": "как ты?"}
    fakes.llm.script("reply-model", plan_json(TEXT, more)).script("guard-model", ok_verdict())
    deferred: list[int] = []

    async def flaky(message_id: int, chat_id: int | None = None) -> None:
        deferred.append(message_id)
        if len(deferred) == 1:
            raise OSError("queue unreachable")

    monkeypatch.setattr(fakes.tasks, "send", flaky)

    result = await ReplyService(deps).run(chat.id)

    # The run is committed SENT: a defer failing after it is logged, not a failed turn.
    assert result.status == RunStatus.SENT and result.outgoing == 2
    run = (await runs(db, chat))[0]
    assert run.status == RunStatus.SENT and run.error is None
    first, second = await outgoing(db, chat)
    assert deferred == [first.id, second.id]            # the next defers still go out
    # The first message stays `pending` until the reaper queues its send again.
    assert first.status == second.status == MessageStatus.PENDING


# --- her stickers (docs/stickers.md) ----------------------------------------------------------


async def test_a_sticker_from_her_list_is_queued_as_her_sticker(db: AsyncSession, deps: Deps,
                                                                fakes: Fakes,
                                                                clock: FixedClock) -> None:
    chat = await setup_chat(db, clock)
    sticker = await make_sticker(db, chat, emoji="🥰")
    fakes.llm.script("reply-model",
                     plan_json(TEXT, {"type": "sticker", "sticker_id": sticker.id}))
    fakes.llm.script("guard-model", ok_verdict())

    assert (await ReplyService(deps).run(chat.id)).status == RunStatus.SENT

    sent = await outgoing(db, chat)
    assert [(m.kind, m.text, m.sticker_id) for m in sent] == [
        (MessageKind.TEXT, "привет!", None), (MessageKind.STICKER, "🥰", sticker.id)]
    assert [c[1] for c in fakes.tasks.of("send")] == [m.id for m in sent]
    user = fakes.llm.calls_for("reply-model")[0]["messages"][1].parts[0].text or ""
    assert f"- {sticker.id} 🥰 (Утята)" in user
    guard = fakes.llm.calls_for("guard-model")[0]["messages"][1].parts[0].text or ""
    assert "2. [стикер]" in guard


async def test_a_sticker_not_in_her_list_is_repaired(db: AsyncSession, deps: Deps,
                                                     fakes: Fakes, clock: FixedClock) -> None:
    chat = await setup_chat(db, clock)
    await make_sticker(db, chat)
    foreign = await make_sticker(db, await olya_chat(db))          # another persona's
    fakes.llm.script("reply-model", plan_json({"type": "sticker", "sticker_id": foreign.id}),
                     plan_json(TEXT))
    fakes.llm.always("guard-model", ok_verdict())

    assert (await ReplyService(deps).run(chat.id)).status == RunStatus.SENT

    repair = fakes.llm.calls_for("reply-model")[1]["messages"][-1].parts[0].text or ""
    assert f"стикера {foreign.id} нет в списке «Стикеры»" in repair
    sent = await outgoing(db, chat)
    assert [(m.kind, m.text) for m in sent] == [(MessageKind.TEXT, "привет!")]


async def test_without_stickers_a_sticker_plan_is_answered_with_text(
        db: AsyncSession, deps: Deps, fakes: Fakes, clock: FixedClock) -> None:
    chat = await setup_chat(db, clock)
    fakes.llm.script("reply-model", plan_json({"type": "sticker", "sticker_id": 1}),
                     plan_json(TEXT))
    fakes.llm.always("guard-model", ok_verdict())

    assert (await ReplyService(deps).run(chat.id)).status == RunStatus.SENT

    first = fakes.llm.calls_for("reply-model")[0]["messages"][1].parts[0].text or ""
    assert "# Стикеры" not in first
    repair = fakes.llm.calls_for("reply-model")[1]["messages"][-1].parts[0].text or ""
    assert "стикеров у тебя нет, ответь текстом" in repair
    assert [m.kind for m in await outgoing(db, chat)] == [MessageKind.TEXT]
