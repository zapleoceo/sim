"""VoiceReplyPort over the Broker's synchronous `POST /v1/voice/reply`: the text of one
spoken reply in a live call, from a fast gemini text model (docs/calls.md, «Клон в
звонке»). The Broker answers in ~0.5 s or fails fast with a fixed category; any failure is
a `PortError` and the call goes on with the live model's own voice."""
from __future__ import annotations

from collections.abc import Sequence

import httpx

from sim.adapters.broker.http import BrokerHttp
from sim.ports import PortError

VOICE_REPLY_PATH = "/v1/voice/reply"
WORKFLOW = "sim-call-reply"
# The Broker's own attempt timeout is 4 s; a reply later than that is worth nothing.
REPLY_TIMEOUT = httpx.Timeout(connect=2.0, read=4.5, write=3.0, pool=2.0)


class BrokerVoiceReply:
    def __init__(self, http: BrokerHttp) -> None:
        self.http = http

    async def reply(self, *, system: str, turns: Sequence[tuple[str, str]], model: str,
                    max_tokens: int = 200) -> str:
        body = {"system": system, "model": model, "max_tokens": max_tokens,
                "workflow": WORKFLOW,
                "turns": [{"role": role, "text": text} for role, text in turns]}
        data = await self.http.json("POST", VOICE_REPLY_PATH, what="voice reply", json=body,
                                    http_timeout=REPLY_TIMEOUT)
        text = str(data.get("text") or "").strip()
        if not text:
            raise PortError("voice reply: empty text")
        return text
