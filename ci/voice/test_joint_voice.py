"""Cross-repository call checks. Only disposable fixtures and the loopback Broker."""
from __future__ import annotations

import asyncio
import os
from unittest.mock import AsyncMock, Mock

import httpx

from sim.adapters.broker.http import BrokerHttp
from sim.adapters.broker.live import BrokerLive
from sim.adapters.broker.speech import BrokerSpeech
from sim.adapters.broker.voice_reply import BrokerVoiceReply
from sim.domain.enums import CallStatus
from sim.services.context.builder import ContextBuilder
from sim.services.voices import CLONED_VOICES
from sim.telegram.calls.bridge import MODEL_DONE, AudioBridge
from sim.telegram.calls.clone_voice import CloneGate, CloneVoiceSession
from sim.telegram.calls.pcm import resample
from tests.fakes.telegram import FakeIncomingCall, FakeTempoFactory
from tests.telegram.conftest import seed_world
from tests.telegram.test_calls import SILENCE_20MS, call_rows, make_service

URL = "http://127.0.0.1:18765"
MODEL = "gemini/gemini-3.8-live"
FIRST = b"\x01\x00" * 480
SECOND = b"\x03\x00" * 480


def caller():
    return FakeIncomingCall(frames=[SILENCE_20MS] * 3, hang_up=asyncio.Event())


async def test_off_and_rollback(db, sessions, clock):
    assert os.environ["GITHUB_ACTIONS"] == "true"
    world = await seed_world(db, live_model=MODEL)
    assert world.persona.call_clone_voice is False
    world.persona.voice_id = next(v.id for v in CLONED_VOICES if v.call_voice == "Achird")
    world.persona.call_speed = 1.1
    await db.commit()
    async with httpx.AsyncClient(base_url=URL, trust_env=False) as client:
        http = BrokerHttp(URL, "fixture", client=client)
        live = BrokerLive.from_http(http)
        service, _, _, _ = make_service(sessions, clock, live)
        service.context = ContextBuilder(clock, service.settings)
        service.speech = BrokerSpeech(http)
        service.replier = BrokerVoiceReply(http)
        service.speech.stream = Mock(wraps=service.speech.stream)
        service.replier.reply = AsyncMock(wraps=service.replier.reply)
        async with db.begin():
            ctx = await service.context.for_call(db, world.chat.id)
        assert ctx.clone_voice == "" and ctx.voice == "Achird"
        gate = CloneGate()
        service.gate = gate

        async def ordinary(name):
            assert (await client.post(f"/fixture/{name}")).json() == {"route_enabled": False}
            service.tempo = FakeTempoFactory()
            call = caller()
            call.external_id = name
            before = service.replier.reply.await_count
            async with asyncio.timeout(12):
                status = await service.handle(world.channel.id, call)
            async with db.begin():
                row = (await call_rows(db))[-1]
            assert status == CallStatus.ENDED and not row.error, row.error
            assert call.log == ["answer", "hangup"]
            heard = b"".join(call.played)
            assert heard == resample(FIRST + SECOND, 24000, 48000)
            words = [(line["who"], line["text"]) for line in row.transcript]
            assert words == [("client", "hello"), ("persona", "one"),
                             ("client", "next"), ("persona", "two")]
            [tempo] = service.tempo.made
            expected = ["feed", "reset"] if name == "interrupt" else []
            assert tempo.log == expected + ["feed", "feed", "flush", "reset"]
            counters = (await client.get("/observed")).json()
            assert counters == {
                "live": 1, "uplink": 1, "closed": 1,
                **({"turns": 2} if name != "control" else {}),
                **({"interrupted": 1} if name == "interrupt" else {}),
            }, counters
            assert service.replier.reply.await_count == before
            service.speech.stream.assert_not_called()
            print(name, counters, "reply=0 tts=0", len(heard), "PCM bytes", tempo.log)
            return heard, words

        baseline = await ordinary("control")
        assert await ordinary("plain") == baseline
        assert await ordinary("interrupt") == baseline

        # Separate fault injection. Drive the fallback wrapper directly without
        # changing either switch. No clone identifier or audio is sent for synthesis.
        assert (await client.post("/fixture/fallback")).json() == {"route_enabled": False}
        live_session = await live.open(model=MODEL, system="fixture", voice="Achird",
                                       language="ru", greeting="", max_seconds=10, turn_ends=True)
        wrapped = CloneVoiceSession(live_session, service.speech, service.replier,
                                    voice="fixture", system="fixture", gate=gate)
        call = caller()
        async with asyncio.timeout(12):
            outcome = await AudioBridge(call, wrapped, max_seconds=8).run()
            await wrapped.finish()
        assert outcome.reason == MODEL_DONE
        assert b"".join(call.played) == resample(FIRST, 24000, 48000)
        assert [line["text"] for line in outcome.transcript] == ["hello", "one"]
        service.replier.reply.assert_awaited_once()
        service.speech.stream.assert_not_called()
        counters = (await client.get("/observed")).json()
        assert counters == {"live": 1, "uplink": 1, "closed": 1, "turns": 1,
                            "/v1/voice/reply": 1, "reply:404": 1}, counters
        print("isolated fault injection", counters, "admission=0 tts=0 Live PCM restored")
        assert world.persona.call_clone_voice is False
        assert await ordinary("rollback") == baseline
        service.replier.reply.assert_awaited_once()
