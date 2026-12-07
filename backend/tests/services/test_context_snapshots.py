"""Context snapshots (docs/agents-catalog.md, §7 stage 2): the system and user parts of the reply
context of Marina and СимДима on fixed synthetic data, compared with files in `snapshots/`. They
are the reference for the refactoring stages (AgentRunner, cutting the builder): «без изменения
поведения» means these files do not change. A change to a prompt or a block is a deliberate one —
update the files in the same PR.

On a mismatch the actual text is written next to the reference as `<name>.actual.txt` (CI
uploads those as the `context-snapshots` artifact); `SIM_UPDATE_SNAPSHOTS=1` rewrites the
references. Database ids depend on the order tests run in, so `id N` is numbered by first
appearance."""
from __future__ import annotations

import difflib
import os
import re
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from sim.clock import FixedClock
from sim.config import Settings
from sim.services.context.builder import ContextBuilder, ReplyContext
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


async def test_reply_contexts_match_the_snapshots(db: AsyncSession, clock: FixedClock,
                                                  settings: Settings) -> None:
    _, dima, her_chat, his_chat, _ = await two_personas(db)
    configured = settings.model_copy(update={"vera_memory": {dima.id: 18},
                                             "vera_owners": {dima.id: HIS_TG},
                                             "cloned_voice_personas": {CLONE: [dima.id]}})
    await add_message(db, her_chat, "привет) как прошёл день?", at=clock.now())
    await add_message(db, his_chat, "здорово, что смотришь сейчас?", at=clock.now())
    builder = ContextBuilder(clock, configured)

    changed = [check("reply_marina", snapshot_text(await builder.for_reply(db, her_chat.id))),
               check("reply_simdima", snapshot_text(await builder.for_reply(db, his_chat.id)))]
    if any(changed):
        pytest.fail("\n\n".join(c for c in changed if c))
