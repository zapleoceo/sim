"""The owner's own chat (sim/services/owner.py; Office `sim-dima-owner-instant-loyal-20261212`):
the inbox and the phone check answer him at once, the burst pause is short, the reply has his
rule instead of «Без отказов», and the guard does not check his answers. Any other chat is
unchanged. Fakes, synthetic data."""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from sim.clock import FixedClock
from sim.db.models import Persona
from sim.domain.attention import AttentionAction
from sim.domain.plan import ReplyPlan
from sim.domain.writing import DEFAULT_MODE
from sim.services.attention.check import CheckStatus, PhoneCheck
from sim.services.attention.schedule import request_check
from sim.services.deps import Deps
from sim.services.inbox import Inbox
from sim.services.owner import OWNER_PAUSE_S, OWNER_RULE, reply_pause_s
from sim.services.reply import ReplyService, needs_guard
from sim.services.writing import NO_REFUSALS, style_block
from tests.services.conftest import Fakes
from tests.services.factories import add_message, make_channel, make_chat, make_persona
from tests.services.test_inbox import PEER, inbound

OWNER_TG = PEER.external_id
PLAN = ReplyPlan.model_validate({"messages": [{"type": "text", "text": "привет"}]})


def owned(deps: Deps, persona: Persona, owner: str = OWNER_TG) -> Deps:
    return replace(deps, settings=deps.settings.model_copy(
        update={"vera_owners": {persona.id: owner}}))


async def test_his_message_is_answered_after_a_short_pause_without_a_phone_check(
        db: AsyncSession, deps: Deps, fakes: Fakes, clock: FixedClock) -> None:
    persona = await make_persona(db, reply_delay_s=10)
    channel = await make_channel(db, persona)

    await Inbox(owned(deps, persona)).ingest(inbound(channel.id, clock))

    [(_, _, delay)] = fakes.tasks.of("reply")
    assert delay == OWNER_PAUSE_S and fakes.tasks.of("phone_check") == []


async def test_anyone_else_still_waits_for_her_phone_check(
        db: AsyncSession, deps: Deps, fakes: Fakes, clock: FixedClock) -> None:
    persona = await make_persona(db, reply_delay_s=10)
    channel = await make_channel(db, persona)

    await Inbox(owned(deps, persona, owner="999")).ingest(inbound(channel.id, clock))

    assert fakes.tasks.of("reply") == [] and len(fakes.tasks.of("phone_check")) == 1


async def test_the_phone_check_answers_him_now_without_the_agent(
        db: AsyncSession, deps: Deps, fakes: Fakes, clock: FixedClock) -> None:
    persona = await make_persona(db)
    chat = await make_chat(db, persona, external_id=OWNER_TG)
    await add_message(db, chat, "ты где?", at=clock.now() - timedelta(seconds=30))
    assert await request_check(db, persona.id, clock.now(), clock.now())

    result = await PhoneCheck(owned(deps, persona)).run(persona.id)

    assert result.status == CheckStatus.DONE
    assert [d.action for d in result.decisions] == [AttentionAction.REPLY_NOW]
    assert fakes.tasks.of("reply") == [("reply", chat.id, 0)] and fakes.llm.calls == []


def test_the_burst_pause_is_short_only_for_him() -> None:
    persona = Persona(reply_delay_s=10)
    assert reply_pause_s(persona, owner=True) == OWNER_PAUSE_S
    assert reply_pause_s(persona, owner=False) == 10.0
    assert reply_pause_s(Persona(reply_delay_s=1), owner=True) == 1.0
    now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    waiting = SimpleNamespace(last_in_message_id=1, last_in_at=now)
    assert ReplyService._burst_left(persona, waiting, now, owner=True) == OWNER_PAUSE_S
    assert ReplyService._burst_left(persona, waiting, now) == 10.0


def test_his_rule_stands_for_no_refusals_in_the_style() -> None:
    his = style_block(DEFAULT_MODE, no_refusals=True, owner=True, gender="male")
    assert OWNER_RULE in his and NO_REFUSALS not in his
    others = style_block(DEFAULT_MODE, no_refusals=True, gender="male")
    assert OWNER_RULE not in others and NO_REFUSALS in others


def test_the_guard_is_off_only_in_his_chat() -> None:
    def turn(owner: bool, last_in: int | None = 7) -> Any:
        return SimpleNamespace(owner=owner, last_in_message_id=last_in)

    silent = ReplyPlan.model_validate({"messages": []})
    assert not needs_guard(PLAN, turn(owner=True))
    assert not needs_guard(silent, turn(owner=True))
    assert needs_guard(PLAN, turn(owner=False))
    assert needs_guard(silent, turn(owner=False))              # silence to his question
    assert not needs_guard(silent, turn(owner=False, last_in=None))   # she writes first
    assert needs_guard(PLAN, turn(owner=True), owner_guard=True)      # SIM_OWNER_GUARD=true


@pytest.mark.parametrize(("owner_tg", "owner_guard", "checked"), [
    (OWNER_TG, False, False), (OWNER_TG, True, True), ("999", False, True)],
    ids=["his-chat-guard-off", "his-chat-guard-on", "another-chat"])
async def test_the_preview_takes_the_same_guard_path_as_the_real_turn(
        db: AsyncSession, deps: Deps, owner_tg: str, owner_guard: bool, checked: bool,
        monkeypatch: pytest.MonkeyPatch) -> None:
    """Dot #8689: `dry_decide` (the preview, sim.tools.dry_turns) knew nothing of the owner, so
    his chat was checked there and not in the real turn."""
    persona = await make_persona(db)
    chat = await make_chat(db, persona, external_id=OWNER_TG)
    owned_deps = owned(deps, persona, owner=owner_tg)
    owned_deps = replace(owned_deps, settings=owned_deps.settings.model_copy(
        update={"owner_guard": owner_guard}))
    service = ReplyService(owned_deps)
    guarded: list[int] = []

    async def plan(turn: Any, messages: Any) -> tuple[ReplyPlan, str]:
        return PLAN, "{}"

    async def check(**kwargs: Any) -> Any:
        guarded.append(kwargs["chat_id"])
        return SimpleNamespace(ok=True, model_dump=lambda: {"ok": True, "reason": ""})

    monkeypatch.setattr(service, "_plan", plan)
    monkeypatch.setattr(service.guard, "check", check)

    decision = await service.dry_decide(chat.id, "ты где?")

    assert decision.plan == PLAN
    assert guarded == ([chat.id] if checked else [])
