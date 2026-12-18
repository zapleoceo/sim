"""Chat routes and fallback (routing.py): a spent provider or subscription does not fail a call."""
from __future__ import annotations

import httpx
import pytest
import respx

from sim.adapters.broker.chat import BrokerLlm
from sim.adapters.broker.http import BrokerHttp, BrokerHttpError, CancelUnconfirmed, JobFailed
from sim.adapters.broker.routing import (
    ChatRouting,
    Route,
    chat_routes,
    falls_back,
    is_access_denial,
)
from sim.config import Settings
from sim.ports import ChatMessage, ChatPart, PortError
from tests.adapters.helpers import FakeTime, done, failed, pending, sent_json, submitted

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
    for status in (404, 429, 503):
        assert falls_back(BrokerHttpError("x", retryable=status >= 429, status=status))
    assert falls_back(PortError("chat job 7 error: quota_exhausted"))
    assert not falls_back(CancelUnconfirmed("x", job_id="7"))


def forbidden(payload: object) -> BrokerHttpError:
    return BrokerHttpError("x", retryable=False, status=403, payload=payload)


POLICY = ("model_not_allowed", "account_not_allowed", "agent_policy_missing",
          "agent_project_not_allowed", "project_not_allowed")


def test_403_on_the_key_scope_falls_back_but_access_denial_stops() -> None:
    scope = forbidden({"detail": "project lacks scope: llm:vision"})
    assert falls_back(scope)
    assert not is_access_denial(scope)
    # Policy decisions, data or project access refused, or a 403 that does not say why:
    # never another provider.
    for payload in (*({"error": code} for code in POLICY),
                    {"detail": "access to this project's data is denied"},
                    {"detail": "Not permitted"}, {"error": "permission_denied"},
                    {"detail": "x project lacks scope: llm:vision"}, None, "forbidden"):
        assert is_access_denial(forbidden(payload))
        assert not falls_back(forbidden(payload))


def test_policy_denial_in_a_job_result_stops() -> None:
    for code in POLICY:
        denial = JobFailed(f"chat job 7 error: {code}", retryable=False, code=code)
        assert is_access_denial(denial)
        assert not falls_back(denial)
    assert falls_back(JobFailed("chat job 7 error: quota_exhausted", retryable=False,
                                code="quota_exhausted"))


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


class SlowJob:
    """Job 7 at a fake Broker: running past its budget until cancelled; `on_cancel` is the
    cancel answer and `after_cancel` what a poll reports from then on."""

    def __init__(self, broker: respx.MockRouter, *, on_cancel: dict[str, object] | None,
                 after_cancel: httpx.Response, before_cancel: httpx.Response | None = None,
                 ) -> None:
        self.cancelled = False
        self.before_cancel = before_cancel or pending(7, poll_after_s=10)
        self.after_cancel = after_cancel
        self.on_cancel = on_cancel
        self.get = broker.get("/v1/jobs/7").mock(side_effect=self.poll)
        self.cancel = broker.post("/v1/jobs/7/cancel").mock(side_effect=self.cancelling)

    def poll(self, request: httpx.Request) -> httpx.Response:
        return self.after_cancel if self.cancelled else self.before_cancel

    def cancelling(self, request: httpx.Request) -> httpx.Response:
        if self.on_cancel is None:      # the cancel request itself fails
            return httpx.Response(500, json={"detail": "db down"})
        self.cancelled = True
        return httpx.Response(200, json=self.on_cancel)


async def test_job_done_after_its_budget_is_the_answer(
        http: BrokerHttp, broker: respx.MockRouter, fake_time: FakeTime) -> None:
    """The budget ran out just as the job finished: its answer is taken, nothing else runs."""
    post = broker.post("/v1/jobs").mock(side_effect=[submitted(7), submitted(8)])
    late: list[float] = []

    def poll(request: httpx.Request) -> httpx.Response:
        # The last poll inside the budget (subscription_budget_s=120) still sees it running;
        # the check right after the timeout sees it done.
        if fake_time.now >= 1000.0 + 120.0:
            late.append(fake_time.now)
        return done(7, text="late", cost_usd=0.01) if len(late) > 1 else pending(7, 10)

    broker.get("/v1/jobs/7").mock(side_effect=poll)
    cancel = broker.post("/v1/jobs/7/cancel").mock(return_value=httpx.Response(200, json={}))
    result = await BrokerLlm(http, routing=ON).chat(model=CODEX, messages=TEXT)
    assert (result.text, result.usage.job_id, result.usage.cost_usd) == ("late", "7", 0.01)
    assert "sim_fallback" not in result.raw
    assert cancel.call_count == 0
    assert post.call_count == 1                 # no second job, no second charge


async def test_cancel_race_job_finishes_at_the_cancel(
        http: BrokerHttp, broker: respx.MockRouter) -> None:
    """Cancel lands as the job finishes (already_terminal, done): its answer is taken and the
    fallback route is never called."""
    post = broker.post("/v1/jobs").mock(side_effect=[submitted(7), submitted(8)])
    job = SlowJob(broker, on_cancel={"job_id": 7, "state": "already_terminal",
                                     "status": "done"},
                  after_cancel=done(7, text="raced", cost_usd=0.02))
    result = await BrokerLlm(http, routing=ON).chat(model=CODEX, messages=TEXT)
    assert (result.text, result.usage.job_id) == ("raced", "7")
    assert job.cancel.call_count == 1
    assert post.call_count == 1                 # no second job, no second charge


async def test_cancel_requested_job_that_still_finishes_is_the_answer(
        http: BrokerHttp, broker: respx.MockRouter) -> None:
    post = broker.post("/v1/jobs").mock(side_effect=[submitted(7), submitted(8)])
    SlowJob(broker, on_cancel={"job_id": 7, "state": "cancel_requested", "status": "running"},
            after_cancel=done(7, text="finished anyway"))
    result = await BrokerLlm(http, routing=ON).chat(model=CODEX, messages=TEXT)
    assert result.text == "finished anyway"
    assert post.call_count == 1


async def test_confirmed_cancel_then_fallback(http: BrokerHttp,
                                              broker: respx.MockRouter) -> None:
    post = broker.post("/v1/jobs").mock(side_effect=[submitted(7), submitted(8)])
    SlowJob(broker, on_cancel={"job_id": 7, "state": "cancel_requested", "status": "running"},
            after_cancel=httpx.Response(200, json={"job_id": 7, "status": "cancelled"}))
    broker.get("/v1/jobs/8").mock(return_value=done(8, text="ok"))
    result = await BrokerLlm(http, routing=ON).chat(model=CODEX, messages=TEXT)
    assert result.text == "ok"
    assert result.raw["sim_fallback"]["attempt"] == 1
    assert post.call_count == 2


async def test_unconfirmed_cancel_stops_the_call(http: BrokerHttp,
                                                 broker: respx.MockRouter) -> None:
    """Still running after the cancel's confirm budget: no second route (it would pay twice)."""
    post = broker.post("/v1/jobs").mock(side_effect=[submitted(7), submitted(8)])
    SlowJob(broker, on_cancel={"job_id": 7, "state": "cancel_requested", "status": "running"},
            after_cancel=httpx.Response(200, json={"job_id": 7, "status": "running",
                                                   "poll_after_s": 5}))
    with pytest.raises(CancelUnconfirmed) as info:
        await BrokerLlm(http, routing=ON).chat(model=CODEX, messages=TEXT)
    assert info.value.job_id == "7"
    assert post.call_count == 1


async def test_failed_cancel_request_stops_the_call(http: BrokerHttp,
                                                    broker: respx.MockRouter) -> None:
    post = broker.post("/v1/jobs").mock(side_effect=[submitted(7), submitted(8)])
    SlowJob(broker, on_cancel=None, after_cancel=pending(7, poll_after_s=10))
    with pytest.raises(CancelUnconfirmed):
        await BrokerLlm(http, routing=ON).chat(model=CODEX, messages=TEXT)
    assert post.call_count == 1


async def test_key_scope_403_falls_back_to_the_chain(http: BrokerHttp,
                                                     broker: respx.MockRouter) -> None:
    post = broker.post("/v1/jobs").mock(side_effect=[
        httpx.Response(403, json={"detail": "project lacks scope: llm:chat"}), submitted(8)])
    broker.get("/v1/jobs/8").mock(return_value=done(8, text="ok"))
    result = await BrokerLlm(http, routing=ON).chat(model="gemini/flash", messages=TEXT)
    assert result.text == "ok"
    assert "model" not in sent_json(post, 1)


async def test_data_access_403_is_not_sent_elsewhere(
        http: BrokerHttp, broker: respx.MockRouter, caplog: pytest.LogCaptureFixture) -> None:
    post = broker.post("/v1/jobs").mock(side_effect=[
        httpx.Response(403, json={"detail": "access to this project's data is denied"}),
        submitted(8)])
    with pytest.raises(BrokerHttpError) as info:
        await BrokerLlm(http, routing=ON).chat(model="gemini/flash", messages=TEXT,
                                               label="memory")
    assert info.value.status == 403
    assert post.call_count == 1                 # the same data went to no other route
    assert "refused by access or policy, not sent to another route" in caplog.text


@pytest.mark.parametrize("code", POLICY)
async def test_policy_403_is_not_retried_on_another_route(
        http: BrokerHttp, broker: respx.MockRouter, code: str) -> None:
    post = broker.post("/v1/jobs").mock(side_effect=[
        httpx.Response(403, json={"error": code}), submitted(8)])
    with pytest.raises(BrokerHttpError) as info:
        await BrokerLlm(http, routing=ON).chat(model=CODEX, messages=TEXT)
    assert info.value.status == 403
    assert post.call_count == 1                 # no second route


@pytest.mark.parametrize("code", POLICY)
async def test_policy_denial_in_the_job_result_is_not_retried_on_another_route(
        http: BrokerHttp, broker: respx.MockRouter, code: str,
        caplog: pytest.LogCaptureFixture) -> None:
    post = broker.post("/v1/jobs").mock(side_effect=[submitted(7), submitted(8)])
    broker.get("/v1/jobs/7").mock(return_value=failed(
        7, error="outside the project's agent policy", error_code=code))
    with pytest.raises(JobFailed) as info:
        await BrokerLlm(http, routing=ON).chat(model=CODEX, messages=TEXT)
    assert info.value.code == code
    assert post.call_count == 1                 # no second route
    assert "refused by access or policy" in caplog.text


async def test_policy_denial_found_after_a_timeout_is_not_retried(
        http: BrokerHttp, broker: respx.MockRouter, fake_time: FakeTime) -> None:
    """The job ended with a policy denial just past its budget: settle reports it, the call
    stops, no cancel and no second route."""
    post = broker.post("/v1/jobs").mock(side_effect=[submitted(7), submitted(8)])
    late: list[float] = []

    def poll(request: httpx.Request) -> httpx.Response:
        if fake_time.now >= 1000.0 + 120.0:    # past subscription_budget_s
            late.append(fake_time.now)
        if len(late) > 1:                       # settle's check, after the JobTimeout
            return failed(7, error="outside the project's agent policy",
                          error_code="model_not_allowed")
        return pending(7, poll_after_s=10)

    broker.get("/v1/jobs/7").mock(side_effect=poll)
    cancel = broker.post("/v1/jobs/7/cancel").mock(return_value=httpx.Response(200, json={}))
    with pytest.raises(JobFailed) as info:
        await BrokerLlm(http, routing=ON).chat(model=CODEX, messages=TEXT)
    assert info.value.code == "model_not_allowed"
    assert len(late) == 2                       # it was settle that saw the denial
    assert cancel.call_count == 0
    assert post.call_count == 1
