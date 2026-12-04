"""Closed Dima preview. This module never reads messenger chats or Vera history."""
from __future__ import annotations

from asyncio import timeout
from typing import Literal

from litestar import Response, get, post
from litestar.exceptions import HTTPException, NotFoundException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from sim.api.context import AdminContext, ApiContext
from sim.db.models import AdminUser
from sim.ports import PortError
from sim.services.context.dima_preview import compare_answers

PATH = "/preview/dima"
PRIVATE_HEADERS = {"Cache-Control": "no-store"}


class PreviewIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    question: str = Field(min_length=1, max_length=500)
    fact: str = Field(min_length=1, max_length=300)
    approved: Literal[True]


async def _owner(ctx: ApiContext, db: AsyncSession, admin: AdminContext) -> str:
    owner_id = ctx.settings.dima_preview_owner_telegram_id
    model = ctx.settings.dima_preview_model.strip()
    if not owner_id or not model:
        raise NotFoundException()
    account = await db.get(AdminUser, admin.admin_id)
    if account is None or not account.is_active or account.telegram_id != owner_id:
        raise NotFoundException()
    return model


@get(PATH, cache=False)
async def dima_preview_status(
    ctx: ApiContext, db: AsyncSession, admin: AdminContext,
) -> Response[dict[str, bool]]:
    await _owner(ctx, db, admin)
    return Response({"available": True}, headers=PRIVATE_HEADERS)


@post(PATH, status_code=200)
async def dima_preview_compare(
    ctx: ApiContext, db: AsyncSession, admin: AdminContext, data: PreviewIn,
) -> Response[dict[str, str]]:
    model = await _owner(ctx, db, admin)
    # No fallback provider selection, source discovery, persistence, or channel tools here.
    try:
        async with timeout(45):
            answers = await compare_answers(
                ctx.deps.llm, model=model, question=data.question, fact=data.fact,
            )
    except (PortError, TimeoutError):
        # Provider errors may include request traces. Do not send those to the browser.
        raise HTTPException(status_code=502, detail="Модель не вернула два ответа") from None
    return Response(answers, headers=PRIVATE_HEADERS)


ROUTES = [dima_preview_status, dima_preview_compare]
