"""Private Telegram calls of a userbot account over py-tgcalls / ntgcalls (kept from v1, where
it works in production with py-tgcalls 3.0).

Telethon carries no VoIP; py-tgcalls attaches to the SAME Telethon client (one session must not
be connected twice) and drives ntgcalls. Audio is raw PCM both ways (`ExternalMedia.AUDIO` out
via `send_frame`, `RecordStream` in via StreamFrames updates).

Her own call (`dial` -> `ring`) is the same private call started from this side: py-tgcalls
requests it, waits up to the ring timeout for the callee to pick up and raises TimedOutAnswer /
CallDeclined / CallBusy otherwise (here: `NoAnswer`).

Picking up is bounded: py-tgcalls waits `ANSWER_TIMEOUT_S` for the caller's side to confirm the
key exchange, and a caller who hangs up meanwhile cancels the pending answer at once (py-tgcalls
would otherwise keep the chat's lock until its timeout and a quick redial would wait).

Everything py-tgcalls is reached through `lib` (loaded lazily by `load_pytgcalls`), so the
module imports without the native library and tests drive it with a fake."""
from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from time import monotonic
from types import SimpleNamespace
from typing import Any

from telethon import events
from telethon.tl.types import PhoneCallRequested, UpdatePhoneCall

from sim.ports import Peer
from sim.telegram.calls.avatar_output import AvatarOutput, camera_stream, pattern
from sim.telegram.calls.avatar_portrait import Portrait
from sim.telegram.calls.backend import CallGone, CallHandler, NoAnswer
from sim.telegram.calls.video import CAMERA_MAX_AGE_S, CameraFrame
from sim.telegram.peers import input_peer, peer_from_user

log = logging.getLogger(__name__)

CALL_RATE_HZ = 48_000           # Telegram calls run at 48 kHz; ntgcalls frames are 10 ms
ANSWER_TIMEOUT_S = 20           # the caller's confirmation of a picked-up call (CallConfig.timeout)
_ENDED = object()
VIDEO_REQUEST_TTL_S = 60
VIDEO_REQUEST_LIMIT = 128
VIDEO_PRE_ROLL_FRAMES = 100      # one second of Telegram's 10 ms input frames


def load_pytgcalls() -> SimpleNamespace:  # pragma: no cover - needs the native ntgcalls wheel
    from pytgcalls import PyTgCalls
    from pytgcalls.exceptions import CallBusy, CallDeclined, CallDiscarded, TimedOutAnswer
    from pytgcalls.types import (
        CallConfig,
        ChatUpdate,
        Device,
        Direction,
        ExternalMedia,
        MediaStream,
        RecordStream,
        StreamFrames,
    )
    from pytgcalls.types.raw import AudioParameters

    lib = SimpleNamespace(
        PyTgCalls=PyTgCalls, CallConfig=CallConfig, ChatUpdate=ChatUpdate, Device=Device,
        Direction=Direction, ExternalMedia=ExternalMedia, MediaStream=MediaStream,
        RecordStream=RecordStream, StreamFrames=StreamFrames, AudioParameters=AudioParameters,
        TimedOutAnswer=TimedOutAnswer, CallDeclined=CallDeclined, CallBusy=CallBusy,
        CallDiscarded=CallDiscarded,
    )
    with contextlib.suppress(ImportError):
        from pytgcalls.types import Frame
        from pytgcalls.types.raw import VideoParameters

        lib.Frame = Frame
        lib.VideoParameters = VideoParameters
    with contextlib.suppress(ImportError):
        from ntgcalls import StreamMode
        from pytgcalls.methods.utilities.stream_params import StreamParams

        lib.StreamMode = StreamMode
        lib.StreamParams = StreamParams
    return lib


def has_status(status: Any, flag: Any) -> bool:
    """ChatUpdate.Status is a flag set; compare as flags, falling back to equality."""
    try:
        return bool(status & flag)
    except TypeError:
        return bool(status == flag)


class TelegramCall:
    """`IncomingCall` (and `OutgoingCall`, `ring`) over one py-tgcalls private call."""

    def __init__(self, backend: PyTgCallsBackend, chat_id: int, *,
                 video_requested: bool = False, capture_camera: bool = False) -> None:
        self.backend = backend
        self.chat_id = chat_id
        self.external_id = str(chat_id)
        self.rate_hz = backend.rate_hz
        self.inbox: asyncio.Queue[Any] = asyncio.Queue()
        self.over = asyncio.Event()     # the call ended, whoever ended it
        self.answered = False           # we started picking up: the call is ours to hang up
        self.video_requested = video_requested
        self.capture_camera = capture_camera or video_requested
        self.camera_ready = asyncio.Event()
        self.camera_frame: CameraFrame | None = None
        self.audio_streaming = False
        self.avatar: AvatarOutput | None = None
        self.portrait: Portrait | None = None
        self.avatar_upgrade: asyncio.Task[None] | None = None
        self.camera_until = 0.0
        self.remote_camera_on = False
        self.video_handoff = False

    def bind_portrait(self, portrait: Portrait) -> None:
        if (self.backend.portrait_enabled and self.capture_camera and not self.ended
                and not self.answered and self.portrait is None):
            self.portrait = portrait

    @property
    def avatar_enabled(self) -> bool:
        return self.backend.avatar_enabled or self.portrait is not None

    async def wait_for_camera(self) -> None:
        await self.camera_ready.wait()

    def has_fresh_camera(self) -> bool:
        return self.camera_frame is not None and self.camera_frame.fresh()

    def feed_camera(self, frame: CameraFrame) -> None:
        if not self.ended and frame.valid():
            self.camera_frame = frame
            self.camera_until = frame.received_at + CAMERA_MAX_AGE_S
            self.camera_ready.set()
            if self.video_handoff and self.remote_camera_on:
                self._maybe_attach()

    def _camera_active(self) -> bool:
        # The relay consumes camera_frame. Keep only its expiry for the outgoing track.
        return (self.remote_camera_on and self.video_handoff and not self.ended
                and self.backend.active.get(self.chat_id) is self
                and self.avatar_enabled and monotonic() <= self.camera_until)

    def upgrade_avatar(self) -> None:
        """Only the successful incoming voice -> video handoff can request this."""
        self.video_handoff = True
        self._maybe_attach()

    def _maybe_attach(self) -> None:
        if (not self.video_requested and self.capture_camera and self.answered
                and self.avatar_upgrade is None and self._camera_active()):
            self.avatar_upgrade = asyncio.create_task(self._attach_camera())

    async def _attach_camera(self) -> None:
        # play() can dial a missing peer. Only reconfigure an existing capture source.
        lib, calls = self.backend.lib, self.backend.calls
        try:
            async with asyncio.timeout(1):
                params = lib.AudioParameters(self.rate_hz, 1)
                stream, output = camera_stream(
                    lib, calls, self.chat_id, params, self.rate_hz, self.portrait or pattern)
                description = await lib.StreamParams.get_stream_params(stream)
                if (description.microphone is None or description.camera is None
                        or not self._camera_active()):
                    return
                await calls._binding.set_stream_sources(
                    self.chat_id, lib.StreamMode.CAPTURE, description)
                if self._camera_active():
                    self.avatar = output
                    output.start(enabled=self._camera_active)
        except Exception as exc:
            log.warning("avatar upgrade unavailable (%s)", type(exc).__name__)

    def stop_avatar(self) -> None:
        self.video_handoff = False
        if self.avatar_upgrade is not None:
            self.avatar_upgrade.cancel()
        if self.avatar is not None:
            self.avatar.stop()

    def take_camera_frame(self) -> CameraFrame | None:
        frame, self.camera_frame = self.camera_frame, None
        return frame if frame is not None and frame.fresh() else None

    @property
    def ended(self) -> bool:
        return self.over.is_set()

    async def peer(self) -> Peer:
        """The caller as a Peer; Telethon has the user cached from the call update."""
        try:
            return peer_from_user(await self.backend.client.get_entity(self.chat_id))
        except Exception as exc:
            log.warning("caller %s not resolved: %s", self.chat_id, type(exc).__name__)
            return Peer(external_id=self.external_id)

    async def decline(self) -> None:
        """Rejects a ringing call (py-tgcalls discards a private call it has not joined)."""
        self.remote_ended()
        self.backend.forget(self)
        with contextlib.suppress(Exception):
            await self.backend.calls.leave_call(self.chat_id)

    async def answer(self) -> None:
        if self.ended:
            raise CallGone("the caller hung up before the call was picked up")
        self.answered = True
        accept = asyncio.ensure_future(self.accept())
        gone = asyncio.ensure_future(self.over.wait())
        try:
            await asyncio.wait({accept, gone}, return_when=asyncio.FIRST_COMPLETED)
            picked_up = accept.done()
            if picked_up:
                await accept
        finally:
            for task in (accept, gone):
                task.cancel()
            await asyncio.gather(accept, gone, return_exceptions=True)
        if not picked_up:
            # A cancelled accept may have left a half-made call in ntgcalls, and py-tgcalls
            # would then take the next ring of this chat for a call it is already in.
            with contextlib.suppress(Exception):
                await self.backend.calls.leave_call(self.chat_id)
            raise CallGone("the caller hung up while the call was being picked up")

    async def accept(self, timeout_s: int | None = None) -> None:
        lib, calls = self.backend.lib, self.backend.calls
        params = lib.AudioParameters(self.rate_hz, 1)
        stream = lib.MediaStream(lib.ExternalMedia.AUDIO, params)
        if self.video_requested and self.avatar_enabled:
            try:
                stream, self.avatar = camera_stream(
                    lib, calls, self.chat_id, params, self.rate_hz, self.portrait or pattern)
            except Exception as exc:
                log.warning("call avatar unavailable (%s)", type(exc).__name__)
        await calls.play(self.chat_id, stream,
                         lib.CallConfig(timeout=timeout_s or self.backend.answer_timeout_s))
        if self.avatar is not None and not self.ended:
            self.avatar.start()
        if self.capture_camera:
            try:
                await calls.record(self.chat_id, lib.RecordStream(True, params, camera=True))
                return
            except Exception as exc:
                self.capture_camera = False
                log.warning("call camera receiver unavailable (%s)", type(exc).__name__)
        await calls.record(self.chat_id, lib.RecordStream(True, params))

    async def ring(self, timeout_s: int) -> None:
        """Her call: py-tgcalls requests it and waits for the callee (`OutgoingCall`)."""
        lib = self.backend.lib
        self.answered = True
        try:
            await self.accept(timeout_s)
        except lib.TimedOutAnswer:
            reason = "no_answer"
        except lib.CallBusy:
            reason = "busy"
        except (lib.CallDeclined, lib.CallDiscarded):
            reason = "declined"
        else:
            return
        self.remote_ended()
        self.backend.forget(self)
        with contextlib.suppress(Exception):
            await self.backend.calls.leave_call(self.chat_id)
        raise NoAnswer(reason)

    def feed(self, pcm: bytes) -> None:
        if not self.ended:
            if (self.video_requested and not self.audio_streaming
                    and self.inbox.qsize() >= VIDEO_PRE_ROLL_FRAMES):
                self.inbox.get_nowait()
            self.inbox.put_nowait(pcm)

    def remote_ended(self) -> None:
        if not self.ended:
            self.over.set()
            self.stop_avatar()
            self.camera_frame = None
            self.inbox.put_nowait(_ENDED)

    async def frames(self) -> AsyncIterator[bytes]:
        self.audio_streaming = True
        while True:
            item = await self.inbox.get()
            if item is _ENDED:
                return
            yield item

    async def play(self, pcm: bytes) -> None:
        if not self.ended:
            await self.backend.calls.send_frame(self.chat_id, self.backend.lib.Device.MICROPHONE,
                                                pcm)
            if self.avatar is not None and not self.ended:
                self.avatar.played(pcm)

    def interrupt_avatar(self) -> None:
        if self.avatar is not None:
            self.avatar.interrupt()

    async def hangup(self) -> None:
        """Ends an answered call; an unanswered one is only forgotten."""
        already = self.ended
        self.remote_ended()
        self.backend.forget(self)
        if self.answered and not already:
            with contextlib.suppress(Exception):
                await self.backend.calls.leave_call(self.chat_id)


class PyTgCallsBackend:
    """`CallBackend`: attaches py-tgcalls to a connected Telethon client and turns its updates
    into calls."""

    def __init__(self, client: Any, *, lib: SimpleNamespace | None = None,
                 rate_hz: int = CALL_RATE_HZ, answer_timeout_s: int = ANSWER_TIMEOUT_S,
                 video_enabled: bool = False, avatar_enabled: bool = False,
                 portrait_enabled: bool = False) -> None:
        self.client = client
        self.lib = lib or load_pytgcalls()
        self.rate_hz = rate_hz
        self.answer_timeout_s = answer_timeout_s
        self.on_call: CallHandler | None = None
        self.active: dict[int, TelegramCall] = {}
        self.tasks: set[asyncio.Task[None]] = set()
        self.started = False
        self.video_enabled = video_enabled
        self.avatar_enabled = video_enabled and avatar_enabled
        self.portrait_enabled = video_enabled and portrait_enabled and not avatar_enabled
        self.video_requests: dict[int, float] = {}
        if self.video_enabled:
            # PyTgCalls installs its own raw handler in the constructor. Telethon
            # dispatches in registration order, so remember the video bit first.
            self.client.add_event_handler(self.on_phone_call, events.Raw(types=UpdatePhoneCall))
        try:
            self.calls = self.lib.PyTgCalls(self.client)
        except Exception:
            if self.video_enabled:
                self.client.remove_event_handler(self.on_phone_call)
            raise

    async def start(self, on_call: CallHandler) -> None:
        self.on_call = on_call
        if self.started:
            return
        self.calls.on_update()(self.on_update)
        try:
            await self.calls.start()
        except Exception:
            if self.video_enabled:
                self.client.remove_event_handler(self.on_phone_call)
            raise
        self.started = True
        if self.avatar_enabled or self.portrait_enabled:
            self._watch_remote_camera()

    def _watch_remote_camera(self) -> None:
        loop = asyncio.get_running_loop()

        def changed(chat_id: int, source: Any) -> None:
            if getattr(source.device, "name", "").upper() == "CAMERA":
                active = getattr(source.state, "name", "").upper() == "ACTIVE"
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(self._remote_camera, chat_id, active)

        try:
            self.calls._binding.on_remote_source_change(changed)
        except Exception as exc:
            log.warning("avatar camera signal unavailable (%s)", type(exc).__name__)

    def _remote_camera(self, chat_id: int, active: bool) -> None:
        call = self.active.get(chat_id)
        if call is not None and not call.ended and not call.video_requested:
            call.remote_camera_on = active
            if active:
                call._maybe_attach()
            else:
                call.camera_until = 0.0
                call.interrupt_avatar()

    async def on_phone_call(self, update: UpdatePhoneCall) -> None:
        """py-tgcalls drops the video bit when it synthesizes INCOMING_CALL."""
        request = update.phone_call
        if isinstance(request, PhoneCallRequested):
            self.video_requests.pop(request.admin_id, None)
            if request.video:
                if len(self.video_requests) >= VIDEO_REQUEST_LIMIT:
                    self.video_requests.pop(next(iter(self.video_requests)))
                self.video_requests[request.admin_id] = monotonic() + VIDEO_REQUEST_TTL_S

    async def dial(self, peer: Peer) -> TelegramCall:
        """Her call to the client; it rings on `TelegramCall.ring`. py-tgcalls finds the user
        in Telethon's entity cache, so the user is fetched first by the stored access hash (the
        cache is empty after a restart). A call already going on with this person is refused
        (`NoAnswer("busy")`)."""
        user_id = int(peer.external_id)
        if user_id in self.active:
            raise NoAnswer("busy")
        with contextlib.suppress(Exception):
            await self.client.get_entity(await input_peer(self.client, peer))
        call = TelegramCall(self, user_id)
        self.active[user_id] = call
        return call

    def forget(self, call: TelegramCall) -> None:
        """Only its own entry: the same person may already be ringing again."""
        if self.active.get(call.chat_id) is call:
            del self.active[call.chat_id]

    async def on_update(self, _client: Any, update: Any) -> None:
        lib = self.lib
        if isinstance(update, lib.StreamFrames):
            call = self.active.get(int(update.chat_id))
            if call is None or call.ended or update.direction != lib.Direction.INCOMING:
                return
            if update.device == lib.Device.MICROPHONE:
                for frame in update.frames:
                    call.feed(bytes(frame.frame))
            elif (call.capture_camera and update.device == lib.Device.CAMERA and update.frames):
                frame = update.frames[-1]
                info = frame.info
                call.feed_camera(CameraFrame(
                    frame.frame, info.width, info.height, int(info.rotation)))
            return
        if not isinstance(update, lib.ChatUpdate):
            return
        chat_id, status, statuses = int(update.chat_id), update.status, lib.ChatUpdate.Status
        if has_status(status, statuses.INCOMING_CALL):
            if chat_id in self.active or chat_id <= 0:
                return
            video = self.video_requests.pop(chat_id, 0.0) > monotonic()
            call = TelegramCall(self, chat_id, video_requested=video,
                                capture_camera=self.video_enabled)
            self.active[chat_id] = call
            task = asyncio.ensure_future(self.run(call))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
        elif any(has_status(status, getattr(statuses, name, 0))
                 for name in ("DISCARDED_CALL", "LEFT_CALL", "BUSY_CALL")):
            self.video_requests.pop(chat_id, None)
            call = self.active.pop(chat_id, None)
            if call is not None:
                call.remote_ended()

    async def run(self, call: TelegramCall) -> None:
        try:
            if self.on_call is not None:
                await self.on_call(call)
        except Exception:
            log.exception("call handler failed")
        finally:
            await call.hangup()
