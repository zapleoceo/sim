"""Her next touch as pure rules (sim/domain/follow_up.py, docs/follow-up.md): when the touch
lands (never in her night), the limit of touches without an answer, the stored decision, her
messenger links, the leads-table pick and the registration link check; the plan's `next`."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from sim.adapters.broker.blocks import response_format
from sim.domain.follow_up import (
    MAX_HOURS,
    MAX_UNANSWERED,
    MIN_HOURS,
    FollowUp,
    client_follow_up,
    decide,
    due_time,
    follow_up_data,
    follow_up_of,
    follow_up_view,
    link_error,
    own_link,
)
from sim.domain.plan import ReplyPlan, reply_plan_schema

KYIV = ZoneInfo("Europe/Kyiv")
NOON = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)          # 12:00 in Kyiv


def test_the_touch_is_kept_between_two_hours_and_a_month() -> None:
    assert due_time(NOON, 0.5, KYIV, 0) == NOON + timedelta(hours=MIN_HOURS)
    assert due_time(NOON, 5, KYIV, 0) == NOON + timedelta(hours=5)
    assert due_time(NOON, 10_000, KYIV, 0) - NOON <= timedelta(hours=MAX_HOURS)
    assert due_time(NOON, 0.25, KYIV, 0, min_hours=0) == NOON + timedelta(minutes=15)


def test_a_touch_in_her_night_moves_to_her_morning() -> None:
    # 12:00 + 11 h = 23:00 in Kyiv -> tomorrow 09:00 + the spread.
    late = due_time(NOON, 11, KYIV, 30)
    assert late.astimezone(KYIV) == datetime(2026, 12, 6, 9, 30, tzinfo=KYIV)
    # 12:00 + 17 h = 05:00 -> the same morning at 09:00 (the spread is capped at 90 min).
    early = due_time(NOON, 17, KYIV, 500)
    assert early.astimezone(KYIV) == datetime(2026, 12, 6, 10, 30, tzinfo=KYIV)
    # 12:00 + 9 h = 21:00 is still her evening.
    assert due_time(NOON, 9, KYIV, 30).astimezone(KYIV).hour == 21


def test_after_too_many_touches_without_an_answer_she_stops() -> None:
    due = NOON + timedelta(days=1)
    writes = decide(write=True, why="тёплый", topic="как дела", due_at=due, now=NOON,
                    unanswered=MAX_UNANSWERED - 1)
    assert (writes.write, writes.topic, writes.due_at, writes.why) == (True, "как дела", due,
                                                                       "тёплый")
    stops = decide(write=True, why="тёплый", topic="как дела", due_at=due, now=NOON,
                   unanswered=MAX_UNANSWERED)
    assert not stops.write and stops.due_at is None
    assert f"уже {MAX_UNANSWERED} раз подряд" in stops.why
    quiet = decide(write=False, why="  попросил не писать ", topic="", due_at=None, now=NOON,
                   unanswered=0)
    assert (quiet.write, quiet.why) == (False, "попросил не писать")
    assert decide(write=False, why="", topic="", due_at=None, now=NOON, unanswered=0).why


def test_the_stored_decision_reads_back_and_bad_data_is_none() -> None:
    follow = FollowUp(write=True, why="обещал рассказать", decided_at=NOON, topic="собеседование",
                      due_at=NOON + timedelta(hours=26), contact_id=7)
    assert follow_up_of(follow_up_data(follow)) == follow
    assert follow_up_of({}) is None and follow_up_of(None) is None
    assert follow_up_of({"write": "yes", "decided_at": NOON.isoformat()}) is None
    assert follow_up_of({"write": True, "decided_at": "вчера"}) is None
    view = follow_up_view(follow_up_data(follow))
    assert view is not None and view["due_at"] == follow.due_at and view["contact_id"] == 7


def test_the_leads_table_shows_the_earliest_planned_touch() -> None:
    later = follow_up_data(FollowUp(write=True, why="", decided_at=NOON, topic="b",
                                    due_at=NOON + timedelta(days=2)))
    sooner = follow_up_data(FollowUp(write=True, why="", decided_at=NOON, topic="a",
                                     due_at=NOON + timedelta(days=1)))
    silent = follow_up_data(FollowUp(write=False, why="не нужно",
                                     decided_at=NOON + timedelta(hours=1)))
    picked = client_follow_up([later, silent, sooner, {}])
    assert picked is not None and picked["topic"] == "a"
    only_silent = client_follow_up([silent, {}])
    assert only_silent is not None and only_silent["why"] == "не нужно"
    assert client_follow_up([{}]) is None


def test_her_messenger_links() -> None:
    assert own_link("telegram_user", "7386378600", "@SvetloMarina") == "https://t.me/SvetloMarina"
    assert own_link("instagram", "1", "@marina") == "https://instagram.com/marina"
    assert own_link("whatsapp", "+84 58 218", "") == "https://wa.me/8458218"
    assert own_link("telegram_user", "1", "Марина Светлова") == ""     # no username
    assert own_link("whatsapp", None, "") == ""


@pytest.mark.parametrize(("link", "ok"), [
    ("", True), ("https://rcipm.com/r/abc", True), ("http://x.y", True),
    ("rcipm.com/r/abc", False), ("https://x.y/a b", False),
])
def test_the_registration_link_check(link: str, ok: bool) -> None:
    assert (link_error(link) == "") is ok


def test_the_plan_next() -> None:
    plan = ReplyPlan.model_validate({"messages": [], "next": {
        "write": True, "in_hours": 26, "topic": "собеседование", "why": "обещал"}})
    assert plan.next is not None and plan.next.in_hours == 26
    assert ReplyPlan.model_validate({"messages": []}).next is None
    with pytest.raises(ValidationError):           # «write» needs a topic
        ReplyPlan.model_validate({"next": {"write": True, "why": "так"}})
    with pytest.raises(ValidationError):           # and always a why
        ReplyPlan.model_validate({"next": {"write": False}})


def test_the_model_must_decide_next() -> None:
    """With `next` optional the model left it out of every first review (2026-12-05): the
    schema it answers by requires it, never null; parsing still accepts a plan without it."""
    schema = reply_plan_schema()
    assert "next" in schema["required"]
    assert schema["properties"]["next"]["$ref"] == "#/$defs/NextSpec"
    sent = response_format(schema, "reply")["json_schema"]["schema"]
    assert "next" in sent["required"]
    assert "null" not in str(sent["properties"]["next"])
    assert set(sent["properties"]["next"]["required"]) == {"write", "why"}
    assert ReplyPlan.model_json_schema()["properties"]["next"]["anyOf"]   # the model unchanged


def test_the_model_must_write_every_field() -> None:
    """With only `next` required Gemini left `messages` out of 9 of 11 turns (2026-12-05): she
    «answered» in `next.why` and sent nothing. Every field is required; lists may be empty,
    `recall` and `call` null; parsing still fills a missing field with its default."""
    sent = response_format(reply_plan_schema(), "reply")["json_schema"]["schema"]
    assert sent["required"] == ["messages", "remember", "canon", "recall", "call", "next"]
    assert sent["properties"]["messages"]["type"] == "array"
    assert all("default" not in field for field in sent["properties"].values())
    for nullable in ("recall", "call"):
        assert "null" in str(sent["properties"][nullable])
    plan = ReplyPlan.model_validate({"next": {"write": False, "why": "молчит"}})
    assert (plan.messages, plan.remember, plan.canon) == ([], [], [])
    assert plan.recall is None and plan.call is None
