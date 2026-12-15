"""Context snapshots (docs/agents-catalog.md, §7 stages 2 and 4): replies and calls for Marina
and СимДима on fixed synthetic data, compared with files in `snapshots/`. They
are the reference for the refactoring stages (AgentRunner, cutting the builder): «без изменения
поведения» means these files do not change. A change to a prompt or a block is a deliberate one —
update the files in the same PR.

On a mismatch the actual text is written next to the reference as `<name>.actual.txt` (CI
uploads those as the `context-snapshots` artifact); `SIM_UPDATE_SNAPSHOTS=1` rewrites the
references. Database ids depend on the order tests run in, so `id N` is numbered by first
appearance."""
from __future__ import annotations

import difflib
import json
import os
import re
from dataclasses import asdict
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from sim.clock import FixedClock
from sim.config import Settings
from sim.db.models import Chat
from sim.services.context.builder import ContextBuilder, ReplyContext
from sim.services.memory import life
from tests.services.factories import add_message
from tests.services.test_persona_isolation import CLONE, HIS_TG, two_personas

SNAPSHOTS = Path(__file__).parent / "snapshots"
MEDIA_ID = re.compile(r"\bid (\d+)")


def normalized(text: str) -> str:
    seen: dict[str, int] = {}

    def number(found: re.Match[str]) -> str:
        return f"id <{seen.setdefault(found.group(1), len(seen) + 1)}>"

    return MEDIA_ID.sub(number, text)


def snapshot_text(ctx: ReplyContext) -> str:
    parts = []
    for message in ctx.messages:
        body = "\n".join(part.text or "" for part in message.parts)
        parts.append(f"===== {message.role} =====\n{body}")
    return normalized("\n\n".join(parts)) + "\n"


def check(name: str, actual: str) -> str:
    """"" when `actual` matches the reference; else a diff, and `<name>.actual.txt` next to it."""
    reference = SNAPSHOTS / f"{name}.txt"
    pending = SNAPSHOTS / f"{name}.actual.txt"
    if os.environ.get("SIM_UPDATE_SNAPSHOTS") == "1":
        reference.write_text(actual, encoding="utf-8", newline="\n")
        return ""
    expected = reference.read_text(encoding="utf-8") if reference.exists() else ""
    if actual == expected:
        pending.unlink(missing_ok=True)
        return ""
    pending.write_text(actual, encoding="utf-8", newline="\n")
    diff = "\n".join(list(difflib.unified_diff(expected.splitlines(), actual.splitlines(),
                                               "reference", "actual", lineterm=""))[:60])
    return f"context snapshot {name} changed (see {pending.name}):\n{diff}"


async def snapshot_chats(db: AsyncSession, clock: FixedClock,
                         settings: Settings) -> tuple[ContextBuilder, Chat, Chat]:
    _, dima, her_chat, his_chat, _ = await two_personas(db)
    configured = settings.model_copy(update={"vera_memory": {dima.id: 18},
                                             "vera_owners": {dima.id: HIS_TG},
                                             "cloned_voice_personas": {CLONE: [dima.id]}})
    await add_message(db, her_chat, "привет) как прошёл день?", at=clock.now())
    await add_message(db, his_chat, "здорово, что смотришь сейчас?", at=clock.now())
    return ContextBuilder(clock, configured), her_chat, his_chat


async def test_reply_contexts_match_the_snapshots(db: AsyncSession, clock: FixedClock,
                                                  settings: Settings) -> None:
    builder, her_chat, his_chat = await snapshot_chats(db, clock, settings)
    changed = [check("reply_marina", snapshot_text(await builder.for_reply(db, her_chat.id))),
               check("reply_simdima", snapshot_text(await builder.for_reply(db, his_chat.id)))]
    if any(changed):
        pytest.fail("\n\n".join(c for c in changed if c))


@pytest.mark.parametrize("persona", ["marina", "simdima"])
@pytest.mark.parametrize("direction", ["in", "out"])
async def test_call_context_matches_snapshot(
    db: AsyncSession, clock: FixedClock, settings: Settings, monkeypatch: pytest.MonkeyPatch,
    persona: str, direction: str,
) -> None:
    builder, her_chat, his_chat = await snapshot_chats(db, clock, settings)
    # The factual policy targets an ID in production. Test sequences vary with collection order.
    monkeypatch.setattr(life, "FACTUAL_PERSONA_IDS", frozenset({his_chat.persona_id}))
    chat = her_chat if persona == "marina" else his_chat
    topic = "  обсудить фильм  " if direction == "out" else None
    ctx = await builder.for_call(db, chat.id, outgoing_topic=topic)
    fields = asdict(ctx)
    system = fields.pop("system")
    # The opt-in clone field, when present, must stay off for these ordinary calls.
    assert fields.pop("clone_voice", "") == ""
    if persona == "simdima":
        assert ctx.facts is not None and ctx.facts.persona_id == chat.persona_id
        fields["facts"]["persona_id"] = "<simdima>"
    else:
        assert ctx.facts is None
    metadata = json.dumps(fields, ensure_ascii=False, indent=2, sort_keys=True)
    actual = f"{metadata}\n\n===== system =====\n{system}\n"
    diff = check(f"call_{persona}_{direction}", actual)
    if diff:
        pytest.fail(diff)
