"""LivePort over the Broker WebSocket `/v1/live` (Gemini Live). One socket is one call:

  -> {"type": "start", model, voice, system, language, greeting, max_seconds, workflow,
      key_tier (only "paid" / "free")}
  <- {"type": "ready", input_rate_hz: 16000, output_rate_hz: 24000, max_seconds}
  -> binary 16 kHz mono s16le PCM, {"type": "text", text} (a typed turn) ... {"type": "end"}
  With `tools` in start (docs/calls.md): <- {"type": "tool_call", id, name, args} and
  {"type": "tool_cancel", id}; -> {"type": "tool_result", id, result}
  <- binary 24 kHz PCM, {"type": "transcript", role, text}, {"type": "interrupted"} ...
  <- {"type": "done", transcript, duration_s, tokens_in, tokens_out, cost_usd, end_reason}
A refusal is {"type": "error", code, detail} and a close with 4000 + HTTP status.

One reader task owns the receive side, so `events()` and `finish()` never read concurrently."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from typing import Any

from websockets.asyncio.client import connect as ws_connect

from sim.adapters.broker.http import USER_AGENT, BrokerHttp, as_int
from sim.adapters.broker.tier import with_tier
from sim.ports import AUTO_TIER, LiveEvent, PortError

log = logging.getLogger(__name__)

LIVE_PATH = "/v1/live"
CONNECT_TIMEOUT_S = 15.0
READY_TIMEOUT_S = 45.0          # the Broker walks its keys while connecting to Google
DONE_TIMEOUT_S = 15.0
VIDEO_DONE_TIMEOUT_S = 18.0
VIDEO_MODEL = "gpt-live-1.2"
VIDEO_EVENT_BACKLOG = 32
DEFAULT_WORKFLOW = "sim-call"
RETRYABLE_LIVE_STATUS = frozenset({408, 429, 500, 502, 503, 504})
ERROR_TEXT_LIMIT = 300

type Connect = Callable[[str, dict[str, str]], Awaitable[Any]]


def live_url(base_url: str) -> str:
    base = base_url.rstrip("/")
    if base.startswith("https://"):
        base = "wss://" + base.removeprefix("https://")
    elif base.startswith("http://"):
        base = "ws://" + base.removeprefix("http://")
    return base + LIVE_PATH


async def websocket_connect(url: str, headers: dict[str, str]) -> Any:  # pragma: no cover
    # Cloudflare in front of the Broker refuses a client without a User-Agent.
    return await ws_connect(url, additional_headers=headers, user_agent_header=USER_AGENT,
                            max_size=None, open_timeout=CONNECT_TIMEOUT_S)


def start_message(*, model: str, system: str, voice: str, language: str, greeting: str,
                  max_seconds: int, workflow: str, key_tier: str = AUTO_TIER,
                  tools: Sequence[Mapping[str, Any]] = ()) -> dict[str, Any]:
    message: dict[str, Any] = {"type": "start", "system": system, "workflow": workflow}
    for name, value in (("model", model), ("voice", voice), ("language", language),
                        ("greeting", greeting)):
        if value:
            message[name] = value
    if max_seconds > 0:
        message["max_seconds"] = int(max_seconds)
    if tools:
        message["tools"] = [dict(tool) for tool in tools]
    return with_tier(message, key_tier, model)


def parse_message(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, str | bytes | bytearray):
        return None
    try:
        message = json.loads(raw)
    except ValueError:
        return None
    return message if isinstance(message, dict) else None


def refusal_error(message: Mapping[str, Any]) -> PortError:
    """`{"type": "error", "code", "detail"}` → PortError; the code is an HTTP status or the
    WebSocket close code (4000 + status). Caps, overload and timeouts are retryable."""
    status = as_int(message.get("code"))
    if status is not None and status >= 4000:
        status -= 4000
    detail = str(message.get("detail") or message.get("type") or "no answer")[:ERROR_TEXT_LIMIT]
    return PortError(f"live: refused ({message.get('code')}): {detail}",
                     retryable=status in RETRYABLE_LIVE_STATUS)


def event_of(message: Mapping[str, Any]) -> LiveEvent | None:
    """A JSON frame as a LiveEvent. `interrupted` (the caller talked over the model) is passed
    on so the call can drop the audio it has not played yet."""
    kind = message.get("type")
    if kind == "transcript":
        role = message.get("role")
        text = str(message.get("text") or "")
        if role == "user":
            return LiveEvent("transcript_in", text=text)
        if role == "assistant":
            return LiveEvent("transcript_out", text=text)
        return None
    if kind in ("interrupted", "turn_complete"):
        # turn_complete: her turn ended — the bridge closes the turn (tempo flush) and her
        # cloned voice (docs/calls.md, «Клон в звонке») knows the next audio is a new turn.
        return LiveEvent(kind)
    if kind == "tool_call":
        call_id, args = str(message.get("id") or ""), message.get("args")
        if not call_id:
            return None
        return LiveEvent("tool_call", data={"id": call_id, "name": str(message.get("name") or ""),
                                            "args": args if isinstance(args, dict) else {}})
    if kind == "tool_cancel":
        return LiveEvent("tool_cancel", data={"id": str(message.get("id") or "")})
    if kind == "error":     # after `ready`: the call goes quiet, the Broker closes it
        return LiveEvent("error", text=str(message.get("detail") or "")[:ERROR_TEXT_LIMIT],
                         data={"code": message.get("code")})
    return None


async def close_quietly(ws: Any) -> None:
    with contextlib.suppress(Exception):
        await ws.close()


class BrokerLiveSession:
    def __init__(self, ws: Any, ready: Mapping[str, Any], *,
                 done_timeout_s: float = DONE_TIMEOUT_S, turn_ends: bool = False,
                 video: bool = False) -> None:
        self.ws = ws
        # The Broker's turn_complete is passed on only when asked for (her cloned voice,
        # docs/calls.md «Клон в звонке»); an ordinary call never sees it, exactly as before
        # the adapter knew the event (Dot #9631).
        self.turn_ends = turn_ends
        self.ready = dict(ready)
        self.done_timeout_s = done_timeout_s
        self.summary: dict[str, Any] = {}
        self._finished = False
        self._video = video
        self._overflow = False
        self._queue: asyncio.Queue[LiveEvent | None] = asyncio.Queue()
        self._reader = asyncio.ensure_future(self._read())

    async def _read(self) -> None:
        try:
            async for raw in self.ws:
                if isinstance(raw, bytes | bytearray):
                    if self._video and (self._finished or self._overflow):
                        continue
                    self._enqueue(LiveEvent("audio", audio=bytes(raw)))
                    continue
                message = parse_message(raw)
                if message is None:
                    continue
                if message.get("type") == "done":
                    self.summary = message
                    self._queue.put_nowait(LiveEvent("done", data=message))
                    break
                event = event_of(message)
                if (event is not None and not (self._video and (self._finished or self._overflow))
                        and (event.kind != "turn_complete" or self.turn_ends)):
                    self._enqueue(event)
        except Exception as exc:    # a dropped socket ends the call; it is not a crash
            log.warning("live session read ended: %s", type(exc).__name__)
            self._queue.put_nowait(LiveEvent("error", text=f"socket: {type(exc).__name__}"))
        finally:
            self._queue.put_nowait(None)

    def _enqueue(self, event: LiveEvent) -> None:
        if self._video and self._queue.qsize() >= VIDEO_EVENT_BACKLOG:
            self._overflow = True
            self._queue.put_nowait(LiveEvent("error", text="media backlog"))
        else:
            self._queue.put_nowait(event)

    async def send_audio(self, pcm16k: bytes) -> None:
        if self._finished or not pcm16k:
            return
        try:
            await self.ws.send(pcm16k)
        except Exception as exc:
            raise PortError(f"live: send failed: {type(exc).__name__}") from exc

    async def send_video(self, jpeg: bytes) -> None:
        if not self._finished:
            await self.ws.send(json.dumps({
                "type": "video_frame", "jpeg": base64.b64encode(jpeg).decode("ascii"),
            }))

    async def stop_video(self) -> None:
        if not self._finished:
            await self.ws.send('{"type":"video_stop"}')

    async def send_text(self, text: str) -> None:
        """A typed turn for the live model (`{"type": "text"}`): the «алло» nudge of the
        opening (sim/telegram/calls/opening.py)."""
        if self._finished or not text.strip():
            return
        try:
            await self.ws.send(json.dumps({"type": "text", "text": text}, ensure_ascii=False))
        except Exception as exc:
            raise PortError(f"live: send failed: {type(exc).__name__}") from exc

    async def send_tool_result(self, call_id: str, result: str) -> None:
        """The answer to a `tool_call`: the model goes on with its turn."""
        if self._finished:
            return
        try:
            await self.ws.send(json.dumps({"type": "tool_result", "id": call_id,
                                           "result": result}, ensure_ascii=False))
        except Exception as exc:
            raise PortError(f"live: send failed: {type(exc).__name__}") from exc

    async def events(self) -> AsyncIterator[LiveEvent]:
        while True:
            item = await self._queue.get()
            if item is None:
                self._queue.put_nowait(None)     # every later reader stops too
                return
            yield item

    async def finish(self) -> dict[str, Any]:
        """Hang up, wait briefly for the Broker's `done` summary and close. Returns the summary
        (transcript, duration_s, tokens, cost_usd, end_reason) or {} when none arrived."""
        if not self._finished:
            self._finished = True
            with contextlib.suppress(Exception):
                await self.ws.send(json.dumps({"type": "end"}))
            try:
                await asyncio.wait_for(asyncio.shield(self._reader), self.done_timeout_s)
            except TimeoutError:
                self._reader.cancel()
            finally:
                await close_quietly(self.ws)
        return dict(self.summary)


class BrokerLive:
    def __init__(self, base_url: str, project_key: str, *, connect: Connect = websocket_connect,
                 ready_timeout_s: float = READY_TIMEOUT_S, done_timeout_s: float = DONE_TIMEOUT_S,
                 workflow: str = DEFAULT_WORKFLOW) -> None:
        self.url = live_url(base_url)
        self.project_key = project_key
        self.connect = connect
        self.ready_timeout_s = ready_timeout_s
        self.done_timeout_s = done_timeout_s
        self.workflow = workflow

    @classmethod
    def from_http(cls, http: BrokerHttp, **kwargs: Any) -> BrokerLive:
        return cls(http.base_url, http.project_key, **kwargs)

    async def open(self, *, model: str, system: str, voice: str, language: str,
                   greeting: str, max_seconds: int, key_tier: str = AUTO_TIER,
                   tools: Sequence[Mapping[str, Any]] = (),
                   turn_ends: bool = False) -> BrokerLiveSession:
        start = start_message(model=model, system=system, voice=voice, language=language,
                              greeting=greeting, max_seconds=max_seconds,
                              workflow=self.workflow, key_tier=key_tier, tools=tools)
        return await self._open(start, turn_ends=turn_ends)

    async def open_video(self, *, system: str, language: str,
                         max_seconds: int) -> BrokerLiveSession:
        start = start_message(model=VIDEO_MODEL, system=system, voice="", language=language,
                              greeting="", max_seconds=max_seconds,
                              workflow="sim-telegram-video-call",
                              key_tier="paid")
        start["video"] = True
        return await self._open(start, video=True, turn_ends=True)

    async def _open(self, start: dict[str, Any], *, turn_ends: bool = False,
                    video: bool = False) -> BrokerLiveSession:
        try:
            ws = await self.connect(self.url, {"X-Project-Key": self.project_key})
        except Exception as exc:
            raise PortError(f"live: connect failed: {type(exc).__name__}: {exc}"[:ERROR_TEXT_LIMIT],
                            retryable=True) from exc
        try:
            await ws.send(json.dumps(start, ensure_ascii=False))
            timeout = min(self.ready_timeout_s, 18.0) if video else self.ready_timeout_s
            first = parse_message(await asyncio.wait_for(ws.recv(), timeout))
        except asyncio.CancelledError:
            await close_quietly(ws)
            raise
        except Exception as exc:
            await close_quietly(ws)
            raise PortError(f"live: no answer to start: {type(exc).__name__}",
                            retryable=True) from exc
        if first is None or first.get("type") != "ready":
            await close_quietly(ws)
            raise refusal_error(first or {})
        session = BrokerLiveSession(ws, first, turn_ends=turn_ends, video=video,
                                    done_timeout_s=(max(self.done_timeout_s, VIDEO_DONE_TIMEOUT_S)
                                                    if video else self.done_timeout_s))
        if video and (first.get("model") not in (VIDEO_MODEL, f"openai/{VIDEO_MODEL}")
                      or (first.get("input_rate_hz"), first.get("output_rate_hz"),
                          first.get("video_input")) != (24000, 24000, "jpeg")):
            await session.finish()
            raise PortError("live: incompatible video session")
        return session
