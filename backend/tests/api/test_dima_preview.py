"""The real owner/CSRF and preview HTTP path against disposable PostgreSQL and fake ports."""
from __future__ import annotations

import json
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from sim.clock import FixedClock
from sim.config import Settings
from sim.ports import ChatResult, OwnMessage, PortError, Usage
from tests.api.fakes import FakeDeps
from tests.api.helpers import ADMIN_TG_ID, ApiClient, login, make_admin

PATH = "/api/preview/dima"
QUESTION = "Какого цвета лабораторный куб?"
FACT = "Куб цвета Ultraviolet-472."
PAYLOAD = {"question": QUESTION, "fact": FACT, "approved": True}
MODEL = "fake/model"


class ControlledModel:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    async def chat(self, *, model: str, messages: Any, **_: Any) -> ChatResult:
        self.calls.append((model, messages))
        payload = json.loads(messages[1].parts[0].text)
        return ChatResult(text=payload["approved_fact"] or "Не знаю.", usage=Usage(model))


@pytest.fixture
def enabled(settings: Settings) -> None:
    settings.dima_preview_owner_telegram_id = ADMIN_TG_ID
    settings.dima_preview_model = MODEL


async def test_owner_compares_model_answers(
    api: ApiClient, deps: FakeDeps, enabled: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = ControlledModel()
    monkeypatch.setattr(deps, "llm", fake)
    assert (await api.get(PATH)).json() == {"available": True}
    response = await api.post(PATH, json=PAYLOAD)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"baseline": "Не знаю.", "with_fact": FACT}
    assert len(fake.calls) == 2
    (model_a, a), (model_b, b) = fake.calls
    assert model_a == model_b == MODEL and a[0] == b[0]
    assert json.loads(a[1].parts[0].text) == {"question": QUESTION, "approved_fact": None}
    assert json.loads(b[1].parts[0].text) == {"question": QUESTION, "approved_fact": FACT}
    assert not deps.tasks.calls


async def test_closed_unless_configured(api: ApiClient, deps: FakeDeps) -> None:
    assert (await api.get(PATH)).status_code == 404
    assert (await api.post(PATH, json=PAYLOAD)).status_code == 404
    assert not deps.llm.chats


async def test_another_admin_denied(
    client: ApiClient, deps: FakeDeps, db: AsyncSession, clock: FixedClock, enabled: None,
) -> None:
    await make_admin(db, tg_id=1199)
    await login(client, clock, tg_id=1199)
    assert (await client.get(PATH)).status_code == 404
    assert (await client.post(PATH, json=PAYLOAD)).status_code == 404
    assert not deps.llm.chats


async def test_auth_csrf_and_approval_are_mandatory(
    client: ApiClient, deps: FakeDeps, db: AsyncSession, clock: FixedClock, enabled: None,
) -> None:
    assert (await client.post(PATH, json=PAYLOAD)).status_code == 401
    await make_admin(db)
    await login(client, clock)
    for body in ({**PAYLOAD, "approved": False}, {**PAYLOAD, "chat_id": 1},
                 {**PAYLOAD, "fact": " "}, {**PAYLOAD, "fact": "a" * 301}):
        assert (await client.post(PATH, json=body)).status_code == 400
    del client.headers["X-CSRF-Token"]
    assert (await client.post(PATH, json=PAYLOAD)).status_code == 403
    assert not deps.llm.chats


async def test_provider_error_does_not_reveal_input(
    api: ApiClient, deps: FakeDeps, enabled: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fail(**_kwargs: Any) -> ChatResult:
        raise PortError(FACT)

    monkeypatch.setattr(deps.llm, "chat", fail)
    response = await api.post(PATH, json=PAYLOAD)
    assert response.status_code == 502
    assert FACT not in response.text


async def test_sources_require_matching_owner_and_do_not_call_model(
    api: ApiClient, deps: FakeDeps, enabled: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeMemory:
        async def own_messages(self, query: str, *, author_id: int, limit: int):
            assert (query, author_id, limit) == (QUESTION, 73, 8)
            return [OwnMessage("2026-01-01", FACT, 42), OwnMessage("", "no source")]

    monkeypatch.setattr(deps, "life_memory", FakeMemory(), raising=False)
    deps.settings.vera_memory = {2: 73}
    deps.settings.vera_owners = {2: "wrong"}
    path = PATH + "/sources"
    assert (await api.post(path, json={"question": QUESTION})).status_code == 404
    deps.settings.vera_owners = {2: str(ADMIN_TG_ID)}
    assert (await api.post(path, json={"question": QUESTION, "author": 1})).status_code == 400
    result = await api.post(path, json={"question": QUESTION})
    assert result.headers["cache-control"] == "no-store"
    assert result.json() == [{"day": "2026-01-01", "event": 42, "text": FACT}]
    assert not deps.llm.chats and not deps.tasks.calls
