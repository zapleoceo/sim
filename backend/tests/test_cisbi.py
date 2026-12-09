"""CISBI contracts, isolated from the partner and actual email delivery."""
from __future__ import annotations

import json

import httpx
import pytest

from sim.adapters.cisbi import REGISTER_URL, Registration, register


async def test_register_sends_only_consented_email_and_campaign() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == REGISTER_URL
        assert request.method == "POST"
        assert request.headers["X-API-Key"] == "ci-placeholder"
        assert json.loads(request.content) == {
            "email": "test@example.test", "lang": "en", "subId": "ci-only",
        }
        return httpx.Response(201, json={"id": "test-1", "emailSent": True})

    result = await register("ci-placeholder", email="test@example.test", lang="en",
                            campaign="ci-only", transport=httpx.MockTransport(handle))
    assert result == Registration("created", email_sent=True)


@pytest.mark.parametrize(("code", "status"), [
    (400, "invalid_email"), (401, "bad_key"), (409, "already_registered"),
    (307, "unknown"), (500, "unknown"),
])
async def test_no_return_of_partner_errors_or_automatic_retry(code: int, status: str) -> None:
    attempts = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        assert str(request.url) == REGISTER_URL
        return httpx.Response(code, headers={"Location": "https://other.example.test"},
                              json={"error": "internal partner data"})

    result = await register("ci-placeholder", email="test@example.test", lang="ru",
                            transport=httpx.MockTransport(handle))
    assert result.status == status
    assert not result.email_sent
    assert attempts == 1


async def test_timeout_is_unknown_and_not_retried() -> None:
    attempts = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise httpx.ReadTimeout("test timeout", request=request)

    result = await register("ci-placeholder", email="test@example.test", lang="ru",
                            transport=httpx.MockTransport(handle))
    assert result == Registration("unknown")
    assert attempts == 1


@pytest.mark.parametrize(("body", "status"), [
    ({"id": "test-1", "emailSent": False}, "created"),
    ({"emailSent": True}, "unknown"),
])
async def test_creation_does_not_imply_email(body: dict[str, object], status: str) -> None:
    def handle(_: httpx.Request) -> httpx.Response:
        return httpx.Response(201, json=body)

    result = await register("ci-placeholder", email="test@example.test", lang="ru",
                            transport=httpx.MockTransport(handle))
    assert result.status == status
    assert not result.email_sent
