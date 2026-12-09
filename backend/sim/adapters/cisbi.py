"""CISBI partner registration. Never expose partner error bodies or credentials."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import httpx

REGISTER_URL = "https://cisbi.com/backend-api/v1/partner/register"
USER_AGENT = "Integration/1.0"

RegisterStatus = Literal["created", "already_registered", "invalid_email", "bad_key", "unknown"]


@dataclass(frozen=True)
class Registration:
    status: RegisterStatus
    email_sent: bool = False


async def register(
    api_key: str,
    *,
    email: str,
    lang: Literal["ru", "en"],
    campaign: str = "",
    transport: httpx.AsyncBaseTransport | None = None,
) -> Registration:
    """One POST only. A timeout may mean an account exists; never resend automatically."""
    body = {"email": email, "lang": lang}
    if campaign:
        body["subId"] = campaign
    try:
        async with httpx.AsyncClient(
            timeout=5.0, follow_redirects=False, trust_env=False, transport=transport,
        ) as client:
            response = await client.post(
                REGISTER_URL,
                headers={"X-API-Key": api_key, "User-Agent": USER_AGENT},
                json=body,
            )
    except httpx.RequestError:
        return Registration("unknown")
    match response.status_code:
        case 201:
            try:
                data = response.json()
            except ValueError:
                return Registration("unknown")
            if not isinstance(data, dict) or not data.get("id"):
                return Registration("unknown")
            return Registration("created", email_sent=data.get("emailSent") is True)
        case 400:
            return Registration("invalid_email")
        case 401:
            return Registration("bad_key")
        case 409:
            return Registration("already_registered")
        case _:
            return Registration("unknown")
