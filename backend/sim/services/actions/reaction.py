"""`{"type": "reaction", "emoji": "👍"}`: her emoji on his last message (docs/reply.md,
«Реакция») — a pending outgoing row of kind reaction: the emoji is its text, the message it
answers is `reply_to_external_id`. Not a message of its own in the messenger."""
from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sim.db.models import Message
from sim.domain.enums import Author, Direction, MessageKind
from sim.domain.plan import ReactionAction
from sim.services.actions.base import ActionContext, ActionHandler, ApplyResult
from sim.services.outbox import enqueue_message


async def last_incoming(session: AsyncSession, chat_id: int) -> Message | None:
    """His newest message the messenger knows (it has an external id)."""
    return await session.scalar(
        select(Message).where(Message.chat_id == chat_id, Message.direction == Direction.IN,
                              Message.external_id.is_not(None))
        .order_by(Message.id.desc()).limit(1))


class ReactionHandler(ActionHandler):
    action_type = ReactionAction

    async def apply(self, session: AsyncSession, action: Any, prepared: Any,
                    ctx: ActionContext, result: ApplyResult) -> None:
        target = await last_incoming(session, ctx.chat_id)
        if target is None:
            result.notes.append(f"реакция {action.emoji}: не на что поставить")
            return
        message = await enqueue_message(session, chat_id=ctx.chat_id, author=Author.PERSONA,
                                        kind=MessageKind.REACTION, text=action.emoji,
                                        reply_run_id=ctx.reply_run_id)
        message.reply_to_external_id = target.external_id
        result.message_ids.append(message.id)
