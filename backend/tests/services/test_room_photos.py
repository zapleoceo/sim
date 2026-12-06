"""The owner's own photos of a room of his home (docs/persona-life.md, «Облик и дом»). The owner,
2026-12-06: «Это обзор моей комнаты, очень внимательно её надо тоже использовать». A room's
photos (`Room.media_ids`) are private files of the persona's library and go to the image model
first, so a picture at home is that very room; a clone gets its own copies."""
from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sim.db.models import MediaAsset
from sim.domain.enums import ClonePart
from sim.domain.life import PersonaLife
from sim.services.generation import room_ids
from sim.services.media_library import catalog_for_chat, make_private
from sim.services.persona_clone import clone_persona
from tests.fakes.ai import MemoryStorage
from tests.services.factories import make_chat, make_media, make_persona


def home(*media_ids: int) -> dict[str, Any]:
    return {"home": {"details": "студия", "rooms": [
        {"name": "Комната", "details": "кровать и стол", "media_ids": list(media_ids)}]},
        "wardrobe": [{"name": "Дома", "outfit": "без футболки", "media_id": 7}]}


def test_the_life_lists_the_owner_photos_once() -> None:
    life = PersonaLife.model_validate(home(3, 4, 7))
    assert life.own_photo_ids() == [7, 3, 4]


async def test_his_room_photos_go_first_to_the_image_model(db: AsyncSession) -> None:
    dima = await make_persona(db, name="Дима", gender="male")
    desk = await make_media(db, dima.id, caption="стол у окна")
    bed = await make_media(db, dima.id, caption="кровать")

    found = await room_ids(db, dima.id, "Комната", skip=[], own=[desk.id, bed.id])
    assert found == [desk.id, bed.id]
    assert await room_ids(db, dima.id, "Комната", skip=[desk.id], own=[desk.id]) == []


async def test_room_photos_are_private_and_follow_a_clone(db: AsyncSession) -> None:
    storage = MemoryStorage()
    dima = await make_persona(db, name="Дима", gender="male")
    desk = await make_media(db, dima.id, caption="стол у окна", storage=storage, data=b"DESK")
    selfie = await make_media(db, dima.id, caption="селфи", storage=storage, data=b"SELF")
    await make_private(db, dima.id, [desk.id])
    dima.life = {"home": home(desk.id)["home"]}
    await db.flush()
    chat = await make_chat(db, dima, name="Олег")
    available, _ = await catalog_for_chat(db, dima.id, chat.id)
    assert [a.id for a in available] == [selfie.id]

    clone = await clone_persona(db, storage, dima.id, "Дима 2",
                                [ClonePart.WORLD, ClonePart.MEDIA])
    copies = {m.caption: m for m in await db.scalars(
        select(MediaAsset).where(MediaAsset.persona_id == clone.id))}
    assert clone.life["home"]["rooms"][0]["media_ids"] == [copies["стол у окна"].id]
    assert copies["стол у окна"].private
    without = await clone_persona(db, storage, dima.id, "Дима 3", [ClonePart.WORLD])
    assert without.life["home"]["rooms"][0]["media_ids"] == []


async def test_the_photos_that_show_the_task_go_first(db: AsyncSession) -> None:
    """The owner, 2026-12-07: «кадр с телека» is taken by the photos with the TV on them, not
    by the first three of the room; a tie keeps his order."""
    dima = await make_persona(db, name="Дима", gender="male")
    desk = await make_media(db, dima.id, caption="Дом: стол у окна с ноутбуком и зеркалом")
    bed = await make_media(db, dima.id, caption="Дом: кровать и балкон")
    sofa = await make_media(db, dima.id, caption="Дом: диван и картина")
    tv = await make_media(db, dima.id, caption="Дом: стена с телевизором на полке, кровать")
    own = [desk.id, bed.id, sofa.id, tv.id]

    found = await room_ids(db, dima.id, "Комната", skip=[], own=own,
                           task="экран телевизора, на нём фильм, снято с кровати")
    assert found == [tv.id, bed.id, desk.id]
    laptop = await room_ids(db, dima.id, "Комната", skip=[], own=own, task="фильм на ноутбуке")
    assert laptop[0] == desk.id
    assert await room_ids(db, dima.id, "Комната", skip=[], own=own) == [desk.id, bed.id, sofa.id]
