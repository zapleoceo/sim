"""Explicit venue sets are scoped to one persona and the scheduled location."""
from __future__ import annotations

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from sim.clock import FixedClock
from sim.domain.enums import ClonePart, GenerationKind, GenerationStatus
from sim.domain.life import PersonaLife, Place
from sim.domain.plan import GenerateSpec
from sim.services.deps import Deps
from sim.services.generation import GenerationService, start_generation
from sim.services.life.scene import place_details
from sim.services.persona_clone import clone_persona
from tests.services.conftest import CRITIC_MODEL, Fakes
from tests.services.factories import fresh, make_chat, make_media, make_persona
from tests.services.life_seed import SATURDAY, day_plan, utc
from tests.services.test_look_and_home import _day, _persona
from tests.services.test_strict_interior import MATCH


def test_whole_labels_only_and_no_cross_zone_inheritance() -> None:
    terrace = Place(name="Linden / Terrace", aliases=["Двор Липы"],
                    details="cedar bench", media_ids=[7])
    hall = Place(name="Linden / Hall", aliases=["Зал Липы"], media_ids=[8])
    life = PersonaLife(places=[terrace, hall])
    assert life.reference_place("  LINDEN: terrace  ") == terrace
    assert life.reference_place("ЗАЛ ЛИПЫ") == hall
    for elsewhere in ("Linden", "driving past Linden / Terrace", "дома", "зал"):
        assert life.reference_place(elsewhere) is None
        assert place_details(life, elsewhere) == ""
    assert place_details(life, "двор липы") == "cedar bench"
    assert life.own_photo_ids() == [7, 8]
    with pytest.raises(ValidationError):
        PersonaLife(places=[terrace, Place(name="Other", aliases=["Linden: terrace"],
                                           media_ids=[9])])


async def test_venue_copies_do_not_share_ids(db: AsyncSession, fakes: Fakes) -> None:
    original = await make_persona(db, name="Venue test")
    photo = await make_media(db, original.id, storage=fakes.storage, data=b"PLACE")
    photo.private = True
    original.life = {"places": [{"name": "Cafe", "media_ids": [photo.id]}]}
    await db.flush()
    copied = await clone_persona(db, fakes.storage, original.id, "With venue",
                                 [ClonePart.WORLD, ClonePart.MEDIA])
    [copy_id] = copied.life["places"][0]["media_ids"]
    assert copy_id != photo.id
    no_media = await clone_persona(db, fakes.storage, original.id, "No venue", [ClonePart.WORLD])
    assert no_media.life["places"][0]["media_ids"] == []


@pytest.mark.parametrize(("place", "prompt", "want_ref"), [
    ("Двор Липы", "улыбается за столом", True),
    ("рынок", "показывает Двор Липы", False),
    ("дома, спальня", "показывает Двор Липы", False),
])
async def test_only_scene_binds_the_nonhome_set(
        db: AsyncSession, deps: Deps, fakes: Fakes, clock: FixedClock,
        place: str, prompt: str, want_ref: bool) -> None:
    person = await _persona(db)
    chat = await make_chat(db, person)
    face = await make_media(db, person.id, is_reference=True, storage=fakes.storage, data=b"FACE")
    anchor = await make_media(db, person.id, storage=fakes.storage, data=b"PLACE")
    anchor.private = True
    person.life = {**person.life, "places": [{"name": "Cafe Linden", "aliases": ["Двор Липы"],
                                              "details": "cedar bench", "media_ids": [anchor.id]}]}
    events = day_plan()
    events[3] = events[3].model_copy(update={"place": place})
    await _day(db, person, events)
    clock.at = utc(SATURDAY, "12:00")
    fakes.llm.script(CRITIC_MODEL, MATCH if want_ref else '{"ok":true}')
    generation = await start_generation(
        db, persona=person, chat_id=chat.id, reply_run_id=None, kind=GenerationKind.PHOTO,
        spec=GenerateSpec(prompt=prompt, shot="selfie", caption="проверка"))
    assert await GenerationService(deps).run(generation.id) == GenerationStatus.DONE
    current = await fresh(db, generation)
    assert current.ref_media_ids == ([face.id, anchor.id] if want_ref else [face.id])
    assert current.scene.get("canonical_place_ids") == ([anchor.id] if want_ref else None)
    [img] = fakes.image_gen.calls
    assert ("copy their fixed setting only" in img["prompt"]) == want_ref
    if want_ref:
        assert "room" not in current.scene and "canonical_room_ids" not in current.scene
        assert "reference images 2–2" in img["prompt"]
        [review] = fakes.llm.calls_for(CRITIC_MODEL)
        assert "место не квартира" in review["messages"][0].parts[0].text
        assert review["messages"][1].parts[-1].data == b"PLACE"


@pytest.mark.parametrize(("reply", "expected", "attempts"), [
    ('{"ok":true,"interior_ok":true,"anchors":["bench"],"light_ok":false,'
     '"light_evidence":"direct light from a solid unlit wall"}', GenerationStatus.FAILED, 2),
    ('{"ok":true,"interior_ok":true,"anchors":["bench"],"light_ok":true,'
     '"light_evidence":"Не знаю, источник не подтверждён"}', GenerationStatus.FAILED, 2),
    (MATCH, GenerationStatus.FAILED, 1),
    ('{"ok":true,"interior_ok":true,"anchors":["bench"],"light_ok":true,'
     '"light_evidence":"window matches nose shadow"}', GenerationStatus.DONE, 1),
])
async def test_opt_in_venue_lighting_gates_delivery(
        db: AsyncSession, deps: Deps, fakes: Fakes, clock: FixedClock,
        reply: str, expected: GenerationStatus, attempts: int) -> None:
    person = await _persona(db)
    chat = await make_chat(db, person)
    anchor = await make_media(db, person.id, storage=fakes.storage, data=b"ZONE")
    anchor.private = True
    zone = {"name": "Synthetic venue", "media_ids": [anchor.id],
            "lighting_reference": "window at right; solid wall in front has no light"}
    person.life = {**person.life, "places": [zone]}
    events = day_plan()
    events[3] = events[3].model_copy(update={"place": zone["name"]})
    await _day(db, person, events)
    clock.at = utc(SATURDAY, "12:00")
    fakes.llm.script(CRITIC_MODEL, *([reply] * attempts))
    generation = await start_generation(
        db, persona=person, chat_id=chat.id, reply_run_id=None, kind=GenerationKind.PHOTO,
        spec=GenerateSpec(prompt="портрет за столом", shot="selfie", caption="проверка"))
    assert await GenerationService(deps).run(generation.id) == expected
    current = await fresh(db, generation)
    assert len(fakes.image_gen.calls) == attempts
    assert all(zone["lighting_reference"] in c["prompt"] for c in fakes.image_gen.calls)
    assert bool(current.result_media_id) == (expected == GenerationStatus.DONE)
    assert bool(fakes.tasks.of("send")) == (expected == GenerationStatus.DONE)


@pytest.mark.parametrize(("scene_place", "canonical_place", "uses_light"), [
    ("Cafe Linden / Table 22", "Cafe Linden / Table 22", True),
    ("  СТОЛ №22 КАФЕ ЛИПА  ", "Cafe Linden / Table 22", True),
    ("Cafe Linden", None, False),
    ("Cafe Linden / Terrace", "Cafe Linden / Terrace", False),
])
async def test_light_evidence_follows_exact_scene_zone_not_the_action_text(
        db: AsyncSession, deps: Deps, fakes: Fakes, clock: FixedClock,
        scene_place: str, canonical_place: str | None, uses_light: bool) -> None:
    person = await _persona(db)
    chat = await make_chat(db, person)
    table_photo = await make_media(db, person.id, storage=fakes.storage, data=b"TABLE_22")
    terrace_photo = await make_media(db, person.id, storage=fakes.storage, data=b"TERRACE")
    table_photo.private = terrace_photo.private = True
    lighting = "daytime key from the east window; west wall unlit"
    person.life = {**person.life, "places": [
        {"name": "Cafe Linden / Table 22", "aliases": ["Стол №22 кафе Липа"],
         "media_ids": [table_photo.id], "lighting_reference": lighting},
        {"name": "Cafe Linden / Terrace", "media_ids": [terrace_photo.id]},
    ]}
    events = day_plan()
    events[3] = events[3].model_copy(update={"place": scene_place})
    await _day(db, person, events)
    clock.at = utc(SATURDAY, "12:00")
    # Legacy critic reply lacks light evidence and should fail only for the opted-in table.
    fakes.llm.script(CRITIC_MODEL, MATCH if canonical_place else '{"ok":true}')
    generation = await start_generation(
        db, persona=person, chat_id=chat.id, reply_run_id=None, kind=GenerationKind.PHOTO,
        spec=GenerateSpec(prompt="Сделай портрет за столом №22 кафе Липа", shot="selfie",
                          caption="проверка"))
    expected = GenerationStatus.FAILED if uses_light else GenerationStatus.DONE
    assert await GenerationService(deps).run(generation.id) == expected
    current = await fresh(db, generation)
    assert current.scene.get("canonical_place") == canonical_place
    expected_refs = [table_photo.id] if uses_light else [terrace_photo.id]
    assert current.scene.get("canonical_place_ids") == (expected_refs if canonical_place else None)
    [img] = fakes.image_gen.calls
    assert (lighting in img["prompt"]) == uses_light
    [review] = fakes.llm.calls_for(CRITIC_MODEL)
    messages = review["messages"]
    assert ("light_evidence" in messages[0].parts[0].text) == uses_light
    assert (lighting in messages[1].parts[0].text) == uses_light
    assert bool(fakes.tasks.of("send")) == (not uses_light)
