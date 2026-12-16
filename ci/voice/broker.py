"""Only the upstream, project lookup and billing are fakes. Listen on loopback in CI."""
import asyncio
import os
import secrets
import sys
import tempfile
from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock

import uvicorn
from _isolation import isolate_env
from cryptography.fernet import Fernet
from fastapi import FastAPI

if os.environ.get("GITHUB_ACTIONS") != "true":
    raise RuntimeError("GitHub Actions only")


def local_only(event, args):
    if event == "socket.connect" and args[1][0] != "127.0.0.1":
        raise RuntimeError("External connections disabled")


sys.addaudithook(local_only)
isolate_env(os.environ, tempfile.mkdtemp())
os.environ.update(
    DATABASE_URL="sqlite+aiosqlite:///:memory:", DIRECT_DATABASE_URL="",
    TOKEN_SECRET=Fernet.generate_key().decode(), ADMIN_KEY=secrets.token_hex(24),
    INTERNAL_SECRET=secrets.token_hex(24), SESSION_SECRET=secrets.token_hex(24),
    LITELLM_LOCAL_MODEL_COST_MAP="True",
)
os.environ.pop("VOICE_REPLY_ENABLED", None)

from aibroker.config import get_settings
from aibroker.providers.gemini_live import LiveEvent, LiveUsage
from aibroker.routes import live, voice_reply
from aibroker.services import live_service as svc
from aibroker.services.attempt import AttemptResult, Flow

assert not get_settings().VOICE_REPLY_ENABLED
app = FastAPI()
app.include_router(live.router, prefix="/v1")
app.include_router(voice_reply.router, prefix="/v1")
project = SimpleNamespace(id=1, name="fixture", allowed_scopes=["llm:live", "llm:chat"])
live.project_by_key = AsyncMock(return_value=project)
live.admit_request = AsyncMock()
app.dependency_overrides[voice_reply.require_project] = lambda: SimpleNamespace(project=project)
counts = Counter()
scenario = "plain"


@app.post("/fixture/{name}")
def fixture(name: str):
    global scenario
    scenario = name
    counts.clear()
    return {"route_enabled": get_settings().VOICE_REPLY_ENABLED}


@app.get("/observed")
def observed():
    return dict(counts)


@app.middleware("http")
async def count_http(request, call_next):
    if request.url.path.startswith("/v1/"):
        counts[request.url.path] += 1
    result = await call_next(request)
    if request.url.path == "/v1/voice/reply":
        counts[f"reply:{result.status_code}"] += 1
    return result


async def forbidden(*args, **kwargs):
    counts["forbidden"] += 1
    raise AssertionError("disabled reply reached admission or provider")


voice_reply.admit_request = forbidden
voice_reply.run_voice_reply = forbidden


class Upstream:
    model_served = "fixture"

    def __init__(self):
        self.mic = asyncio.Event()

    async def send_text(self, text):
        pass

    async def send_audio(self, pcm):
        assert len(pcm) >= 1280
        self.mic.set()

    async def events(self):
        await asyncio.wait_for(self.mic.wait(), 5)
        counts["uplink"] += 1
        yield LiveEvent("input_text", text="hello")
        if scenario == "interrupt":
            yield LiveEvent("audio", audio=b"\x02\x00" * 480)
            counts["interrupted"] += 1
            yield LiveEvent("interrupted")
        yield LiveEvent("output_text", text="one")
        yield LiveEvent("audio", audio=b"\x01\x00" * 480)
        if scenario != "control":
            counts["turns"] += 1
            yield LiveEvent("turn_complete")
        if scenario != "fallback":
            yield LiveEvent("input_text", text="next")
            yield LiveEvent("output_text", text="two")
            yield LiveEvent("audio", audio=b"\x03\x00" * 480)
            if scenario != "control":
                counts["turns"] += 1
                yield LiveEvent("turn_complete")

    def billed_usage(self):
        return LiveUsage()

    async def close(self):
        counts["closed"] += 1


async def open_fixture(**kwargs):
    assert kwargs["voice"] == "Achird"
    counts["live"] += 1
    return Upstream()


async def attempt(spec):
    payload, meta = await spec.call("fixture")
    return AttemptResult(flow=Flow.SUCCESS, payload=payload, meta=meta)


svc.pick_and_reserve = AsyncMock(return_value=SimpleNamespace(label="fixture"))
svc.open_live = open_fixture
svc.run_attempt = attempt
uvicorn.run(app, host="127.0.0.1", port=18765, access_log=False, lifespan="off", loop="asyncio")
