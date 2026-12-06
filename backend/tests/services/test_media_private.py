"""Private media (docs/api.md «Медиатека», docs/persona-life.md «Гардероб»): a private file is
never offered to send, only used as a reference. An audit (2026-12-06): privacy used to be
computed from the wardrobe links, so removing a look or cloning СимДима made the owner's
photos sendable again — now it is a flag on the file, kept by a clone."""
from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sim.db.models import MediaAsset
from sim.domain.enums import ClonePart, MediaSource
from sim.services.media_library import ForeignMedia, catalog_for_chat, make_private
from sim.services.persona_clone import clone_persona
from tests.fakes.ai import MemoryStorage
from tests.services.factories import make_chat, make_media, make_persona

LOOK = {"name": "Гавайская", "outfit": "гавайская рубашка", "occasions": "кафе"}


async def test_a_private_file_is_never_offered_even_without_its_look(db: AsyncSession) -> None:
    persona = await make_persona(db)
    chat = await make_chat(db, persona)
    look = await make_media(db, persona.id, caption="образ")
    face = await make_media(db, persona.id, caption="лицо", is_reference=True)
    await make_private(db, persona.id, [look.id])
    persona.life = {"wardrobe": []}            # the look is gone, the photo stays private
    await db.flush()

    available, _ = await catalog_for_chat(db, persona.id, chat.id)

    assert [a.id for a in available] == [face.id]


async def test_only_her_own_library_files_can_be_made_private(db: AsyncSession) -> None:
    marina = await make_persona(db)
    dima = await make_persona(db, name="Дима", gender="male")
    hers = await make_media(db, marina.id)
    generated = await make_media(db, dima.id, source=MediaSource.GENERATED)

    for wrong in ([hers.id], [generated.id], [999_999]):
        with pytest.raises(ForeignMedia):
            await make_private(db, dima.id, wrong)
    assert not hers.private and not generated.private


async def test_a_clone_keeps_private_files_private_and_its_looks_on_its_copies(
        db: AsyncSession) -> None:
    storage = MemoryStorage()
    dima = await make_persona(db, name="Дима", gender="male")
    look = await make_media(db, dima.id, caption="образ", storage=storage, data=b"LOOK")
    selfie = await make_media(db, dima.id, caption="селфи", storage=storage, data=b"SELF")
    await make_private(db, dima.id, [look.id])
    dima.life = {"wardrobe": [{**LOOK, "media_id": look.id}]}
    await db.flush()

    clone = await clone_persona(db, storage, dima.id, "Дима 2",
                                [ClonePart.WORLD, ClonePart.MEDIA])

    copies = {m.caption: m for m in await db.scalars(
        select(MediaAsset).where(MediaAsset.persona_id == clone.id))}
    assert copies["образ"].private and not copies["селфи"].private
    assert clone.life["wardrobe"][0]["media_id"] == copies["образ"].id
    chat = await make_chat(db, clone, name="Лид")
    available, _ = await catalog_for_chat(db, clone.id, chat.id)
    assert [a.id for a in available] == [copies["селфи"].id]
    assert selfie.id not in [a.id for a in available]


async def test_a_clone_without_the_library_keeps_the_look_without_a_photo(
        db: AsyncSession) -> None:
    storage = MemoryStorage()
    dima = await make_persona(db, name="Дима", gender="male")
    look = await make_media(db, dima.id, storage=storage)
    dima.avatar_media_id = look.id
    dima.life = {"wardrobe": [{**LOOK, "media_id": look.id}]}
    await db.flush()

    clone = await clone_persona(db, storage, dima.id, "Дима 3", [ClonePart.WORLD])

    assert clone.life["wardrobe"][0]["media_id"] is None
    assert clone.life["wardrobe"][0]["outfit"] == "гавайская рубашка"
    assert clone.avatar_media_id is None
