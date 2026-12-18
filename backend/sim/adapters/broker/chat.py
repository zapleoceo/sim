"""LlmPort over the Broker job API: `POST /v1/jobs?capability=...`, then the poll. One call tries
its routes in order (routing.py): the persona's pinned model first, then the Broker's own chain
without the pin, so one spent provider or subscription does not fail the call. The catalog half
of the port (`list_models`) is delegated to `BrokerModelCatalog`."""
from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from sim.adapters.broker.blocks import (
    clamp_max_tokens,
    message_payload,
    response_format,
    workflow_tag,
)
from sim.adapters.broker.http import (
    BrokerHttp,
    JobFailed,
    JobOutcome,
    is_subscription_model,
    usage_of,
)
from sim.adapters.broker.models import BrokerModelCatalog
from sim.adapters.broker.routing import (
    ChatRouting,
    Route,
    chat_routes,
    falls_back,
    is_access_denial,
)
from sim.adapters.broker.tier import with_tier
from sim.adapters.broker.waiter import JobTimeout
from sim.ports import AUTO_TIER, ChatMessage, ChatResult, ModelInfo, PortError

log = logging.getLogger(__name__)

JOBS_PATH = "/v1/jobs"
# Poll-body fields too large or useless to keep in `ChatResult.raw` (it is logged to llm_call).
BULKY_KEYS = frozenset({"files", "video_base64", "audio_base64", "image_base64"})


def chat_body(*, model: str, messages: Sequence[ChatMessage], json_schema: dict[str, Any] | None,
              max_tokens: int, workflow: str | None, label: str,
              key_tier: str = AUTO_TIER) -> dict[str, Any]:
    """The `/v1/jobs` body. Subscription models (claude-sub/, codex-sub/) reject anything but the
    default max_tokens / temperature, so neither is sent for them (nor the key tier)."""
    body: dict[str, Any] = {"messages": [message_payload(message) for message in messages]}
    if model:
        body["model"] = model
    if json_schema is not None:
        body["response_format"] = response_format(json_schema, label)
    if not is_subscription_model(model):
        body["max_tokens"] = clamp_max_tokens(max_tokens)
    if workflow:
        body["workflow"] = workflow
    return with_tier(body, key_tier, model)


class BrokerLlm:
    def __init__(self, http: BrokerHttp, *, catalog: BrokerModelCatalog | None = None,
                 routing: ChatRouting | None = None) -> None:
        self.http = http
        self.catalog = catalog or BrokerModelCatalog(http)
        self.routing = routing or ChatRouting()

    async def chat(self, *, model: str, messages: Sequence[ChatMessage],
                   json_schema: dict[str, Any] | None = None, max_tokens: int = 4096,
                   label: str = "", key_tier: str = AUTO_TIER) -> ChatResult:
        """The answer of the first route that gives one. A failure the next route cannot get
        past (routing.falls_back) or the last route's failure is raised as it is."""
        if not messages:
            raise PortError("chat: no messages")
        routes = chat_routes(model, messages, json_schema, self.routing)
        for index, route in enumerate(routes):
            what = f"chat {route.capability}"
            start = self.http.clock()
            try:
                outcome = await self._submit(route, messages=messages, json_schema=json_schema,
                                             max_tokens=max_tokens, label=label,
                                             key_tier=key_tier)
            except PortError as exc:
                if index == len(routes) - 1 or not falls_back(exc):
                    self._report_denial(exc, route=route, label=label)
                    raise
                if isinstance(exc, JobTimeout):
                    # Its real state first: a finished job is the answer, a running one is
                    # stopped (and the stop confirmed) before another route may run.
                    try:
                        data = await self.http.settle(exc.job_id, what=what)
                    except JobFailed as ended:
                        if not falls_back(ended):
                            self._report_denial(ended, route=route, label=label)
                            raise
                        data = None
                    if data is not None:
                        outcome = JobOutcome(job_id=exc.job_id, data=data,
                                             latency_ms=self.http.elapsed_ms(start))
                        return self._result(outcome, route=route, model=model, attempt=index)
                nxt = routes[index + 1]
                log.warning("chat %s: %s %s failed, falling back to %s %s: %s", label or "-",
                            route.capability, route.model or "(chain)", nxt.capability,
                            nxt.model or "(chain)", exc)
                continue
            return self._result(outcome, route=route, model=model, attempt=index)
        raise PortError("chat: no route")       # unreachable: chat_routes is never empty

    @staticmethod
    def _report_denial(exc: PortError, *, route: Route, label: str) -> None:
        if is_access_denial(exc):
            log.error("chat %s: %s %s refused by access or policy, not sent to another route: "
                      "%s", label or "-", route.capability, route.model or "(chain)", exc)

    async def _submit(self, route: Route, *, messages: Sequence[ChatMessage],
                      json_schema: dict[str, Any] | None, max_tokens: int, label: str,
                      key_tier: str) -> JobOutcome:
        workflow = workflow_tag(label)
        body = chat_body(model=route.model, messages=messages, json_schema=json_schema,
                         max_tokens=max_tokens, workflow=workflow, label=label,
                         key_tier=key_tier)
        params = {"capability": route.capability}
        if workflow:
            params["workflow"] = workflow
        if route.queue:
            params["queue"] = route.queue
        budget = route.budget_s or (self.http.media_budget_s
                                    if is_subscription_model(route.model)
                                    else self.http.poll_budget_s)
        return await self.http.submit(JOBS_PATH, body, what=f"chat {route.capability}",
                                      budget_s=budget, params=params)

    @staticmethod
    def _result(outcome: JobOutcome, *, route: Route, model: str, attempt: int) -> ChatResult:
        text = outcome.data.get("text")
        raw = {k: v for k, v in outcome.data.items() if k not in BULKY_KEYS}
        if attempt:
            raw["sim_fallback"] = {"attempt": attempt, "capability": route.capability,
                                   "pinned": route.model or None}
        return ChatResult(
            text=text if isinstance(text, str) else "",
            usage=usage_of(outcome.data, model=route.model or model,
                           latency_ms=outcome.latency_ms, job_id=outcome.job_id),
            raw=raw,
        )

    async def list_models(self) -> list[ModelInfo]:
        return await self.catalog.list_models()
