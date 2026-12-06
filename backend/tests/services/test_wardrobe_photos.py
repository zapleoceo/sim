"""A wardrobe look with its photo, and a man in the picture prompt (docs/persona-life.md,
«Гардероб»; docs/context.md, «Род персонажа»).

The owner (2026-12-06): «все детали очень важны: очки, обувь, сумка — чтобы СимДима отвечал моими
же образами». A look's library photo goes to the image model right after the face references;
and the prompt, written for Marina («the same woman», «her phone»), speaks of a man for him."""
from __future__ import annotations

from datetime import date
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from sim.clock import FixedClock
from sim.domain.enums import GenerationKind, GenerationStatus
from sim.domain.life import Ambience, BusyLevel, Outfit, outfit_photo
from sim.domain.plan import GenerateSpec
from sim.domain.scene import Light, SceneCard, ShotType
from sim.services.deps import Deps
from sim.services.generation import GenerationService, start_generation
from sim.services.visual import media_prompt
from tests.services.conftest import Fakes
from tests.services.factories import fresh, make_chat, make_media, make_persona
from tests.services.life_seed import SATURDAY, SEED, TZ, day_plan, utc
from tests.services.test_look_and_home import _day

HOME_CLOTHES = "серый домашний свитер и тёмные леггинсы"      # day_plan() at 09:00–11:00


def scene(outfit: str = "тёмно-синяя гавайская рубашка, белые очки") -> SceneCard:
    return SceneCard(day=date(2026, 12, 7), event_id="e", place="кафе", place_details="",
                     activity="пьёт кофе", with_whom=("Лена",), outfit=outfit,
                     light=Light.DAYLIGHT, ambience=Ambience.CAFE, busy=BusyLevel.FREE,
                     indoors=True)


def test_the_photo_of_the_look_she_wears_now() -> None:
    wardrobe = [Outfit(name="Гавайская", outfit="Тёмно-синяя гавайская рубашка, белые очки",
                       media_id=7),
                Outfit(name="Дома", outfit="без футболки")]
    assert outfit_photo(wardrobe, "тёмно-синяя  гавайская рубашка, белые очки") == 7
    assert outfit_photo(wardrobe, "без футболки") is None            # no photo of this look
    assert outfit_photo(wardrobe, "лавандовое худи") is None


def test_the_picture_prompt_speaks_of_a_man_for_him() -> None:
    his = media_prompt(stage="image", action="улыбается", scene=scene(),
                       shot=ShotType.FRONT_SELFIE, identity_refs=1,
                       appearance="bald, short grey beard", gender="male")
    assert "The same man as in the first 1 reference image(s)" in his
    assert "his phone's front camera" in his and "He wears: тёмно-синяя" in his
    assert "With him now: Лена" in his and "His appearance (keep exactly)" in his
    assert "woman" not in his and " her " not in his and "⟨" not in his
    video = media_prompt(stage="video", action="машет", scene=scene(),
                         shot=ShotType.FRONT_SELFIE, speech="привет", language="ru",
                         round_note=True, gender="male")
    assert "He says in Russian" in video and "his phone's front camera" in video
    assert "⟨" not in video
    hers = media_prompt(stage="image", action="улыбается", scene=scene(),
                        shot=ShotType.FRONT_SELFIE, identity_refs=1)
    assert "The same woman as in the first 1" in hers and "She wears:" in hers


def test_the_references_go_face_outfit_continuity_room() -> None:
    prompt = media_prompt(stage="image", action="улыбается", scene=scene(),
                          shot=ShotType.FRONT_SELFIE, identity_refs=2, outfit_refs=1,
                          continuity_refs=1, continuity_same_place=False, gender="male")
    assert ("Reference image(s) 3–3: his outfit — wear exactly these clothes, shoes, glasses, "
            "bag and accessories") in prompt
    assert "Reference image(s) 4–4: the same clothes as in this photo (he is" in prompt


async def test_a_generated_photo_gets_the_photo_of_her_look(
        db: AsyncSession, deps: Deps, fakes: Fakes, clock: FixedClock) -> None:
    persona = await make_persona(db, timezone=TZ, life=SEED["life"])
    look = await make_media(db, persona.id, storage=fakes.storage, data=b"LOOK")
    life: dict[str, Any] = {**SEED["life"], "wardrobe": [
        {"name": "Дома", "outfit": HOME_CLOTHES, "occasions": "дом", "media_id": look.id}]}
    persona.life = life
    await db.flush()
    face = await make_media(db, persona.id, is_reference=True, storage=fakes.storage,
                            data=b"FACE")
    chat = await make_chat(db, persona)
    await _day(db, persona, day_plan())

    clock.at = utc(SATURDAY, "10:00")                  # cleaning at home, in the home clothes
    generation = await start_generation(
        db, persona=persona, chat_id=chat.id, reply_run_id=None, kind=GenerationKind.PHOTO,
        spec=GenerateSpec(prompt="улыбается", caption="дома", tags=[]))
    assert await GenerationService(deps).run(generation.id) == GenerationStatus.DONE
    generation = await fresh(db, generation)

    assert generation.ref_media_ids[:2] == [face.id, look.id]
    prompt = fakes.image_gen.calls[-1]["prompt"]
    assert "Reference image(s) 2–2: her outfit — wear exactly these clothes" in prompt
    assert len(fakes.image_gen.calls[-1]["references"]) == len(generation.ref_media_ids)
