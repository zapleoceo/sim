"""Her film shelf on the dashboard (docs/api.md, «Фильмотека»): the owner pastes a list (his NAS,
2026-12-07: «все фильмы на насе я смотрел»), marks favourites, finds and deletes a film."""
from __future__ import annotations

from tests.api.helpers import ApiClient, World, pp


async def test_films_are_added_found_starred_and_deleted(api: ApiClient, world: World) -> None:
    added = await api.put(pp(world, "/films"), json={
        "source": "nas", "text": "Брат (1997) — криминал\nБрат 2 (2000)\n\nБрат (1997)\nGiven"})
    assert added.status_code == 200 and added.json() == {"added": 3, "count": 3}

    shelf = (await api.get(pp(world, "/films"))).json()
    assert shelf["count"] == 3 and shelf["last"] is not None and shelf["favorites"] == []
    found = (await api.get(pp(world, "/films"), params={"q": "криминал"})).json()["items"]
    assert [f["title"] for f in found] == ["Брат"]
    film = found[0]
    assert (film["year"], film["genres"], film["source"]) == (1997, "криминал", "nas")

    starred = await api.patch(pp(world, f"/films/{film['id']}"), json={"favorite": True})
    assert starred.json()["favorite"] is True
    assert [f["title"] for f in (await api.get(pp(world, "/films"))).json()["favorites"]] == [
        "Брат"]
    assert (await api.delete(pp(world, f"/films/{film['id']}"))).status_code == 204
    assert (await api.get(pp(world, "/films"))).json()["count"] == 2
    assert (await api.patch(pp(world, "/films/999999"), json={"favorite": True})).status_code \
        == 404
    assert (await api.put(pp(world, "/films"), json={"text": "  \n"})).status_code == 400


async def test_the_owner_confirms_a_guessed_film(api: ApiClient, world: World) -> None:
    await api.put(pp(world, "/films"),
                  json={"source": "vera_inferred", "text": "Форрест Гамп (1994)"})
    shelf = (await api.get(pp(world, "/films"))).json()
    assert shelf["count"] == 0 and shelf["last"] is None
    [guess] = shelf["items"]
    assert guess["source"] == "vera_inferred"
    confirmed = await api.patch(pp(world, f"/films/{guess['id']}"), json={"source": "owner"})
    assert confirmed.json()["source"] == "owner"
    assert (await api.get(pp(world, "/films"))).json()["count"] == 1
