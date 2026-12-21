"""One persona turn (docs/reply.md): task `agent.reply_chat` -> `ReplyService.run(chat_id)`.

1. Start (transaction, chat row locked): skip when AI is off anywhere, the chat waits for an
   operator or nothing is unanswered; wait for a burst of messages (`persona.reply_delay_s`)
   and for attachments still being understood (up to 90 s) by re-queueing the reply; otherwise
   create `reply_run` with the context snapshot. WHEN a turn starts at all is decided before
   it: by her phone check (docs/attention.md), or at once with «Всегда сразу». The chat is
   marked read up to the newest client message and the client sees «печатает» while the
   model thinks. A day without a plan
   asks the daily planner for one (task `agent.plan_day`).
2. Decide (no transaction): the reply model returns a JSON plan (one repair retry when the
   JSON or the media choice is invalid). A plan with `recall` and no messages («а помнишь…?»)
   makes code look the days up (sim/services/memory/recall.py) and ask the model again with a
   «Из памяти» block — once per turn. The guard checks the plan; on a block the model tries
   once more with the reason; a second block -> run blocked, chat needs an operator.
3. Prepare (no transaction): slow per-action work (TTS, cutting a video to a circle), each
   announced by its Telegram status («записывает голосовое», «записывает кружок»...).
4. Commit (transaction, chat row locked): if a newer client message arrived meanwhile the plan
   is dropped (run skipped) and the reply is re-queued; else pending messages / generations
   are written in plan order, `canon` facts about herself go to `persona_canon`, the plan's
   `remember` facts go to today's «заметки дня» (`chat.day_notes`, seen by the next turn at
   once; the passport is updated at night, docs/memory.md), and after commit the messages are
   queued for sending and the generations for running, and the plan's `call` becomes her
   planned call (docs/initiative.md) — best effort: a failing defer is only
   logged and never turns the sent run into a failed one; the reaper (sim/services/reaper.py)
   queues such rows again. A turn that queues nothing (silence, block, failure, dropped plan)
   cancels the status."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from sim.call_scope import call_scope
from sim.db.models import Chat, Client, Persona, ReplyRun
from sim.db.session import transaction
from sim.domain.agent_prompts import NOTE_ASKED_MARK, PHOTO_ASKED_MARK, VIDEO_ASKED_MARK
from sim.domain.agents import AgentKey, agent_config
from sim.domain.ai_gate import AiBlock, ai_block
from sim.domain.enums import EventKind, LlmPurpose, RunStatus
from sim.domain.grammar import gendered
from sim.domain.memory import with_notes
from sim.domain.plan import (
    GenerateSpec,
    MediaAction,
    PhotoAction,
    ReplyPlan,
    TextAction,
    VideoAction,
    VideoNoteAction,
    reply_plan_schema,
)
from sim.domain.presence import THINKING
from sim.events import append_event
from sim.ports import ChatMessage, ChatPart, PortError
from sim.services.actions import ActionContext, ApplyResult, handler_for
from sim.services.agent_runner import AgentRunner
from sim.services.capabilities import Capabilities
from sim.services.context.builder import ContextBuilder, ReplyContext, speakers_of
from sim.services.context.facts import to_local
from sim.services.context.instructions import REPLY_TURN
from sim.services.context.render import one_line
from sim.services.context.window import local_day
from sim.services.deps import Deps
from sim.services.follow_up import apply_next
from sim.services.guard import MEDIA_WORDS, Guard
from sim.services.initiative import plan_her_call
from sim.services.life.canon import add_canon
from sim.services.life.films import films_section, search_films
from sim.services.life.store import load_days
from sim.services.memory.life import (
    NOT_REMEMBER_MARK,
    LifeRecall,
    guard_evidence,
    recall_life,
    redact,
    use_factual_life,
)
from sim.services.memory.recall import Recollection, recollect
from sim.services.owner import is_owner_chat, reply_pause_s
from sim.services.plan_check import MEDIA_RULES, PlanError, validated_plan
from sim.services.presence import mark_read, show_busy, stop_busy
from sim.services.queue import after_commit
from sim.services.turn_state import Unanswered, newer_client_message, unanswered

log = logging.getLogger(__name__)

UNDERSTANDING_WAIT_S = 90.0     # longest wait for attachments before answering anyway
UNDERSTANDING_POLL_S = 5.0
DEBOUNCE_SLACK_S = 0.5
PLAN_ROUNDS = 2                 # first answer + one retry after a guard block
PLAN_SCHEMA = reply_plan_schema()

REPAIR_NOTE = ("Ответ не подошёл: {errors}. Верни исправленный JSON-план строго по схеме, "
               "без текста вокруг.")
BLOCKED_NOTE = ("Проверка не пропустила этот ответ: {reason}. Напиши другой ответ без этой "
                "ошибки, снова JSON-планом.")
ASKED_MEDIA_NOTE = ("он просил {what}, модель дважды отказала — {what} того, что вижу, "
                    "собрал код")
ASKED_PHOTO_CAPTION = "держи)"
# Twice a claim about his past with nothing in his memory on it (`NOT_REMEMBER_MARK`).
NOT_REMEMBER_LINE = "не помню точно, если честно"
NOT_REMEMBER_NOTE = "дважды утверждал о своём прошлом без памяти — ушло «не помню точно»"
# The return for a claim the memory does not hold (Главный, 2026-12-08): not «write another
# answer» — the same line from code each time sounds like a bot, and two returns made a 20 s turn.
UNCONFIRMED_NOTE = (
    "Проверка не пропустила ответ: о своём прошлом ты ⟨сказала|сказал⟩ то, чего нет в памяти. "
    "Ничего не утверждай о том, где ⟨была|был⟩, что ⟨делала|делал⟩, с кем и что "
    "⟨смотрела|смотрел⟩. Ответь своими словами, коротко, в своей манере: переспроси («ты про "
    "какое лето?», «это когда было?») или скажи, что не помнишь точно. Снова JSON-планом.")
LINE_HEAD = re.compile(r"^\[[^\]]*\]\s*[^:]{1,60}:\s*")     # «[06.12 23:17] Дима: »
# What the guard says he asks for (rule 6) → what code sends after a second refusal.
ASKED_MEDIA: dict[str, type[MediaAction]] = {
    PHOTO_ASKED_MARK: PhotoAction,
    VIDEO_ASKED_MARK: VideoAction,
    NOTE_ASKED_MARK: VideoNoteAction,
}
MEDIA_TYPES = {PhotoAction: "photo", VideoAction: "video", VideoNoteAction: "video_note"}


def asked_kind(reason: str) -> type[MediaAction] | None:
    return next((kind for mark, kind in ASKED_MEDIA.items() if reason.startswith(mark)), None)


def can_make(kind: type[MediaAction], caps: Capabilities) -> bool:
    """She may send a new one of this kind now (the same switches as the plan check)."""
    rule = MEDIA_RULES[kind]
    return (rule.allowed(caps) and rule.generate(caps)
            and not (kind is VideoNoteAction and caps.camera_block))


def asked_media_plan(asked: str, kind: type[MediaAction],
                     caps: Capabilities) -> ReplyPlan | None:
    """The guard found twice that he asks for a photo, a video or a video note and the answer
    had none (the owner, 2026-12-06: «СимДима всё равно не шлёт фото»): a new one of what she
    sees, with a short line, instead of a third refusal (docs/reply.md, «Просьба прислать
    фото»). A video or a video note she can not make now falls back to a photo; None when not
    even a photo can be made."""
    chosen = next((k for k in (kind, PhotoAction) if can_make(k, caps)), None)
    if chosen is None:
        return None
    request = one_line(LINE_HEAD.sub("", asked))[:300]
    prompt = (f"то, что он просит показать ({request}), — то, что сейчас перед тобой"
              if request else "то, что сейчас перед тобой")
    media = chosen.model_validate({"type": MEDIA_TYPES[chosen], "generate": GenerateSpec(
        prompt=prompt, caption="то, что вижу", shot="view")})
    return ReplyPlan(messages=[media, TextAction(type="text", text=ASKED_PHOTO_CAPTION)])


RECALLED_NOTE = ("recall: ты уже ⟨вспоминала|вспоминал⟩ в этом ходе — ответь собеседнику "
                 "сообщениями по тому, что ⟨вспомнила|вспомнил⟩")


@dataclass(frozen=True)
class TurnResult:
    """What the turn did. `status` None = no run was created (skipped or re-queued)."""

    status: RunStatus | None
    run_id: int | None = None
    reason: str = ""
    requeue_s: float | None = None
    outgoing: int = 0               # messages + generations queued by a sent turn


# A dry turn (`dry_decide`): his question stands for a new message that is not in the chat.
DRY_LINE = "[новое сообщение] {line}"
DRY_MESSAGE_ID = -1


@dataclass
class _Turn:
    run_id: int
    chat_id: int
    persona: Persona
    ctx: ReplyContext
    last_in_message_id: int | None = None
    trigger_event_id: int | None = None
    plan_today: date | None = None          # today has no plan: ask the planner for it
    recall: Recollection | None = None      # what she looked up this turn (once)
    life: LifeRecall | None = None          # what his memory gave this turn (Vera asked)
    owner: bool = False                     # the owner's own chat (sim/services/owner.py)


@dataclass
class _Decision:
    plan: ReplyPlan
    verdicts: list[dict[str, Any]] = field(default_factory=list)
    attempts: int = 0
    blocked: bool = False


def needs_guard(plan: ReplyPlan, turn: _Turn, owner_guard: bool = False) -> bool:
    """The guard checks every answer except when nothing of his waits (she writes first) and in
    the owner's own chat unless `SIM_OWNER_GUARD` (the owner, 2026-12-12: «в чате со мной
    выключи проверку», sim/services/owner.py)."""
    if turn.owner and not owner_guard:
        return False
    return bool(plan.messages) or turn.last_in_message_id is not None


def _message(role: str, text: str) -> ChatMessage:
    return ChatMessage(role=role, parts=[ChatPart(text=text)])


def turn_scope_name(chat_id: int, last_in_message_id: int | None,
                    trigger_event_id: int | None = None) -> str:
    """The idempotency scope of one turn: the chat and the newest client message it answers;
    a turn with no client message (a missed call, she writes first) — the event it answers,
    so two such turns never share the Broker's cached calls."""
    if last_in_message_id is None and trigger_event_id is not None:
        return f"reply-{chat_id}-event-{trigger_event_id}"
    return f"reply-{chat_id}-{last_in_message_id or 0}"


class ReplyService:
    def __init__(self, deps: Deps) -> None:
        self.deps = deps
        self.builder = ContextBuilder(deps.clock, deps.settings)
        self.guard = Guard(deps.llm, deps.sessions)
        self.runner = AgentRunner(deps.llm, deps.sessions)

    async def run(self, chat_id: int) -> TurnResult:
        started = await self._start(chat_id)
        if isinstance(started, TurnResult):
            if started.requeue_s is not None:
                await self.deps.tasks.reply(chat_id, started.requeue_s)
            return started
        turn = started
        if turn.plan_today is not None:
            # This turn uses the routine; the next ones get the planned day.
            await self.deps.tasks.plan_day(turn.persona.id, turn.plan_today.isoformat())
        # The persona "reads" the chat and starts typing while the model thinks.
        await mark_read(self.deps.tasks, turn.last_in_message_id)
        await show_busy(self.deps.tasks, turn.chat_id, THINKING)
        try:
            result = await self._handle(turn)
        except Exception:
            await stop_busy(self.deps.tasks, turn.chat_id)
            raise
        if not result.outgoing:
            # Silence, a block, a failure or a dropped plan: no message will end the status.
            await stop_busy(self.deps.tasks, turn.chat_id)
        return result

    async def _handle(self, turn: _Turn) -> TurnResult:
        try:
            # The model and guard calls of this turn are the same calls on a retry of the task,
            # whatever the newer clock in the prompt: the Broker re-attaches them by position
            # (docs/broker.md §2b). A newer client message is another turn, with new keys.
            with call_scope(turn_scope_name(turn.chat_id, turn.last_in_message_id,
                                            turn.trigger_event_id),
                            sequential=True):
                decision = await self._decide(turn)
            if decision.blocked:
                await self._block(turn, decision)
                return TurnResult(RunStatus.BLOCKED, turn.run_id, "guard blocked twice")
            prepared = await self._prepare(turn, decision.plan)
            return await self._commit(turn, decision, prepared)
        except PlanError as exc:
            await self._fail(turn, f"план не прошёл проверку: {exc}")
            return TurnResult(RunStatus.FAILED, turn.run_id, str(exc))
        except PortError as exc:
            await self._fail(turn, str(exc) or type(exc).__name__)
            if exc.retryable:
                raise
            return TurnResult(RunStatus.FAILED, turn.run_id, str(exc))
        except Exception as exc:
            await self._fail(turn, f"внутренняя ошибка: {exc!r}")
            raise

    # --- 1. start -------------------------------------------------------------------------

    async def _start(self, chat_id: int) -> _Turn | TurnResult:
        async with transaction(self.deps.sessions) as session:
            chat = await session.get(Chat, chat_id, with_for_update=True)
            if chat is None:
                return TurnResult(None, reason="chat not found")
            persona = await session.get(Persona, chat.persona_id)
            client = await session.get(Client, chat.client_id)
            blocked = ai_block(persona, client, chat)
            if blocked == AiBlock.NEEDS_OPERATOR:
                return TurnResult(None, reason="waiting for an operator")
            if blocked is not None or persona is None:
                return TurnResult(None, reason="AI is off")
            waiting = await unanswered(session, chat_id)
            if waiting is None:
                return TurnResult(None, reason="nothing to answer")
            now = self.deps.clock.now()
            owner = await is_owner_chat(session, self.deps.settings, chat)
            wait_left = self._burst_left(persona, waiting, now, owner)
            if wait_left > DEBOUNCE_SLACK_S:
                return TurnResult(None, reason="client is still typing", requeue_s=wait_left)
            understanding_s = None
            if waiting.pending_since is not None:
                understanding_s = (now - waiting.pending_since).total_seconds()
            if understanding_s is not None and understanding_s < UNDERSTANDING_WAIT_S:
                return TurnResult(None, reason="attachments are being understood",
                                  requeue_s=UNDERSTANDING_POLL_S)
            run = ReplyRun(chat_id=chat_id, status=RunStatus.RUNNING,
                           trigger_event_id=waiting.last_in_event_id, attempts=0)
            session.add(run)
            if not agent_config(persona, AgentKey.REPLY).model:
                run.status = RunStatus.FAILED
                run.error = "не выбрана модель ответов"
                run.finished_at = now
                await session.flush()
                return TurnResult(RunStatus.FAILED, run.id, run.error)
            ctx = await self.builder.for_reply(session, chat_id)
            run.context = ctx.snapshot
            await session.flush()
            return _Turn(run_id=run.id, chat_id=chat_id, persona=persona, ctx=ctx,
                         last_in_message_id=waiting.last_in_message_id,
                         trigger_event_id=waiting.last_in_event_id,
                         plan_today=await self._unplanned_today(session, persona, now),
                         owner=owner)

    @staticmethod
    def _burst_left(persona: Persona, waiting: Unanswered, now: datetime,
                    owner: bool = False) -> float:
        """Seconds until the client has finished a burst of messages (`reply_delay_s` after
        the newest one; the owner's own chat — `reply_pause_s`). Nothing to wait for when no
        client message waits (a missed call, a talk, a planned message: docs/initiative.md)."""
        if waiting.last_in_message_id is None:
            return 0.0
        burst_until = waiting.last_in_at + timedelta(seconds=reply_pause_s(persona, owner))
        return (burst_until - now).total_seconds()

    @staticmethod
    async def _unplanned_today(session: AsyncSession, persona: Persona,
                               now: datetime) -> date | None:
        """Today's local date when the planner is on and today has no plan yet."""
        if not agent_config(persona, AgentKey.LIFE).model:
            return None
        today = to_local(now, persona.timezone).date()
        rows = await load_days(session, persona.id, today, today)
        return None if rows.get(today) is not None else today

    # --- 2. decide ------------------------------------------------------------------------

    async def dry_decide(self, chat_id: int, question: str) -> _Decision:
        """One turn on `question` as his new message, for `sim.tools.dry_turns` (docs/reply.md,
        «Вхолостую»): the real context of the chat and the same plan, recall and guard path as
        `run`, without sending, presence or a new message in the chat. Its rows (a reply_run, the
        llm_call journal) are written — the caller gives `Deps` whose sessions roll back."""
        async with transaction(self.deps.sessions) as session:
            chat = await session.get(Chat, chat_id)
            if chat is None:
                raise ValueError(f"no chat {chat_id}")
            persona = await session.get(Persona, chat.persona_id)
            client = await session.get(Client, chat.client_id)
            ctx = await self.builder.for_reply(session, chat_id)
            # The same owner check as `run` (Dot #8689): his preview follows his real path.
            owner = await is_owner_chat(session, self.deps.settings, chat)
            run = ReplyRun(chat_id=chat_id, context=ctx.snapshot)
            session.add(run)
            await session.flush()
        assert persona is not None
        line = f"{(client.name if client else '') or 'Он'}: {question}"
        user = ctx.messages[-1].parts[0].text or ""
        user = (user.removesuffix(REPLY_TURN) + f"{DRY_LINE.format(line=line)}\n\n{REPLY_TURN}"
                if user.endswith(REPLY_TURN) else f"{user}\n\n{DRY_LINE.format(line=line)}")
        ctx = replace(ctx, messages=[*ctx.messages[:-1], _message("user", user)],
                      client_lines=[*ctx.client_lines, line])
        turn = _Turn(run_id=run.id, chat_id=chat_id, persona=persona, ctx=ctx,
                     last_in_message_id=DRY_MESSAGE_ID, owner=owner)
        return await self._decide(turn)

    async def _decide(self, turn: _Turn) -> _Decision:
        messages = list(turn.ctx.messages)
        if evidence := await self._owner_context(turn):
            messages.append(_message("user", evidence))
        decision: _Decision | None = None
        for attempt in range(1, PLAN_ROUNDS + 1):
            plan, raw = await self._plan(turn, messages)
            if plan.wants_recall and turn.recall is None:
                messages = [*messages, _message("assistant", raw),
                            _message("user", await self._recall(turn, plan))]
                await show_busy(self.deps.tasks, turn.chat_id, THINKING)
                plan, raw = await self._plan(turn, messages)
            if decision is None:
                decision = _Decision(plan=plan)
            decision.plan, decision.attempts = plan, attempt
            if not needs_guard(plan, turn, self.deps.settings.owner_guard):
                return decision
            verdict = await self.guard.check(
                persona=turn.persona, facts=turn.ctx.facts, client_lines=turn.ctx.client_lines,
                plan=plan, chat_id=turn.chat_id, reply_run_id=turn.run_id,
                memory=guard_evidence(turn.ctx.self_known, turn.life),
            )
            decision.verdicts.append({**verdict.model_dump(), "attempt": attempt})
            if verdict.ok:
                return decision
            messages = [*messages, _message("assistant", raw),
                        _message("user", return_note(verdict.reason, turn.persona.gender))]
        assert decision is not None
        reason = str(decision.verdicts[-1].get("reason", "")) if decision.verdicts else ""
        kind = asked_kind(reason)
        asked = turn.ctx.client_lines[-1] if turn.ctx.client_lines else ""
        fallback = asked_media_plan(asked, kind, turn.ctx.capabilities) if kind else None
        if fallback is not None:
            # He asks for a photo / video / video note and the model refused twice: it goes.
            decision.plan = fallback
            what = MEDIA_WORDS[type(fallback.messages[0])]
            decision.verdicts.append({"ok": True, "reason": ASKED_MEDIA_NOTE.format(what=what),
                                      "attempt": 0})
            return decision
        if reason.startswith(NOT_REMEMBER_MARK):
            # A claim about his past that his memory does not hold, twice: one honest line goes
            # instead of a held answer (Главный, 2026-12-08).
            decision.plan = ReplyPlan(messages=[TextAction(type="text", text=NOT_REMEMBER_LINE)])
            decision.verdicts.append({"ok": True, "reason": NOT_REMEMBER_NOTE, "attempt": 0})
            return decision
        if not decision.plan.messages:
            return decision         # silent twice (rule 4, SILENT_MARK): nothing to hold back
        decision.blocked = True
        return decision

    async def _plan(self, turn: _Turn, messages: list[ChatMessage]) -> tuple[ReplyPlan, str]:
        raw = await self._call_model(turn, messages)
        try:
            return self._validate(turn, raw), raw
        except PlanError as exc:
            log.info("chat %s run %s: invalid plan, repairing: %s", turn.chat_id, turn.run_id,
                     exc)
            repair = [*messages, _message("assistant", raw),
                      _message("user", REPAIR_NOTE.format(errors="; ".join(exc.errors)))]
            raw = await self._call_model(turn, repair)
            return self._validate(turn, raw), raw

    def _validate(self, turn: _Turn, raw: str) -> ReplyPlan:
        plan = validated_plan(raw, catalog=turn.ctx.catalog, caps=turn.ctx.capabilities,
                              stickers=turn.ctx.stickers)
        if plan.wants_recall and turn.recall is not None:
            raise PlanError([gendered(RECALLED_NOTE, turn.persona.gender)])
        return plan

    async def _owner_context(self, turn: _Turn) -> str:
        """Ground the first draft. Keep the model's targeted recall available."""
        settings = self.deps.settings
        if (turn.ctx.self_known is None or not turn.ctx.client_lines
                or turn.last_in_message_id in (None, DRY_MESSAGE_ID)
                or self.deps.life_memory is None or not settings.vera_think
                or not use_factual_life(settings, turn.persona.id)):
            return ""
        # Re-check the actual delivery peer before crossing the memory boundary.
        async with transaction(self.deps.sessions) as session:
            chat = await session.get(Chat, turn.chat_id)
            if chat is None:
                return ""
            _, own = await self.builder.vera_scope(session, turn.persona.id, chat)
        if not own:
            return ""
        topic = redact(" ".join(turn.ctx.client_lines[-2:]))[-200:].strip()
        life = await recall_life(self.deps.life_memory, settings, turn.persona.id,
                                 topic, turn.persona.gender)
        if not life.request:
            return ""
        # The topic contains actual chat lines. Keep them out of run metadata.
        turn.life = replace(life, request={**life.request, "query": "текущий диалог"})
        return life.text

    async def _recall(self, turn: _Turn, plan: ReplyPlan) -> str:
        """«А помнишь…?»: the days she looks up, as the «Из памяти» block. A Vera persona also
        gets its own messages about the topic (docs/memory.md, «Память Веры»)."""
        assert plan.recall is not None
        persona = turn.persona
        async with transaction(self.deps.sessions) as session:
            current = await session.get(Chat, turn.chat_id)
            real, own = (await self.builder.vera_scope(session, persona.id, current)
                         if current is not None else (False, False))
        # Vera and the facts taken from her only in the owner's own chat (Dot #8341).
        life = (await recall_life(self.deps.life_memory, self.deps.settings, persona.id,
                                  plan.recall.query, persona.gender)
                if own else LifeRecall())
        async with transaction(self.deps.sessions) as session:
            chat = await session.get(Chat, turn.chat_id)
            client = await session.get(Client, chat.client_id) if chat is not None else None
            if client is None:
                raise PlanError(["чат пропал"])
            films = (films_section(await search_films(session, persona.id, plan.recall.query),
                                   persona.gender) if own or not real else "")
            found = await recollect(session, turn.chat_id, plan.recall,
                                    speakers_of(persona, client), self.deps.clock.now(),
                                    gender=persona.gender,
                                    life="\n\n".join(t for t in (life.text, films) if t))
        turn.life = life if life.request else None
        turn.recall = (replace(found, request={**found.request, "life": life.request})
                       if life.request else found)
        return turn.recall.text

    async def _call_model(self, turn: _Turn, messages: list[ChatMessage]) -> str:
        note: dict[str, Any] = {"json_schema": "ReplyPlan"}
        if turn.recall is not None:
            note["recall"] = turn.recall.request        # the second call, after «Из памяти»
        elif turn.life is not None:
            note["recall"] = {"life": turn.life.request}
        return await self.runner.ask(
            agent_config(turn.persona, AgentKey.REPLY), messages, purpose=LlmPurpose.REPLY,
            label="reply", schema=PLAN_SCHEMA, chat_id=turn.chat_id, reply_run_id=turn.run_id,
            note=note)

    # --- 3. prepare -----------------------------------------------------------------------

    def _action_context(self, turn: _Turn) -> ActionContext:
        return ActionContext(deps=self.deps, persona=turn.persona, chat_id=turn.chat_id,
                             reply_run_id=turn.run_id, writing=turn.ctx.writing)

    async def _prepare(self, turn: _Turn, plan: ReplyPlan) -> list[Any]:
        actx = self._action_context(turn)
        prepared = []
        for action in plan.messages:
            handler = handler_for(action)
            busy = handler.busy(action)
            if busy is not None:            # «записывает голосовое» before TTS, etc.
                await show_busy(self.deps.tasks, turn.chat_id, busy)
            prepared.append(await handler.prepare(action, actx))
        return prepared

    # --- 4. commit ------------------------------------------------------------------------

    async def _commit(self, turn: _Turn, decision: _Decision, prepared: list[Any]) -> TurnResult:
        result = ApplyResult()
        requeue = False
        async with transaction(self.deps.sessions) as session:
            chat = await session.get(Chat, turn.chat_id, with_for_update=True)
            run = await session.get(ReplyRun, turn.run_id)
            if chat is None or run is None:
                return TurnResult(None, turn.run_id, "chat or run disappeared")
            persona = await session.get(Persona, chat.persona_id)
            client = await session.get(Client, chat.client_id)
            self._record(run, decision, turn.recall)
            skip_reason = ""
            if await newer_client_message(session, chat.id, run.trigger_event_id or 0):
                skip_reason, requeue = "пришло новое сообщение, ответ пересобран", True
            elif ai_block(persona, client, chat) is not None:
                skip_reason = "ИИ выключили, пока готовился ответ"
            if skip_reason:
                run.status = RunStatus.SKIPPED
                run.error = skip_reason
                run.finished_at = self.deps.clock.now()
            else:
                await self._apply(session, chat, turn, decision, prepared, result, run)
        if requeue and persona is not None:
            await self.deps.tasks.reply(turn.chat_id, reply_pause_s(persona, turn.owner))
            return TurnResult(RunStatus.SKIPPED, turn.run_id, "newer client message")
        if run.status == RunStatus.SKIPPED:
            return TurnResult(RunStatus.SKIPPED, turn.run_id, run.error or "")
        await self._queue_committed(turn, result)
        return TurnResult(RunStatus.SENT, turn.run_id,
                          outgoing=len(result.message_ids) + len(result.generation_ids))

    async def _queue_committed(self, turn: _Turn, result: ApplyResult) -> None:
        """Best effort after the commit: the run is SENT and its rows are stored, so a failing
        defer is only logged — it must never turn a sent run into a failed one. A pending
        message or a queued generation left without a job is queued again by the reaper
        (sim/services/reaper.py); a missed memory refresh comes with the next turn."""
        tasks = self.deps.tasks
        where = f"chat {turn.chat_id} run {turn.run_id}"
        for message_id in result.message_ids:
            await after_commit(f"{where}: send {message_id}",
                               tasks.send(message_id, turn.chat_id))
        for generation_id in result.generation_ids:
            await after_commit(f"{where}: generation {generation_id}",
                               tasks.generate(generation_id))
        if turn.ctx.needs_compression:
            await after_commit(f"{where}: memory", tasks.refresh_memory(turn.chat_id))

    async def _apply(self, session: AsyncSession, chat: Chat, turn: _Turn,
                     decision: _Decision, prepared: list[Any], result: ApplyResult,
                     run: ReplyRun) -> None:
        actx = self._action_context(turn)
        for action, ready in zip(decision.plan.messages, prepared, strict=True):
            await handler_for(action).apply(session, action, ready, actx, result)
        now = self.deps.clock.now()
        if decision.plan.canon:
            life = (turn.recall.request.get("life") or {}) if turn.recall is not None else {}
            await add_canon(session, persona_id=turn.persona.id, facts=decision.plan.canon,
                            chat_id=turn.chat_id, event_id=run.trigger_event_id,
                            vera_shown=frozenset(life.get("events", [])))
        if decision.plan.remember:
            # «Заметки дня»: seen by the next turn at once, read by the night summary.
            chat.day_notes = with_notes(chat.day_notes, local_day(now, turn.persona.timezone),
                                        [fact.fact for fact in decision.plan.remember])
        if decision.plan.call is not None and turn.ctx.capabilities.call_out:
            # She dials within a minute (docs/initiative.md): the minute tick places the call.
            await plan_her_call(session, turn.chat_id, decision.plan.call.topic, now,
                                in_minutes=decision.plan.call.in_minutes)
        if decision.plan.next is not None:
            # Her next touch (docs/follow-up.md): replaces the previous decision.
            await apply_next(session, chat, decision.plan.next, persona_tz=turn.persona.timezone,
                             now=now)
        await self._journal_blocks(session, turn, decision)
        run.status = RunStatus.SENT
        run.error = "; ".join(result.notes) or None
        run.finished_at = now

    @staticmethod
    def _record(run: ReplyRun, decision: _Decision, recall: Recollection | None) -> None:
        run.plan = decision.plan.model_dump(mode="json")
        run.guard_verdicts = list(decision.verdicts)
        run.attempts = decision.attempts
        if recall is not None:
            run.context = {**(run.context or {}), "recall": recall.request,
                           "recall_text": recall.text}

    async def _journal_blocks(self, session: AsyncSession, turn: _Turn,
                              decision: _Decision) -> None:
        for verdict in decision.verdicts:
            if not verdict.get("ok"):
                await append_event(
                    session, chat_id=turn.chat_id, kind=EventKind.GUARD_BLOCKED,
                    actor="guard", reply_run_id=turn.run_id,
                    data={"reason": verdict.get("reason", ""), "attempt": verdict["attempt"]},
                )

    async def _block(self, turn: _Turn, decision: _Decision) -> None:
        async with transaction(self.deps.sessions) as session:
            chat = await session.get(Chat, turn.chat_id, with_for_update=True)
            run = await session.get(ReplyRun, turn.run_id)
            if chat is None or run is None:
                return
            self._record(run, decision, turn.recall)
            last = decision.verdicts[-1] if decision.verdicts else {}
            reason = str(last.get("reason", ""))
            run.status = RunStatus.BLOCKED
            run.error = f"проверка не пропустила ответ дважды: {reason}"
            run.finished_at = self.deps.clock.now()
            chat.needs_operator = True
            await self._journal_blocks(session, turn, decision)
            await append_event(session, chat_id=chat.id, kind=EventKind.OPERATOR_NEEDED,
                               actor="guard", reply_run_id=run.id, data={"reason": reason})

    async def _fail(self, turn: _Turn, error: str) -> None:
        log.warning("chat %s run %s failed: %s", turn.chat_id, turn.run_id, error)
        async with transaction(self.deps.sessions) as session:
            run = await session.get(ReplyRun, turn.run_id)
            if run is None or run.status != RunStatus.RUNNING:
                return      # already finished (sent, skipped): an error after it changes nothing
            run.status = RunStatus.FAILED
            run.error = error[:2000]
            run.finished_at = self.deps.clock.now()


def return_note(reason: str, gender: str) -> str:
    """What the reply model reads after a block: a claim about his past the memory does not
    hold gets its own note (say it in your words, do not claim); everything else — the generic
    one."""
    if reason.startswith(NOT_REMEMBER_MARK):
        return gendered(UNCONFIRMED_NOTE, gender)
    return BLOCKED_NOTE.format(reason=reason)
