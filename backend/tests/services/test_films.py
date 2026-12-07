"""«Фильмотека» (docs/persona-life.md). The owner, 2026-12-07: «все фильмы на насе я смотрел»,
«Их там много» — a table, not the prompt: the context shows the film she saw the other day (the
same for three days) and a few favourites; a recall searches the rest."""
from __future__ import annotations

import logging
from datetime import date, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from sim.services.life.films import (
    FAVORITES,
    INFERRED,
    LAST_DAYS,
    FilmItem,
    film_shelf,
    films_block,
    films_section,
    import_films,
    parse_lines,
    search_films,
)
from tests.services.factories import make_persona

DAY = date(2026, 12, 7)


def test_a_pasted_list_becomes_films() -> None:
    items = parse_lines("Человек-паук (2002) — фантастика, боевик\nБрат | 1997 | криминал\n\n"
                        "Given\nЗверополис 2 (2025)")
    assert [(i.title, i.year, i.genres) for i in items] == [
        ("Человек-паук", 2002, "фантастика, боевик"), ("Брат", 1997, "криминал"),
        ("Given", 0, ""), ("Зверополис 2", 2025, "")]


async def test_a_film_is_on_the_shelf_once_and_a_star_stays(db: AsyncSession) -> None:
    dima = await make_persona(db, name="Дима", gender="male")
    assert await import_films(db, dima.id, [FilmItem(title="Брат", year=1997)], "nas") == 1
    again = [FilmItem(title="  брат ", year=1997, favorite=True), FilmItem(title="Брат", year=2000)]
    assert await import_films(db, dima.id, again, "owner") == 1
    shelf = await film_shelf(db, dima.id, DAY)
    assert shelf.count == 2 and [f.title for f in shelf.favorites] == ["Брат"]
    assert shelf.favorites[0].source == "nas"


async def test_the_last_film_holds_for_three_days(db: AsyncSession) -> None:
    dima = await make_persona(db, name="Дима", gender="male")
    await import_films(db, dima.id, [FilmItem(title=f"Фильм {n}", year=2000 + n)
                                     for n in range(20)], "nas")
    start = date.fromordinal(DAY.toordinal() // LAST_DAYS * LAST_DAYS)
    shelves = [await film_shelf(db, dima.id, start + timedelta(days=d)) for d in range(LAST_DAYS)]
    lasts = {shelf.last.title for shelf in shelves if shelf.last is not None}
    assert len(lasts) == 1
    block = films_block(await film_shelf(db, dima.id, start), "male")
    assert block.startswith("# Кино (твоя фильмотека)")
    assert f"Последний фильм, который ты смотрел (на днях): «{lasts.pop()}»" in block
    assert "Всего ты видел 20 фильмов" in block


async def test_a_recall_finds_films_by_genre_title_or_year(db: AsyncSession) -> None:
    dima = await make_persona(db, name="Дима", gender="male")
    text = ("Брат (1997) — криминал\nОстров проклятых (2010) — триллер\n"
            "Головоломка (2015) — мультфильм")
    await import_films(db, dima.id, parse_lines(text), "nas")
    assert [f.title for f in await search_films(db, dima.id, "триллеры какие смотрел")] == [
        "Остров проклятых"]
    assert [f.title for f in await search_films(db, dima.id, "фильм 2015 года")] == ["Головоломка"]
    assert await search_films(db, dima.id, "да") == []
    section = films_section(await search_films(db, dima.id, "брат"), "female")
    assert section == "## Из фильмотеки (фильмы, которые ты видела)\n- «Брат» (1997, криминал)"


async def test_no_films_no_block(db: AsyncSession) -> None:
    marina = await make_persona(db)
    assert films_block(await film_shelf(db, marina.id, DAY), "female") == ""
    assert films_section([], "female") == ""


async def test_a_guessed_film_is_never_seen_until_confirmed(db: AsyncSession) -> None:
    """Главный, 2026-12-07: the top-250 titles came from a banner he shared, not from his words —
    a guess (`vera_inferred`) is kept for the owner, never «the last film» or a recall hit."""
    dima = await make_persona(db, name="Дима", gender="male")
    await import_films(db, dima.id, [FilmItem(title="Остров проклятых", year=2010,
                                              genres="триллер", favorite=True)], INFERRED)
    await import_films(db, dima.id, [FilmItem(title="Джентльмены", year=2019)], "vera")
    for day in range(LAST_DAYS * 4):
        shelf = await film_shelf(db, dima.id, DAY + timedelta(days=day))
        assert shelf.count == 1 and shelf.last is not None and shelf.last.title == "Джентльмены"
        assert shelf.favorites == []
    assert await search_films(db, dima.id, "триллер остров") == []


async def test_favourites_over_the_cap_are_cut_with_a_warning(
        db: AsyncSession, caplog: pytest.LogCaptureFixture) -> None:
    """Главный, 2026-12-07: six were marked and a cap of 5 dropped the sixth silently — the cap
    is 10 now, and a cut shows in the log."""
    dima = await make_persona(db, name="Дима", gender="male")
    six = [FilmItem(title=f"Фильм {i}", year=2000 + i, favorite=True) for i in range(6)]
    await import_films(db, dima.id, six, "vera")
    with caplog.at_level(logging.WARNING, logger="sim.services.life.films"):
        shelf = await film_shelf(db, dima.id, DAY)
    assert len(shelf.favorites) == 6 and not caplog.records
    more = [FilmItem(title=f"Ещё {i}", year=2000 + i, favorite=True)
            for i in range(FAVORITES - len(six) + 1)]
    await import_films(db, dima.id, more, "vera")
    with caplog.at_level(logging.WARNING, logger="sim.services.life.films"):
        shelf = await film_shelf(db, dima.id, DAY)
    assert [f.title for f in shelf.favorites] == [i.title for i in [*six, *more]][:FAVORITES]
    assert "favourite films" in caplog.text
