"""The persona's life (docs/persona-life.md): her static world (`persona.life`), the events of a
planned day (`persona_day.events`) and the JSON the daily planner must return.

Pure pydantic models and checks: the API, the planner, the context and the scene all read the
same definitions. Times are local wall-clock "HH:MM" in the persona's time zone; an event whose
end is earlier than its start runs past midnight."""
from __future__ import annotations

import re
from enum import StrEnum
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

from sim.domain.enums import ArcStatus

DAY_MINUTES = 24 * 60
HHMM_PATTERN = r"^([01]\d|2[0-3]):[0-5]\d$"
PLAN_MIN_EVENTS = 6
PLAN_MAX_EVENTS = 14
DAY_MAX_EVENTS = 30
# An outfit may change only when the place changes, after a pause this long, or around an
# event she is away for (a run, a shower, sleep).
OUTFIT_CHANGE_GAP_MIN = 30
MAX_OUTFIT_CHANGES = 6

HHMM = Annotated[str, Field(pattern=HHMM_PATTERN, description="Local time HH:MM.")]
Name = Annotated[str, Field(min_length=1, max_length=120)]
Weekday = Annotated[int, Field(ge=0, le=6, description="0 = Monday … 6 = Sunday.")]


class BusyLevel(StrEnum):
    """How reachable she is during an event (docs/persona-life.md, «Занятость»)."""

    FREE = "free"           # answers as usual
    PARTIAL = "partial"     # answers late and short
    AWAY = "away"           # phone not in hand (sleep, a run): answers after the event


class Mood(StrEnum):
    """Her mood during an event of the day (docs/persona-life.md, «Настроение дня»): the owner
    (2026-11-22) — she is always too polite, never nervous; a day of a living person has bad
    stretches. The planner chooses it with a concrete reason; the reply follows it
    (sim/services/writing.py)."""

    GOOD = "good"               # in a good mood, joking
    CALM = "calm"               # even (the default)
    TIRED = "tired"
    IRRITATED = "irritated"
    UPSET = "upset"             # sad, hurt
    ANXIOUS = "anxious"         # on edge, worried


MOOD_WORDS = {Mood.GOOD: "хорошее", Mood.CALM: "ровное", Mood.TIRED: "устала",
              Mood.IRRITATED: "раздражена, не в духе", Mood.UPSET: "расстроена",
              Mood.ANXIOUS: "на нервах"}


class Ambience(StrEnum):
    """The sound of the place: background of voice notes and of generated videos."""

    NONE = "none"
    QUIET_HOME = "quiet_home"
    KITCHEN = "kitchen"
    STREET = "street"
    PARK = "park"
    CAFE = "cafe"
    CAR = "car"
    TRANSPORT = "transport"
    OFFICE = "office"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


def minutes(hhmm: str) -> int:
    """`07:30` -> 450."""
    hours, mins = hhmm.split(":")
    return int(hours) * 60 + int(mins)


def hhmm(total: int) -> str:
    """450 -> `07:30`; minutes past midnight wrap around."""
    value = total % DAY_MINUTES
    return f"{value // 60:02d}:{value % 60:02d}"


def span(start: str, end: str) -> tuple[int, int]:
    """(start, end) in minutes; an end not after the start is on the next day."""
    first, last = minutes(start), minutes(end)
    return first, last if last > first else last + DAY_MINUTES


# --- the static world ------------------------------------------------------------------------


class RoutineSlot(_Strict):
    """One line of her usual week: on these weekdays, from `start` to `end`, she does this."""

    days: list[Weekday] = Field(min_length=1, max_length=7)
    start: HHMM
    end: HHMM
    activity: str = Field(min_length=1, max_length=300)
    place: str = Field(default="", max_length=200)
    with_whom: list[Name] = Field(default_factory=list, max_length=10)
    busy: BusyLevel = BusyLevel.FREE
    outfit: str = Field(default="", max_length=300)
    ambience: Ambience | None = None

    @model_validator(mode="after")
    def _not_empty(self) -> RoutineSlot:
        if self.start == self.end:
            raise ValueError("start and end must differ")
        return self


class Person(_Strict):
    name: Name
    relation: str = Field(default="", max_length=200)
    traits: str = Field(default="", max_length=1000)
    contact: str = Field(default="", max_length=300)
    notes: str = Field(default="", max_length=1000)


class Hobby(_Strict):
    name: Name
    details: str = Field(default="", max_length=1000)
    frequency: str = Field(default="", max_length=120)


def place_label(text: str) -> str:
    """Case, spacing and punctuation do not distinguish otherwise equal scene labels."""
    return " ".join(re.findall(r"\w+", text.casefold()))


class Place(_Strict):
    name: Name
    lighting_reference: str = Field(default="", max_length=600)
    kind: str = Field(default="", max_length=60)
    details: str = Field(default="", max_length=1000)
    media_ids: list[int] = Field(default_factory=list, max_length=6)
    aliases: list[Name] = Field(default_factory=list, max_length=12)

    def reference_labels(self) -> set[str]:
        return {label for name in (self.name, *self.aliases) if (label := place_label(name))}


Detail = Annotated[str, Field(max_length=300)]


class Look(_Strict):
    """The constant details of her look, the same on every photo and video until the owner
    changes them (docs/persona-life.md, «Облик и дом»). Free text, any language."""

    nails: Detail = ""          # colour, shape and length of the manicure
    earrings: Detail = ""
    jewelry: Detail = ""        # rings, necklace, watch, bracelets
    hair: Detail = ""           # usual styling, clips, hair ties
    other: Detail = ""          # glasses, tattoos, a scar, perfume bottle on the shelf, ...

    def details(self) -> list[tuple[str, str]]:
        """(field, value) of the filled details, in a fixed order."""
        return [(key, " ".join(value.split())) for key, value in self.model_dump().items()
                if value.strip()]


class Room(_Strict):
    """One room of her apartment, described once so every picture of it is the same room.
    `layout`, `lamps` and `window_view` are the three things that drifted from photo to photo
    on production (where the desk stands, which lamp, what is outside): each is fixed apart."""

    name: Name
    details: str = Field(default="", max_length=1000)
    layout: Detail = ""         # where the furniture stands: «the desk by the left window»
    lamps: Detail = ""          # exactly which lamps: «a brass swing-arm desk lamp»
    window_view: Detail = ""    # what is outside its window, always the same
    # The owner's own photos of this room (his library, private): the image model gets them
    # first, so a picture at home is this very room (the owner, 2026-12-06: «Это обзор моей
    # комнаты, очень внимательно её надо тоже использовать»).
    media_ids: list[int] = Field(default_factory=list, max_length=6)

    strict_reference: bool = False  # only explicitly assigned private library photos are canon

    def fixed(self) -> list[tuple[str, str]]:
        """(field, value) of the filled fixed parts — layout, lamps, window view — one line
        each."""
        return [(key, " ".join(value.split())) for key, value in
                (("layout", self.layout), ("lamps", self.lamps),
                 ("window_view", self.window_view)) if value.strip()]


class Home(_Strict):
    """Her own apartment: always the same place (owner: «чтобы не было ощущения, что она
    вечно в новом помещении»). `details` — the whole flat; `rooms` — each room. The first room
    is where she is at home when nothing points to another room."""

    details: str = Field(default="", max_length=1000)
    rooms: list[Room] = Field(default_factory=list, max_length=12)


class Location(_Strict):
    """Where she lives (docs/persona-life.md, «Место и климат»): the planner's season and
    holidays come from it — СимДима in Nha Trang got a «winter» December with a hoodie and
    German holidays while the calendar knew only Marina's Dresden (2026-12-06). Empty = the
    old default (Germany, the seasons of the north)."""

    city: str = Field(default="", max_length=120)
    country: str = Field(default="", max_length=120)     # «Вьетнам», «Германия» or a code
    climate: str = Field(default="", max_length=300,
                         description="The weather of the year in a line, e.g. «жарко круглый "
                                     "год, сезон дождей октябрь–декабрь».")

    @property
    def empty(self) -> bool:
        return not (self.city.strip() or self.country.strip() or self.climate.strip())

    def line(self) -> str:
        """«Нячанг, Вьетнам; климат: …» — for the planner and her context."""
        where = ", ".join(part.strip() for part in (self.city, self.country) if part.strip())
        climate = f"климат: {self.climate.strip()}" if self.climate.strip() else ""
        return "; ".join(part for part in (where, climate) if part)


class Outfit(_Strict):
    """One of her real looks (docs/persona-life.md, «Гардероб»): the planner dresses her only
    from these, word for word, and photos and videos wear exactly that."""

    name: Name
    outfit: str = Field(min_length=1, max_length=300,
                        description="Exactly what she wears: items, colours, shoes, glasses, "
                                    "bag.")
    occasions: str = Field(default="", max_length=300,
                           description="Where and when she wears it: «кафе, прогулка», «дома».")
    # A library photo of this look: generated photos copy the clothes, shoes, glasses and bag
    # from it, not only from the text (the owner, 2026-12-06: «все детали очень важны»).
    media_id: int | None = None


class PersonaLife(_Strict):
    """`persona.life`. Empty is valid: then there is no routine and nothing to plan from."""

    routine: list[RoutineSlot] = Field(default_factory=list, max_length=60)
    people: list[Person] = Field(default_factory=list, max_length=60)
    hobbies: list[Hobby] = Field(default_factory=list, max_length=40)
    places: list[Place] = Field(default_factory=list, max_length=40)
    look: Look = Field(default_factory=Look)
    home: Home = Field(default_factory=Home)
    location: Location = Field(default_factory=Location)
    wardrobe: list[Outfit] = Field(default_factory=list, max_length=40)

    @model_validator(mode="after")
    def unique_reference_places(self) -> PersonaLife:
        used: set[str] = set()
        for place in self.places:
            if place.media_ids:
                labels = place.reference_labels()
                if not labels or labels & used:
                    raise ValueError("У мест с эталонами должны быть однозначные названия")
                used.update(labels)
        return self

    def reference_place(self, scene_place: str) -> Place | None:
        label = place_label(scene_place)
        return next((p for p in self.places if p.media_ids and label in p.reference_labels()),
                    None)

    def own_photo_ids(self) -> list[int]:
        """The owner's photos the life points to (wardrobe looks, rooms): private files of
        this persona's library (sim/services/media_library.make_private)."""
        looks = [item.media_id for item in self.wardrobe if item.media_id is not None]
        rooms = [media_id for room in self.home.rooms for media_id in room.media_ids]
        venues = [media_id for place in self.places for media_id in place.media_ids]
        return list(dict.fromkeys([*looks, *rooms, *venues]))

    @property
    def empty(self) -> bool:
        return not (self.routine or self.people or self.hobbies or self.places
                    or not self.location.empty)


# --- a planned day ---------------------------------------------------------------------------


class DayEvent(_Strict):
    """One event of a planned day."""

    start: HHMM
    end: HHMM
    title: str = Field(min_length=1, max_length=200, description="What she does.")
    place: str = Field(default="", max_length=200)
    with_whom: list[Name] = Field(default_factory=list, max_length=10)
    busy: BusyLevel = BusyLevel.FREE
    details: str = Field(default="", max_length=600,
                         description="Small concrete incidents and details of this event.")
    outfit: str = Field(default="", max_length=300,
                        description="What she wears during this event (same as before unless "
                                    "she plausibly changed).")
    ambience: Ambience = Field(default=Ambience.NONE,
                               description="The sound of the place during this event.")
    mood: Mood = Field(default=Mood.CALM, description="Her mood during this event.")
    mood_why: str = Field(default="", max_length=200,
                          description="The concrete reason of a mood that is not calm.")


class ArcUpdate(_Strict):
    arc_id: int
    stage: str = Field(min_length=1, max_length=500)
    status: ArcStatus = ArcStatus.ACTIVE


class DayPlan(_Strict):
    """What the daily planner returns (`response_format: json_schema`)."""

    events: list[DayEvent] = Field(min_length=PLAN_MIN_EVENTS, max_length=PLAN_MAX_EVENTS)
    arc_updates: list[ArcUpdate] = Field(default_factory=list, max_length=10)
    yesterday_summary: str = Field(default="", max_length=1000)


def day_errors(events: list[DayEvent]) -> list[str]:
    """Times in order, no overlaps, only the last event may run past midnight."""
    errors: list[str] = []
    previous_end: int | None = None
    for i, event in enumerate(events):
        if event.start == event.end:
            errors.append(f"events[{i}]: начало и конец совпадают")
            continue
        first, last = span(event.start, event.end)
        if last > DAY_MINUTES and i != len(events) - 1:
            errors.append(f"events[{i}]: через полночь может идти только последнее событие")
        if previous_end is not None and first < previous_end:
            errors.append(f"events[{i}]: начинается раньше, чем кончилось предыдущее "
                          f"({event.start} < {hhmm(previous_end)}), события по порядку и без "
                          "наложений")
        previous_end = last
    return errors


def outfit_errors(events: list[DayEvent]) -> list[str]:
    """The planner keeps her clothes through the day: every event says what she wears, and the
    outfit changes only with a reason (another place, a pause, after being away)."""
    errors = [f"events[{i}]: не указано outfit" for i, event in enumerate(events)
              if not event.outfit.strip()]
    changes = 0
    for i in range(1, len(events)):
        before, after = events[i - 1], events[i]
        if _same(before.outfit, after.outfit) or not after.outfit.strip():
            continue
        changes += 1
        gap = minutes(after.start) - span(before.start, before.end)[1]
        reason = (not _same(before.place, after.place) or gap >= OUTFIT_CHANGE_GAP_MIN
                  or BusyLevel.AWAY in (before.busy, after.busy))
        if not reason:
            errors.append(f"events[{i}]: одежда сменилась без причины (то же место, без паузы) — "
                          "оставь ту же одежду или добавь событие, где она переодевается")
    if changes > MAX_OUTFIT_CHANGES:
        errors.append(f"одежда меняется {changes} раз за день — слишком часто")
    return errors


def wardrobe_errors(events: list[DayEvent], wardrobe: list[Outfit]) -> list[str]:
    """With a wardrobe every outfit of the day is one of its looks, word for word (the owner,
    2026-12-06: «чтобы СимДима отвечал моими же образами»). No wardrobe — nothing to check."""
    if not wardrobe:
        return []
    known = {" ".join(item.outfit.lower().split()) for item in wardrobe}
    return [f"events[{i}]: outfit «{event.outfit}» не из гардероба — возьми один образ "
            "из «Гардероба» дословно" for i, event in enumerate(events)
            if event.outfit.strip() and " ".join(event.outfit.lower().split()) not in known]


def outfit_photo(wardrobe: list[Outfit], outfit: str) -> int | None:
    """The library photo of the wardrobe look she wears now (`outfit` word for word, as the
    planner wrote it), or None."""
    for item in wardrobe:
        if item.media_id is not None and _same(item.outfit, outfit):
            return item.media_id
    return None


def _same(a: str, b: str) -> bool:
    return " ".join(a.lower().split()) == " ".join(b.lower().split())
