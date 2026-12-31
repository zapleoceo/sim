"""Dedicated, default-off Academy identity bridge; never an admin API."""
from __future__ import annotations

import hmac
import json
from typing import Any

from litestar import Request, Response, post
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from sim.api.auth import PUBLIC
from sim.api.context import ApiContext
from sim.api.errors import error_response
from sim.services.shared_customer import (
    SUBJECT,
    enabled_key,
    resolve_telegram_customer,
    subject_allowed,
)

KEY_HEADER = "X-Academy-Passport-Key"
NO_STORE = {"Cache-Control": "no-store"}


@post("/integrations/academy/passport", opt={PUBLIC: True}, status_code=200)
async def passport_bridge(
    request: Request[Any, Any, Any], ctx: ApiContext, db: AsyncSession,
) -> Response[Any]:
    key = enabled_key(ctx.settings)
    # Never reuse a more privileged secret; a dashboard admin session is insufficient.
    if key is None:
        return error_response(404, "Сервис недоступен", NO_STORE)
    if not hmac.compare_digest(key.encode(), request.headers.get(KEY_HEADER, "").encode()):
        return error_response(403, "Сервис недоступен", NO_STORE)
    try:
        raw = await request.body()
        data = json.loads(raw) if len(raw) <= 512 else None
    except (ValueError, UnicodeError):
        data = None
    if (not isinstance(data, dict) or data.keys() != {"provider", "subject"}
            or data["provider"] != "telegram"
            or not isinstance(subject := data["subject"], str) or not SUBJECT.fullmatch(subject)):
        return error_response(400, "Нужен проверенный Telegram ID", NO_STORE)

    # The owner's own SIM chats remain outside this educational projection.
    if not subject_allowed(ctx.settings, subject):
        return error_response(404, "Общий профиль недоступен", NO_STORE)
    try:
        customer = await resolve_telegram_customer(db, subject)
    except SQLAlchemyError:
        await db.rollback()
        return error_response(503, "Общий профиль недоступен", NO_STORE)
    if customer is None:
        return error_response(404, "Общий профиль недоступен", NO_STORE)
    return Response({"customer_id": customer.customer_id, "known_to_sim": customer.known_to_sim,
                     "profile": customer.profile}, status_code=200, headers=NO_STORE)


ROUTES = [passport_bridge]
