"""Chat routes and fallback (routing.py): the pinned model only by default; a spent provider
or subscription falls back only to the directions the configuration names."""
from __future__ import annotations

import httpx
import pytest
import respx

from sim.adapters.broker.chat import BrokerLlm
from sim.adapters.broker.http import BrokerHttp, BrokerHttpError, CancelUnconfirmed, JobFailed
from sim.adapters.broker.routing import (
    ChatRouting,
    Direction,
    Route,
    chat_routes,
    falls_back,
    is_access_denial,
    is_budget_cap,
)
from sim.adapters.broker.waiter import JobTimeout
from sim.config import Settings
from sim.ports import ChatMessage, ChatPart, PortError
from tests.adapters.helpers import FakeTime, done, failed, pending, sent_json, submitted

SCHEMA = {"type": "object", "properties": {"facts": {"type": "array"}}}
TEXT = [ChatMessage(role="user", parts=[ChatPart(text="hi")])]
PHOTO = [ChatMessage(role="user", parts=[ChatPart(text="what"),
                                         ChatPart(data=b"jpg", mime="image/jpeg")])]
CODEX = "codex-sub/gpt-6.1-sol"
QUOTA = "quota_exhausted: You've hit your usage limit."
# An explicit allowlist: text may go on to the Broker's `structured` chain, files to `vision`.
ON = ChatRouting(text_fallback=(Direction(chain="structured"),),
                 files_fallback=(Direction(chain="vision"),), subscription_budget_s=120.0)


@pytest.mark.parametrize("model", ["", CODEX, "gemini/gemini-3.5-flash"])
def test_default_is_the_pinned_model_only(model: str) -> None:
    """No routing env: text and files go where the persona pins them and nowhere else."""
    routing = ChatRouting.from_settings(Settings())
    assert (routing.text_fallback, routing.files_fallback, routing.text_lane) == ((), (), "")
    for messages, schema in ((TEXT, SCHEMA), (TEXT, None), (PHOTO, None)):
        routes = chat_routes(model, messages, schema, routing)
        assert len(routes) == 1
        assert routes[0].model == model         # no unpinned route unless it was unpinned
        assert routes[0].budget_s is None       # a subscription waits its usual budget


@pytest.mark.parametrize("messages", [TEXT, PHOTO], ids=["text", "files"])
async def test_default_env_sends_no_second_route_for_text_or_files(
        http: BrokerHttp, broker: respx.MockRouter, messages: list[ChatMessage]) -> None:
    routing = ChatRouting.from_settings(Settings())
    post = broker.post("/v1/jobs").mock(side_effect=[submitted(7), submitted(8)])
    broker.get("/v1/jobs/7").mock(return_value=failed(7, error=QUOTA))
    with pytest.raises(JobFailed):
        await BrokerLlm(http, routing=routing).chat(model=CODEX, messages=messages)
    assert post.call_count == 1                 # the pin only
    assert sent_json(post, 0)["model"] == CODEX


def test_settings_name_the_directions() -> None:
    routing = ChatRouting.from_settings(Settings(
        broker_text_fallback=" gemini/gemini-3.5-flash , chain:structured, gemini, chain: ",
        broker_files_fallback="gemini/gemini-3.5-flash",
        broker_text_lane=" chat:batch ", broker_text_queue="", broker_subscription_budget_s=0))
    assert routing == ChatRouting(
        text_fallback=(Direction(model="gemini/gemini-3.5-flash"), Direction(chain="structured")),
        files_fallback=(Direction(model="gemini/gemini-3.5-flash"),),
        text_lane="chat:batch", subscription_budget_s=None)   # bare "gemini" is no direction


def test_allowlist_routes_only_to_the_listed_directions() -> None:
    routing = ChatRouting(text_fallback=(Direction(model="gemini/gemini-3.5-flash"),),
                          files_fallback=(Direction(model="gemini/gemini-3.5-flash-lite"),),
                          subscription_budget_s=120.0)
    assert chat_routes(CODEX, TEXT, SCHEMA, routing) == [
        Route("chat:smart", CODEX, budget_s=120.0),
        Route("structured", "gemini/gemini-3.5-flash")]
    assert chat_routes("deepseek/chat", TEXT, None, routing) == [
        Route("chat:smart", "deepseek/chat"), Route("chat:smart", "gemini/gemini-3.5-flash")]
    assert chat_routes(CODEX, PHOTO, None, routing) == [
        Route("vision", CODEX), Route("vision", "gemini/gemini-3.5-flash-lite")]
    # Text directions never apply to files, nor files directions to text.
    text_only = ChatRouting(text_fallback=(Direction(model="gemini/gemini-3.5-flash"),))
    assert chat_routes(CODEX, PHOTO, None, text_only) == [Route("vision", CODEX)]


async def test_allowlisted_fallback_goes_to_the_listed_provider_only(
        http: BrokerHttp, broker: respx.MockRouter) -> None:
    routing = ChatRouting(files_fallback=(Direction(model="gemini/gemini-3.5-flash-lite"),))
    post = broker.post("/v1/jobs").mock(side_effect=[submitted(7), submitted(8), submitted(9)])
    broker.get("/v1/jobs/7").mock(return_value=failed(7, error=QUOTA))
    broker.get("/v1/jobs/8").mock(return_value=failed(8, error="no provider",
                                                      error_code="capacity_busy"))
    with pytest.raises(JobFailed, match="job 8"):
        await BrokerLlm(http, routing=routing).chat(model=CODEX, messages=PHOTO)
    assert post.call_count == 2                 # the pin, the one listed model; no chain
    assert [sent_json(post, i).get("model") for i in range(2)] == [
        CODEX, "gemini/gemini-3.5-flash-lite"]
    assert post.calls[1].request.url.params["capability"] == "vision"


def test_chain_direction_is_explicit() -> None:
    assert chat_routes(CODEX, TEXT, SCHEMA, ON) == [
        Route("chat:smart", CODEX, budget_s=120.0), Route("structured")]
    assert chat_routes(CODEX, PHOTO, None, ON) == [Route("vision", CODEX), Route("vision")]


def test_text_lane_takes_subscription_calls_unpinned() -> None:
    routing = ChatRouting(text_lane="chat:batch", text_queue="sim-batch")
    assert chat_routes(CODEX, TEXT, SCHEMA, routing) == [
        Route("chat:batch", queue="sim-batch")]


def test_only_confirmed_provider_failures_rotate() -> None:
    for status in (408, 425, 429, 500, 502, 503, 504):
        assert falls_back(BrokerHttpError("x", retryable=True, status=status))
    assert falls_back(JobFailed("chat job 7 error: quota_exhausted", retryable=False,
                                code="quota_exhausted"))
    assert falls_back(JobTimeout("chat job 7 still pending after 60s", job_id="7"))
    for status in (400, 401, 403, 404, 409, 410, 413, 422):
        assert not falls_back(BrokerHttpError("x", retryable=False, status=status))
    assert not falls_back(BrokerHttpError("chat: ConnectError", retryable=True))  # no answer
    assert not falls_back(PortError("chat: the answer is not JSON", retryable=True))
    assert not falls_back(CancelUnconfirmed("x", job_id="7"))


def forbidden(payload: object) -> BrokerHttpError:
    return BrokerHttpError("x", retryable=False, status=403, payload=payload)


POLICY = ("model_not_allowed", "account_not_allowed", "agent_policy_missing",
          "agent_project_not_allowed", "project_not_allowed")


def test_every_403_stops() -> None:
    # A missing key scope, policy decisions, data or project access refused, or a 403 that does
    # not say why: never another provider.
    for payload in ({"detail": "project lacks scope: llm:vision"},
                    *({"error": code} for code in POLICY),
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
    routing = ChatRouting(text_lane="chat:batch", text_queue="sim-batch")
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


async def test_key_scope_403_is_not_retried_on_another_route(
        http: BrokerHttp, broker: respx.MockRouter, caplog: pytest.LogCaptureFixture) -> None:
    post = broker.post("/v1/jobs").mock(side_effect=[
        httpx.Response(403, json={"detail": "project lacks scope: llm:chat"}), submitted(8)])
    with pytest.raises(BrokerHttpError) as info:
        await BrokerLlm(http, routing=ON).chat(model="gemini/flash", messages=TEXT)
    assert info.value.status == 403
    assert post.call_count == 1                 # a single submit
    assert "stopped (access, policy or budget)" in caplog.text


BUDGET_TEXTS = ("daily budget cap reached — retry after 00:00 UTC",
                "monthly budget cap reached — retry after the 1st of next month, 00:00 UTC")


def test_spent_budget_stops() -> None:
    for text in BUDGET_TEXTS:
        for status in (402, 429, 503):
            http_cap = BrokerHttpError(f"chat chat:smart: HTTP {status}: {text}",
                                       retryable=False, status=status, payload={"detail": text})
            assert is_budget_cap(http_cap) and not falls_back(http_cap)
        job_cap = JobFailed(f"chat job 7 error: {text}", retryable=False, code=text)
        assert is_budget_cap(job_cap) and not falls_back(job_cap)
    cap = BrokerHttpError('chat: HTTP 429: {"error":"request_cap_exhausted"}', retryable=False,
                          status=429, payload={"error": "request_cap_exhausted"})
    assert not falls_back(cap)


@pytest.mark.parametrize("status", [429, 503])
async def test_budget_cap_over_http_is_not_retried_on_another_route(
        http: BrokerHttp, broker: respx.MockRouter, status: int,
        caplog: pytest.LogCaptureFixture) -> None:
    post = broker.post("/v1/jobs").mock(side_effect=[
        httpx.Response(status, json={"detail": BUDGET_TEXTS[0]}), submitted(8)])
    with pytest.raises(BrokerHttpError) as info:
        await BrokerLlm(http, routing=ON).chat(model="gemini/flash", messages=TEXT)
    assert info.value.status == status
    assert post.call_count == 1                 # a single submit
    assert "stopped (access, policy or budget)" in caplog.text


@pytest.mark.parametrize("fields", [{"error": BUDGET_TEXTS[0]},
                                    {"error": BUDGET_TEXTS[1], "error_code": BUDGET_TEXTS[1]}])
async def test_budget_cap_in_the_job_result_is_not_retried_on_another_route(
        http: BrokerHttp, broker: respx.MockRouter, fields: dict[str, str]) -> None:
    post = broker.post("/v1/jobs").mock(side_effect=[submitted(7), submitted(8)])
    broker.get("/v1/jobs/7").mock(return_value=httpx.Response(
        200, json={"job_id": 7, "status": "error", **fields}))
    with pytest.raises(JobFailed) as info:
        await BrokerLlm(http, routing=ON).chat(model=CODEX, messages=TEXT)
    assert info.value.retryable is False
    assert post.call_count == 1                 # a single submit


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
    assert "stopped (access, policy or budget), not sent to another route" in caplog.text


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
    assert "stopped (access, policy or budget)" in caplog.text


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
