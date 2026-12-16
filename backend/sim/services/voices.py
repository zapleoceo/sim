"""The voices a persona can speak with: Gemini TTS prebuilt voices and the voices cloned in our
Google project (`CLONED_VOICES`), both accepted by the Broker (`POST /v1/speech`). The persona page
offers this list (`GET /api/voices?persona_id=`: a cloned voice only to the personas it is given
to, `may_speak`; filtered by gender and searched by tone) and plays a sample
of each (`GET /api/voices/{id}/sample`); `persona.voice_id` must be one of the ids.

A sample is one short phrase spoken by the persona's TTS model, kept in this process
(`SampleCache`): the first listen costs one TTS call, the next ones nothing."""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from enum import StrEnum

SAMPLE_TEXT = "Привет! Это мой голос. Как тебе, нравится? Если что, могу говорить и быстрее."
SAMPLE_CACHE_SIZE = 64


class VoiceGender(StrEnum):
    FEMALE = "female"
    MALE = "male"


GENDER_WORDS = {VoiceGender.FEMALE: "женский", VoiceGender.MALE: "мужской"}


@dataclass(frozen=True)
class Voice:
    id: str
    tone: str
    gender: VoiceGender
    title: str = ""             # the name in the list; empty = the id
    # Gemini Live can speak it; a replicated voice needs paid tier 3 there, so a call uses
    # `call_voice` instead (`voice_for_calls`).
    live: bool = True
    call_voice: str = ""

    @property
    def label(self) -> str:
        return f"{self.title or self.id} — {self.tone}, {GENDER_WORDS[self.gender]}"

    def view(self) -> dict[str, str]:
        return {"id": self.id, "label": self.label, "gender": self.gender.value,
                "tone": self.tone}


F, M = VoiceGender.FEMALE, VoiceGender.MALE
GEMINI_VOICES: tuple[Voice, ...] = (
    Voice("Zephyr", "яркий", F),
    Voice("Puck", "бодрый", M),
    Voice("Charon", "информативный", M),
    Voice("Kore", "уверенный", F),
    Voice("Fenrir", "живой", M),
    Voice("Leda", "юный", F),
    Voice("Orus", "твёрдый", M),
    Voice("Aoede", "лёгкий", F),
    Voice("Callirrhoe", "спокойный", F),
    Voice("Autonoe", "яркий", F),
    Voice("Enceladus", "с придыханием", M),
    Voice("Iapetus", "чёткий", M),
    Voice("Umbriel", "спокойный", M),
    Voice("Algieba", "мягкий", M),
    Voice("Despina", "мягкий", F),
    Voice("Erinome", "чёткий", F),
    Voice("Algenib", "с хрипотцой", M),
    Voice("Rasalgethi", "информативный", M),
    Voice("Laomedeia", "бодрый", F),
    Voice("Achernar", "мягкий", F),
    Voice("Alnilam", "твёрдый", M),
    Voice("Schedar", "ровный", M),
    Voice("Gacrux", "зрелый", F),
    Voice("Pulcherrima", "напористый", F),
    Voice("Achird", "дружелюбный", M),
    Voice("Zubenelgenubi", "непринуждённый", M),
    Voice("Vindemiatrix", "нежный", F),
    Voice("Sadachbia", "живой", M),
    Voice("Sadaltager", "знающий", M),
    Voice("Sulafat", "тёплый", F),
)
# Voices replicated from a real person's recording in our Google project (`POST /v1beta/voices`
# with the person's consent recording; docs/reply.md, «Голоса»). The Broker passes the id to
# Gemini TTS (voice notes, samples); Gemini Live needs paid tier 3 for them (refused on
# 2026-12-06), so calls keep a prebuilt voice. Google drops a voice a year after its last use.
CLONED_VOICES: tuple[Voice, ...] = (
    # The first clone: from one 19 s voice note.
    Voice("voice_o5dxpbotuar3", "живой голос владельца, первая запись", M,
          title="Дима (клон 1)", live=False, call_voice="Achird"),
    # 2026-12-06: the same consent, a 28 s source (that note + 9 s of another one); the owner
    # found it closest in timbre.
    Voice("voice_pj4pw8ivyagl", "живой голос владельца, ближе по тембру", M,
          title="Дима (клон 2)", live=False, call_voice="Achird"),
)
VOICES: tuple[Voice, ...] = (*GEMINI_VOICES, *CLONED_VOICES)
VOICE_IDS: frozenset[str] = frozenset(voice.id for voice in VOICES)
_BY_ID = {voice.id: voice for voice in VOICES}


def is_voice(voice_id: str) -> bool:
    return voice_id in VOICE_IDS


CLONED_IDS: frozenset[str] = frozenset(voice.id for voice in CLONED_VOICES)
VoiceOwners = Mapping[str, Collection[int]]


def is_cloned(voice_id: str) -> bool:
    return voice_id in CLONED_IDS


def may_speak(voice_id: str, persona_id: int | None, owners: VoiceOwners) -> bool:
    """A prebuilt voice: any persona. A cloned one — a real person's voice — only the personas
    it is given to (`SIM_CLONED_VOICE_PERSONAS`, docs/reply.md «Голоса»)."""
    if not is_voice(voice_id):
        return False
    return not is_cloned(voice_id) or (persona_id is not None
                                      and persona_id in owners.get(voice_id, ()))


def voices_for(persona_id: int | None, owners: VoiceOwners) -> tuple[Voice, ...]:
    """The voices the persona page offers this persona."""
    return tuple(voice for voice in VOICES if may_speak(voice.id, persona_id, owners))


def stand_in(voice_id: str) -> str:
    """The prebuilt voice that speaks for a cloned one where the clone can not: in calls
    (Live needs tier 3) and when TTS fails with the clone. "" = none (a prebuilt voice)."""
    voice = _BY_ID.get(voice_id)
    return "" if voice is None else voice.call_voice


def voice_for_calls(voice_id: str) -> str:
    """The voice of her calls: her own, or the stand-in of a voice Live can not speak (a
    replicated one)."""
    voice = _BY_ID.get(voice_id)
    if voice is None or voice.live:
        return voice_id
    return stand_in(voice_id)


def call_clone(voice_id: str, enabled: bool) -> str:
    """The cloned voice her calls re-speak the live model's words with
    (`persona.call_clone_voice`, docs/calls.md «Клон в звонке»); "" = the live voice itself
    (the switch is off, or her voice is a prebuilt one Live speaks anyway)."""
    return voice_id if enabled and is_cloned(voice_id) else ""


def voices_to_speak(voice_id: str) -> tuple[str, ...]:
    """Her voice for a voice note, then its stand-in: a failed clone still sends a voice
    note, not text (the owner, 2026-12-06)."""
    return tuple(dict.fromkeys(v for v in (voice_id, stand_in(voice_id)) if v))


class SampleCache:
    """WAV samples by (TTS model, voice), the oldest dropped past `SAMPLE_CACHE_SIZE`."""

    def __init__(self, size: int = SAMPLE_CACHE_SIZE) -> None:
        self.size = size
        self.items: OrderedDict[tuple[str, str], tuple[bytes, str]] = OrderedDict()

    def get(self, model: str, voice: str) -> tuple[bytes, str] | None:
        found = self.items.get((model, voice))
        if found is not None:
            self.items.move_to_end((model, voice))
        return found

    def put(self, model: str, voice: str, data: bytes, mime: str) -> None:
        self.items[(model, voice)] = (data, mime)
        self.items.move_to_end((model, voice))
        while len(self.items) > self.size:
            self.items.popitem(last=False)


SAMPLES = SampleCache()
