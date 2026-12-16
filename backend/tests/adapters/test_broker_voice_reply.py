"""BrokerVoiceReply: the text of her spoken reply in a call (docs/calls.md «Клон в звонке»)."""
from __future__ import annotations

import httpx
import pytest
import respx

from sim.adapters.broker.http import BrokerHttp
from sim.adapters.broker.voice_reply import WORKFLOW, BrokerVoiceReply
from sim.ports import PortError
from tests.adapters.helpers import sent_json


async def test_reply_sends_the_dialogue_and_returns_the_text(
        http: BrokerHttp, broker: respx.MockRouter) -> None:
    post = broker.post("/v1/voice/reply").mock(return_value=httpx.Response(
        200, json={"text": " Привет! Да вот, завтракаю. ", "model": "gemini/gemini-3.5-flash-lite",
                   "tokens_in": 7000, "tokens_out": 9, "cost_usd": 0.0007,
                   "latency_ms": 480, "request_id": 77}))
    text = await BrokerVoiceReply(http).reply(
        system="Ты Дима.", turns=[("user", "Привет!"), ("model", "Алло?")],
        model="gemini/gemini-3.5-flash-lite")
    assert text == "Привет! Да вот, завтракаю."
    assert sent_json(post) == {
        "system": "Ты Дима.", "model": "gemini/gemini-3.5-flash-lite", "max_tokens": 200,
        "workflow": WORKFLOW, "turns": [{"role": "user", "text": "Привет!"},
                                        {"role": "model", "text": "Алло?"}]}


@pytest.mark.parametrize("response", [
    httpx.Response(503, json={"detail": "no paid gemini key"}),
    httpx.Response(502, json={"detail": "voice reply failed: rate_limited"}),
    httpx.Response(200, json={"text": "  "}),
])
async def test_any_failure_is_a_port_error(http: BrokerHttp, broker: respx.MockRouter,
                                           response: httpx.Response) -> None:
    broker.post("/v1/voice/reply").mock(return_value=response)
    with pytest.raises(PortError):
        await BrokerVoiceReply(http).reply(system="s", turns=[("user", "a")], model="m")
