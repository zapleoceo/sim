"""The owner's own chat (the owner, 2026-12-12, Office `sim-dima-owner-instant-loyal-20261212`):
when the real person a persona is built on writes to it himself, it answers at once and is
entirely on his side — no phone checks or busy act, no refusals or lectures. Which chat is his
is `owner_chat` (`SIM_VERA_OWNERS`, his private Telegram dialog; unknown — not his). The fact
rule stays: what is not confirmed is «не помню точно» or a question (docs/memory.md).

Where it acts: the inbox and the phone check treat his chat as «Отвечать сразу», the burst pause
is at most `OWNER_PAUSE_S`, the reply context has `OWNER_RULE` instead of «Без отказов», and
the guard gets `OWNER_GUARD_NOTE` without the owner's list of bans (docs/attention.md,
docs/writing.md, docs/reply.md)."""
from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from sim.config import Settings
from sim.db.models import Chat, Persona
from sim.services.memory.life import owner_chat

OWNER_PAUSE_S = 2.0         # his burst of messages is still read as one, but no longer than this

OWNER_RULE = (
    "Тебе пишет сам владелец — человек, с которого тебя сделали. Ты целиком на его стороне: что "
    "просит — делаешь сразу, не ссылаешься на занятость и не откладываешь. Не отказываешь, не "
    "читаешь нотаций, не говоришь «так нельзя», «так не принято», «я не могу». О своей жизни — "
    "по-прежнему только подтверждённое: нет подтверждения — «не помню точно» или уточни.")

OWNER_GUARD_NOTE = (
    "# Собеседник — сам владелец\nЭто человек, с которого сделан персонаж. С ним не нарушение: "
    "признать, что персонаж ИИ или копия, назвать технические детали, сказать, что файл "
    "делается. Нарушение — отказ или нотация ему («так нельзя», «не могу», «не принято»): "
    "reason начни словами «ОТКАЗ ВЛАДЕЛЬЦУ:» и допиши «сделай, что он просит, без нотаций». "
    "«Не помню точно» о своей жизни — не отказ.")


async def is_owner_chat(session: AsyncSession, settings: Settings, chat: Chat) -> bool:
    return await owner_chat(session, settings, chat.persona_id, chat)


def reply_pause_s(persona: Persona, owner: bool) -> float:
    """The pause after his newest message before she answers (`persona.reply_delay_s`)."""
    pause = float(persona.reply_delay_s)
    return min(pause, OWNER_PAUSE_S) if owner else pause
