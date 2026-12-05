"""Her next touch in a chat (docs/follow-up.md). Pure: the service (sim/services/follow_up.py)
brings the clock, the rows and the randomness.

After every turn she decides what comes next with this client: write first at a time about a
topic, or not write and why (the owner, 2026-12-05: «после каждого отправленного Мариной
сообщения проводился анализ, когда и что в следующий раз написать… стоит ли нам вообще с этим
клиентом общаться»). The decision lives on the chat (`chat.follow_up`), a «write» decision is
also her planned message (`planned_contact`, source `persona`), which the minute tick turns
into a turn of its own (docs/initiative.md). A newer turn — he wrote earlier, or the touch
itself — replaces the decision.

Limits are code, not the model's: at least `MIN_HOURS` ahead, at most `MAX_HOURS`; never in
her night (moved to her morning); after `MAX_UNANSWERED` touches in a row without his answer
she stops writing first until he writes."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

MIN_HOURS = 2.0                         # her next touch is at least this far ahead
MAX_HOURS = 24.0 * 30                   # ... and at most a month ahead
MAX_UNANSWERED = 4                      # her touches in a row without his answer: then silence
MORNING_HOUR = 9                        # a touch planned for her night moves to her morning
NIGHT_FROM = 22                         # her local hours [22:00, 09:00) are night
MORNING_SPREAD_MIN = 90                 # ... to 09:00 + up to this many minutes
MAX_TEXT = 300
REVIEW_TOPIC = "посмотреть переписку и решить, стоит ли написать ему первой и о чём"
REVIEW_WHY = "план ещё не составлен: она просмотрит переписку и решит"
SILENCE_WHY = ("уже {n} раз подряд писала первой без ответа — больше не пишет, пока он не "
               "напишет сам")

# `chat.follow_up` keys.
WRITE = "write"
DUE_AT = "due_at"
TOPIC = "topic"
WHY = "why"
CONTACT_ID = "contact_id"
DECIDED_AT = "decided_at"
BY = "by"
BY_PERSONA = "persona"
BY_SYSTEM = "system"                    # the first review of a chat nobody planned yet
BY_MANAGER = "manager"                  # the team cancelled her planned message
CANCELLED_WHY = "команда отменила её сообщение; решит заново, когда он напишет"


@dataclass(frozen=True)
class FollowUp:
    """One decision: write first at `due_at` about `topic` (`write`), or not, and why."""

    write: bool
    why: str
    decided_at: datetime
    topic: str = ""
    due_at: datetime | None = None
    contact_id: int | None = None
    by: str = BY_PERSONA


def clip(text: str) -> str:
    return " ".join((text or "").split())[:MAX_TEXT]


def _when(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def follow_up_of(data: dict[str, Any] | None) -> FollowUp | None:
    """The stored decision, read leniently; None = not decided yet (or unreadable)."""
    if not data or not isinstance(data.get(WRITE), bool):
        return None
    decided = _when(data.get(DECIDED_AT))
    if decided is None:
        return None
    contact = data.get(CONTACT_ID)
    return FollowUp(write=data[WRITE], why=clip(str(data.get(WHY) or "")), decided_at=decided,
                    topic=clip(str(data.get(TOPIC) or "")), due_at=_when(data.get(DUE_AT)),
                    contact_id=contact if isinstance(contact, int) else None,
                    by=str(data.get(BY) or BY_PERSONA))


def follow_up_data(follow: FollowUp) -> dict[str, Any]:
    return {WRITE: follow.write, WHY: follow.why, TOPIC: follow.topic,
            DUE_AT: follow.due_at.isoformat() if follow.due_at else None,
            CONTACT_ID: follow.contact_id, DECIDED_AT: follow.decided_at.isoformat(),
            BY: follow.by}


def is_night(hour: int) -> bool:
    return hour >= NIGHT_FROM or hour < MORNING_HOUR


def due_time(now: datetime, in_hours: float, tz: ZoneInfo, spread_min: float, *,
             min_hours: float = MIN_HOURS) -> datetime:
    """`in_hours` from now, clamped to [`min_hours`, MAX_HOURS]; a moment in her night moves
    to her next morning, `MORNING_HOUR` + `spread_min` minutes (the caller picks it at
    random). Returned in her zone."""
    hours = min(max(in_hours, min_hours), MAX_HOURS)
    due = (now + timedelta(hours=hours)).astimezone(tz)
    if not is_night(due.hour):
        return due
    morning = due.replace(hour=MORNING_HOUR, minute=0, second=0, microsecond=0)
    if due.hour >= NIGHT_FROM:
        morning += timedelta(days=1)
    return morning + timedelta(minutes=max(0.0, min(spread_min, MORNING_SPREAD_MIN)))


def own_link(kind: str, account_id: str | None, account_label: str) -> str:
    """Her public address in a messenger from the connected account ("" = unknown): what she
    gives when a client wants to move to another messenger (her prompt asks for it)."""
    name = (account_label or "").strip().lstrip("@")
    if kind == "telegram_user" and name and " " not in name:
        return f"https://t.me/{name}"
    if kind == "instagram" and name and " " not in name:
        return f"https://instagram.com/{name}"
    if kind == "whatsapp":
        digits = "".join(ch for ch in (account_id or account_label or "") if ch.isdigit())
        return f"https://wa.me/{digits}" if digits else ""
    return ""


def decide(*, write: bool, why: str, topic: str, due_at: datetime | None, now: datetime,
           unanswered: int) -> FollowUp:
    """Her decision with the code's limit: after `MAX_UNANSWERED` touches without an answer
    she does not write first, whatever the model said."""
    if write and unanswered >= MAX_UNANSWERED:
        return FollowUp(write=False, why=SILENCE_WHY.format(n=unanswered), decided_at=now)
    if write:
        return FollowUp(write=True, why=clip(why), topic=clip(topic), due_at=due_at,
                        decided_at=now)
    return FollowUp(write=False, why=clip(why) or "решила пока не писать", decided_at=now)


def follow_up_view(data: dict[str, Any] | None) -> dict[str, Any] | None:
    """The decision for the dashboard; None = not decided yet."""
    follow = follow_up_of(data)
    if follow is None:
        return None
    return {"write": follow.write, "due_at": follow.due_at, "topic": follow.topic,
            "why": follow.why, "decided_at": follow.decided_at, "by": follow.by,
            "contact_id": follow.contact_id}


def client_follow_up(decisions: list[dict[str, Any]]) -> dict[str, Any] | None:
    """One client's touch over all his chats (the leads table): the earliest planned message,
    else the latest decision."""
    views = [v for v in map(follow_up_view, decisions) if v is not None]
    planned = [v for v in views if v["write"] and v["due_at"] is not None]
    if planned:
        return min(planned, key=lambda v: v["due_at"])
    return max(views, key=lambda v: v["decided_at"]) if views else None


def link_error(link: str) -> str:
    """Why a registration link can not be stored ("" = it can; empty clears it)."""
    if link and not link.lower().startswith(("https://", "http://")):
        return "Ссылка должна начинаться с https://"
    if any(ch.isspace() for ch in link):
        return "В ссылке не должно быть пробелов"
    return ""
