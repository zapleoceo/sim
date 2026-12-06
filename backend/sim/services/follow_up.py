"""Her next touch in a chat, against the database (docs/follow-up.md; rules and limits:
sim/domain/follow_up.py).

- `apply_next` — the reply turn's commit: her decision (`plan.next`) replaces the previous one;
  her pending planned message in this chat is cancelled and a «write» decision becomes a new
  one (`planned_contact`, source `persona`), which the minute tick turns into a turn of its own
  (docs/initiative.md). A plan without `next` keeps the previous decision.
- `unanswered_touches` — her first messages in a row since his last message (touches that
  sent something; a silent look is not one).
- `lead_block` — what the reply model sees about leading this client: his registration link
  (or that it is not ready), her messengers, the current decision, the unanswered count.
- `plan_reviews` — the minute tick: a chat with the AI on and no decision yet gets a review
  touch soon, so every client has a plan.

The dashboard reads the decision with `sim.domain.follow_up.follow_up_view`."""
from __future__ import annotations

import secrets
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime

from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from sim.db.models import (
    Channel,
    Chat,
    ChatEvent,
    Client,
    Message,
    Persona,
    PlannedContact,
    ReplyRun,
)
from sim.domain.enums import (
    ChannelStatus,
    ContactKind,
    ContactSource,
    ContactStatus,
    Direction,
    EventKind,
    MessageStatus,
)
from sim.domain.follow_up import (
    BY_MANAGER,
    BY_SYSTEM,
    CANCELLED_WHY,
    MORNING_SPREAD_MIN,
    REVIEW_TOPIC,
    REVIEW_WHY,
    FollowUp,
    decide,
    due_time,
    follow_up_data,
    follow_up_of,
    own_link,
)
from sim.domain.initiative import KIND_KEY
from sim.domain.plan import NextSpec
from sim.services.context.facts import WEEKDAYS, human_gap, to_local, zone
from sim.services.initiative import OPEN_CONTACTS, PERSONA_ACTOR, finish_contact

REPLACED = "заменено новым планом"
REVIEW_BATCH = 5                        # chats given a first review per minute tick
REVIEW_SOON_H = (10 / 60, 2.0)          # the first review comes in 10 min – 2 h
LEAD_HEADING = "# Как ты ведёшь этого человека (видишь только ты)"
NO_LINK = ("ещё не готова — никакую ссылку не давай и не выдумывай; если пора, скажи, что "
           "пришлёшь чуть позже")
MESSENGER_NAMES = {"telegram_user": "Telegram", "whatsapp": "WhatsApp", "instagram": "Instagram"}

Pick = Callable[[float, float], float]


def _pick() -> Pick:
    return secrets.SystemRandom().uniform


async def her_pending(session: AsyncSession, chat_id: int) -> list[PlannedContact]:
    """Her own planned messages in this chat that have not started (locked)."""
    return list(await session.scalars(
        select(PlannedContact)
        .where(PlannedContact.chat_id == chat_id,
               PlannedContact.source == ContactSource.PERSONA,
               PlannedContact.kind == ContactKind.MESSAGE,
               PlannedContact.status == ContactStatus.PLANNED)
        .with_for_update()))


async def unanswered_touches(session: AsyncSession, chat_id: int) -> int:
    """How many times in a row she wrote first since his last message: her own touches (an
    `initiative` event) whose turn sent something. A touch where she looked and stayed silent
    (the first review, a stale occasion) is not one: on 2026-12-05 two silent reviews read as
    «писала первой 2 раза», and she let five leads go."""
    last_in = select(func.coalesce(func.max(ChatEvent.id), 0)).where(
        ChatEvent.chat_id == chat_id, ChatEvent.kind == EventKind.MESSAGE_IN).scalar_subquery()
    wrote = exists().where(ReplyRun.trigger_event_id == ChatEvent.id,
                           Message.reply_run_id == ReplyRun.id,
                           Message.direction == Direction.OUT,
                           Message.status != MessageStatus.FAILED)
    count = await session.scalar(
        select(func.count()).select_from(ChatEvent)
        .where(ChatEvent.chat_id == chat_id, ChatEvent.kind == EventKind.INITIATIVE,
               ChatEvent.id > last_in,
               ChatEvent.data[KIND_KEY].astext == ContactKind.MESSAGE.value, wrote))
    return int(count or 0)


async def _store(session: AsyncSession, chat: Chat, follow: FollowUp, now: datetime) -> FollowUp:
    """Cancel her pending message, plan the new one when she writes, keep the decision."""
    for contact in await her_pending(session, chat.id):
        finish_contact(contact, ContactStatus.CANCELLED, REPLACED, now)
    if follow.write and follow.due_at is not None:
        contact = PlannedContact(
            chat_id=chat.id, kind=ContactKind.MESSAGE, source=ContactSource.PERSONA,
            topic=follow.topic, due_at=follow.due_at.astimezone(UTC), created_by=PERSONA_ACTOR,
            status=ContactStatus.PLANNED, result="")
        session.add(contact)
        await session.flush()
        follow = replace(follow, contact_id=contact.id)
    chat.follow_up = follow_up_data(follow)
    return follow


async def apply_next(session: AsyncSession, chat: Chat, spec: NextSpec, *, persona_tz: str,
                     now: datetime, pick: Pick | None = None) -> FollowUp:
    """Her decision of this turn becomes the chat's (the caller commits)."""
    unanswered = await unanswered_touches(session, chat.id)
    due = None
    if spec.write:
        due = due_time(now, spec.in_hours, zone(persona_tz),
                       (pick or _pick())(0.0, MORNING_SPREAD_MIN))
    follow = decide(write=spec.write, why=spec.why, topic=spec.topic, due_at=due, now=now,
                    unanswered=unanswered)
    return await _store(session, chat, follow, now)


async def plan_reviews(session: AsyncSession, now: datetime, pick: Pick | None = None) -> int:
    """A first review for chats nobody planned yet (the AI on everywhere, the messenger
    connected, something was said, nothing planned): she looks at the chat soon and decides."""
    choose = pick or _pick()
    open_contact = exists().where(PlannedContact.chat_id == Chat.id,
                                  PlannedContact.status.in_(OPEN_CONTACTS))
    rows = (await session.execute(
        select(Chat, Persona.timezone)
        .join(Client, Client.id == Chat.client_id)
        .join(Persona, Persona.id == Chat.persona_id)
        .join(Channel, Channel.id == Chat.channel_id)
        .where(~Chat.follow_up.has_key("write"), Chat.ai_enabled, Client.ai_enabled,
               Persona.ai_enabled, Persona.is_active, ~Chat.needs_operator,
               Chat.last_message_at.is_not(None), Channel.status == ChannelStatus.CONNECTED,
               ~open_contact)
        .order_by(Chat.last_message_at.desc())
        .limit(REVIEW_BATCH)
        .with_for_update(of=Chat, skip_locked=True))).all()
    for chat, tz in rows:
        due = due_time(now, choose(*REVIEW_SOON_H), zone(tz), choose(0.0, MORNING_SPREAD_MIN),
                       min_hours=0.0)
        await _store(session, chat, FollowUp(write=True, why=REVIEW_WHY, topic=REVIEW_TOPIC,
                                             due_at=due, decided_at=now, by=BY_SYSTEM), now)
    return len(rows)


NOT_WRITING = ("пока не пишешь ему первым, если он замолчит (это только про первое "
               "сообщение; на его новое сообщение отвечай заново)")


def plan_line(follow: FollowUp | None, now: datetime, tz: str) -> str:
    """Her current decision in words, for her own context; no gendered words (the persona may
    be a man, docs/context.md «Род персонажа»)."""
    if follow is None:
        return "ещё не решено, когда ты напишешь ему по своей инициативе"
    if not follow.write:
        # Not her past reason: «настаивает на кадре, пока не сменит тему» kept СимДима refusing
        # a photo he asked for again (2026-12-06). The reason is for the team (the dashboard).
        return NOT_WRITING
    if follow.due_at is None:
        return f"твоё намерение — написать ему: «{follow.topic}»"
    local = to_local(follow.due_at, tz)
    when = (f"{WEEKDAYS[local.weekday()]} {local:%d.%m} в {local:%H:%M}"
            f" ({'через ' + human_gap(follow.due_at - now) if follow.due_at > now else 'сейчас'})")
    why = f" — {follow.why}" if follow.why else ""
    return f"напишешь ему по своей инициативе {when}: «{follow.topic}»{why}"


async def lead_block(session: AsyncSession, chat: Chat, client: Client, persona: Persona,
                     now: datetime) -> str:
    """«Как ты ведёшь этого человека»: the link, her messengers, the plan, the silence."""
    link = (client.registration_link or "").strip()
    lines = [f"- Его личная ссылка регистрации: {link or NO_LINK}."]
    channels = (await session.scalars(
        select(Channel).where(Channel.persona_id == persona.id,
                              Channel.status == ChannelStatus.CONNECTED)
        .order_by(Channel.id))).all()
    own = [f"{MESSENGER_NAMES.get(str(c.kind), str(c.kind))} — {address}" for c in channels
           if (address := own_link(str(c.kind), c.account_id, c.account_label))]
    if own:
        lines.append("- Твои мессенджеры (если ему удобнее в другом): " + "; ".join(own) + ".")
    lines.append(f"- Твой план: {plan_line(follow_up_of(chat.follow_up), now, persona.timezone)}.")
    unanswered = await unanswered_touches(session, chat.id)
    if unanswered:
        lines.append(f"- Твоих сообщений ему по своей инициативе подряд без ответа: {unanswered}.")
    return "\n".join([LEAD_HEADING, *lines])



async def contact_cancelled(session: AsyncSession, contact: PlannedContact,
                            now: datetime) -> None:
    """The team cancelled her planned message: the chat's decision says so (she decides again
    in her next turn)."""
    chat = await session.get(Chat, contact.chat_id)
    follow = follow_up_of(chat.follow_up) if chat is not None else None
    if chat is not None and follow is not None and follow.contact_id == contact.id:
        chat.follow_up = follow_up_data(FollowUp(write=False, why=CANCELLED_WHY,
                                                 decided_at=now, by=BY_MANAGER))
