"""«Фильмотека» (docs/persona-life.md): the films the persona has seen, `persona_film`.

The owner, 2026-12-07: «все фильмы на насе я смотрел», «Их там много». The list never goes into
the prompt or the canon as a whole. The context shows a short «Кино» block: the film she saw
«the other day» — picked by code from the shelf and the same for `LAST_DAYS` days, so the answer
to «что последнее смотрел?» is stable without writing anything — and a few favourites. A recall
about films (a genre, a year, an actor in a title) searches the shelf: «Из фильмотеки».
A picture «where the actors are» is a frame of that same last film (the reply model has its
title in the block)."""
from __future__ import annotations

import logging
import re
import zlib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date

from pydantic import BaseModel, Field
from sqlalchemy import ColumnElement, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from sim.db.models import PersonaFilm
from sim.domain.grammar import gendered
from sim.services.context.facts import plural_ru

LAST_DAYS = 3                   # «the last film» changes this often
# A film only guessed from his messages (a list he shared, not his words): kept for the owner to
# confirm, never «seen» by the persona (Главный, 2026-12-07: the top-250 banner is a guess).
INFERRED = "vera_inferred"
# Главный, 2026-12-07: the owner marked six and a cap of 5 dropped the sixth silently. Over the
# cap the block shows the first ones and the cut goes to the log.
FAVORITES = 10
SEARCH_LIMIT = 10
SEARCH_ROWS = 200
STEM = 4
FILMS_HEADING = "# Кино (твоя фильмотека)"
LAST_LINE = ("- Последний фильм, который ты ⟨смотрела|смотрел⟩ (на днях): {film} — на вопрос, что "
             "⟨смотрела|смотрел⟩, называй его; кадр с актёрами — из него.")
FAVORITES_LINE = "- Любимые: {films}."
COUNT_LINE = ("- Всего ты ⟨видела|видел⟩ {count} — про жанр, год или другой фильм: recall с query, "
              "найдётся в фильмотеке.")
SECTION_HEADING = "## Из фильмотеки (фильмы, которые ты ⟨видела|видел⟩)"
WORD = re.compile(r"\w+")
YEAR = re.compile(r"\b(19|20)\d{2}\b")
# «Название (2010)», «Название (2010) — драма, комедия», «Название | 2010 | драма»; a hyphen
# inside a title («Человек-паук») is not a separator, a spaced dash is.
PARTS = re.compile(r"\s*\|\s*|\s+[—–-]\s+")
TITLE_YEAR = re.compile(r"^(?P<title>.+?)\s*\((?P<year>\d{4})\)$")
YEAR_ONLY = re.compile(r"\d{4}")

log = logging.getLogger(__name__)


class FilmItem(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    year: int = Field(default=0, ge=0, le=2100)
    genres: str = Field(default="", max_length=200)
    favorite: bool = False


@dataclass(frozen=True)
class FilmShelf:
    count: int = 0
    last: PersonaFilm | None = None
    favorites: list[PersonaFilm] = field(default_factory=list)


def title_key(title: str) -> str:
    return " ".join(title.lower().split())


def film_words(film: PersonaFilm) -> str:
    """«Брат 2» (2000, криминал)."""
    extra = ", ".join(part for part in (str(film.year) if film.year else "", film.genres) if part)
    return f"«{film.title}»" + (f" ({extra})" if extra else "")


def parse_lines(text: str) -> list[FilmItem]:
    """One film per line; empty lines and lines without a title are skipped."""
    items = []
    for line in text.splitlines():
        parts = [part for part in PARTS.split(line.strip()) if part.strip()]
        if not parts:
            continue
        title, rest, year = parts[0].strip(), parts[1:], 0
        match = TITLE_YEAR.match(title)
        if match is not None:
            title, year = match.group("title"), int(match.group("year"))
        if rest and YEAR_ONLY.fullmatch(rest[0].strip()):
            year = int(rest.pop(0))
        items.append(FilmItem(title=title[:300], year=year,
                              genres=", ".join(p.strip() for p in rest)[:200]))
    return items


async def import_films(session: AsyncSession, persona_id: int, items: Iterable[FilmItem],
                       source: str) -> int:
    """Adds the films not on the shelf yet (title and year); a favourite mark is kept or set,
    never taken off. Returns how many were added."""
    existing = {(row.title_key, row.year): row for row in await session.scalars(
        select(PersonaFilm).where(PersonaFilm.persona_id == persona_id))}
    added = 0
    for item in items:
        key = (title_key(item.title), item.year)
        row = existing.get(key)
        if row is not None:
            row.favorite = row.favorite or item.favorite
            row.genres = row.genres or item.genres
            continue
        row = PersonaFilm(persona_id=persona_id, title=" ".join(item.title.split()),
                          title_key=key[0], year=item.year, genres=item.genres, source=source,
                          favorite=item.favorite)
        session.add(row)
        existing[key] = row
        added += 1
    await session.flush()
    return added


def seen(persona_id: int) -> tuple[ColumnElement[bool], ...]:
    """Her films, the guessed ones left out."""
    return PersonaFilm.persona_id == persona_id, PersonaFilm.source != INFERRED


async def film_shelf(session: AsyncSession, persona_id: int, today: date) -> FilmShelf:
    count = await session.scalar(
        select(func.count()).select_from(PersonaFilm).where(*seen(persona_id)))
    if not count:
        return FilmShelf()
    period = today.toordinal() // LAST_DAYS
    offset = zlib.crc32(f"{persona_id}:{period}".encode()) % count
    last = await session.scalar(select(PersonaFilm).where(*seen(persona_id))
                                .order_by(PersonaFilm.id).offset(offset).limit(1))
    favorites = list(await session.scalars(
        select(PersonaFilm).where(*seen(persona_id), PersonaFilm.favorite)
        .order_by(PersonaFilm.id).limit(FAVORITES + 1)))
    if len(favorites) > FAVORITES:
        log.warning("persona %s: more than %s favourite films, the block shows the first %s",
                    persona_id, FAVORITES, FAVORITES)
        favorites = favorites[:FAVORITES]
    return FilmShelf(count=count, last=last, favorites=favorites)


def films_block(shelf: FilmShelf | None, gender: str) -> str:
    if shelf is None or not shelf.count or shelf.last is None:
        return ""
    lines = [FILMS_HEADING, LAST_LINE.format(film=film_words(shelf.last))]
    if shelf.favorites:
        lines.append(FAVORITES_LINE.format(films=", ".join(film_words(f) for f in shelf.favorites)))
    count = f"{shelf.count} {plural_ru(shelf.count, 'фильм', 'фильма', 'фильмов')}"
    lines.append(COUNT_LINE.format(count=count))
    return gendered("\n".join(lines), gender)


def stems(text: str) -> list[str]:
    return list(dict.fromkeys(w[:STEM] for w in WORD.findall(text.lower()) if len(w) >= STEM))


async def search_films(session: AsyncSession, persona_id: int, query: str) -> list[PersonaFilm]:
    """The films whose title or genres share the most word stems with the query (or its year)."""
    words = stems(query)
    years = [int(m.group(0)) for m in YEAR.finditer(query)]
    if not words and not years:
        return []
    conditions = [PersonaFilm.title_key.contains(w) for w in words]
    conditions += [func.lower(PersonaFilm.genres).contains(w) for w in words]
    conditions += [PersonaFilm.year == year for year in years]
    rows = list(await session.scalars(
        select(PersonaFilm).where(*seen(persona_id), or_(*conditions))
        .order_by(PersonaFilm.id).limit(SEARCH_ROWS)))

    def score(film: PersonaFilm) -> int:
        text = f"{film.title_key} {film.genres.lower()}"
        return sum(w in text for w in words) + sum(film.year == y for y in years)

    return sorted(rows, key=score, reverse=True)[:SEARCH_LIMIT]


def films_section(found: Sequence[PersonaFilm], gender: str) -> str:
    if not found:
        return ""
    return gendered("\n".join([SECTION_HEADING, *(f"- {film_words(f)}" for f in found)]), gender)
