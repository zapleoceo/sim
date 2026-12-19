"""Which Broker routes one chat call tries, in order (docs/broker.md, «Маршруты и фолбэк»).

A route is a capability, an optional model pin and an optional queue. The first route is what
the persona chose (its pinned model). By default it is the only one: SIM data go only where the
persona sends them. Further routes exist only where the owner allowed them by name:

- `text_fallback` (SIM_BROKER_TEXT_FALLBACK) for text, `files_fallback`
  (SIM_BROKER_FILES_FALLBACK) for calls with files: a comma list of directions, tried in order
  after the pin fails. `provider/model` sends to that model only (so to that provider only);
  `chain:<capability>` sends to the Broker's own chain of that capability without a pin (every
  provider in it). The Broker cannot narrow its chain to some providers, so a bare provider name
  is not a direction and is ignored;
- `text_lane` (SIM_BROKER_TEXT_LANE, e.g. `chat:batch` of AIbroker#267): subscription-pinned
  text goes to that lane without the pin instead (the Broker rotates the subscriptions there).

A JSON schema goes with every route. Switching to the Broker's queues (`queue=`) is
`text_queue` — configuration, not code."""
from __future__ import annotations

import logging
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

log = logging.getLogger(__name__)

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


CHAIN_PREFIX = "chain:"


@dataclass(frozen=True)
class Direction:
    """One allowed fallback direction: a pinned model, or the Broker's chain of a capability."""

    model: str = ""                     # "provider/model": that model (provider) only
    chain: str = ""                     # capability: the Broker's whole chain, no pin


def parse_directions(raw: str, *, setting: str) -> tuple[Direction, ...]:
    """`provider/model, chain:<capability>, ...` -> directions, in order. Anything else (a bare
    provider name, an empty chain) cannot be held to by the Broker and is left out."""
    out: list[Direction] = []
    for item in (part.strip() for part in raw.split(",")):
        if not item:
            continue
        if item.startswith(CHAIN_PREFIX) and item[len(CHAIN_PREFIX):].strip():
            out.append(Direction(chain=item[len(CHAIN_PREFIX):].strip()))
        elif "/" in item and not item.startswith(CHAIN_PREFIX):
            out.append(Direction(model=item))
        else:
            log.warning("%s: %r is not a direction (provider/model or chain:<capability>), "
                        "left out", setting, item)
    return tuple(out)


@dataclass(frozen=True)
class ChatRouting:
    """The routing configuration of `BrokerLlm` (Settings: SIM_BROKER_*). The default is the
    pinned model only: no fallback anywhere."""

    text_fallback: tuple[Direction, ...] = ()    # after a failed text pin, in order
    files_fallback: tuple[Direction, ...] = ()   # after a failed pin of a call with files
    text_lane: str = ""                 # e.g. "chat:batch": subscription-pinned text goes there
    text_queue: str = ""                # Broker queue for text calls (B1), "" = none
    subscription_budget_s: float | None = None   # wait for a pinned subscription before moving on

    @classmethod
    def from_settings(cls, settings: Settings) -> ChatRouting:
        return cls(
            text_fallback=parse_directions(settings.broker_text_fallback,
                                           setting="SIM_BROKER_TEXT_FALLBACK"),
            files_fallback=parse_directions(settings.broker_files_fallback,
                                            setting="SIM_BROKER_FILES_FALLBACK"),
            text_lane=settings.broker_text_lane.strip(),
            text_queue=settings.broker_text_queue.strip(),
            subscription_budget_s=settings.broker_subscription_budget_s or None)


def fallback_route(direction: Direction, *, messages: Sequence[ChatMessage],
                   json_schema: dict[str, Any] | None, queue: str) -> Route:
    if direction.chain:
        return Route(direction.chain, queue=queue)
    # A pinned model takes no queue (the Broker refuses both together).
    return Route(pick_capability(direction.model, messages, json_schema), direction.model)


def chat_routes(model: str, messages: Sequence[ChatMessage],
                json_schema: dict[str, Any] | None, routing: ChatRouting) -> list[Route]:
    """The routes of one call, first one first: the persona's pin, then only the directions
    the configuration names (none by default)."""
    first = pick_capability(model, messages, json_schema)     # the persona's own choice
    if has_attachments(messages):
        directions = routing.files_fallback
        primary = Route(first, model)
        queue = ""
    else:
        directions = routing.text_fallback
        queue = routing.text_queue
        if is_subscription_model(model):
            if routing.text_lane:
                return [Route(routing.text_lane, queue=queue)]
            # A pin with somewhere to go waits the shorter budget; alone, its usual one.
            primary = Route(first, model,
                            budget_s=routing.subscription_budget_s if directions else None)
        else:
            primary = Route(first, model, queue=queue)
    return dedupe([primary, *(fallback_route(direction, messages=messages,
                                             json_schema=json_schema, queue=queue)
                              for direction in directions)])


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
