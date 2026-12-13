"""`recall` inside an open call (docs/calls.md, «Вспомнить во время разговора»; Dot #8525):
the call is opened first, then the caller asks, the live model calls the tool and the answer
goes back into the same session. Three synthetic cases — a fresh fact, conflicting memory,
nothing/failure/timeout — and a chat that may not see his memory. Fake live session, fake
call, fake Vera: no provider, no Telegram, no real memory."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from functools import partial
from typing import Any

import pytest

from sim.config import Settings
from sim.domain.enums import CallStatus
from sim.ports import LiveEvent, OwnMessage, PortError
from sim.services.memory.life import CallFactsAsk, call_facts
from sim.telegram.calls.recall import (
    MEMORY,
    RECALL_NOTHING,
    RECALL_RULE,
    RECALL_TOOL,
    CallRecall,
    memory_log,
    memory_note,
)
from sim.telegram.calls.service import CallService, with_fallback
from tests.fakes.telegram import (
    FakeCallContext,
    FakeChatResolver,
    FakeContextBuilder,
    FakeIncomingCall,
    FakeLive,
    FakeLiveSession,
    FakeTasks,
    RecordingSleep,
)
from tests.telegram.conftest import seed_world
from tests.telegram.test_calls import SILENCE_20MS, call_rows, settings

PRE_CALL = CallFactsAsk(persona_id=2, query="привет как ты")
QUESTION = "где ты сейчас живёшь?"
ASKED = {"id": "t1", "name": "recall", "args": {"query": "где живёшь"}}
HER_AUDIO = b"\x01\x00" * 480


class Vera:
    """His memory: `before` answers the pre-call look-up, `during` the question in the call."""

    def __init__(self, during: list[OwnMessage] | None = None, *,
                 error: Exception | None = None, hold: bool = False) -> None:
        self.during, self.error, self.hold = during or [], error, hold
        self.asked: list[str] = []
        self.cancelled = False

    async def live_messages(self, query: str, *, author_id: int,
                            limit: int) -> list[OwnMessage]:
        self.asked.append(query)
        if query == PRE_CALL.query:
            return []
        if self.hold:
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        if self.error is not None:
            raise self.error
        return self.during


class AskingSession(FakeLiveSession):
    """The model: hears the question, calls the tool, keeps talking while the look-up runs and
    answers from what comes back."""

    def __init__(self, answer: str) -> None:
        super().__init__([])
        self.answer = answer
        self.pending_while_talking: int | None = None
        self.answered = asyncio.Event()

    async def send_tool_result(self, call_id: str, result: str) -> None:
        await super().send_tool_result(call_id, result)
        self.answered.set()

    async def events(self) -> AsyncIterator[LiveEvent]:
        yield LiveEvent("transcript_in", text=QUESTION)
        yield LiveEvent("tool_call", data=ASKED)
        yield LiveEvent("audio", audio=HER_AUDIO)
        self.pending_while_talking = len(self.tool_results)   # the downlink did not wait
        async with asyncio.timeout(5):
            await self.answered.wait()
        yield LiveEvent("transcript_out", text=self.answer)
        await asyncio.sleep(0.05)                   # her frames reach the call
        self.emitted.set()
        await self.finished.wait()


async def talk(db, sessions, clock, vera: Vera, *, answer: str = "ага") -> tuple[Any, Any, Any]:
    world = await seed_world(db)
    config = settings(call_live_recall=True).model_copy(
        update={"vera_memory": {2: 18}})
    session = AskingSession(answer)
    live = FakeLive(session)
    call = FakeIncomingCall(frames=[SILENCE_20MS] * 4, hang_up=session.emitted)
    service = CallService(
        sessions=sessions, settings=config, clock=clock, live=live, inbox=FakeChatResolver(),
        context=FakeContextBuilder(context=FakeCallContext(facts=PRE_CALL)), tasks=FakeTasks(),
        sleep=RecordingSleep(), uniform=lambda low, high: low,
        memory=partial(call_facts, vera, config))
    assert await service.handle(world.channel.id, call) == CallStatus.ENDED
    return session, live, call


async def test_a_fresh_fact_reaches_the_next_words_of_the_same_call(db, sessions, clock):
    vera = Vera([OwnMessage(day="2026-12-01", text="переехал в Дананг", event_id=7)])

    session, live, call = await talk(db, sessions, clock, vera, answer="я теперь в Дананге")

    assert live.opened[0]["tools"] == [RECALL_TOOL]
    assert live.opened[0]["system"] == f"Ты Марина.{RECALL_RULE}"
    assert vera.asked == [PRE_CALL.query, "где живёшь"]       # asked after the call was open
    [(call_id, result)] = session.tool_results
    assert call_id == "t1" and "- 2026-12-01 [событие 7]: переехал в Дананг" in result
    assert session.pending_while_talking == 0 and call.played and session.audio_in
    assert session.texts == []                                # no typed turn, no second reply
    [row] = await call_rows(db)
    # Call 39: the journal of the look-ups is in the transcript, between the words.
    assert [line["who"] for line in row.transcript] == [MEMORY, "client", MEMORY, "persona"]
    assert row.transcript[0]["text"] == "До звонка «привет как ты» → ничего не нашлось"
    assert row.transcript[2]["text"].startswith(
        "Вспомнить «где живёшь» → найдено 1: 2026-12-01 [событие 7], ")
    assert row.transcript[3]["text"] == "я теперь в Дананге"


async def test_a_conflict_goes_newest_first_with_the_rule_to_ask_or_not_remember(db, sessions,
                                                                                 clock):
    vera = Vera([OwnMessage(day="2025-03-01", text="живу в Нячанге"),
                 OwnMessage(day="2026-12-01", text="переехал в Дананг")])

    session, _, _ = await talk(db, sessions, clock, vera)

    result = session.tool_results[0][1]
    assert result.index("переехал в Дананг") < result.index("живу в Нячанге")
    assert "Более позднее сообщение важнее" in result and "«не помню точно»" in result


@pytest.mark.parametrize("vera", [
    Vera([]), Vera(error=PortError("vera down")), Vera(error=RuntimeError("boom")),
    Vera(hold=True)], ids=["nothing", "port-error", "crash", "timeout"])
async def test_nothing_found_never_becomes_a_fact(db, sessions, clock, vera: Vera,
                                                  monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("sim.services.memory.life.CALL_FACTS_TIMEOUT_S", 0.05)

    session, _, call = await talk(db, sessions, clock, vera, answer="не помню точно")

    assert session.tool_results == [("t1", RECALL_NOTHING)]
    assert call.played                                        # her audio went on
    assert vera.cancelled is vera.hold
    [row] = await call_rows(db)
    [note] = [line["text"] for line in row.transcript if line["text"].startswith("Вспомнить")]
    assert note.startswith("Вспомнить «где живёшь» → ничего")


@pytest.mark.parametrize(("found", "failed", "note"), [
    ("Найдено:\n- 2026-12-12 [событие 619204]: курьер\n- 2026-12-05: касса", "",
     "Вспомнить «бот» → найдено 2: 2026-12-12 [событие 619204], 2026-12-05, 0.8 с"),
    ("", "", "Вспомнить «бот» → ничего не нашлось, 0.8 с"),
    ("", "не успела", "Вспомнить «бот» → ничего (не успела), 0.8 с"),
], ids=["found", "nothing", "timeout"])
def test_a_memory_note_says_what_was_asked_found_and_how_long(found, failed, note) -> None:
    assert memory_note("Вспомнить", " бот ", found, seconds=0.8, failed=failed) == note


async def test_a_timeout_and_an_empty_question_are_journaled_and_logged(caplog) -> None:
    notes: list[str] = []
    clock = iter([0.0, 3.5, 10.0, 10.0])

    async def lookup(query: str) -> str:
        raise TimeoutError

    async def send(call_id: str, result: str) -> None:
        pass

    recall = CallRecall(lookup, monotonic=lambda: next(clock))
    recall.bind(send, notes.append)
    caplog.set_level("INFO", logger="sim.telegram.calls.recall")
    recall.asked({"id": "a", "name": "recall", "args": {"query": "где был вчера"}})
    await asyncio.sleep(0.01)
    recall.asked({"id": "b", "name": "recall", "args": {}})
    await asyncio.sleep(0.01)

    assert notes == ["Вспомнить «где был вчера» → ничего (не успела), 3.5 с",
                     "Вспомнить: ничего (без запроса), 0.0 с"]
    # The shared log: only how much and how long, never his question (Dot #8693).
    assert "call recall: nothing (не успела), 3.5 s" in caplog.text
    assert "где был вчера" not in caplog.text


def test_the_service_log_line_has_no_question_and_no_events() -> None:
    found = "Найдено:\n- 2026-12-12 [событие 619204]: курьер\n- 2026-12-05: касса"
    assert memory_log(found, seconds=0.8) == "found 2, 0.8 s"
    assert memory_log("", failed="без запроса") == "nothing (без запроса)"
    assert memory_log("") == "found 0"


def test_memory_lines_alone_keep_the_brokers_transcript() -> None:
    """Dot #8693: no words from the live events but a look-up — the Broker's transcript still
    stands in, with the journal kept in time order."""
    journal = [{"who": MEMORY, "text": "Вспомнить «x» → ничего не нашлось", "t": 4.0}]
    summary = {"transcript": [{"role": "user", "text": "алло", "t": 1.0},
                              {"role": "model", "text": "да, слушаю", "t": 6.0}]}

    assert with_fallback(journal, summary) == [
        {"who": "client", "text": "алло", "t": 1.0}, journal[0],
        {"who": "persona", "text": "да, слушаю", "t": 6.0}]
    said = [{"who": "client", "text": "привет", "t": 0.5}, *journal]
    assert with_fallback(said, summary) == said


@pytest.mark.parametrize(("facts", "enabled"), [(None, True), (PRE_CALL, False)],
                         ids=["not-the-owner", "switched-off"])
async def test_a_call_without_the_tool_never_asks_the_memory(db, sessions, clock, facts, enabled):
    world = await seed_world(db)
    vera = Vera([OwnMessage(day="2026-12-01", text="секрет")])
    session = FakeLiveSession([LiveEvent("transcript_in", text=QUESTION),
                               LiveEvent("tool_call", data=ASKED)])
    live = FakeLive(session)
    config: Settings = settings(call_live_recall=enabled).model_copy(
        update={"vera_memory": {2: 18}})
    service = CallService(
        sessions=sessions, settings=config, clock=clock, live=live, inbox=FakeChatResolver(),
        context=FakeContextBuilder(context=FakeCallContext(facts=facts)), tasks=FakeTasks(),
        sleep=RecordingSleep(), memory=partial(call_facts, vera, config))

    await service.handle(world.channel.id,
                         FakeIncomingCall(frames=[SILENCE_20MS], hang_up=session.emitted))

    assert "tools" not in live.opened[0] and live.opened[0]["system"] == "Ты Марина."
    assert vera.asked == ([] if facts is None else [PRE_CALL.query])
    assert session.tool_results == []


async def test_a_dropped_or_unfinished_question_is_cancelled() -> None:
    sent: list[tuple[str, str]] = []
    cancelled: list[str] = []

    async def lookup(query: str) -> str:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.append(query)
            raise
        return "поздно"

    async def send(call_id: str, result: str) -> None:
        sent.append((call_id, result))

    recall = CallRecall(lookup)
    recall.bind(send)
    for call_id in ("a", "b"):
        recall.asked({"id": call_id, "name": "recall", "args": {"query": call_id}})
    await asyncio.sleep(0)
    recall.cancel("a")
    await recall.close()

    assert sorted(cancelled) == ["a", "b"] and sent == [] and recall.tasks == {}


async def test_an_unknown_tool_is_answered_without_a_look_up() -> None:
    sent: list[tuple[str, str]] = []

    async def lookup(query: str) -> str:
        raise AssertionError("not asked")

    async def send(call_id: str, result: str) -> None:
        sent.append((call_id, result))

    recall = CallRecall(lookup)
    recall.bind(send)
    recall.asked({"id": "x", "name": "other", "args": {"query": "что угодно"}})
    await asyncio.sleep(0.01)

    assert sent == [("x", RECALL_NOTHING)]
