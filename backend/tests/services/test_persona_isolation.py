"""Two personas in one database never mix (docs/personas.md, «Изоляция»). The owner, 2026-12-06:
«Симы между собой не пересекаются». An audit found leaks one by one — the owner's wardrobe
photos in the «can send» catalog, his cloned voice open to everyone, Marina's female forms in
СимДима's prompts; this test puts both personas side by side with everything personal and checks
each context, catalog, voice and memory rule holds only its own.

Synthetic data only."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from sim.clock import FixedClock
from sim.config import Settings
from sim.db.models import PersonaCanon
from sim.domain.enums import CanonStatus
from sim.services.context.builder import ContextBuilder
from sim.services.deps import Deps
from sim.services.media_library import catalog_for_chat, make_private
from sim.services.memory.life import LIFE_HEADING
from sim.services.reply import ReplyService
from sim.services.voices import may_speak, voices_for
from tests.services.conftest import Fakes
from tests.services.factories import add_message, make_chat, make_media, make_persona, ok_verdict
from tests.services.test_context_builder import context_text
from tests.services.test_life_memory import FakeLifeMemory

CLONE = "voice_pj4pw8ivyagl"
HIS_TG = "555000"        # his chat is the owner's own: Vera there and only there (Dot #8341)


async def two_personas(db: AsyncSession):
    marina = await make_persona(db)
    dima = await make_persona(db, name="Дима", gender="male", prompt="Ты Дима.",
                              voice_id=CLONE)
    her_selfie = await make_media(db, marina.id, caption="селфи Марины на балконе")
    his_selfie = await make_media(db, dima.id, caption="селфи Димы у Веранды")
    his_look = await make_media(db, dima.id, caption="личное фото образа Димы")
    await make_private(db, dima.id, [his_look.id])
    dima.life = {"wardrobe": [{"name": "Гавайская", "outfit": "гавайская рубашка",
                               "occasions": "кафе", "media_id": his_look.id}]}
    db.add_all([PersonaCanon(persona_id=marina.id, fact="Собаку Марины зовут Бублик",
                             status=CanonStatus.ACTIVE),
                PersonaCanon(persona_id=dima.id, fact="Дима пересматривал Дюну",
                             status=CanonStatus.ACTIVE, source="vera", vera_event_ids=[501])])
    await db.flush()
    her_chat = await make_chat(db, marina, name="Петя")
    his_chat = await make_chat(db, dima, name="Олег", external_id=HIS_TG)
    return marina, dima, her_chat, his_chat, (her_selfie, his_selfie, his_look)


async def test_each_context_catalog_and_voice_holds_only_its_own(
        db: AsyncSession, clock: FixedClock, settings: Settings) -> None:
    marina, dima, her_chat, his_chat, (her_selfie, his_selfie, _) = await two_personas(db)
    configured = settings.model_copy(update={"vera_memory": {dima.id: 18},
                                             "vera_owners": {dima.id: HIS_TG},
                                             "cloned_voice_personas": {CLONE: [dima.id]}})
    builder = ContextBuilder(clock, configured)

    her_catalog, _ = await catalog_for_chat(db, marina.id, her_chat.id)
    his_catalog, _ = await catalog_for_chat(db, dima.id, his_chat.id)
    assert [a.id for a in her_catalog] == [her_selfie.id]
    assert [a.id for a in his_catalog] == [his_selfie.id]          # his look photo is private

    hers = await builder.for_reply(db, her_chat.id)
    his = await builder.for_reply(db, his_chat.id)
    her_text, his_text = context_text(hers), context_text(his)
    assert set(hers.catalog) == {her_selfie.id} and set(his.catalog) == {his_selfie.id}
    for foreign in ("Димы", "Дюну", "Ты Дима", "## Твоя настоящая жизнь", "Олег"):
        assert foreign not in her_text, foreign
    for foreign in ("Марины", "Бублик", "Петя", "Ты Марина"):
        assert foreign not in his_text, foreign
    assert "## Твоя настоящая жизнь" in his_text and "Дима пересматривал Дюну" in his_text
    assert "личное фото образа" not in his_text

    her_call = await builder.for_call(db, her_chat.id)
    his_call = await builder.for_call(db, his_chat.id)
    assert "Бублик" not in his_call.system and "Дюну" not in her_call.system
    assert his_call.voice == "Achird" and her_call.voice == marina.voice_id
    assert may_speak(CLONE, dima.id, configured.cloned_voice_personas)
    assert not may_speak(CLONE, marina.id, configured.cloned_voice_personas)
    assert CLONE not in {v.id for v in voices_for(marina.id, configured.cloned_voice_personas)}


async def test_only_his_turn_asks_vera(db: AsyncSession, deps: Deps, fakes: Fakes,
                                       clock: FixedClock) -> None:
    _, dima, her_chat, his_chat, _ = await two_personas(db)
    memory = FakeLifeMemory()
    vera = replace(deps, settings=deps.settings.model_copy(update={
        "vera_memory": {dima.id: 18}, "vera_owners": {dima.id: HIS_TG}}), life_memory=memory)
    for chat in (her_chat, his_chat):
        await add_message(db, chat, "какой фильм последний смотрел?",
                          at=clock.now() - timedelta(minutes=1))
    recall = json.dumps({"messages": [], "recall": {"query": "фильм"}})
    answer = json.dumps({"messages": [{"type": "text", "text": "Дюну )"}]}, ensure_ascii=False)
    fakes.llm.script("reply-model", recall, answer, recall, answer,
                     ok_verdict())                 # the owner's guard: the reply's route
    fakes.llm.script("guard-model", ok_verdict())

    await ReplyService(vera).run(her_chat.id)
    assert memory.asked == []
    await ReplyService(vera).run(his_chat.id)
    assert memory.asked == [("фильм", 18, 8)]
    texts = [call["messages"][-1].parts[0].text or ""
             for call in fakes.llm.calls_for("reply-model")]
    assert LIFE_HEADING not in texts[1] and LIFE_HEADING in texts[3]
