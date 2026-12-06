"""The «алло» handshake at the start of a call (docs/calls.md, «Начало звонка»).

In life a call opens with «Алло?» — and a pause for the other side. The live model, told the
caller said «Алло?», answered with a whole speech (the owner, 2026-12-06: «сначала происходит
алло-хэндшейк, а Сим сразу спич толкает»). So her first turn is an instruction to say one or
two words and wait (`CallContext.greeting`, the rules in `CALL_RULES`), and this watch is the
technique behind it: until the caller says something, a silence of `OPENING_SILENCE_S` after
her words (or after he picked up her call) sends the live model one more short nudge
(`CallContext.nudge`, «Алло, слышно?»), at most `OPENING_NUDGES` times. Once he speaks the
opening is over and the watch is silent for the rest of the call.

Pure state: the audio bridge feeds it the model events and asks `due()` on a timer."""
from __future__ import annotations

from dataclasses import dataclass

OPENING_SILENCE_S = 3.0
OPENING_NUDGES = 2
OPENING_TICK_S = 0.2

HER_TURN_ENDS = frozenset({"turn_complete", "interrupted"})


@dataclass
class Opening:
    nudge: str                       # "" = no watch
    started: float                   # the bridge's clock when the call was answered
    her_turn: bool = False           # her words are coming (the greeting was sent, or a nudge)
    silence_s: float = OPENING_SILENCE_S
    max_nudges: int = OPENING_NUDGES
    heard: bool = False              # the caller said something: the opening is over
    nudges: int = 0

    def __post_init__(self) -> None:
        self.quiet_since = self.started

    @property
    def active(self) -> bool:
        return bool(self.nudge.strip()) and not self.heard and self.nudges < self.max_nudges

    def event(self, kind: str, now: float) -> None:
        """A live model event: the caller's speech ends the opening; her audio is her turn."""
        if kind == "transcript_in":
            self.heard = True
        elif kind == "audio":
            self.her_turn = True
        elif kind in HER_TURN_ENDS:
            self.her_turn = False
            self.quiet_since = now

    def due(self, now: float, *, playing: bool) -> bool:
        """Time to nudge: still the opening, she is neither talking nor playing, and the line
        has been quiet for `silence_s`."""
        if not self.active:
            return False
        if self.her_turn or playing:
            self.quiet_since = now
            return False
        return now - self.quiet_since >= self.silence_s

    def sent(self, now: float) -> None:
        self.nudges += 1
        self.her_turn = True
        self.quiet_since = now
