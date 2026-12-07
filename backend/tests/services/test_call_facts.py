"""Facts of his life in a call (docs/memory.md, «Звонок»). The owner, 2026-12-08 (Dot #8328): a
reliable current source beats general memory — a call never makes up a fact of his life, and
facts taken from Vera (canon, films) are only for the owner's own chat. Synthetic data only."""
from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from sim.clock import FixedClock
from sim.config import Settings
from sim.db.models import PersonaCanon
from sim.domain.enums import CanonStatus
from sim.domain.grammar import gendered
from sim.services.context.builder import ContextBuilder
from sim.services.life.films import FilmItem, import_films
from sim.services.memory.life import CALL_LIFE_RULE, FACTS_RULE
from tests.services.factories import make_chat, make_persona

OWNER_TG = "555000"


async def dima_with_facts(db: AsyncSession):
    marina = await make_persona(db)
    dima = await make_persona(db, name="Дима", gender="male", prompt="Ты Дима.")
    db.add_all([
        PersonaCanon(persona_id=dima.id, fact="Дима пересматривал Дюну", source="vera",
                     vera_event_ids=[501], status=CanonStatus.ACTIVE),
        PersonaCanon(persona_id=dima.id, fact="Дима пьёт кофе без сахара", source="invented",
                     status=CanonStatus.ACTIVE)])
    await import_films(db, dima.id, [FilmItem(title="Джентльмены", year=2019, favorite=True)],
                       "vera")
    await db.flush()
    stranger = await make_chat(db, dima, name="Олег", external_id="777000")
    owner = await make_chat(db, dima, name="Дима", external_id=OWNER_TG)
    hers = await make_chat(db, marina, name="Петя")
    return marina, dima, stranger, owner, hers


def configured(settings: Settings, dima_id: int, *, owners: bool = True) -> Settings:
    return settings.model_copy(update={"vera_memory": {dima_id: 18},
                                       "vera_owners": {dima_id: OWNER_TG} if owners else {}})


async def test_a_call_never_makes_up_his_life(db: AsyncSession, clock: FixedClock,
                                              settings: Settings) -> None:
    _, dima, stranger, _, hers = await dima_with_facts(db)
    builder = ContextBuilder(clock, configured(settings, dima.id))

    his = (await builder.for_call(db, stranger.id)).system
    her = (await builder.for_call(db, hers.id)).system

    assert gendered(CALL_LIFE_RULE, "male") in his and FACTS_RULE in his
    assert "не помнишь точно" in his and "ты про какой?" in his
    assert "Твоя настоящая жизнь" not in her and FACTS_RULE not in her      # Marina as she is


async def test_vera_facts_only_in_the_owners_own_call(db: AsyncSession, clock: FixedClock,
                                                      settings: Settings) -> None:
    """Dot #8328: canon with source=vera only within the scope of the person on the line; the
    invented canon is his persona and goes everywhere."""
    _, dima, stranger, owner, _ = await dima_with_facts(db)
    builder = ContextBuilder(clock, configured(settings, dima.id))

    to_stranger = (await builder.for_call(db, stranger.id)).system
    to_owner = (await builder.for_call(db, owner.id)).system

    assert "пересматривал Дюну" not in to_stranger and "Джентльмены" not in to_stranger
    assert "кофе без сахара" in to_stranger
    assert "пересматривал Дюну" in to_owner and "Джентльмены" in to_owner
    assert "кофе без сахара" in to_owner


async def test_no_owner_configured_means_no_vera_facts_in_any_call(
        db: AsyncSession, clock: FixedClock, settings: Settings) -> None:
    """The owner's chat is known from the server config only; without it — fail closed."""
    _, dima, stranger, owner, _ = await dima_with_facts(db)
    builder = ContextBuilder(clock, configured(settings, dima.id, owners=False))

    for chat in (stranger, owner):
        system = (await builder.for_call(db, chat.id)).system
        assert "пересматривал Дюну" not in system and "Джентльмены" not in system
        assert "кофе без сахара" in system and FACTS_RULE in system


async def test_a_text_reply_keeps_its_memory_rules(db: AsyncSession, clock: FixedClock,
                                                   settings: Settings) -> None:
    """The chat keeps Vera's deep search (the owner, 2026-12-07); only «додумай» is gone."""
    _, dima, stranger, _, _ = await dima_with_facts(db)
    frame = await ContextBuilder(clock, configured(settings, dima.id)).reply_frame(db, stranger.id)
    assert "## Твоя настоящая жизнь" in frame.system and FACTS_RULE in frame.system
    assert "додумай" not in frame.system
