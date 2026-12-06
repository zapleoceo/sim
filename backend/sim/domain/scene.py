"""The scene she is in right now: one source of truth for every photo, video, video note and voice
note (docs/persona-life.md, «Сцена и непрерывность»). Computed by code from the day plan (or the
routine) and the clock, never invented per generation."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from typing import Any

from sim.domain.life import Ambience, BusyLevel, Mood


class Light(StrEnum):
    MORNING_DAYLIGHT = "morning_daylight"
    DAYLIGHT = "daylight"
    GOLDEN_HOUR = "golden_hour"
    EVENING_LAMP = "evening_lamp"
    NIGHT = "night"


class ShotType(StrEnum):
    FRONT_SELFIE = "front_selfie"       # her phone's front camera at arm's length
    MIRROR_SELFIE = "mirror_selfie"     # the phone is seen only in the mirror
    TAKEN_BY_OTHER = "taken_by_other"   # someone she is with took it
    VIEW = "view"                       # her phone's rear camera on what she sees; not her
    TIMER = "timer"                     # her phone propped up on a self-timer, nobody near


class Framing(StrEnum):
    """The angle of a new picture, chosen by the reply model (`generate.framing`). The owner,
    2026-12-06: a live person shoots from the arm, from above, from the side, in the mirror, full
    length by a friend, from the back, from far; and a view close, far, from above, from the
    side — and does not repeat the last angle."""

    CLOSE = "close"
    HALF = "half"
    FULL = "full"
    BACK = "back"
    FAR = "far"
    ABOVE = "above"
    SIDE = "side"


# Framings a front selfie at arm's length can not give: someone (or a self-timer) shoots them.
DISTANT_FRAMINGS = frozenset({Framing.FULL, Framing.BACK, Framing.FAR})
# A view (she is not in it) has no back and no «full length».
VIEW_FRAMINGS = frozenset({Framing.CLOSE, Framing.FAR, Framing.ABOVE, Framing.SIDE})

SHOT_WORDS: dict[str, str] = {
    ShotType.FRONT_SELFIE: "селфи с руки",
    ShotType.MIRROR_SELFIE: "в зеркале",
    ShotType.TAKEN_BY_OTHER: "снял кто-то рядом",
    ShotType.TIMER: "на таймере",
    ShotType.VIEW: "вид без тебя",
}
FRAMING_WORDS: dict[str, str] = {
    Framing.CLOSE: "крупно",
    Framing.HALF: "по пояс",
    Framing.FULL: "в полный рост",
    Framing.BACK: "со спины",
    Framing.FAR: "издалека",
    Framing.ABOVE: "сверху",
    Framing.SIDE: "сбоку",
}


def shot_words(shot: str, framing: str = "") -> str:
    """«селфи с руки, сверху» — how a past picture was taken, for her facts."""
    words = (SHOT_WORDS.get(shot, shot), FRAMING_WORDS.get(framing, ""))
    return ", ".join(word for word in words if word)


class CameraHold(StrEnum):
    """How a video note / speaking video is filmed at this moment (visual.camera_for)."""

    HANDHELD = "handheld"       # front camera in her hand at arm's length (the usual way)
    PROPPED = "propped"         # the phone leans on something: her hands are busy
    IMPOSSIBLE = "impossible"   # she can not film now (driving, running, shower, asleep)


@dataclass(frozen=True)
class Camera:
    hold: CameraHold
    reason: str                 # Russian, for the journal and the plan check


@dataclass(frozen=True)
class SceneCard:
    day: date
    event_id: str               # stable within one event: same id = same room, same clothes
    place: str
    place_details: str
    activity: str
    with_whom: tuple[str, ...]
    outfit: str
    light: Light
    ambience: Ambience
    busy: BusyLevel
    indoors: bool
    mood: Mood = Mood.CALM      # her mood now and why (the planned event, docs/persona-life.md)
    mood_why: str = ""

    def as_json(self) -> dict[str, Any]:
        """What a generation row keeps (`generation.scene`) to find same-scene photos later;
        the activity and the light are shown with the picture in the media library."""
        return {"day": self.day.isoformat(), "event_id": self.event_id, "place": self.place,
                "outfit": self.outfit, "ambience": self.ambience.value,
                "activity": self.activity, "light": self.light.value}
