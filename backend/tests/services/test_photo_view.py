"""«То, что видишь» (docs/reply.md, «Фото, видео и кружки»): a photo of what the persona sees —
a TV screen, food, the view — taken with the rear camera, the persona not in it.

The owner (2026-12-06): asked «пришли кадр с телека», СимДима refused three times; the generator
could only draw the persona, so the model talked its way out. A view photo has no face, look or
earlier photos as references, and a screen in it is never a real film frame."""
from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from sim.clock import FixedClock
from sim.domain.enums import GenerationKind, GenerationStatus
from sim.domain.plan import GenerateSpec
from sim.domain.scene import ShotType
from sim.services.context.instructions import FORMAT_RULES
from sim.services.deps import Deps
from sim.services.generation import GenerationService, start_generation
from sim.services.visual import VIEW_SCREENS, choose_shot, media_prompt
from tests.services.conftest import Fakes
from tests.services.factories import fresh, make_chat, make_media, make_persona
from tests.services.life_seed import SATURDAY, SEED, TZ, day_plan, utc
from tests.services.test_look_and_home import _day
from tests.services.test_wardrobe_photos import HOME_CLOTHES, scene

TV = "экран телевизора с размытой сценой погони в горах, рядом пульт на диване"


def test_a_view_is_asked_for() -> None:
    assert choose_shot(scene(), "view", spoken=False) == ShotType.VIEW
    assert choose_shot(None, "view", spoken=False) == ShotType.VIEW
    # A video note of what he sees (the owner, 2026-12-06): she talks behind the camera.
    assert choose_shot(scene(), "view", spoken=True) == ShotType.VIEW
    assert GenerateSpec(prompt=TV, caption="кино", shot="view").shot == "view"


def test_the_view_prompt_has_the_place_and_not_the_persona() -> None:
    prompt = media_prompt(stage="image", action=TV, scene=scene(), shot=ShotType.VIEW,
                          appearance="bald, short grey beard", gender="male")

    assert "his phone's rear camera of what he sees" in prompt
    assert "He is NOT in the picture" in prompt
    assert "Place: кафе." in prompt and "Light:" in prompt
    assert f"What is in the picture: {TV}" in prompt and VIEW_SCREENS in prompt
    assert "wears" not in prompt and "appearance" not in prompt
    assert "The same man" not in prompt and "reference image" not in prompt
    assert "With him now" not in prompt
    assert "⟨" not in prompt
    video = media_prompt(stage="video", action=TV, scene=scene(), shot=ShotType.VIEW,
                         gender="male")
    assert "rear camera" in video and "he is not in the frame" in video
    assert "manicure" not in video


def test_the_rules_offer_the_view_instead_of_a_refusal() -> None:
    assert '"view" (то, что ты видишь сам' in FORMAT_RULES
    assert "не отказывайся и не уводи в игру" in FORMAT_RULES


async def test_a_view_photo_gets_no_face_or_look_references(
        db: AsyncSession, deps: Deps, fakes: Fakes, clock: FixedClock) -> None:
    persona = await make_persona(db, timezone=TZ, life=SEED["life"], gender="male")
    look = await make_media(db, persona.id, storage=fakes.storage, data=b"LOOK")
    life: dict[str, Any] = {**SEED["life"], "wardrobe": [
        {"name": "Дома", "outfit": HOME_CLOTHES, "occasions": "дом", "media_id": look.id}]}
    persona.life = life
    await db.flush()
    face = await make_media(db, persona.id, is_reference=True, storage=fakes.storage,
                            data=b"FACE")
    chat = await make_chat(db, persona)
    await _day(db, persona, day_plan())

    clock.at = utc(SATURDAY, "10:00")
    generation = await start_generation(
        db, persona=persona, chat_id=chat.id, reply_run_id=None, kind=GenerationKind.PHOTO,
        spec=GenerateSpec(prompt=TV, caption="кино", tags=["кино"], shot="view"))
    assert await GenerationService(deps).run(generation.id) == GenerationStatus.DONE
    generation = await fresh(db, generation)

    assert generation.scene["shot"] == "view"
    assert face.id not in generation.ref_media_ids and look.id not in generation.ref_media_ids
    assert len(fakes.image_gen.calls[-1]["references"]) == len(generation.ref_media_ids)
    prompt = fakes.image_gen.calls[-1]["prompt"]
    assert "He is NOT in the picture" in prompt and "The same man" not in prompt
