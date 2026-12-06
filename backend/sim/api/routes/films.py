"""`/api/personas/{id}/films`: her film shelf on the dashboard (docs/persona-life.md
«Фильмотека», docs/api.md). The owner adds a list (his NAS: «все фильмы на насе я смотрел»),
marks favourites and sees the film she «saw the other day»."""
from __future__ import annotations

from typing import Any

from litestar import delete, get, patch, put
from litestar.exceptions import ClientException, NotFoundException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from sim.api import views
from sim.api.context import ApiContext
from sim.api.queries import persona_or_404
from sim.api.schemas import FilmPatchIn, FilmsIn, sent_fields
from sim.db.models import PersonaFilm
from sim.services.context.facts import to_local
from sim.services.life.films import (
    FilmItem,
    film_shelf,
    import_films,
    parse_lines,
    search_films,
)

Json = dict[str, Any]
RECENT = 100                    # the newest films shown without a search


async def _film_or_404(db: AsyncSession, persona_id: int, film_id: int) -> PersonaFilm:
    film = await db.get(PersonaFilm, film_id)
    if film is None or film.persona_id != persona_id:
        raise NotFoundException(detail=f"Фильм не найден: {film_id}")
    return film


@get("/personas/{persona_id:int}/films")
async def list_films(persona_id: int, db: AsyncSession, ctx: ApiContext, q: str = "") -> Json:
    persona = await persona_or_404(db, persona_id)
    today = to_local(ctx.deps.clock.now(), persona.timezone).date()
    shelf = await film_shelf(db, persona.id, today)
    if q.strip():
        items = await search_films(db, persona.id, q)
    else:
        items = list(await db.scalars(select(PersonaFilm).where(
            PersonaFilm.persona_id == persona.id).order_by(PersonaFilm.id.desc()).limit(RECENT)))
    return {"count": shelf.count, "last": views.film_view(shelf.last) if shelf.last else None,
            "favorites": [views.film_view(f) for f in shelf.favorites],
            "items": [views.film_view(f) for f in items]}


@put("/personas/{persona_id:int}/films")
async def add_films(persona_id: int, data: FilmsIn, db: AsyncSession) -> Json:
    persona = await persona_or_404(db, persona_id)
    items = [*parse_lines(data.text),
             *(FilmItem(title=i.title, year=i.year, genres=i.genres, favorite=i.favorite)
               for i in data.items)]
    if not items:
        raise ClientException(detail="Список пуст: по фильму в строке, «Название (год) — жанр»")
    added = await import_films(db, persona.id, items, data.source)
    count = await db.scalar(select(func.count()).select_from(PersonaFilm)
                            .where(PersonaFilm.persona_id == persona.id))
    return {"added": added, "count": count}


@patch("/personas/{persona_id:int}/films/{film_id:int}")
async def update_film(persona_id: int, film_id: int, data: FilmPatchIn,
                      db: AsyncSession) -> Json:
    persona = await persona_or_404(db, persona_id)
    film = await _film_or_404(db, persona.id, film_id)
    sent = sent_fields(data)
    if "favorite" in sent:
        film.favorite = sent["favorite"]
    if "source" in sent:
        film.source = sent["source"]
    await db.flush()
    return views.film_view(film)


@delete("/personas/{persona_id:int}/films/{film_id:int}", status_code=204)
async def delete_film(persona_id: int, film_id: int, db: AsyncSession) -> None:
    persona = await persona_or_404(db, persona_id)
    film = await _film_or_404(db, persona.id, film_id)
    await db.delete(film)
    await db.flush()


ROUTES = [list_films, add_films, update_film, delete_film]
