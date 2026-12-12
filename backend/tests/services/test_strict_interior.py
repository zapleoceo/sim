"""Opt-in room canon: the normal photo entry point must fail closed without sending."""
from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from sim.clock import FixedClock
from sim.domain.enums import GenerationKind, GenerationStatus, MediaSource
from sim.domain.life import Home, Room
from sim.domain.plan import GenerateSpec
from sim.ports import PortError
from sim.services.deps import Deps
from sim.services.frame_critic import UNREADABLE, parse_frame_verdict
from sim.services.generation import GenerationService, canonical_room_ids, start_generation
from sim.services.life.home import home_room
from tests.services.conftest import CRITIC_MODEL, Fakes
from tests.services.factories import fresh, make_chat, make_media, make_persona
from tests.services.life_seed import SATURDAY, day_plan, utc
from tests.services.test_look_and_home import _day, _persona, scene

MATCH = '{"ok":true,"interior_ok":true,"anchors":["desk below the window"],"reason":""}'
DRIFT = '{"ok":true,"interior_ok":false,"anchors":[],"reason":"lamp moved to opposite wall"}'


def test_unknown_is_not_a_match_in_strict_mode() -> None:
    for payload in ('not json', '{"ok":true}', MATCH.replace('true', '"true"', 1)):
        verdict = parse_frame_verdict(payload, strict=True)
        assert not verdict.ok and verdict.reason == UNREADABLE
    assert not parse_frame_verdict(DRIFT, strict=True).ok
    assert not parse_frame_verdict(MATCH.replace("desk below the window", " "), strict=True).ok
    assert parse_frame_verdict(MATCH, strict=True).ok


def test_a_movable_object_does_not_change_the_explicit_room() -> None:
    room = Room(name="кухня", strict_reference=True)
    home = Home(rooms=[Room(name="кабинет"), room])
    assert home_room(home, scene("дома, кухня"), "печатает на ноутбуке") == room
    assert home_room(home, scene("дома, кабинет"), "на ноутбуке в кухне") == room
    assert home_room(home, scene("дома, кабинет"), "у кухонной мойки") == room
    assert home_room(home, scene("дома, кабинет"), "laptop in the kitchen") == room
    assert home_room(home, scene("рынок"), "на кухне") is None


async def test_strict_source_is_scoped_private_and_never_automatic(db: AsyncSession) -> None:
    person = await make_persona(db)
    other = await make_persona(db, name="Second test owner")
    anchor = await make_media(db, person.id)
    anchor.private = True
    wrong = await make_media(db, other.id)
    generated = await make_media(db, person.id, source=MediaSource.GENERATED)
    face = await make_media(db, person.id, is_reference=True)
    public = await make_media(db, person.id)
    for asset in (wrong, generated, face):
        asset.private = True
    await db.flush()
    assert await canonical_room_ids(db, person.id, [anchor.id, anchor.id], "") == [anchor.id]
    for invalid in (wrong.id, generated.id, face.id, public.id):
        assert await canonical_room_ids(db, person.id, [anchor.id, invalid], "") == []


@pytest.mark.parametrize(("responses", "status", "frames"), [
    ([DRIFT, MATCH], GenerationStatus.DONE, 2),
    ([DRIFT, DRIFT], GenerationStatus.FAILED, 2),
    (["malformed"], GenerationStatus.FAILED, 1),
    ([PortError("critic unavailable")], GenerationStatus.FAILED, 1),
    ([], GenerationStatus.FAILED, 0),
])
async def test_room_canon_gates_storage_and_dispatch(
        db: AsyncSession, deps: Deps, fakes: Fakes, clock: FixedClock,
        responses: list[str | PortError], status: GenerationStatus, frames: int) -> None:
    persona = await _persona(db)
    chat = await make_chat(db, persona)
    anchor = await make_media(db, persona.id, storage=fakes.storage, data=b"ROOM")
    anchor.private = True
    room = Room(name="спальня", layout="desk below the window", strict_reference=True,
                media_ids=[anchor.id] if responses else [])
    persona.life = {**persona.life, "home": Home(rooms=[room]).model_dump()}
    await _day(db, persona, day_plan())
    clock.at = utc(SATURDAY, "21:40")
    if responses:
        fakes.llm.script(CRITIC_MODEL, *responses)
    generation = await start_generation(db, persona=persona, chat_id=chat.id, reply_run_id=None,
                                        kind=GenerationKind.PHOTO,
                                        spec=GenerateSpec(prompt="покажи спальню", shot="view",
                                                          caption="комната"))
    assert await GenerationService(deps).run(generation.id) == status
    current = await fresh(db, generation)
    assert len(fakes.image_gen.calls) == frames
    assert bool(current.result_media_id) == (status == GenerationStatus.DONE)
    assert bool(fakes.tasks.of("send")) == (status == GenerationStatus.DONE)
    assert current.scene["canonical_room_ids"] == ([anchor.id] if responses else [])
    if frames:
        assert all(call["references"] == [(b"ROOM", "image/jpeg")]
                   for call in fakes.image_gen.calls)
        call = fakes.llm.calls_for(CRITIC_MODEL)[0]
        assert "desk below the window" in call["messages"][1].parts[0].text
        assert "interior_ok" in call["messages"][0].parts[0].text


async def test_repeat_selfie_does_not_reuse_generated_room_or_wrong_view(
        db: AsyncSession, deps: Deps, fakes: Fakes, clock: FixedClock) -> None:
    persona = await _persona(db)
    chat = await make_chat(db, persona)
    face = await make_media(db, persona.id, is_reference=True, storage=fakes.storage, data=b"FACE")
    library = await make_media(db, persona.id, storage=fakes.storage, data=b"STUDIO")
    library.private = True
    room = Room(name="спальня", layout="desk by east wall",
                lamps="drum floor lamp on the right of the desk",
                window_view="courtyard brick wall", strict_reference=True, media_ids=[library.id])
    persona.life = {**persona.life, "home": Home(rooms=[room]).model_dump()}
    await _day(db, persona, day_plan())
    clock.at = utc(SATURDAY, "21:40")
    wrong_view = ('{"ok":true,"interior_ok":false,"anchors":["desk"],'
                  '"reason":"lake instead of the courtyard"}')
    fakes.llm.script(CRITIC_MODEL, MATCH, wrong_view, MATCH)
    for _ in range(2):
        current = await start_generation(
            db, persona=persona, chat_id=chat.id, reply_run_id=None, kind=GenerationKind.PHOTO,
            spec=GenerateSpec(prompt="селфи в спальне", shot="selfie", caption="вечер"))
        assert await GenerationService(deps).run(current.id) == GenerationStatus.DONE
        assert (await fresh(db, current)).ref_media_ids == [face.id, library.id]
    assert len(fakes.image_gen.calls) == 3
    last = fakes.image_gen.calls[-1]
    assert "lake instead of the courtyard" in last["prompt"]
    assert "drum floor lamp on the right of the desk" in last["prompt"]
    assert last["references"] == [(b"FACE", "image/jpeg"), (b"STUDIO", "image/jpeg")]
