"""Chat routes and fallback (routing.py): a spent provider or subscription does not fail a call."""
from __future__ import annotations

import httpx
import pytest
import respx

from sim.adapters.broker.chat import BrokerLlm
from sim.adapters.broker.http import BrokerHttp, BrokerHttpError
from sim.adapters.broker.routing import ChatRouting, Route, chat_routes, falls_back
from sim.config import Settings
from sim.ports import ChatMessage, ChatPart, PortError
from tests.adapters.helpers import done, failed, pending, sent_json, submitted

SCHEMA = {"type": "object", "properties": {"facts": {"type": "array"}}}
TEXT = [ChatMessage(role="user", parts=[ChatPart(text="hi")])]
PHOTO = [ChatMessage(role="user", parts=[ChatPart(text="what"),
                                         ChatPart(data=b"jpg", mime="image/jpeg")])]
CODEX = "codex-sub/gpt-6.1-sol"
QUOTA = "quota_exhausted: You've hit your usage limit."
ON = ChatRouting(fallback=True, subscription_budget_s=120.0)


def test_subscription_text_pin_then_api_lane() -> None:
    assert chat_routes(CODEX, TEXT, SCHEMA, ON) == [
        Route("chat:smart", CODEX, budget_s=120.0), Route("structured")]
    assert chat_routes(CODEX, TEXT, None, ON)[1] == Route("chat:smart")


def test_text_lane_takes_subscription_calls_unpinned() -> None:
    routing = ChatRouting(fallback=True, text_lane="chat:batch", text_queue="sim-batch")
    assert chat_routes(CODEX, TEXT, SCHEMA, routing) == [
        Route("chat:batch", queue="sim-batch")]


def test_api_pin_then_chain_and_vision_then_chain() -> None:
    assert chat_routes("gemini/flash", TEXT, SCHEMA, ON) == [
        Route("structured", "gemini/flash"), Route("structured")]
    assert chat_routes(CODEX, PHOTO, None, ON) == [Route("vision", CODEX), Route("vision")]


def test_unpinned_call_is_one_route() -> None:
    assert chat_routes("", TEXT, None, ON) == [Route("chat:smart")]


def test_fallback_off_keeps_only_the_first_route() -> None:
    assert chat_routes(CODEX, TEXT, SCHEMA, ChatRouting()) == [Route("chat:smart", CODEX)]


def test_request_errors_do_not_fall_back() -> None:
    for status in (400, 401, 413, 422):
        assert not falls_back(BrokerHttpError("x", retryable=False, status=status))
    for status in (403, 404, 429, 503):
        assert falls_back(BrokerHttpError("x", retryable=status >= 429, status=status))
    assert falls_back(PortError("chat job 7 error: quota_exhausted"))


def test_settings_build_routing() -> None:
    routing = ChatRouting.from_settings(Settings(
        broker_text_lane=" chat:batch ", broker_text_queue="", broker_subscription_budget_s=0))
    assert routing == ChatRouting(fallback=True, text_lane="chat:batch",
                                  subscription_budget_s=None)


async def test_spent_subscription_answers_from_the_api_lane(
        http: BrokerHttp, broker: respx.MockRouter) -> None:
    post = broker.post("/v1/jobs").mock(side_effect=[submitted(7), submitted(8)])
    broker.get("/v1/jobs/7").mock(return_value=failed(7, error=QUOTA))
    broker.get("/v1/jobs/8").mock(return_value=done(
        8, text='{"facts": []}', model="gemini/gemini-3.5-flash"))
    result = await BrokerLlm(http, routing=ON).chat(
        model=CODEX, messages=TEXT, json_schema=SCHEMA, label="memory")
    assert result.text == '{"facts": []}'
    assert result.usage.model == "gemini/gemini-3.5-flash"
    assert result.usage.job_id == "8"
    assert result.raw["sim_fallback"] == {"attempt": 1, "capability": "structured",
                                          "pinned": None}
    first, second = sent_json(post, 0), sent_json(post, 1)
    assert post.calls[0].request.url.params["capability"] == "chat:smart"
    assert first["model"] == CODEX
    assert post.calls[1].request.url.params["capability"] == "structured"
    assert "model" not in second
    assert second["response_format"] == first["response_format"]   # the schema goes along
    assert second["max_tokens"] == 4096


async def test_stuck_subscription_gives_way_after_its_budget(
        http: BrokerHttp, broker: respx.MockRouter) -> None:
    broker.post("/v1/jobs").mock(side_effect=[submitted(7), submitted(8)])
    broker.get("/v1/jobs/7").mock(return_value=pending(7, poll_after_s=10))
    broker.get("/v1/jobs/8").mock(return_value=done(8, text="ok"))
    cancel = broker.post("/v1/jobs/7/cancel").mock(return_value=httpx.Response(
        200, json={"job_id": 7, "state": "cancelled"}))
    result = await BrokerLlm(http, routing=ON).chat(model=CODEX, messages=TEXT)
    assert result.text == "ok"
    assert cancel.call_count == 1               # the abandoned subscription job is dropped


async def test_pinned_api_model_down_answers_from_the_chain(
        http: BrokerHttp, broker: respx.MockRouter) -> None:
    post = broker.post("/v1/jobs").mock(side_effect=[
        httpx.Response(503, json={"detail": "all keys of gemini/flash exhausted"}),
        submitted(8)])
    broker.get("/v1/jobs/8").mock(return_value=done(8, text="ok", model="groq/x"))
    result = await BrokerLlm(http, routing=ON).chat(model="gemini/flash", messages=TEXT,
                                                    key_tier="paid")
    assert result.text == "ok"
    assert sent_json(post, 1)["key_tier"] == "paid"
    assert "model" not in sent_json(post, 1)


async def test_text_lane_sends_batch_with_queue(http: BrokerHttp,
                                                broker: respx.MockRouter) -> None:
    routing = ChatRouting(fallback=True, text_lane="chat:batch", text_queue="sim-batch")
    post = broker.post("/v1/jobs").mock(return_value=submitted())
    broker.get("/v1/jobs/7").mock(return_value=done(text="{}"))
    await BrokerLlm(http, routing=routing).chat(model=CODEX, messages=TEXT,
                                                json_schema=SCHEMA, label="life")
    params = post.calls.last.request.url.params
    assert (params["capability"], params["queue"]) == ("chat:batch", "sim-batch")
    body = sent_json(post)
    assert "model" not in body
    assert body["response_format"]["type"] == "json_schema"


async def test_bad_request_is_not_retried_elsewhere(http: BrokerHttp,
                                                    broker: respx.MockRouter) -> None:
    post = broker.post("/v1/jobs").mock(return_value=httpx.Response(
        400, json={"detail": "json_schema_problem"}))
    with pytest.raises(BrokerHttpError) as info:
        await BrokerLlm(http, routing=ON).chat(model="gemini/flash", messages=TEXT,
                                               json_schema=SCHEMA)
    assert info.value.status == 400
    assert post.call_count == 1


async def test_last_route_error_is_raised(http: BrokerHttp, broker: respx.MockRouter) -> None:
    broker.post("/v1/jobs").mock(side_effect=[submitted(7), submitted(8)])
    broker.get("/v1/jobs/7").mock(return_value=failed(7, error=QUOTA))
    broker.get("/v1/jobs/8").mock(return_value=failed(8, error="no provider",
                                                      error_code="capacity_busy"))
    with pytest.raises(PortError, match="job 8") as info:
        await BrokerLlm(http, routing=ON).chat(model=CODEX, messages=TEXT)
    assert info.value.retryable is True
