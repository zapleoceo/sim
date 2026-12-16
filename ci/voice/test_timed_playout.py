"""CI-only playout measurements. No live accounts, no provider or phone connection."""
import asyncio
import hashlib
import json
import os
import statistics
import time
import wave
from array import array
from pathlib import Path

import httpx

from sim.adapters.broker.http import BrokerHttp
from sim.adapters.broker.speech import SPEECH_STREAM_PATH, BrokerSpeech
from sim.adapters.broker.voice_reply import VOICE_REPLY_PATH, BrokerVoiceReply
from sim.telegram.calls.bridge import MODEL_DONE, AudioBridge
from sim.telegram.calls.clone_voice import CLONE_DEADLINE_S, CloneGate, CloneVoiceSession
from sim.telegram.calls.tempo import ffmpeg_tempo
from tests.adapters.test_broker_live import DONE, Connector, FakeSocket, live
from tests.fakes.telegram import FakeIncomingCall

OUT = Path(os.environ["AUDIO_OUT"])
LIVE_WORDS = "Первый сигнал. Проверка."
REPLY_WORDS = "Второй сигнал. Проверка."


class Record(FakeIncomingCall):
    def __init__(self):
        super().__init__(hang_up=asyncio.Event())
        self.ticks = []

    async def play(self, pcm):
        self.ticks.append(time.monotonic())
        await super().play(pcm)


class Replay(httpx.AsyncByteStream):
    async def __aiter__(self):
        data = (OUT / "second.pcm").read_bytes()
        # Split on odd boundaries too. Nominally 100 ms PCM per 25 ms.
        for i in range(0, len(data), 4799):
            if i:
                await asyncio.sleep(0.025)
            yield data[i:i + 4799]


def write_wav(path, audio, rate):
    with wave.open(str(path), "wb") as dest:
        dest.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        dest.writeframes(audio)


def measure(record, start, mode, run):
    frames = record.played
    assert frames and all(len(frame) == 960 for frame in frames)
    ticks = [round(1000 * (t - start), 2) for t in record.ticks]
    # 10ms RMS at least -48dBFS. Exclude leading and trailing silence.
    active = [i for i, frame in enumerate(frames)
              if sum(s * s for s in array("h", frame)) / 480 >= (32768 * 10**(-48/20)) ** 2]
    assert len(active) >= 20
    gaps = [round(b - a, 2) for a, b in zip(ticks, ticks[1:])]
    silence = [10 * (b - a - 1) for a, b in zip(active, active[1:])]
    samples = b"".join(frames)
    digest = hashlib.sha256(samples).hexdigest()
    # Preserve startup and any actual underruns separately from the raw PCM.
    if run == 1:
        write_wav(OUT / f"{mode}.wav", samples, 48000)
        timeline = bytearray()
        for frame, tick in zip(frames, ticks):
            pos = round(tick * 48) * 2
            if pos - len(timeline) >= 960 or not timeline:
                timeline.extend(bytes(pos - len(timeline)))
            timeline.extend(frame)
        write_wav(OUT / f"{mode}-timed.wav", timeline, 48000)
    metrics = dict(mode=mode, run=run, first_ms=ticks[active[0]], duration_ms=len(frames)*10,
                   max_silence_ms=max(silence), max_frame_interval_ms=max(gaps),
                   frame_intervals_over_30ms=sum(g > 30 for g in gaps), sha256=digest)
    print("AUDIO", json.dumps(metrics))
    return dict(metrics, frame_timestamps_ms=ticks)


async def play(mode, run):
    paths = []

    async def mock(request):
        path = request.url.path
        paths.append(path)
        if path == VOICE_REPLY_PATH:
            if mode == "timeout":
                await asyncio.sleep(CLONE_DEADLINE_S + 1)
                raise AssertionError("request was not cancelled")
            if mode == "disabled":
                return httpx.Response(404, json={"detail": "disabled"})
            if mode == "quota":
                return httpx.Response(503, json={"detail": "quota"})
            return httpx.Response(200, json={"text": REPLY_WORDS})
        assert path == SPEECH_STREAM_PATH
        if mode == "rate_limit":
            return httpx.Response(429, json={"detail": "rate_limited"})
        return httpx.Response(200, stream=Replay())

    socket = FakeSocket()
    call = Record()
    async with httpx.AsyncClient(transport=httpx.MockTransport(mock)) as client:
        broker = BrokerHttp("https://fixture.invalid", "fixture", client=client)
        session = await live(Connector(socket)).open(
            model="gemini/live", system="fixture", voice="Achird", language="ru",
            greeting="", max_seconds=15, turn_ends=mode != "control")
        if mode not in ("control", "turn_end"):
            session = CloneVoiceSession(session, BrokerSpeech(broker), BrokerVoiceReply(broker),
                                        voice="fixture", system="fixture", gate=CloneGate())
        # Capture the exact PCM emitted by FFmpeg before the 10 ms frame buffer.
        raw = bytearray()

        def observed_tempo(speed, in_hz, out_hz, sink, *, phone):
            def observe(pcm):
                raw.extend(pcm)
                sink(pcm)
            return ffmpeg_tempo(speed, in_hz, out_hz, observe, phone=phone)

        bridge = AudioBridge(call, session, max_seconds=12, speed=1.1, phone=True,
                             tempo=observed_tempo)
        first = (OUT / "first.pcm").read_bytes()
        start = time.monotonic()
        socket.push(json.dumps({"type":"transcript", "role":"user", "text":"test"}),
                    first, json.dumps({"type":"transcript","role":"assistant","text":LIVE_WORDS}),
                    json.dumps({"type":"turn_complete"}), json.dumps(DONE))
        outcome = await bridge.run()
        await session.finish()
        assert not bridge.tempo.broken
        assert outcome.reason == MODEL_DONE and not outcome.error
        words = [line["text"] for line in outcome.transcript]
        assert words == ["test", REPLY_WORDS if mode == "stream" else LIVE_WORDS], words
        expected = [] if mode in ("control", "turn_end") else [VOICE_REPLY_PATH]
        if mode in ("stream", "rate_limit"):
            expected.append(SPEECH_STREAM_PATH)
        assert paths == expected, paths
        # Ordinary sessions ignore turn ends. The opt-in path pads the final
        # partial frame on turn_complete, retaining the last few milliseconds.
        playable = raw[:len(raw) // 960 * 960] if mode == "control" else raw + bytes(-len(raw) % 960)
        assert b"".join(call.played) == playable
        return dict(measure(call, start, mode, run), raw_bytes=len(raw),
                    raw_sha256=hashlib.sha256(raw).hexdigest())


async def test_timed_playout():
    assert os.environ.get("GITHUB_ACTIONS") == "true"
    for name in ("first", "second"):
        write_wav(OUT / f"{name}-input.wav", (OUT / f"{name}.pcm").read_bytes(), 24000)
    reports = []
    for repeat in range(1, 6):
        for mode in ("control", "stream"):
            reports.append(await play(mode, repeat))
    for mode in ("turn_end", "disabled", "quota", "rate_limit", "timeout"):
        reports.append(await play(mode, 1))
    (OUT / "measurements.json").write_text(json.dumps(reports, indent=2))
    lines = ["## Offline playout, milliseconds", "",
             "Synthetic speech and the bundled ambience, FFmpeg at 1.1x with phone filter.",
             "Clock starts at the injected turn. No provider or network latency.",
             "Silence is internal audio below -48 dBFS. Frame period is 10 ms.", "",
             "|Scenario|Runs|First sound p50|First sound max|Longest silence|Max interval|Intervals >30ms|",
             "|---|---:|---:|---:|---:|---:|---:|"]
    for mode in dict.fromkeys(r["mode"] for r in reports):
        rows = [r for r in reports if r["mode"] == mode]
        onset = [r["first_ms"] for r in rows]
        lines.append(f"|{mode}|{len(rows)}|{statistics.median(onset)}|{max(onset)}|"
                     f"{max(r['max_silence_ms'] for r in rows)}|"
                     f"{max(r['max_frame_interval_ms'] for r in rows)}|"
                     f"{sum(r['frame_intervals_over_30ms'] for r in rows)}|")
    summary = "\n".join(lines) + "\n"
    (OUT / "report.md").write_text(summary)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
        f.write(summary)
    print(summary)
    control = reports[0]
    ended = next(row for row in reports if row["mode"] == "turn_end")
    for row in reports:
        mode = row["mode"]
        assert (row["raw_sha256"] == control["raw_sha256"]) == (mode != "stream"), mode
        if mode != "stream":
            assert row["sha256"] == (control if mode == "control" else ended)["sha256"], mode
    print("FFmpeg bytes before framing", control["raw_bytes"],
          "pad bytes at turn end", -control["raw_bytes"] % 960,
          "all four fallback outputs match the Live turn-end control byte for byte")
    assert reports[-1]["first_ms"] >= 1000 * CLONE_DEADLINE_S
