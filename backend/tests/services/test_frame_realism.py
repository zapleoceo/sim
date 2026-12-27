"""One truth per turn and a plausible frame (docs/persona-life.md «Критик кадра», «Фильмотека»).
The owner, 2026-12-07, about the live chat 11 run: «Джентльмены» in words and a romcom on the
TV; a selfie in sunglasses at night at home holding a phone with the film that is on the TV
behind him; «я и так уже три кадра скинул» let through by the guard."""
from __future__ import annotations

from dataclasses import replace

from sqlalchemy.ext.asyncio import AsyncSession

from sim.clock import FixedClock
from sim.domain.agent_prompts import CRITIC_PROMPT, GUARD_PROMPT, PLANNER_PROMPT
from sim.domain.scene import Light, ShotType
from sim.services.context.instructions import FORMAT_RULES
from sim.services.deps import Deps
from sim.services.frame_critic import critic_messages
from sim.services.generation import GenerationService
from sim.services.life.films import FilmItem, import_films
from sim.services.visual import INDOORS_NIGHT, SCREEN_FILM, media_prompt
from sim.tools.dry_turns import QUESTION_SETS
from tests.services.conftest import CRITIC_MODEL, Fakes
from tests.services.test_frame_critic import queued
from tests.services.test_wardrobe_photos import scene


def test_a_refusal_because_he_already_sent_is_a_refusal() -> None:
    assert "«я и так уже скинул»" in GUARD_PROMPT and "на новую просьбу нужен новый файл" in (
        " ".join(GUARD_PROMPT.split()))


def test_the_critic_checks_plausibility_and_the_film() -> None:
    critic = " ".join(CRITIC_PROMPT.split())
    assert "солнечные очки на глазах дома или ночью — нарушение" in critic
    assert "держать телефон с тем же фильмом, что идёт на телевизоре за спиной" in critic
    assert "Если дан фильм — на экране сцена в его духе" in critic
    [_, user] = critic_messages("P", asked="кадр где актёры", task="экран", film="«Брат» (1997)",
                                frame=(b"F", "image/png"), rooms=[])
    assert "# Фильм, который персонаж сейчас смотрит\n«Брат» (1997)" in (user.parts[0].text or "")


def test_no_sunglasses_at_home_or_at_night() -> None:
    assert "Солнцезащитные очки, сумка, рюкзак — только вне дома и днём" in " ".join(
        PLANNER_PROMPT.split())
    home = media_prompt(stage="image", action="улыбается", scene=scene(),
                        shot=ShotType.FRONT_SELFIE, gender="male")
    assert INDOORS_NIGHT.replace("⟨her|him⟩", "him") in home
    street = replace(scene(), indoors=False, light=Light.DAYLIGHT)
    assert "no sunglasses" not in media_prompt(stage="image", action="улыбается", scene=street,
                                               shot=ShotType.FRONT_SELFIE, gender="male")


def test_the_screen_shows_the_named_film() -> None:
    assert "Фильм на экране — тот, что ты называешь в переписке" in " ".join(FORMAT_RULES.split())
    view = media_prompt(stage="image", action="экран телевизора", scene=scene(),
                        shot=ShotType.VIEW, gender="male", film="«Брат» (1997)")
    assert SCREEN_FILM.format(film="«Брат» (1997)") in view
    assert "a new scene each time" in view


async def test_the_film_on_the_shelf_reaches_the_picture_and_the_critic(
        db: AsyncSession, deps: Deps, fakes: Fakes, clock: FixedClock) -> None:
    generation = await queued(db, clock)
    await import_films(db, generation.persona_id, [FilmItem(title="Брат", year=1997)], "nas")

    await GenerationService(deps).run(generation.id)

    assert "it is «Брат» (1997)" in fakes.image_gen.calls[0]["prompt"]
    [call] = fakes.llm.calls_for(CRITIC_MODEL)
    assert "«Брат» (1997)" in (call["messages"][1].parts[0].text or "")


def test_no_silence_on_a_request_and_a_question_is_not_a_photo_request() -> None:
    """2026-12-07: «кадр с телека» got an empty answer, and «какой фильм последний смотрел?» was
    returned by the guard as a photo request (earlier messages asked for frames)."""
    rules = " ".join(FORMAT_RULES.split())
    assert "На его вопрос или просьбу не молчи: ответь или сделай." in rules
    guard = " ".join(GUARD_PROMPT.split())
    assert "Смотри только на ПОСЛЕДНЕЕ сообщение: вопрос («какой фильм смотрел?»" in guard


def test_faces_on_a_screen_are_invented_and_the_critic_does_not_identify_them() -> None:
    """Главный, 2026-12-07: a frame looked like the film's real actor — a real person's face is
    never generated."""
    view = media_prompt(stage="image", action="экран", scene=scene(), shot=ShotType.VIEW,
                        gender="male", film="«Остров проклятых» (2010)")
    assert "clearly unlike the film's real actors or any real person" in view
    critic = " ".join(CRITIC_PROMPT.split())
    assert ("Лица на экране и у посторонних людей не должны быть похожи "
            "на известных актёров.") in critic
    assert "Лицо самого персонажа не оценивай: его фото тебе не дано." in critic
    assert "Не опознавай людей" in critic


def test_where_are_you_is_a_question_not_a_photo_request() -> None:
    """Главный, 2026-12-07: a dry run of «где ты сейчас?» — the guard asked for a photo twice and
    the code sent one with «держи)». Where he is or what he does is answered in words."""
    guard = " ".join(GUARD_PROMPT.split())
    assert ("«Где ты?», «где ты сейчас?», «что делаешь?», «чем занят?» — вопрос, на него отвечают "
            "словами; фото здесь не нужно, нарушения нет.") in guard
    assert {"где ты сейчас?", "что делаешь?"} <= set(QUESTION_SETS["default"])
