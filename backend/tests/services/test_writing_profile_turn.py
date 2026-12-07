"""A turn of a persona with her own manner (persona.writing, PR 264) is saved: the run's context
snapshot carries the profile as a plain dict. A dry run on 2026-12-08 found `asdict` keeping the
pydantic model, and the reply run could not be written. Synthetic data only."""
from __future__ import annotations

import json
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sim.clock import FixedClock
from sim.db.models import ReplyRun
from sim.domain.enums import RunStatus
from sim.services.context.builder import ContextBuilder
from sim.services.deps import Deps
from sim.services.reply import ReplyService
from tests.services.conftest import Fakes
from tests.services.factories import add_message, make_chat, make_persona, ok_verdict, plan_json

MANNER = {"typical_chars": 31, "long_chars": 127, "end_period": 0.02, "lower_start": 0.44,
          "smile_bracket": 0.14, "emoji": 0.02, "exclaim": 0.01, "burst_max": 4, "typos": 0.28,
          "words": ["щас", "ну"], "avoid": ["спс"]}


async def test_a_turn_with_her_own_manner_is_saved(db: AsyncSession, deps: Deps, fakes: Fakes,
                                                   clock: FixedClock) -> None:
    dima = await make_persona(db, name="Дима", gender="male", prompt="Ты Дима.", writing=MANNER)
    chat = await make_chat(db, dima, name="Олег")
    await add_message(db, chat, "как настроение?", at=clock.now() - timedelta(minutes=1))
    fakes.llm.script("reply-model", plan_json({"type": "text", "text": "норм"}))
    fakes.llm.script("guard-model", ok_verdict())

    result = await ReplyService(deps).run(chat.id)

    assert result.status == RunStatus.SENT
    run = await db.scalar(select(ReplyRun).where(ReplyRun.chat_id == chat.id))
    assert run is not None
    profile = run.context["writing"]["profile"]
    assert profile["typical_chars"] == 31 and profile["avoid"] == ["спс"]
    json.dumps(run.context, ensure_ascii=False)                    # the whole record is JSON


async def test_every_personas_context_snapshot_is_json(db: AsyncSession, clock: FixedClock,
                                                      deps: Deps) -> None:
    """Whatever a persona has — a plain one (Marina), her own manner, a world, Vera, the owner's
    dialog — the reply context snapshot is what a reply run stores, so it must always be JSON."""
    marina = await make_persona(db)
    dima = await make_persona(db, name="Дима", gender="male", prompt="Ты Дима.", writing=MANNER,
                              life={"routine": [], "people": [], "hobbies": [], "places": []})
    settings = deps.settings.model_copy(update={"vera_memory": {dima.id: 18},
                                                "vera_owners": {dima.id: "555000"}})
    builder = ContextBuilder(clock, settings)
    for persona, external in ((marina, None), (dima, None), (dima, "555000")):
        chat = await make_chat(db, persona, name="Петя", external_id=external)
        await add_message(db, chat, "привет", at=clock.now() - timedelta(minutes=1))
        ctx = await builder.for_reply(db, chat.id)
        json.dumps(ctx.snapshot, ensure_ascii=False)
