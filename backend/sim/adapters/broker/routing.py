"""Which Broker routes one chat call tries, in order (docs/broker.md, «Маршруты и фолбэк»).

A route is a capability, an optional model pin and an optional queue. The first route keeps what
the persona chose; the next ones drop the pin, so the Broker walks its own chain with key
rotation (another key, another model, another provider). A call never falls over because one
provider or one subscription ran out:

- text with a subscription pin (codex-sub/, claude-sub/): with `text_lane` set (`chat:batch`,
  AIbroker#267) the call goes straight to that lane without a pin — the Broker rotates the
  subscriptions, then free Gemini, then paid Gemini. Without it: the pin first (on the shorter
  `subscription_budget_s`), then the unpinned API lane;
- text with an API pin: the pin, then the same capability without the pin;
- files attached: `vision` with the pin, then `vision` without it.

A JSON schema goes with every route. Switching to the Broker's queues (`queue=`) is
`text_queue` — configuration, not code."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sim.adapters.broker.blocks import has_attachments, pick_capability
from sim.adapters.broker.http import (
    BrokerHttpError,
    JobFailed,
    is_budget_error,
    is_subscription_model,
)
from sim.adapters.broker.waiter import JobTimeout
from sim.config import Settings
from sim.ports import ChatMessage, PortError

VISION = "vision"
STRUCTURED = "structured"
CHAT_SMART = "chat:smart"
# Rotation is only for a confirmed failure of an available provider. The HTTP answers that
# mean one: the Broker throttled or the providers behind it are down (408/425/429/5xx), never
# a request, access or configuration refusal (other 4xx) and never a lost answer (no status).
ROTATING_STATUS = frozenset({408, 425, 429})
FORBIDDEN = 403
# Explicit policy decisions of the Broker (agent/policy.py, executor._access_problem): the
# project's policy does not allow this model / account / project, or the project has no policy
# at all (agent_policy_missing: fail-closed by design, so a decision too). They stop the call
# whether they come as HTTP 403 `error` or as the `error_code` of a failed job.
POLICY_DENIALS = frozenset({"model_not_allowed", "account_not_allowed", "agent_policy_missing",
                            "agent_project_not_allowed", "project_not_allowed"})


@dataclass(frozen=True)
class Route:
    capability: str
    model: str = ""                     # "" = no pin: the Broker's chain picks the model
    queue: str = ""                     # the Broker queue (`queue=`), "" = not sent
    budget_s: float | None = None       # poll budget; None = the adapter's default for it

    @property
    def pinned(self) -> bool:
        return bool(self.model)


@dataclass(frozen=True)
class ChatRouting:
    """The routing configuration of `BrokerLlm` (Settings: SIM_BROKER_CHAT_*)."""

    fallback: bool = False              # off = only the first route (the old behaviour)
    text_lane: str = ""                 # e.g. "chat:batch": subscription-pinned text goes there
    text_queue: str = ""                # Broker queue for text calls (B1), "" = none
    subscription_budget_s: float | None = None   # wait for a pinned subscription before moving on

    @classmethod
    def from_settings(cls, settings: Settings) -> ChatRouting:
        return cls(fallback=settings.broker_chat_fallback,
                   text_lane=settings.broker_text_lane.strip(),
                   text_queue=settings.broker_text_queue.strip(),
                   subscription_budget_s=settings.broker_subscription_budget_s or None)


def api_capability(json_schema: dict[str, Any] | None) -> str:
    return STRUCTURED if json_schema is not None else CHAT_SMART


def chat_routes(model: str, messages: Sequence[ChatMessage],
                json_schema: dict[str, Any] | None, routing: ChatRouting) -> list[Route]:
    """The routes of one call, first one first. Without `routing.fallback` only the first."""
    first = pick_capability(model, messages, json_schema)     # the persona's own choice
    if has_attachments(messages):
        routes = [Route(first, model), Route(VISION)]
    elif is_subscription_model(model):
        queue = routing.text_queue
        if routing.text_lane:
            routes = [Route(routing.text_lane, queue=queue)]
        else:
            routes = [Route(first, model, budget_s=routing.subscription_budget_s),
                      Route(api_capability(json_schema), queue=queue)]
    else:
        routes = [Route(first, model, queue=routing.text_queue),
                  Route(first, queue=routing.text_queue)]
    if not routing.fallback:
        first = routes[0]
        # Without fallback a subscription pin waits its usual (media) budget, as before.
        return [Route(first.capability, first.model, first.queue)]
    return dedupe(routes)


def dedupe(routes: list[Route]) -> list[Route]:
    """Without a pin the first and the second route are the same request: send it once."""
    seen: set[tuple[str, str, str]] = set()
    out: list[Route] = []
    for route in routes:
        key = (route.capability, route.model, route.queue)
        if key not in seen:
            seen.add(key)
            out.append(route)
    return out


def is_access_denial(exc: PortError) -> bool:
    """A refusal of access or a policy decision: any HTTP 403 (a missing key scope included),
    or a failed job whose `error_code` is a policy denial."""
    if isinstance(exc, JobFailed):
        return exc.code in POLICY_DENIALS
    return isinstance(exc, BrokerHttpError) and exc.status == FORBIDDEN


def is_budget_cap(exc: PortError) -> bool:
    """The project's money cap (daily / monthly budget, request cap) is spent, whatever status
    or job result carries it. The Broker sends it as fixed text only (no code), so the text is
    read; a false match can only stop a call, never send data anywhere."""
    return isinstance(exc, BrokerHttpError | JobFailed) and is_budget_error(str(exc))


def stops_call(exc: PortError) -> bool:
    """An access / policy denial or a spent budget: the call stops and is reported."""
    return is_access_denial(exc) or is_budget_cap(exc)


def falls_back(exc: PortError) -> bool:
    """Whether the next route may answer where this one failed. Only a confirmed failure of an
    available provider: a failed job (quota, capacity, provider error), a job past its budget
    (the caller confirms its stop first, BrokerHttp.settle) and HTTP 408/425/429/5xx. Never an
    access or policy denial, a spent budget, another 4xx, a lost answer or an unconfirmed stop."""
    if stops_call(exc):
        return False
    if isinstance(exc, JobFailed | JobTimeout):
        return True
    if isinstance(exc, BrokerHttpError) and exc.status is not None:
        return exc.status >= 500 or exc.status in ROTATING_STATUS
    return False
