"""«Критик кадра» (docs/persona-life.md). The owner, 2026-12-06, about chat 11: a film «shot» from
across the room, a laptop for «кадр с телека», no actors for «кадр где актёры», «Последнее фото
вообще не из моей квартиры». A vision model looks at the new picture next to what he asked for,
the task and the photos of her room; a failed check gives one more picture with the reason."""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

from sqlalchemy.ext.asyncio import AsyncSession

from sim.clock import FixedClock
from sim.db.models import Generation, Persona
from sim.domain.agent_prompts import CRITIC_PROMPT, GUARD_PROMPT
from sim.domain.agents import AgentKey, agent_config
from sim.domain.enums import GenerationKind, GenerationStatus
from sim.domain.plan import GenerateSpec
from sim.domain.scene import ShotType
from sim.ports import PortError
from sim.services.deps import Deps
from sim.services.frame_critic import UNREADABLE, critic_messages, parse_frame_verdict
from sim.services.generation import GenerationService, start_generation
from sim.services.visual import ROOM_REFS_LINE, VIEW_SCREEN_SPOT, media_prompt
from tests.services.conftest import CRITIC_MODEL, Fakes
from tests.services.factories import add_message, fresh, make_chat
from tests.services.test_wardrobe_photos import scene

ACTORS = GenerateSpec(prompt="экран ноутбука, на нём сцена фильма с актёрами", caption="кадр",
                      shot="view")
NO_ACTORS = '{"ok": false, "reason": "на экране нет актёров, только горы"}'


async def queued(db: AsyncSession, clock: FixedClock) -> Generation:
    chat = await make_chat(db)
    persona = await db.get(Persona, chat.persona_id)
    assert persona is not None
    await add_message(db, chat, "кадр где актёры", at=clock.now() - timedelta(minutes=1))
    return await start_generation(db, persona=persona, chat_id=chat.id, reply_run_id=None,
                                  kind=GenerationKind.PHOTO, spec=ACTORS)


def test_the_critic_is_a_media_role_on_the_vision_model() -> None:
    seeing = SimpleNamespace(agents={"vision": {"model": "v"}})
    assert agent_config(seeing, AgentKey.CRITIC).model == "v"
    assert "та же квартира" in CRITIC_PROMPT and "с места, откуда смотрят" in CRITIC_PROMPT


def test_the_critic_sees_the_request_the_task_the_frame_and_the_room() -> None:
    [system, user] = critic_messages("PROMPT", asked="кадр с телека", task="экран телевизора",
                                     frame=(b"FRAME", "image/png"),
                                     rooms=[(b"ROOM", "image/jpeg")])
    assert system.parts[0].text.startswith("PROMPT\n")
    assert "не оценивай сходство" in system.parts[0].text
    text, frame, room = user.parts
    assert "кадр с телека" in (text.text or "") and "экран телевизора" in (text.text or "")
    assert (frame.data, room.data) == (b"FRAME", b"ROOM")


def test_a_broken_answer_never_holds_the_picture() -> None:
    assert parse_frame_verdict("not json").ok and parse_frame_verdict("x").reason == UNREADABLE


async def test_a_picture_that_misses_the_request_is_made_once_more(
        db: AsyncSession, deps: Deps, fakes: Fakes, clock: FixedClock) -> None:
    generation = await queued(db, clock)
    fakes.llm.script(CRITIC_MODEL, NO_ACTORS, '{"ok": true, "reason": ""}')

    assert await GenerationService(deps).run(generation.id) == GenerationStatus.DONE

    first, second = fakes.image_gen.calls
    assert "Fix this in the new picture: на экране нет актёров" in second["prompt"]
    assert "Fix this" not in first["prompt"]
    [call, _] = fakes.llm.calls_for(CRITIC_MODEL)
    assert "кадр где актёры" in (call["messages"][1].parts[0].text or "")
    generation = await fresh(db, generation)
    assert [v["ok"] for v in generation.scene["critic"]] == [False, True]


async def test_the_second_picture_goes_either_way(db: AsyncSession, deps: Deps, fakes: Fakes,
                                                  clock: FixedClock) -> None:
    generation = await queued(db, clock)
    fakes.llm.script(CRITIC_MODEL, NO_ACTORS, NO_ACTORS)

    assert await GenerationService(deps).run(generation.id) == GenerationStatus.DONE

    assert len(fakes.image_gen.calls) == 2
    assert [v["attempt"] for v in (await fresh(db, generation)).scene["critic"]] == [1, 2]


async def test_a_failing_critic_never_holds_the_picture(db: AsyncSession, deps: Deps,
                                                        fakes: Fakes, clock: FixedClock) -> None:
    generation = await queued(db, clock)
    fakes.llm.script(CRITIC_MODEL, PortError("broker down"))

    assert await GenerationService(deps).run(generation.id) == GenerationStatus.DONE
    assert len(fakes.image_gen.calls) == 1


async def test_without_a_room_the_critic_sees_the_frame_alone(
        db: AsyncSession, deps: Deps, fakes: Fakes, clock: FixedClock) -> None:
    generation = await queued(db, clock)

    await GenerationService(deps).run(generation.id)

    [call] = fakes.llm.calls_for(CRITIC_MODEL)
    parts = call["messages"][1].parts
    # No world, no room: the request with the task, and the frame.
    assert len(parts) == 2 and parts[1].data is not None


def test_home_pictures_only_from_the_room_photos_and_screens_from_the_seat() -> None:
    view = media_prompt(stage="image", action="фильм на экране", scene=scene(),
                        shot=ShotType.VIEW, gender="male")
    assert VIEW_SCREEN_SPOT.replace("⟨she|he⟩", "he").replace("⟨her|his⟩", "his") in view
    assert "never add walls, windows, doors or furniture" in ROOM_REFS_LINE


def test_the_guard_catches_no_in_words_yes_in_deed() -> None:
    """2026-12-06: «Э не, одного хватит)» and a photo in the same answer."""
    assert "7. Слова и действие не расходятся" in GUARD_PROMPT
    assert "«СЛОВА И ДЕЙСТВИЕ:»" in GUARD_PROMPT


async def test_the_critic_answers_in_text_without_a_schema(
        db: AsyncSession, deps: Deps, fakes: Fakes, clock: FixedClock) -> None:
    """2026-12-07: the vision model (a subscription one on production) failed a schema answer
    («did not return JSON»); the verdict is read from the text, fences and words around it."""
    generation = await queued(db, clock)
    fakes.llm.script(CRITIC_MODEL, 'Вот: ```json\n{"ok": true, "reason": ""}\n```')

    assert await GenerationService(deps).run(generation.id) == GenerationStatus.DONE

    [call] = fakes.llm.calls_for(CRITIC_MODEL)
    assert call["json_schema"] is None
    assert (await fresh(db, generation)).scene["critic"] == [{"ok": True, "reason": "",
                                                               "attempt": 1}]
