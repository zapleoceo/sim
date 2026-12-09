"""Prompt economy contracts: semantic data is unchanged; prefix reuse is not a billed hit."""
from __future__ import annotations

import json
from datetime import date

import pytest

from sim.adapters.broker.http import usage_of
from sim.ports import ChatResult
from sim.services.attention.agent import attention_messages
from sim.services.context.budget import estimate_tokens
from sim.services.life.planner import planner_messages
from sim.services.llm_log import describe_result
from sim.services.prompt_json import prompt_json
from tests.services.life_seed import persona


def planner_parts(day: int, summary: int | None, **overrides: object) -> tuple[str, str]:
    model = persona(prompt="Учебный персонаж.", gender="male", **overrides)
    messages = planner_messages(model, date(2026, 12, day), history={}, arcs=[], canon=[],
                                summary_day=date(2026, 12, summary) if summary else None)
    return (messages[0].parts[0].text or "", messages[1].parts[0].text or "")


def test_planner_dates_do_not_invalidate_routine_or_wardrobe() -> None:
    first = planner_parts(5, 4)
    next_day = planner_parts(6, 5)
    no_summary = planner_parts(6, None)
    assert first[0] == next_day[0] == no_summary[0]
    assert first[1].endswith("4 декабря 2026")
    assert next_day[1].endswith("5 декабря 2026")
    assert no_summary[1].endswith("не задана")
    static, day_heading, _ = first[1].partition("# День, который нужно спланировать")
    assert day_heading and next_day[1].startswith(static + day_heading)
    assert "# ТВОЙ РАСПОРЯДОК" in static
    assert "5 декабря 2026" in first[1] and "6 декабря 2026" in next_day[1]
    assert "5 декабря 2026" not in first[0]
    changed = planner_parts(6, 5, life={"places": [{"name": "changed fixture"}]})
    assert changed != next_day and "changed fixture" in changed[1]
    assert "changed fixture" not in next_day[1]


def test_custom_planner_without_summary_placeholder_is_respected() -> None:
    system, user = planner_parts(5, 4, agents={"life": {"prompt": "Only my template: {name}"}})
    assert system.startswith("Only my template: ")
    assert "Дата итога" not in system + user


def test_compact_attention_preserves_history_order_line_breaks_and_empty_values() -> None:
    payload = {"now": "12:05", "chats": [
        {"chat_id": i, "lines": ["две  строки\n«пример»", "😊"], "empty": None} for i in range(6)
    ]}
    msg = attention_messages(persona(), payload)[1].parts[0].text or ""
    pretty = json.dumps(payload, ensure_ascii=False, indent=1)
    assert json.loads(msg) == payload and msg == prompt_json(payload)
    assert list(json.loads(msg)) == list(payload)
    assert (len(pretty), len(msg)) == (634, 415)
    assert (estimate_tokens(pretty), estimate_tokens(msg)) == (182, 119)
    # Input data cannot acquire a system role through serialization.
    fresh = {**payload, "chats": [{"chat_id": 9, "lines": ["ежедневник"]}]}
    assert json.loads(prompt_json(fresh)) == fresh


@pytest.mark.parametrize(("value", "expected"),
                         [(None, None), (0, 0), (512, 512), (-1, None), (True, None),
                          ("NaN", None)])
def test_cache_usage_is_optional_reported_metadata(value: object, expected: int | None) -> None:
    usage = usage_of({"result_meta": {"cache_read_tokens": value, "cache_write_tokens": 0},
                      "tokens_in": 1024}, model="unchanged", latency_ms=5, job_id="42")
    response = describe_result(ChatResult(text="ok", usage=usage))
    assert response.get("cache_read_tokens") == expected
    assert ("cache_read_tokens" in response) == (expected is not None)
    assert response["cache_write_tokens"] == 0
    assert usage.tokens_in == 1024 and usage.model == "unchanged"
