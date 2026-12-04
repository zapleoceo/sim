"""Exercise the real SIM context builder on disposable rows, with no live provider."""
from __future__ import annotations

from dataclasses import replace

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from sim.clock import FixedClock
from sim.config import Settings
from sim.services.context.builder import ContextBuilder
from sim.services.context.closed_preview import PreviewScope, ReviewedFact, compare_context
from tests.services.factories import make_chat, make_persona


async def test_isolated_comparison(db: AsyncSession, clock: FixedClock,
                                   settings: Settings) -> None:
    persona = await make_persona(db, name="Preview A", prompt="Fictional test subject.")
    chat = await make_chat(db, persona, name="Synthetic reviewer", client_ai=False, chat_ai=False)
    builder = ContextBuilder(clock, settings)
    ctx = await builder.for_reply(db, chat.id)
    scope = PreviewScope(persona.id, chat.id)
    fact = ReviewedFact(scope, "synthetic.color", 2, "Ultraviolet-472")
    pair = compare_context(ctx, scope=scope, ref="synthetic.color", revision=2, fact=fact)

    assert pair.baseline == tuple(ctx.messages)
    assert pair.treatment[:-1] == pair.baseline[:-1]
    assert pair.treatment[-1].role == "user"
    assert tuple(pair.treatment[-1].parts[:-1]) == tuple(pair.baseline[-1].parts)
    assert fact.text in (pair.treatment[-1].parts[-1].text or "")
    assert all(fact.text not in (part.text or "") for msg in pair.baseline for part in msg.parts)
    assert (await builder.for_reply(db, chat.id)).messages == list(pair.baseline)
    missing = compare_context(ctx, scope=scope, ref=fact.ref, revision=2, fact=None)
    assert missing.baseline == missing.treatment

    second = await make_persona(db, name="Preview B", prompt="Another fictional test subject.")
    other = await make_chat(db, second, name="Other reviewer", client_ai=False, chat_ai=False)
    other_ctx = await builder.for_reply(db, other.id)
    with pytest.raises(ValueError, match="outside preview"):
        compare_context(other_ctx, scope=scope, ref=fact.ref, revision=2, fact=fact)
    other_chat = await make_chat(db, persona, name="Separate chat", client_ai=False, chat_ai=False)
    separate_ctx = await builder.for_reply(db, other_chat.id)
    with pytest.raises(ValueError, match="outside preview"):
        compare_context(separate_ctx, scope=scope, ref=fact.ref, revision=2, fact=fact)
    for wrong in (replace(fact, scope=PreviewScope(second.id, other.id)),
                  replace(fact, ref="other.key"), replace(fact, revision=1)):
        with pytest.raises(ValueError, match="unapproved"):
            compare_context(ctx, scope=scope, ref=fact.ref, revision=2, fact=wrong)
