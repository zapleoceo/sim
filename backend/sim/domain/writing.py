"""How she types right now (docs/writing.md): the device in her hands and how much attention she
has. The owner (2026-11-22): «стили общения зависят от обстоятельств: со смартфона или с ноута,
голосом или видео, на бегу или в лифте». Pure values; chosen by sim/services/writing.py."""
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from sim.domain.life import Mood


class Device(StrEnum):
    PHONE = "phone"
    LAPTOP = "laptop"


class Pace(StrEnum):
    RELAXED = "relaxed"     # free, phone or laptop in hand
    BUSY = "busy"           # doing something or on a call: one line between things
    MOVING = "moving"       # walking, in a tram, in a lift: one hand, a few words
    SLEEPY = "sleepy"       # late night, in bed


# A word or a short turn of phrase, never a sentence of his (Главный, 2026-12-07).
Phrase = Annotated[str, Field(min_length=1, max_length=40)]
MAX_AVOID = 24


class WritingProfile(BaseModel):
    """Her own manner, counted on the real person's messages — numbers and a few words, never his
    texts (docs/writing.md, «Своя манера»; `persona.writing`, migration 0022). «Главный»,
    2026-12-07: a blind test found СимДима by length, punctuation and stock phrases."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    typical_chars: int = Field(ge=3, le=1000)       # the median message
    long_chars: int = Field(ge=3, le=2000)          # longer than this is rare (p90)
    end_period: float = Field(ge=0, le=1)           # share of messages ending with «.»
    lower_start: float = Field(ge=0, le=1)          # share starting with a small letter
    smile_bracket: float = Field(ge=0, le=1)        # share with «)»
    emoji: float = Field(ge=0, le=1)
    exclaim: float = Field(ge=0, le=1)
    burst_max: int = Field(ge=1, le=5)              # messages in a row (p90)
    # Share of his messages with a typo; the «phone» scales every mode's typo rate by it.
    typos: float | None = Field(default=None, ge=0, le=0.5)
    words: list[Phrase] = Field(default_factory=list, max_length=12)   # his words
    # Not his — words and short stock phrases a model writes and he never does (a ban).
    avoid: list[Phrase] = Field(default_factory=list, max_length=MAX_AVOID)
    source: str = Field(default="", max_length=200)                 # how it was counted


def writing_profile(raw: dict[str, Any] | None) -> WritingProfile | None:
    """The stored profile; none or a broken one — the common rules only."""
    if not raw:
        return None
    try:
        return WritingProfile.model_validate(raw)
    except ValidationError:
        return None


@dataclass(frozen=True)
class WritingMode:
    device: Device
    pace: Pace
    situation: str          # Russian, for the context block: «едет в трамвае»
    max_messages: int       # messages in one turn
    max_chars: int          # a soft limit for one message
    typo_rate: float        # chance that one message gets one smartphone typo
    lowercase_rate: float   # chance that a message starts with a small letter
    mood: Mood = Mood.CALM  # her mood now (the planned event) and why
    mood_why: str = ""
    profile: WritingProfile | None = None   # her own manner on top of the mode


# (device, pace) -> (max_messages, max_chars, typo_rate, lowercase_rate)
LIMITS: dict[tuple[Device, Pace], tuple[int, int, float, float]] = {
    (Device.PHONE, Pace.RELAXED): (3, 220, 0.12, 0.3),
    (Device.PHONE, Pace.BUSY): (1, 90, 0.25, 0.6),
    (Device.PHONE, Pace.MOVING): (1, 60, 0.35, 0.7),
    (Device.PHONE, Pace.SLEEPY): (2, 90, 0.25, 0.8),
    (Device.LAPTOP, Pace.RELAXED): (3, 400, 0.03, 0.0),
    (Device.LAPTOP, Pace.BUSY): (1, 140, 0.06, 0.1),
    (Device.LAPTOP, Pace.MOVING): (1, 60, 0.35, 0.7),
    (Device.LAPTOP, Pace.SLEEPY): (2, 120, 0.1, 0.4),
}


# The typo rate of a free phone: a profile's `typos` scales every mode by its ratio to this.
BASE_TYPO_RATE = LIMITS[(Device.PHONE, Pace.RELAXED)][2]


def mode(device: Device, pace: Pace, situation: str) -> WritingMode:
    messages, chars, typos, lower = LIMITS[(device, pace)]
    return WritingMode(device=device, pace=pace, situation=situation, max_messages=messages,
                       max_chars=chars, typo_rate=typos, lowercase_rate=lower)


# Neutral: the persona may be a man (an audit, 2026-12-06).
DEFAULT_MODE = mode(Device.PHONE, Pace.RELAXED, "свободное время, телефон в руке")
