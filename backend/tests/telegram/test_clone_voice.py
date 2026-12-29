"""Her cloned voice in a call (docs/calls.md, «Клон в звонке»; Dima, 13.12: «Вариант В
делай»): the live model listens and decides when she answers, a fast text model writes her
words, streaming TTS speaks them with the clone; on any failure or a refused quota the held
live voice answers at once. Fake live session, fake text model, fake TTS: no provider."""
from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import AsyncIterator, Sequence
from typing import Any

import pytest

from sim.adapters.broker.http import BrokerHttpError
from sim.domain.enums import CallStatus
from sim.ports import LiveEvent, PortError
from sim.telegram.calls import clone_voice as cv
from sim.telegram.calls.clone_voice import (
    CALL_REPLY_MODEL,
    CALL_TTS_MODEL,
    MEMORY_PREFIX,
    QUOTA_BLOCK_S,
    RATE_BLOCK_S,
    REPLY_RULE,
    CloneGate,
    CloneVoiceSession,
    Dialogue,
    block_seconds,
)
from sim.telegram.calls.service import CallService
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

CLONE = "voice_pj4pw8ivyagl"
LIVE_AUDIO = b"\x01\x00" * 480
CLONE_AUDIO = [b"\x02\x00" * 2400, b"\x03\x00" * 2400]       # 0.1 s each at 24 kHz


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Replier:
    def __init__(self, text: str = "Привет! Да вот, завтракаю.", *,
                 error: Exception | None = None, delay: float = 0.0) -> None:
        self.text, self.error, self.delay = text, error, delay
        self.asked: list[dict[str, Any]] = []

    async def reply(self, *, system: str, turns: Sequence[tuple[str, str]], model: str,
                    max_tokens: int = 200) -> str:
        self.asked.append({"system": system, "turns": list(turns), "model": model})
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return self.text


class Speech:
    def __init__(self, parts: Sequence[bytes] = CLONE_AUDIO, *,
                 error: Exception | None = None, hold: asyncio.Event | None = None) -> None:
        self.parts, self.error, self.hold = list(parts), error, hold
        self.asked: list[dict[str, Any]] = []
        self.stopped = False
        self.started = asyncio.Event()
        self.spoken = asyncio.Event()          # every part went out

    async def stream(self, *, text: str, voice: str, model: str,
                     key_tier: str = "auto") -> AsyncIterator[bytes]:
        self.asked.append({"text": text, "voice": voice, "model": model})
        self.started.set()
        if self.error is not None:
            raise self.error
        try:
            for i, part in enumerate(self.parts):
                if i and self.hold is not None:
                    await self.hold.wait()
                yield part
            self.spoken.set()
        except (asyncio.CancelledError, GeneratorExit):
            self.stopped = True
            raise


class Live:
    """The live model: a script of events; `gate` holds the script at an index."""

    def __init__(self, script: Sequence[LiveEvent | float]) -> None:
        self.script = list(script)
        self.tool_results: list[tuple[str, str]] = []
        self.texts: list[str] = []

    async def send_audio(self, pcm16k: bytes) -> None:
        return None

    async def send_text(self, text: str) -> None:
        self.texts.append(text)

    async def send_tool_result(self, call_id: str, result: str) -> None:
        self.tool_results.append((call_id, result))

    async def finish(self) -> dict[str, Any]:
        return {}

    async def events(self) -> AsyncIterator[LiveEvent]:
        for item in self.script:
            if isinstance(item, float):
                await asyncio.sleep(item)
                continue
            yield item
        yield LiveEvent("done")


def her_turn(*, text: str = "живой текст", pause: float = 0.0) -> list[LiveEvent | float]:
    """He spoke; the live model answers with its own voice and words, then ends the turn."""
    return [LiveEvent("transcript_in", text="Привет, как дела?"),
            LiveEvent("audio", audio=LIVE_AUDIO), LiveEvent("transcript_out", text=text),
            *([pause] if pause else []), LiveEvent("turn_complete")]


async def run(session: CloneVoiceSession) -> list[LiveEvent]:
    out = []
    reply = None
    async with asyncio.timeout(5):
        async for event in session.events():
            # This consumer plays each frame immediately. AudioBridge tests cover buffering.
            if event.kind == "transcript_out":
                reply = event.data.get("clone_reply")
            if event.kind == "turn_complete" and reply is not None:
                reply.played()
            if event.kind in ("turn_complete", "interrupted"):
                reply = None
            out.append(event)
    return out


def kinds(events: list[LiveEvent]) -> list[str]:
    return [e.kind for e in events]


def make(live: Live, speech: Speech, replier: Replier, *, gate: CloneGate | None = None,
         clock: Clock | None = None) -> CloneVoiceSession:
    return CloneVoiceSession(live, speech, replier, voice=CLONE, system="Ты Дима.",
                             gate=gate or CloneGate(clock or Clock()),
                             monotonic=clock or Clock())


# ─── a turn spoken by the clone ──────────────────────────────────────────


async def test_late_video_fragment_waits_for_streaming_clone():
    gate = asyncio.Event()
    speech = Speech(hold=gate)
    session = CloneVoiceSession(Live([]), speech, Replier(), voice=CLONE,
                                system="", gate=CloneGate(Clock()), use_live_words=True)
    for event in her_turn(text="Первая"):
        await session._on(event)
    async with asyncio.timeout(2):
        await speech.started.wait()
        await session._on(LiveEvent("transcript_out", text="Вторая"))
        await session._on(LiveEvent("turn_complete"))
        gate.set()
        await session._clone_finished()
    events = [session.out.get_nowait() for _ in range(session.out.qsize())]
    assert "interrupted" not in kinds(events)
    assert [req["text"] for req in speech.asked] == ["Первая", "Вторая"]
    assert [e.audio for e in events if e.kind == "audio"] == CLONE_AUDIO * 2


async def test_video_input_clears_original_track_still_playing_after_fallback():
    script = [*her_turn(text=""), 0.05, LiveEvent("transcript_in", text="Стоп")]
    session = CloneVoiceSession(Live(script), Speech(), Replier(), voice=CLONE,
                                system="", gate=CloneGate(Clock()), monotonic=Clock(),
                                use_live_words=True)
    events = await run(session)
    assert kinds(events)[-3:] == ["interrupted", "transcript_in", "done"]
    assert [e.audio for e in events if e.kind == "audio"] == [LIVE_AUDIO]


async def test_video_delta_only_stream_starts_a_second_reply(monkeypatch):
    monkeypatch.setattr(cv, "VIDEO_QUIET_S", 0.01)
    speech, replier = Speech(), Replier()
    script = [*her_turn(text="Стол")[:-1], 0.1, *her_turn(text="Книга")[:-1], 0.1]
    session = CloneVoiceSession(Live(script), speech, replier, voice=CLONE,
                                system="", gate=CloneGate(Clock()), use_live_words=True)
    events = await run(session)
    assert [req["text"] for req in speech.asked] == ["Стол", "Книга"]
    assert [e.audio for e in events if e.kind == "audio"] == CLONE_AUDIO * 2
    assert kinds(events).count("turn_complete") == 2
    assert not replier.asked


async def test_video_input_discards_unplayed_delta_without_interrupted_event():
    speech, replier = Speech(), Replier()
    script = [*her_turn()[:-1], *her_turn(text="Новый ответ")[:-1]]
    session = CloneVoiceSession(Live(script), speech, replier, voice=CLONE,
                                system="", gate=CloneGate(Clock()), use_live_words=True)
    events = await run(session)
    assert [req["text"] for req in speech.asked] == ["Новый ответ"]
    assert kinds(events).count("interrupted") == 1
    assert not replier.asked


async def test_video_uses_the_complete_live_answer_without_a_second_model():
    speech, replier = Speech(), Replier()
    script = her_turn(text="Вижу ")
    script.insert(-1, LiveEvent("transcript_out", text="книгу"))
    session = CloneVoiceSession(Live(script), speech, replier, voice=CLONE,
                                system="", gate=CloneGate(Clock()), use_live_words=True)
    events = await run(session)
    assert not replier.asked
    assert [req["text"] for req in speech.asked] == ["Вижу книгу"]
    assert [e.audio for e in events if e.kind == "audio"] == CLONE_AUDIO
    assert kinds(events).count("turn_complete") == 1


async def test_video_missing_words_plays_original_once():
    speech, replier = Speech(), Replier()
    session = CloneVoiceSession(Live(her_turn(text="")), speech, replier, voice=CLONE,
                                system="", gate=CloneGate(Clock()), use_live_words=True)
    events = await run(session)
    assert not replier.asked and not speech.asked
    assert [e.audio for e in events if e.kind == "audio"] == [LIVE_AUDIO]
    assert kinds(events).count("turn_complete") == 1


async def test_video_interruption_discards_pending_words():
    speech, replier = Speech(), Replier()
    script = [*her_turn()[:-1], LiveEvent("interrupted"), *her_turn(text="Теперь вижу")]
    session = CloneVoiceSession(Live(script), speech, replier, voice=CLONE,
                                system="", gate=CloneGate(Clock()), use_live_words=True)
    events = await run(session)
    assert [req["text"] for req in speech.asked] == ["Теперь вижу"]
    assert [e.audio for e in events if e.kind == "audio"] == CLONE_AUDIO
    assert not replier.asked


async def test_her_reply_is_written_by_the_text_model_and_spoken_by_the_clone():
    speech, replier = Speech(), Replier()
    events = await run(make(Live(her_turn()), speech, replier))
    assert kinds(events) == ["transcript_in", "transcript_out", "audio", "audio",
                             "turn_complete", "done"]
    assert events[1].text == "Привет! Да вот, завтракаю."         # not the live model's words
    assert [e.audio for e in events if e.kind == "audio"] == CLONE_AUDIO   # no live audio
    [asked] = replier.asked
    assert asked["model"] == CALL_REPLY_MODEL
    assert asked["system"] == "Ты Дима." + REPLY_RULE
    assert asked["turns"] == [("user", "Привет, как дела?")]
    assert speech.asked == [{"text": "Привет! Да вот, завтракаю.", "voice": CLONE,
                             "model": CALL_TTS_MODEL}]


async def test_every_turn_of_the_call_is_spoken_by_the_clone():
    """After her first clone turn ends, the next live turn starts a new reply (the turn end
    of the live model reaches the wrapper: docs/broker.md, `turn_complete`)."""
    speech, replier = Speech(), Replier()
    events = await run(make(Live([*her_turn(), 0.1, *her_turn(text="второй живой")]), speech,
                            replier))
    assert len(replier.asked) == 2 and len(speech.asked) == 2
    assert [e.text for e in events if e.kind == "transcript_out"] == [replier.text] * 2
    assert all(e.audio != LIVE_AUDIO for e in events if e.kind == "audio")
    assert replier.asked[1]["turns"][-2:] == [("model", replier.text),
                                              ("user", "Привет, как дела?")]


async def test_the_turn_ends_after_her_last_clone_words():
    """The live model ended its turn long before the clone finished speaking."""
    hold = asyncio.Event()
    speech = Speech(hold=hold)
    session = make(Live(her_turn()), speech, Replier())
    out: list[LiveEvent] = []

    async def read():
        async for event in session.events():
            out.append(event)
    reader = asyncio.ensure_future(read())
    await asyncio.sleep(0.05)
    assert kinds(out) == ["transcript_in", "transcript_out", "audio"]   # no turn end yet
    hold.set()
    await asyncio.wait_for(reader, 2)
    assert kinds(out)[-2:] == ["turn_complete", "done"] and kinds(out).count("audio") == 2


async def test_the_dialogue_keeps_what_was_really_said_and_the_memory_she_found():
    replier = Replier()
    session = make(Live(her_turn()), Speech(), replier)
    await session.send_tool_result("t1", "Живёт в Днепре с 2019 года.")
    await run(session)
    assert session.dialogue.turns()[-1] == ("model", "Привет! Да вот, завтракаю.")
    memory = replier.asked[0]["turns"][0]
    assert memory[0] == "user" and MEMORY_PREFIX + "Живёт в Днепре" in memory[1]
    assert session.session.tool_results == [("t1", "Живёт в Днепре с 2019 года.")]


# ─── the live voice answers instead ──────────────────────────────────────


@pytest.mark.parametrize("speech, replier, closed_for", [
    (Speech(error=BrokerHttpError("speech stream: HTTP 503: no paid key", retryable=False,
                                  status=503)), Replier(), QUOTA_BLOCK_S),
    (Speech(error=BrokerHttpError("speech stream: HTTP 502: speech failed: rate_limited",
                                  retryable=True, status=502)), Replier(), RATE_BLOCK_S),
    (Speech(), Replier(error=PortError("voice reply: HTTP 502: voice reply failed: "
                                       "provider_error")), 0.0),
])
async def test_a_failure_or_a_refused_quota_and_the_live_voice_answers_at_once(
        speech, replier, closed_for):
    clock = Clock()
    gate = CloneGate(clock)
    events = await run(make(Live(her_turn()), speech, replier, gate=gate, clock=clock))
    assert kinds(events) == ["transcript_in", "audio", "transcript_out", "turn_complete", "done"]
    assert events[1].audio == LIVE_AUDIO and events[2].text == "живой текст"
    assert gate.until == clock.now + closed_for if closed_for else gate.is_open()


async def test_a_late_reply_gives_way_to_the_live_voice(monkeypatch):
    monkeypatch.setattr(cv, "CLONE_DEADLINE_S", 0.05)
    events = await run(make(Live(her_turn(pause=0.2)), Speech(), Replier(delay=1.0)))
    assert kinds(events) == ["transcript_in", "audio", "transcript_out", "turn_complete", "done"]
    assert events[1].audio == LIVE_AUDIO


async def test_a_closed_clone_skips_the_text_model_for_the_next_turns():
    clock = Clock()
    gate = CloneGate(clock)
    gate.close_for(QUOTA_BLOCK_S)
    replier = Replier()
    events = await run(make(Live(her_turn()), Speech(), replier, gate=gate, clock=clock))
    assert replier.asked == []
    assert kinds(events) == ["transcript_in", "audio", "transcript_out", "turn_complete", "done"]
    clock.now += QUOTA_BLOCK_S
    assert gate.is_open()


@pytest.mark.parametrize("error, seconds", [
    (BrokerHttpError("x: HTTP 503", retryable=False, status=503), QUOTA_BLOCK_S),
    (PortError("speech stream: HTTP 502: speech failed: budget"), QUOTA_BLOCK_S),
    (BrokerHttpError("x: HTTP 502: speech failed: rate_limited", retryable=True, status=502),
     RATE_BLOCK_S),
    (TimeoutError(), 0.0),
    (PortError("speech stream: HTTP 502: speech failed: provider_error"), 0.0),
])
def test_how_long_a_failure_closes_the_clone(error, seconds):
    assert block_seconds(error) == seconds


# ─── he talks over her ───────────────────────────────────────────────────


async def test_the_live_models_interruption_stops_the_clone():
    hold = asyncio.Event()
    speech = Speech(hold=hold)
    live = Live([LiveEvent("transcript_in", text="Привет"),
                 LiveEvent("audio", audio=LIVE_AUDIO), 0.05,
                 LiveEvent("interrupted"), LiveEvent("turn_complete")])
    events = await run(make(live, speech, Replier()))
    assert kinds(events) == ["transcript_in", "transcript_out", "audio", "interrupted",
                             "turn_complete", "done"]
    assert speech.stopped                                      # the rest is never spoken


async def test_his_words_over_her_trailing_clone_words_stop_her():
    clock = Clock()
    live = Live([*her_turn(), 0.05, LiveEvent("transcript_in", text="Подожди")])
    events = await run(make(live, Speech(), Replier(), clock=clock))
    assert kinds(events) == ["transcript_in", "transcript_out", "audio", "audio",
                             "turn_complete", "interrupted", "transcript_in", "done"]


async def test_his_words_while_her_reply_is_still_written_stop_it():
    """The live model ended its turn, the text model has not answered yet, he talks again:
    the reply is dropped, nothing of it is spoken."""
    replier = Replier(delay=0.2)
    live = Live([*her_turn(), 0.05, LiveEvent("transcript_in", text="Алло, слышишь?")])
    events = await run(make(live, Speech(), replier))
    assert kinds(events) == ["transcript_in", "interrupted", "transcript_in", "done"]


async def test_his_words_after_her_clone_words_were_heard_stop_nothing():
    clock = Clock()

    class Later(Live):
        async def events(self):
            async for event in super().events():
                if event.kind == "transcript_in" and event.text == "Ещё вопрос":
                    clock.now += 5                       # her 0.2 s were heard long ago
                yield event
    live = Later([*her_turn(), 0.05, LiveEvent("transcript_in", text="Ещё вопрос")])
    events = await run(make(live, Speech(), Replier(), clock=clock))
    assert "interrupted" not in kinds(events)


def test_a_long_turn_is_cut_to_the_brokers_limit_keeping_its_newest_words():
    """Dot #8943: the Broker takes at most 2000 characters a turn (/v1/voice/reply)."""
    dialogue = Dialogue()
    dialogue.add("user", "старое " * 400 + "последний вопрос?")
    [(role, text)] = dialogue.turns()
    assert role == "user" and len(text) == cv.MAX_TURN_CHARS == 2000
    assert text.endswith("последний вопрос?")


# The Broker's /v1/voice/reply contract (AIbroker#210, routes/voice_reply.py): what it refuses
# with 422. Kept here as numbers so a change on either side breaks this test.
BROKER_MAX_TURN_CHARS, BROKER_MAX_TURNS, BROKER_MAX_SYSTEM_CHARS = 2000, 60, 60_000


class ContractReplier(Replier):
    """Answers like the Broker would: 422 for a request outside its contract."""

    async def reply(self, *, system: str, turns: Sequence[tuple[str, str]], model: str,
                    max_tokens: int = 200) -> str:
        bad = (len(system) > BROKER_MAX_SYSTEM_CHARS or not 1 <= len(turns) <= BROKER_MAX_TURNS
               or any(not 1 <= len(text) <= BROKER_MAX_TURN_CHARS for _, text in turns)
               or any(role not in ("user", "model") for role, _ in turns))
        if bad:
            self.asked.append({"refused": True})
            raise BrokerHttpError("voice reply: HTTP 422: invalid body", retryable=False,
                                  status=422)
        return await super().reply(system=system, turns=turns, model=model,
                                   max_tokens=max_tokens)


async def test_a_long_unbroken_turn_of_his_stays_inside_the_brokers_contract():
    """Dot #9419: he talks for minutes without a pause (one transcript line, no spaces to
    cut at), several turns in a row: every reply request is accepted, none is refused
    with 422, and her clone speaks every turn."""
    replier, speech = ContractReplier(), Speech()
    endless = "а" * 3000 + " " + "слово " * 900                      # ~8400 chars, one turn
    script: list[LiveEvent | float] = []
    for _ in range(3):
        script += [LiveEvent("transcript_in", text=endless), LiveEvent("audio", audio=LIVE_AUDIO),
                   LiveEvent("transcript_out", text="живой"), LiveEvent("turn_complete"), 0.05]
    events = await run(make(Live(script), speech, replier))
    assert [a for a in replier.asked if a.get("refused")] == []
    assert len(replier.asked) == 3 and len(speech.asked) == 3
    assert [e.text for e in events if e.kind == "transcript_out"] == [replier.text] * 3
    longest = max(len(text) for a in replier.asked for _, text in a["turns"])
    assert longest == BROKER_MAX_TURN_CHARS == cv.MAX_TURN_CHARS


def test_the_dialogue_starts_with_him_and_joins_pieces():
    dialogue = Dialogue()
    dialogue.add("model", "Алло?")
    dialogue.add("user", "Привет, ")
    dialogue.add("user", "как дела?")
    assert dialogue.turns() == [("user", cv.CALL_START), ("model", "Алло?"),
                                ("user", "Привет, как дела?")]


# ─── through the call service ────────────────────────────────────────────


async def test_a_call_with_the_switch_on_is_spoken_by_her_clone(db, sessions, clock):
    world = await seed_world(db)
    session = FakeLiveSession([LiveEvent("transcript_in", text="Привет"),
                               LiveEvent("audio", audio=LIVE_AUDIO),
                               LiveEvent("transcript_out", text="живой текст"),
                               LiveEvent("turn_complete")], end=True)
    speech, replier = Speech(), Replier(text="Здорово! Рад слышать.")
    # Let the bridge drain the audio. TTS finishing alone does not mean the call played it.
    call = FakeIncomingCall(frames=[SILENCE_20MS] * 4, hang_up=asyncio.Event())
    service = CallService(
        sessions=sessions, settings=settings(), clock=clock, live=FakeLive(session),
        inbox=FakeChatResolver(), tasks=FakeTasks(), sleep=RecordingSleep(),
        context=FakeContextBuilder(context=FakeCallContext(clone_voice=CLONE)),
        uniform=lambda low, high: low, speech=speech, replier=replier,
        gate=CloneGate(Clock()))
    assert await service.handle(world.channel.id, call) == CallStatus.ENDED
    [row] = await call_rows(db)
    assert [(line["who"], line["text"]) for line in row.transcript] == [
        ("client", "Привет"), ("persona", "Здорово! Рад слышать.")]
    assert speech.asked[0]["voice"] == CLONE
    assert replier.asked[0]["system"].startswith("Ты Марина.")


async def test_the_facts_found_while_the_phone_rang_reach_the_live_model_and_the_clone(
        db, sessions, clock):
    """Astra #9312: the live model is opened with the call context plus the facts looked up
    while the phone rang; her clone's text model must get the same system, not the bare one."""
    world = await seed_world(db)
    session = FakeLiveSession([LiveEvent("transcript_in", text="Привет"),
                               LiveEvent("audio", audio=LIVE_AUDIO),
                               LiveEvent("transcript_out", text="живой текст"),
                               LiveEvent("turn_complete")])
    speech, replier = Speech(), Replier()
    live = FakeLive(session)
    call = FakeIncomingCall(frames=[SILENCE_20MS] * 4, hang_up=speech.spoken)
    service = CallService(
        sessions=sessions, settings=settings(), clock=clock, live=live,
        inbox=FakeChatResolver(), tasks=FakeTasks(), sleep=RecordingSleep(),
        context=FakeContextBuilder(context=FakeCallContext(clone_voice=CLONE)),
        uniform=lambda low, high: low, speech=speech, replier=replier, gate=CloneGate(Clock()))

    async def with_facts(ctx, facts):
        return dataclasses.replace(ctx, system=ctx.system + "\nФАКТ-МАРКЕР-0451"), []
    service.with_facts = with_facts                      # type: ignore[method-assign]
    assert await service.handle(world.channel.id, call) == CallStatus.ENDED
    assert "ФАКТ-МАРКЕР-0451" in live.opened[0]["system"]
    assert "ФАКТ-МАРКЕР-0451" in replier.asked[0]["system"]


async def test_a_call_with_the_switch_off_never_asks_the_clone(db, sessions, clock):
    world = await seed_world(db)
    session = FakeLiveSession([LiveEvent("transcript_in", text="Привет"),
                               LiveEvent("transcript_out", text="живой текст")])
    speech, replier = Speech(), Replier()
    call = FakeIncomingCall(frames=[SILENCE_20MS] * 4, hang_up=session.emitted)
    service = CallService(
        sessions=sessions, settings=settings(), clock=clock, live=FakeLive(session),
        inbox=FakeChatResolver(), tasks=FakeTasks(), sleep=RecordingSleep(),
        context=FakeContextBuilder(), uniform=lambda low, high: low,
        speech=speech, replier=replier)
    assert await service.handle(world.channel.id, call) == CallStatus.ENDED
    assert speech.asked == [] and replier.asked == []
    [row] = await call_rows(db)
    assert row.transcript[-1]["text"] == "живой текст"
