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
from sim.adapters.broker.http import BrokerHttpError, is_subscription_model
from sim.config import Settings
from sim.ports import ChatMessage, PortError

VISION = "vision"
STRUCTURED = "structured"
CHAT_SMART = "chat:smart"
# The request itself is wrong (body, size, schema, key): every other route would refuse it too.
NO_FALLBACK_STATUS = frozenset({400, 401, 413, 422})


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


def falls_back(exc: PortError) -> bool:
    """Whether the next route may answer where this one failed: any provider-side failure
    (a failed job, quota or budget, 403/404/429/5xx, a job still waiting after its budget),
    but not a request the Broker refuses for what it is."""
    return not (isinstance(exc, BrokerHttpError) and exc.status in NO_FALLBACK_STATUS)
