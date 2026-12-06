"""Canon: durable facts the persona told about herself in a chat («соседскую собаку зовут
Рекс»). Stored once (normalized text, sim/domain/fact_text.py), shown in the context of every
chat; a fact the owner rejected is never added again.

Each fact keeps its source (docs/memory.md, «Память Веры»): "vera" — taken from the real
person's own messages that code showed in this turn's «Из твоей жизни», with their Vera event
ids; "invented" — everything else. The model only proposes "vera": a fact whose events were not
shown in this turn is stored as invented, so a made-up fact never looks confirmed by Vera."""
from __future__ import annotations

from collections.abc import Collection, Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sim.db.models import PersonaCanon
from sim.domain.enums import CanonStatus
from sim.domain.fact_text import normalize_fact
from sim.domain.plan import SelfFact

INVENTED, VERA = "invented", "vera"


def fact_source(fact: SelfFact, shown: Collection[int]) -> tuple[str, list[int]]:
    """(source, vera event ids): "vera" only if every event it cites was shown in this turn."""
    events = list(dict.fromkeys(fact.vera_events))
    if fact.source == VERA and events and all(event in shown for event in events):
        return VERA, events
    return INVENTED, []


async def add_canon(session: AsyncSession, *, persona_id: int, facts: Iterable[SelfFact],
                    chat_id: int | None, event_id: int | None,
                    vera_shown: Collection[int] = ()) -> list[PersonaCanon]:
    """The new rows (facts not stored yet in any status). `vera_shown` — the Vera event ids of
    the messages shown in this turn."""
    known = {normalize_fact(fact) for fact in await session.scalars(
        select(PersonaCanon.fact).where(PersonaCanon.persona_id == persona_id))}
    added = []
    for fact in facts:
        clean = " ".join(fact.fact.split())
        key = normalize_fact(clean)
        if not key or key in known:
            continue
        known.add(key)
        source, events = fact_source(fact, vera_shown)
        row = PersonaCanon(persona_id=persona_id, fact=clean, chat_id=chat_id,
                           event_id=event_id, status=CanonStatus.ACTIVE, source=source,
                           vera_event_ids=events)
        session.add(row)
        added.append(row)
    if added:
        await session.flush()
    return added
