"""Drive one outgoing avatar from actual Telegram playback, without a second audio queue."""
from dataclasses import dataclass
from math import sqrt

from sim.telegram.calls.pcm import FRAME_MS, _samples, frame_bytes


@dataclass(frozen=True, slots=True)
class Pose:
    playback_ms: int
    openness: float


class AvatarClock:
    """Consume one played mono frame at a time. Emit 25 poses/s, including silence."""

    def __init__(self, rate_hz: int = 48000) -> None:
        if rate_hz <= 0 or rate_hz * FRAME_MS % 1000:
            raise ValueError("expected an integral number of samples per frame")
        self._frame_size = frame_bytes(rate_hz)
        self._elapsed = 0
        self._peak = 0.0

    def played(self, pcm: bytes) -> Pose | None:
        if len(pcm) != self._frame_size:
            raise ValueError("expected one complete Telegram frame")
        samples = _samples(pcm)
        rms = sqrt(sum(s * s for s in samples) / len(samples))
        self._peak = max(self._peak, min(1.0, (rms - 180) / 6500))
        self._elapsed += FRAME_MS
        if self._elapsed % 40:
            return None
        pose = Pose(self._elapsed, self._peak)
        self._peak = 0.0
        return pose

    def interrupt(self) -> Pose:
        """Discard pre-interruption energy while keeping the playback timeline."""
        self._peak = 0.0
        return Pose(self._elapsed, 0.0)
