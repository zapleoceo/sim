"""SIM ↔ Broker, end to end, for `recall` (docs/calls.md; Dot #8553). Real code of both sides —
SIM's `BrokerLive`, `AudioBridge`, `CallRecall`, `call_facts`; the Broker's start validation,
`GeminiLiveSession` and `relay` — joined by an in-memory socket, with a scripted model in place
of Gemini and a fake memory. No network, no database, no provider, no cost.

Runs only in `.github/workflows/contract-broker.yml`, where the Broker is checked out at a
pinned commit and installed; elsewhere it is skipped. Not covered: the Broker's key choice,
budget booking and its `ready`/`done` frames (they need its database) — `serve` stands in."""
from __future__ import annotations

import asyncio
import json
from functools import partial
from typing import Any

import pytest

pytest.importorskip("aibroker", reason="the Broker is installed only in the contract workflow")

from aibroker.providers.gemini_live import GeminiLiveSession  # noqa: E402
from aibroker.routes.live import SocketClient, _read_start  # noqa: E402
from aibroker.services.live_service import relay  # noqa: E402

from sim.adapters.broker.live import BrokerLive  # noqa: E402
from sim.config import Settings  # noqa: E402
from sim.ports import OwnMessage  # noqa: E402
from sim.services.memory.life import CallFactsAsk, call_facts  # noqa: E402
from sim.telegram.calls.bridge import AudioBridge  # noqa: E402
from sim.telegram.calls.service import CallService  # noqa: E402
from tests.fakes.telegram import FakeCallContext, FakeIncomingCall  # noqa: E402

MODEL = "gemini/test-live"
QUESTION = "где ты сейчас живёшь?"
FRAME = b"\x00\x00" * 960                   # 20 ms of 48 kHz silence
CLOSED = object()


class Pipe:
    """One WebSocket: SIM's side is this object, the Broker's side is `server`."""

    def __init__(self) -> None:
        self.to_broker: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.to_sim: asyncio.Queue[Any] = asyncio.Queue()
        self.sent_by_sim: list[dict[str, Any]] = []
        self.server = ServerSide(self)

    async def send(self, message: str | bytes) -> None:
        if isinstance(message, bytes):
            await self.to_broker.put({"type": "websocket.receive", "bytes": message})
            return
        self.sent_by_sim.append(json.loads(message))
        await self.to_broker.put({"type": "websocket.receive", "text": message})

    async def recv(self) -> Any:
        return await self.to_sim.get()

    async def close(self) -> None:
        await self.to_broker.put({"type": "websocket.disconnect"})

    def __aiter__(self) -> Pipe:
        return self

    async def __anext__(self) -> Any:
        item = await self.to_sim.get()
        if item is CLOSED:
            raise StopAsyncIteration
        return item


class ServerSide:
    """What the Broker's `SocketClient` needs of a Starlette WebSocket."""

    def __init__(self, pipe: Pipe) -> None:
        self.pipe = pipe

    async def receive(self) -> dict[str, Any]:
        return await self.pipe.to_broker.get()

    async def send_bytes(self, data: bytes) -> None:
        await self.pipe.to_sim.put(data)

    async def send_text(self, text: str) -> None:
        await self.pipe.to_sim.put(text)


class Model:
    """Gemini's side of its own socket: hears the caller, asks `recall`, then answers from the
    tool response (or drops the question, `cancels`)."""

    def __init__(self, *, cancels: bool = False) -> None:
        self.cancels = cancels
        self.inbox: asyncio.Queue[str] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []
        self.done = asyncio.Event()
        self.asked = False
        self.audio_while_waiting = 0
        self.say({"setupComplete": {}})

    def say(self, message: dict[str, Any]) -> None:
        self.inbox.put_nowait(json.dumps(message, ensure_ascii=False))

    async def send(self, raw: str) -> None:
        message = json.loads(raw)
        self.sent.append(message)
        if "realtimeInput" in message:
            if not self.asked:
                self.asked = True
                self.say({"serverContent": {"inputTranscription": {"text": QUESTION}}})
                self.say({"toolCall": {"functionCalls": [
                    {"id": "t1", "name": "recall", "args": {"query": "где живёшь"}}]}})
                if self.cancels:
                    asyncio.get_running_loop().call_later(0.05, self.drop)
            elif not any("toolResponse" in m for m in self.sent):
                self.audio_while_waiting += 1
        if "toolResponse" in message:
            result = message["toolResponse"]["functionResponses"][0]["response"]["result"]
            self.answer("я теперь в Дананге" if "Дананг" in result else "не помню точно")

    def drop(self) -> None:
        self.say({"toolCallCancellation": {"ids": ["t1"]}})
        asyncio.get_running_loop().call_later(0.1, self.answer, "ладно")

    def answer(self, text: str) -> None:
        self.say({"serverContent": {"outputTranscription": {"text": text},
                                    "turnComplete": True}})
        asyncio.get_running_loop().call_later(0.05, self.done.set)

    async def recv(self) -> str:
        return await self.inbox.get()

    async def close(self) -> None:
        return None


async def serve(pipe: Pipe, model: Model) -> None:
    """The Broker's `live_endpoint` without its database: its own start validation, upstream
    session and relay."""
    client = SocketClient(pipe.server)
    start = await _read_start(client)
    session = GeminiLiveSession(model, MODEL)
    await session.setup(voice=start.voice, system=start.system, language=start.language,
                        tools=[tool.model_dump() for tool in start.tools] or None)
    await client.send_event({"type": "ready", "model": MODEL})
    if start.greeting:
        await session.send_text(start.greeting)
    _, reason = await relay(session, client, max_seconds=10)
    await client.send_event({"type": "done", "end_reason": reason})
    await pipe.to_sim.put(CLOSED)


class TalkingCall(FakeIncomingCall):
    """The caller's line stays busy until the model is done."""

    async def frames(self) -> Any:
        while not self.hang_up.is_set():
            yield FRAME
            await asyncio.sleep(0.01)
        self._ended = True


class Vera:
    def __init__(self, delay_s: float) -> None:
        self.delay_s, self.asked, self.cancelled = delay_s, [], False

    async def live_messages(self, query: str, *, author_id: int,
                            limit: int) -> list[OwnMessage]:
        self.asked.append(query)
        try:
            await asyncio.sleep(self.delay_s)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return [OwnMessage(day="2026-12-01", text="переехал в Дананг")]


async def run_call(vera: Vera, model: Model, *, enabled: bool) -> tuple[Pipe, Any]:
    pipe = Pipe()

    async def connect(url: str, headers: dict[str, str]) -> Pipe:
        return pipe

    config = Settings(call_live_recall=enabled, vera_memory={2: 18})
    unused: Any = None
    service = CallService(
        sessions=unused, settings=config, clock=unused,
        live=BrokerLive("https://broker.test", "key", connect=connect), inbox=unused,
        context=unused, tasks=unused, memory=partial(call_facts, vera, config))
    ctx = FakeCallContext(facts=CallFactsAsk(2, "привет"), greeting="", model="")
    server = asyncio.ensure_future(serve(pipe, model))
    recall = service.recall_for(ctx)
    session = await service.open_live(ctx, 30, recall)
    call = TalkingCall(hang_up=model.done)
    async with asyncio.timeout(10):
        outcome = await AudioBridge(call, session, max_seconds=8, recall=recall).run()
        await session.finish()
        await server
    return pipe, outcome


async def test_a_recall_goes_to_memory_and_back_into_the_same_call() -> None:
    vera, model = Vera(0.1), Model()

    pipe, outcome = await run_call(vera, model, enabled=True)

    [declaration] = model.sent[0]["setup"]["tools"][0]["functionDeclarations"]
    assert declaration["name"] == "recall" and declaration["parameters"]["required"] == ["query"]
    assert vera.asked == ["где живёшь"]
    [response] = [m for m in model.sent if "toolResponse" in m]
    [answered] = response["toolResponse"]["functionResponses"]
    assert answered["id"] == "t1" and answered["name"] == "recall"
    assert "переехал в Дананг" in answered["response"]["result"]
    assert model.audio_while_waiting > 0             # neither side stopped the caller's audio
    assert [line["text"] for line in outcome.transcript] == [QUESTION, "я теперь в Дананге"]


async def test_a_cancelled_question_stops_the_look_up_and_sends_no_result() -> None:
    vera, model = Vera(5), Model(cancels=True)

    pipe, outcome = await run_call(vera, model, enabled=True)

    assert vera.asked == ["где живёшь"] and vera.cancelled
    assert not [m for m in pipe.sent_by_sim if m["type"] == "tool_result"]
    assert not [m for m in model.sent if "toolResponse" in m]
    assert outcome.transcript[-1]["text"] == "ладно"


async def test_switched_off_no_tool_reaches_the_broker_or_the_model() -> None:
    vera, model = Vera(0), Model()
    model.asked = True                                # it has no tool to call
    asyncio.get_running_loop().call_later(0.2, model.answer, "привет")

    pipe, outcome = await run_call(vera, model, enabled=False)

    assert "tools" not in pipe.sent_by_sim[0] and "tools" not in model.sent[0]["setup"]
    assert "recall" not in pipe.sent_by_sim[0]["system"]
    assert vera.asked == [] and outcome.transcript[-1]["text"] == "привет"
