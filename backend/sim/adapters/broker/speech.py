"""SpeechPort over the synchronous `POST /v1/speech` (Gemini TTS): text → WAV, base64 in the
answer. SIM turns the WAV into an OGG/Opus voice note itself (`media_tools.wav_to_ogg_opus`).

`stream` is the SpeechStreamPort over `POST /v1/speech/stream`: the same body, raw 24 kHz PCM
back in parts while Google generates it (her cloned voice in a call, docs/calls.md «Клон в
звонке»)."""
from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx

from sim.adapters.broker.http import BrokerHttp, as_float, decode_b64, http_error, usage_of
from sim.adapters.broker.tier import with_tier
from sim.ports import AUTO_TIER, AudioResult, PortError

SPEECH_PATH = "/v1/speech"
SPEECH_STREAM_PATH = "/v1/speech/stream"
CALL_WORKFLOW = "sim-call-voice"
MAX_TEXT_CHARS = 5000
MAX_STYLE_CHARS = 300
DEFAULT_WORKFLOW = "sim-voice-note"
# The Broker's own Gemini TTS ceiling is 60 s per key attempt; leave room for a second key.
SPEECH_TIMEOUT = httpx.Timeout(connect=5.0, read=150.0, write=10.0, pool=5.0)
# A streamed phrase: the first part comes in ~0.4 s, a silence of 15 s is a dead stream.
STREAM_TIMEOUT = httpx.Timeout(connect=3.0, read=15.0, write=5.0, pool=3.0)


def speech_body(*, text: str, voice: str, style: str, model: str,
                workflow: str, key_tier: str = AUTO_TIER) -> dict[str, Any]:
    clean = text.strip()
    if not clean:
        raise PortError("speech: empty text")
    if len(clean) > MAX_TEXT_CHARS:
        raise PortError(f"speech: text longer than {MAX_TEXT_CHARS} characters")
    body: dict[str, Any] = {"text": clean, "workflow": workflow}
    if voice:
        body["voice"] = voice
    if style.strip():
        body["style"] = style.strip()[:MAX_STYLE_CHARS]
    if model:
        body["model"] = model
    return with_tier(body, key_tier, model)


async def whole_samples(parts: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    """PCM16 in whole samples only: a chunk may end inside a sample, its odd byte waits for
    the next chunk (Astra #9312); a lone byte at the end is half a sample and is dropped."""
    odd = b""
    async for part in parts:
        data = odd + part
        cut = len(data) - len(data) % 2
        odd = data[cut:]
        if cut:
            yield data[:cut]


class BrokerSpeech:
    def __init__(self, http: BrokerHttp, *, workflow: str = DEFAULT_WORKFLOW) -> None:
        self.http = http
        self.workflow = workflow

    async def synthesize(self, *, text: str, voice: str, style: str, model: str,
                         key_tier: str = AUTO_TIER) -> AudioResult:
        body = speech_body(text=text, voice=voice, style=style, model=model,
                           workflow=self.workflow, key_tier=key_tier)
        start = self.http.clock()
        async with self.http.slot("speech"):
            data = await self.http.json("POST", SPEECH_PATH, what="speech", json=body,
                                        http_timeout=SPEECH_TIMEOUT)
        audio = decode_b64(data.get("audio_base64"), what="speech")
        return AudioResult(
            data=audio,
            mime=str(data.get("mime_type") or "audio/wav"),
            duration_s=as_float(data.get("audio_s")),
            usage=usage_of(data, model=model, latency_ms=self.http.elapsed_ms(start),
                           job_id=None),
        )

    async def stream(self, *, text: str, voice: str, model: str,
                     key_tier: str = AUTO_TIER) -> AsyncIterator[bytes]:
        """Raw PCM parts of one phrase as the Broker relays them; any failure (before or
        during the audio) is a `PortError`. Closing the iterator early (she was interrupted)
        closes the connection; the Broker still books the phrase it generated."""
        body = speech_body(text=text, voice=voice, style="", model=model,
                           workflow=CALL_WORKFLOW, key_tier=key_tier)
        url = f"{self.http.base_url}{SPEECH_STREAM_PATH}"
        try:
            async with self.http.client.stream("POST", url, json=body,
                                               headers=self.http.headers(),
                                               timeout=STREAM_TIMEOUT) as response:
                if response.is_error:
                    await response.aread()
                response.raise_for_status()
                async for part in whole_samples(response.aiter_bytes()):
                    yield part
        except httpx.HTTPError as exc:
            raise http_error("speech stream", exc) from exc
