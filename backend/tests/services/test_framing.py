"""The angle of a new picture (docs/persona-life.md, «Ракурс»). The owner, 2026-12-06: a live
person shoots from the arm, from above, from the side, in the mirror, full length by a friend,
from the back, from far; a view close, far, from above, from the side; videos and video notes
the same, plus a video of what he sees. The reply model picks the angle and does not repeat the
last one (her facts list her last pictures)."""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from sim.clock import FixedClock
from sim.config import Settings
from sim.db.models import Generation
from sim.domain.enums import GenerationKind, GenerationStatus
from sim.domain.plan import GenerateSpec
from sim.domain.scene import Framing, ShotType, shot_words
from sim.services.context.builder import ContextBuilder
from sim.services.context.facts import FactsInput, compute_facts
from sim.services.context.instructions import FORMAT_RULES
from sim.services.visual import (
    PERSON_FRAMING,
    VIEW_FRAMING,
    choose_shot,
    fit_framing,
    media_prompt,
)
from tests.services.factories import add_message, make_chat
from tests.services.test_wardrobe_photos import scene


def test_the_plan_asks_for_an_angle() -> None:
    spec = GenerateSpec(prompt="стою у моря", caption="у моря", shot="timer", framing="back")
    assert (spec.shot, spec.framing) == ("timer", "back")
    with pytest.raises(ValidationError):
        GenerateSpec(prompt="стою у моря", caption="у моря", framing="diagonal")
    assert 'generate.framing — ракурс: "close" (крупно)' in FORMAT_RULES
    assert "Не повторяй ракурс своих последних кадров" in FORMAT_RULES


def test_an_arm_can_not_reach_full_length_someone_or_a_timer_does() -> None:
    assert choose_shot(scene(), "", spoken=False, framing="full") == ShotType.TAKEN_BY_OTHER
    assert choose_shot(scene(), "selfie", spoken=False, framing="back") == ShotType.TAKEN_BY_OTHER
    alone = replace(scene(), with_whom=())
    assert choose_shot(alone, "", spoken=False, framing="far") == ShotType.TIMER
    assert choose_shot(alone, "timer", spoken=False) == ShotType.TIMER
    assert choose_shot(scene(), "", spoken=False, framing="above") == ShotType.FRONT_SELFIE
    assert choose_shot(scene(), "mirror", spoken=False, framing="full") == ShotType.MIRROR_SELFIE
    # A video note is filmed by her: a selfie, or what she sees with her voice behind the camera.
    assert choose_shot(scene(), "", spoken=True, framing="full") == ShotType.FRONT_SELFIE


def test_the_angle_is_kept_only_where_the_shot_can_give_it() -> None:
    assert fit_framing(ShotType.FRONT_SELFIE, "above") == Framing.ABOVE
    assert fit_framing(ShotType.FRONT_SELFIE, "far") is None
    assert fit_framing(ShotType.TIMER, "full") == Framing.FULL
    assert fit_framing(ShotType.VIEW, "above") == Framing.ABOVE
    assert fit_framing(ShotType.VIEW, "back") is None
    assert fit_framing(ShotType.VIEW, "") is None and fit_framing(ShotType.VIEW, "x") is None


def test_the_prompt_says_the_angle() -> None:
    selfie = media_prompt(stage="image", action="улыбается", scene=scene(),
                          shot=ShotType.FRONT_SELFIE, framing=Framing.ABOVE, gender="male")
    assert "a high angle looking down at him" in selfie
    timer = media_prompt(stage="image", action="стоит у воды", scene=scene(), shot=ShotType.TIMER,
                         framing=Framing.FULL, gender="female")
    assert "self-timer" in timer and "seen from head to feet" in timer
    view = media_prompt(stage="image", action="тарелка фо", scene=scene(), shot=ShotType.VIEW,
                        framing=Framing.ABOVE, gender="male")
    assert VIEW_FRAMING[Framing.ABOVE] in view
    assert not any(line in view for line in PERSON_FRAMING.values())


def test_a_video_note_of_what_he_sees_has_his_voice_behind_the_camera() -> None:
    prompt = media_prompt(stage="video", action="показывает комнату", scene=scene(),
                          shot=ShotType.VIEW, speech="вот так я живу", language="ru",
                          round_note=True, gender="male")
    assert "His voice is heard from behind the camera" in prompt
    assert "rear camera" in prompt
    assert "lips are in sync" not in prompt


def test_her_facts_list_her_last_angles() -> None:
    assert shot_words("front_selfie", "above") == "селфи с руки, сверху"
    assert shot_words("view") == "вид без тебя"
    facts = compute_facts(FactsInput(now=datetime(2026, 12, 6, 12, tzinfo=UTC),
                                     persona_tz="Asia/Ho_Chi_Minh",
                                     recent_shots=("селфи с руки, сверху", "в зеркале")))
    assert ("Твои последние новые кадры: селфи с руки, сверху; в зеркале — новый снимай другим "
            "ракурсом.") in facts.lines


async def test_the_context_shows_the_last_done_pictures_newest_first(
        db: AsyncSession, clock: FixedClock, settings: Settings) -> None:
    chat = await make_chat(db)
    await add_message(db, chat, "сфоткайся", at=clock.now() - timedelta(minutes=1))
    for shot, framing, status in (("mirror_selfie", "full", GenerationStatus.DONE),
                                  ("front_selfie", "above", GenerationStatus.DONE),
                                  ("view", "close", GenerationStatus.FAILED)):
        db.add(Generation(persona_id=chat.persona_id, chat_id=chat.id,
                          kind=GenerationKind.PHOTO, prompt="селфи", caption="кадр",
                          status=status, scene={"shot": shot, "framing": framing}))
        await db.flush()

    ctx = await ContextBuilder(clock, settings).for_reply(db, chat.id)

    assert ctx.snapshot["facts_values"]["recent_shots"] == ["селфи с руки, сверху",
                                                            "в зеркале, в полный рост"]
