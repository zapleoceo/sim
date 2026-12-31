"""People no message can reach: the account is deleted or banned, or they blocked her
(docs/telegram.md). Telegram says so when a send fails; after that nobody writes first in the
chat until the person writes again."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from sim.db.models import Chat, Message, PlannedContact
from sim.domain.enums import ContactStatus, Direction, MessageStatus
from sim.domain.follow_up import BY_SYSTEM, FollowUp, follow_up_data

# Telethon error names, as `sim/telegram/messenger.py` `to_port_error` writes them.
LOST_ERRORS = ("InputUserDeactivatedError", "UserIsBlockedError", "YouBlockedUserError")
LOST_WHY = "аккаунт удалён или заблокирован"


def is_lost(error: str) -> bool:
    return error.startswith(LOST_ERRORS)


async def lost_chat(session: AsyncSession, chat_id: int) -> bool:
    """A send failed for good and he has not written since."""
    last_in = select(func.coalesce(func.max(Message.id), 0)).where(
        Message.chat_id == chat_id, Message.direction == Direction.IN).scalar_subquery()
    errors = await session.scalars(select(Message.error).where(
        Message.chat_id == chat_id, Message.direction == Direction.OUT,
        Message.status == MessageStatus.FAILED, Message.id > last_in))
    return any(is_lost(error or "") for error in errors)


async def stop_writing(session: AsyncSession, chat_id: int, now: datetime) -> None:
    """Cancel everything planned in the chat; her decision says why (the caller commits)."""
    for contact in await session.scalars(
            select(PlannedContact).where(PlannedContact.chat_id == chat_id,
                                         PlannedContact.status == ContactStatus.PLANNED)
            .with_for_update()):
        contact.status = ContactStatus.CANCELLED
        contact.result = LOST_WHY
        contact.finished_at = now
    chat = await session.get(Chat, chat_id)
    if chat is not None:
        chat.follow_up = follow_up_data(
            FollowUp(write=False, why=LOST_WHY, decided_at=now, by=BY_SYSTEM))
