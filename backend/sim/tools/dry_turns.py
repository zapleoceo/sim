"""Dry turns (docs/reply.md, «Вхолостую»; docs/agents-catalog.md §6): how a persona would answer
a set of requests in a real chat, by the same path as a turn — context, plan, recall, guard, the
code's media fallback — with nothing sent and nothing kept.

    python -m sim.tools.dry_turns --chat 4 --chat 11 --set default
    python -m sim.tools.dry_turns --chat 11 --question "какой твой любимый фильм?"

Inside the worker container (the keys are in its environment). Every database write of a turn
happens in one outer transaction that is rolled back; presence («печатает») goes nowhere. The
models and Vera are really asked: a dry turn costs what a turn costs."""
from __future__ import annotations

import argparse
import asyncio
import json
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from sim.domain.plan import MediaAction, ReplyPlan, StickerAction, TextAction, VoiceAction
from sim.services.deps import Deps
from sim.services.guard import MEDIA_WORDS
from sim.services.reply import ReplyService

QUESTION_SETS: dict[str, list[str]] = {
    "default": ["пришли кадр, что сейчас смотришь", "скинь видео комнаты",
                "сфоткайся в полный рост", "какой фильм последний смотрел?", "что любишь есть?",
                "где ты сейчас?", "что делаешь?"],
}
TEXT_CHARS = 160


@dataclass(frozen=True)
class DryResult:
    chat_id: int
    question: str
    plan: list[str]
    verdicts: list[str]
    blocked: bool
    seconds: float


class NoTasks:
    """The task queue of a dry turn: «печатает» and every other task go nowhere."""

    def __getattr__(self, name: str) -> Any:
        async def nothing(*args: object, **kwargs: object) -> None:
            return None

        return nothing


@asynccontextmanager
async def rolled_back(engine: AsyncEngine) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Sessions whose commits are savepoints of one outer transaction, rolled back at the end."""
    async with engine.connect() as connection:
        outer = await connection.begin()
        try:
            yield async_sessionmaker(bind=connection, expire_on_commit=False,
                                     join_transaction_mode="create_savepoint")
        finally:
            await outer.rollback()


def plan_lines(plan: ReplyPlan) -> list[str]:
    """What the client would get, one line per action; a picture with its shot and task."""
    lines = []
    for action in plan.messages:
        if isinstance(action, TextAction):
            lines.append(f"текст: {action.text[:TEXT_CHARS]}")
        elif isinstance(action, VoiceAction):
            lines.append(f"голосовое: {action.text[:TEXT_CHARS]}")
        elif isinstance(action, StickerAction):
            lines.append("стикер")
        elif isinstance(action, MediaAction):
            what = MEDIA_WORDS[type(action)]
            gen = action.generate
            lines.append(f"{what}: " + (
                f"{gen.shot or '-'}/{gen.framing or '-'} {gen.prompt[:TEXT_CHARS]}" if gen
                else f"из медиатеки {getattr(action, 'media_id', '')}"))
    return lines or ["(молчит)"]


async def dry_turns(deps: Deps, chats: Sequence[int], questions: Sequence[str]) -> list[DryResult]:
    """Each question in each chat on its own, from the chat as it is now."""
    service = ReplyService(deps)
    results = []
    for chat_id in chats:
        for question in questions:
            started = time.monotonic()
            decision = await service.dry_decide(chat_id, question)
            results.append(DryResult(
                chat_id=chat_id, question=question, plan=plan_lines(decision.plan),
                verdicts=[str(v.get("reason") or "ok") for v in decision.verdicts],
                blocked=decision.blocked, seconds=round(time.monotonic() - started, 1)))
    return results


def table(results: Sequence[DryResult]) -> str:
    """«просьба → план → время», one block per request."""
    blocks = []
    for r in results:
        verdict = "ЗАБЛОКИРОВАНО" if r.blocked else " → ".join(r.verdicts) or "без проверки"
        blocks.append("\n".join([f"[чат {r.chat_id}] {r.question}",
                                 *(f"    {line}" for line in r.plan),
                                 f"    охранник: {verdict}", f"    время: {r.seconds} с"]))
    return "\n\n".join(blocks)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m sim.tools.dry_turns")
    parser.add_argument("--chat", type=int, action="append", required=True)
    parser.add_argument("--set", default="default", choices=sorted(QUESTION_SETS))
    parser.add_argument("--question", action="append", default=[],
                        help="instead of the set; repeat for several")
    parser.add_argument("--json", action="store_true", help="results as JSON lines")
    return parser.parse_args(argv)


async def main(argv: Sequence[str] | None = None) -> None:  # pragma: no cover - real wiring
    from sim.config import get_settings
    from sim.wiring import wire

    args = parse_args(argv)
    questions = args.question or QUESTION_SETS[args.set]
    wired = wire(get_settings(), pool_size=2)
    try:
        async with rolled_back(wired.engine) as sessions:
            deps = replace(wired.deps, sessions=sessions, tasks=NoTasks())
            results = await dry_turns(deps, args.chat, questions)
    finally:
        await wired.aclose()
    if args.json:
        print("\n".join(json.dumps(r.__dict__, ensure_ascii=False) for r in results))
    else:
        print(table(results))


if __name__ == "__main__":  # pragma: no cover
    asyncio.run(main())
