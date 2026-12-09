"""The persona's answer: a strict JSON plan the reply model must return (docs/reply.md).

The JSON schema sent to the Broker (`response_format: json_schema`) is generated from these
models, so the prompt, the validation and the executor share one definition."""
from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from sim.domain.reply_schema import compact_media_union

MAX_CALL_DELAY_MIN = 720


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GenerateSpec(_Strict):
    """Ask for a new photo / video of the persona, made from her reference photos."""

    prompt: str = Field(min_length=3, max_length=2000,
                        description="Only her pose, action, expression and mood. The place, "
                                    "clothes and light come from her current scene.")
    shot: Literal["", "selfie", "mirror", "by_other", "timer", "view"] = Field(
        default="", description="How the picture is taken: a front-camera selfie (default), a "
                                "mirror selfie, taken by someone who is with her now, her "
                                "phone on a self-timer (nobody near), or a view: what she sees "
                                "(a screen, food, the view), she is not in it.")
    framing: Literal["", "close", "half", "full", "back", "far", "above", "side"] = Field(
        default="", description="The angle: close-up, waist up, full length, from the back, "
                                "from far, from above, from the side. Empty = as it comes.")
    caption: str = Field(min_length=3, max_length=300,
                         description="One line: what it is, saved to the media library.")
    tags: list[str] = Field(default_factory=list, max_length=12,
                            description="Short lowercase tags so it can be reused later.")
    speech: str = Field(default="", max_length=400,
                        description="Exact words she says on camera, in the chat language: 1–2 "
                                    "short spoken sentences addressed to this person, "
                                    "continuing the conversation.")


class TextAction(_Strict):
    type: Literal["text"]
    text: str = Field(min_length=1, max_length=4000)


class VoiceAction(_Strict):
    type: Literal["voice"]
    text: str = Field(min_length=1, max_length=1500, description="What she says out loud.")
    style: str = Field(default="", max_length=40,
                       description="Mood of THIS voice message in 1-3 words, e.g. «весело», "
                                   "«устало», «с улыбкой». Empty = her usual manner.")


def tts_style(base: str, mood: str) -> str:
    """The TTS delivery hint: the persona's usual manner plus this message's mood. Kept to a
    few words: the TTS model reads a long description aloud or pauses (seen in production)."""
    return ", ".join(part.strip() for part in (mood, base) if part.strip())[:80]


class PhotoAction(_Strict):
    """Send a ready photo (`media_id` from the catalog) or generate a new one (`generate`)."""

    type: Literal["photo"]
    media_id: int | None = None
    generate: GenerateSpec | None = None
    caption: str = Field(default="", max_length=1000, description="Text under the photo.")


class VideoAction(_Strict):
    type: Literal["video"]
    media_id: int | None = None
    generate: GenerateSpec | None = None
    caption: str = Field(default="", max_length=1000)


class VideoNoteAction(_Strict):
    """A round video message («кружок»): a ready video from the catalog (`media_id`), cut to a
    circle before sending, or a new one (`generate`). Telegram shows no text under a circle."""

    type: Literal["video_note"]
    media_id: int | None = None
    generate: GenerateSpec | None = None


class StickerAction(_Strict):
    """One of her account's stickers, by its id in «Стикеры» (docs/stickers.md)."""

    type: Literal["sticker"]
    sticker_id: int


# Reactions Telegram lets anyone put (WhatsApp takes any emoji): her short answer to his message
# without words, like a person taps one (docs/reply.md, «Реакция»).
REACTIONS = ("👍", "❤", "🔥", "🤣", "😁", "🥰", "👏", "🤔", "😢", "🙏", "👌", "😍", "💯", "🤝",
             "😎", "😱", "🎉")


class ReactionAction(_Strict):
    """Her emoji on his last message (docs/reply.md, «Реакция»): not a message of its own."""

    type: Literal["reaction"]
    emoji: Literal[REACTIONS]  # type: ignore[valid-type]


MediaAction = PhotoAction | VideoAction | VideoNoteAction

Action = Annotated[TextAction | VoiceAction | PhotoAction | VideoAction | VideoNoteAction
                   | StickerAction | ReactionAction, Field(discriminator="type")]


class ClientFact(_Strict):
    fact: str = Field(min_length=3, max_length=300)


class SelfFact(_Strict):
    fact: str = Field(min_length=3, max_length=300,
                      description="A new durable fact she told about herself in this answer.")
    source: Literal["invented", "vera"] = Field(
        default="invented", description="'vera' only when the fact is in her own messages shown "
                                        "in «Из твоей жизни» (their event numbers in "
                                        "vera_events); otherwise 'invented'.")
    vera_events: list[int] = Field(default_factory=list, max_length=8,
                                   description="Event numbers of those messages.")


class RecallSpec(_Strict):
    """«А помнишь…?» (docs/memory.md): look up past days before answering. Either dates — ISO
    or a Russian phrase («позавчера», «в прошлую субботу», «неделю назад») that code resolves
    against her clock — or a topic to search for."""

    date_from: str = Field(default="", max_length=60,
                           description="First day: ISO date or a phrase like «позавчера».")
    date_to: str = Field(default="", max_length=60,
                         description="Last day of a period; empty = the same as date_from.")
    query: str = Field(default="", max_length=200,
                       description="What to look for when the day is unknown, e.g. «работа».")

    @model_validator(mode="after")
    def _something(self) -> RecallSpec:
        if not self.date_from.strip() and not self.query.strip():
            raise ValueError("recall needs date_from or query")
        return self


class CallSpec(_Strict):
    """She calls him herself: within a minute of this turn, or `in_minutes` later (a call back
    she promised on a call, «наберу через полчаса») — her own tool, like a message
    (docs/initiative.md)."""

    topic: str = Field(min_length=1, max_length=300,
                       description="Why she calls, in a few words, e.g. «договорились "
                                   "созвониться».")
    in_minutes: int = Field(default=0, ge=0, le=MAX_CALL_DELAY_MIN,
                            description="In how many minutes she dials: 0 = now (within a "
                                        "minute), 30 = in half an hour; at most 12 hours.")


class NextSpec(_Strict):
    """Her next touch in this chat (docs/follow-up.md): write first in `in_hours` about `topic`,
    or not write (`write` false) — and always why."""

    write: bool = Field(description="True = you will write him first later; false = you do not "
                                    "plan to write first (wait for him, or let him go).")
    in_hours: float = Field(default=0, ge=0, le=720,
                            description="In how many hours you write first (2 = in two hours, "
                                        "24 = tomorrow, 72 = in three days). Only when write.")
    topic: str = Field(default="", max_length=300,
                       description="What you will write about, in a few words. Only when "
                                   "write.")
    why: str = Field(min_length=1, max_length=300,
                     description="Why this time and topic, or why you do not write first.")

    @model_validator(mode="after")
    def _topic(self) -> NextSpec:
        if self.write and not self.topic.strip():
            raise ValueError("next.write needs a topic")
        return self


class ReplyPlan(_Strict):
    """`messages` empty = stay silent this turn (allowed, e.g. the client said goodbye).
    `recall` with no messages = «let me remember first»: code looks the days up and asks again
    (once per turn); with messages it is ignored. `call` = she dials him herself after the
    messages (only where the facts allow it)."""

    messages: list[Action] = Field(default_factory=list, max_length=8)
    # New durable facts about the client learned from the latest messages (name, city, ...).
    remember: list[ClientFact] = Field(default_factory=list, max_length=10)
    # New durable facts about HERSELF invented in this answer (the neighbour's dog is Rex):
    # kept in `persona_canon` and shown in every chat (docs/persona-life.md, «Канон»).
    canon: list[SelfFact] = Field(default_factory=list, max_length=5)
    recall: RecallSpec | None = None
    call: CallSpec | None = None
    # Her next touch: when and about what she writes first, or that she does not and why.
    next: NextSpec | None = None

    @property
    def wants_recall(self) -> bool:
        return self.recall is not None and not self.messages


def reply_plan_schema() -> dict[str, Any]:
    """The schema the reply model answers by (`response_format: json_schema`): `ReplyPlan`
    with EVERY field required — `messages`, `remember`, `canon` may be empty lists, `recall`
    and `call` null — and `next` never null. Parsing stays lenient (a missing field takes its
    default; a plan without `next` keeps the previous decision).

    Gemini writes only the required fields as a rule: with `next` alone required it left
    `messages` out of 9 of 11 turns on 2026-12-05 (she «answered» in `next.why` and sent
    nothing); with nothing required it left `next` out of all six first reviews."""
    schema = ReplyPlan.model_json_schema()
    compact_media_union(schema)
    field = schema["properties"]["next"]
    field.pop("anyOf", None)
    field["$ref"] = "#/$defs/NextSpec"
    for prop in schema["properties"].values():
        prop.pop("default", None)
    schema["required"] = list(schema["properties"])
    return schema


def media_choice_errors(plan: ReplyPlan) -> list[str]:
    """A photo / video / video note action needs exactly one of `media_id` / `generate`."""
    errors = []
    for i, action in enumerate(plan.messages):
        if isinstance(action, MediaAction) and (
            (action.media_id is None) == (action.generate is None)
        ):
            errors.append(f"messages[{i}]: give exactly one of media_id or generate")
    return errors


def speech_errors(plan: ReplyPlan) -> list[str]:
    """A new video note is a spoken message: `generate.speech` must say what she says."""
    errors = []
    for i, action in enumerate(plan.messages):
        if (isinstance(action, VideoNoteAction) and action.generate is not None
                and not action.generate.speech.strip()):
            errors.append(f"messages[{i}]: у нового кружка нужен generate.speech — точные "
                          "слова, которые ты говоришь в камеру этому человеку")
    return errors


class GuardVerdict(_Strict):
    ok: bool
    reason: str = Field(default="", max_length=500)
