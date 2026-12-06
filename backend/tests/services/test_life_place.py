"""Where she lives and what she wears (docs/persona-life.md, «Место и климат», «Гардероб»): the
planner gets her climate and the holidays of her country instead of Marina's Dresden, a prompt
without her gender or Marina's world, and dresses her only from her wardrobe.

СимДима in tropical Nha Trang got a «winter» December, German holidays and a «лавандовое худи»
(2026-12-06)."""
from __future__ import annotations

from datetime import date, datetime
from typing import Any

import pytest

from sim.domain.agent_prompts import PLANNER_PROMPT
from sim.domain.life import BusyLevel, Location, Outfit, PersonaLife, wardrobe_errors
from sim.services.life.calendar import date_facts, holidays_of, vietnam_holiday
from sim.services.life.planner import PlanRejected, parse_day_plan, planner_messages
from sim.services.life.render import routine_block
from sim.services.life.scene import default_outfit, wardrobe_outfit
from tests.services.life_seed import SEED, event, persona

NHA_TRANG = Location(city="Нячанг", country="Вьетнам", climate="жарко круглый год")
HAWAII = Outfit(name="Гавайская рубашка", occasions="кафе, прогулка",
                outfit="тёмно-синяя гавайская рубашка с тропическим принтом, белые очки")
HOME = Outfit(name="Дома", outfit="без футболки, серебряная цепочка", occasions="дом, утро")
DIMA_LIFE: dict[str, Any] = {**SEED["life"], "location": NHA_TRANG.model_dump(),
                             "wardrobe": [HAWAII.model_dump(), HOME.model_dump()]}


def texts(persona_life: dict[str, Any], **overrides: Any) -> tuple[str, str]:
    fields = {"prompt": "Живой человек со своим распорядком.", **overrides}
    messages = planner_messages(persona(life=persona_life, **fields), date(2026, 12, 24),
                                history={}, arcs=[], canon=["люблю кофе"], summary_day=None)
    return messages[0].parts[0].text or "", messages[1].parts[0].text or ""


def test_her_climate_replaces_the_northern_season() -> None:
    assert date_facts(date(2026, 12, 24))[0].endswith("зима.")          # no place: as before
    [line, *_] = date_facts(date(2026, 12, 24), NHA_TRANG)
    assert line == "четверг, 24 декабря 2026, климат: жарко круглый год."
    assert "зима" not in " ".join(date_facts(date(2026, 1, 15), NHA_TRANG))


def test_the_holidays_are_those_of_her_country() -> None:
    assert "Рождество (праздник, магазины закрыты)" in " ".join(
        date_facts(date(2026, 12, 25), Location(country="Германия")))
    vietnam = " ".join(date_facts(date(2026, 9, 1), NHA_TRANG))
    assert "Завтра: День независимости (выходной)." in vietnam
    assert "Тет, вьетнамский Новый год, 1-й день" in (vietnam_holiday(date(2026, 2, 17)) or "")
    assert "канун Тета" in (vietnam_holiday(date(2026, 2, 16)) or "")
    assert "Реформации" not in " ".join(date_facts(date(2026, 10, 31), NHA_TRANG))
    # 30.10.2026 is a Friday: no «Выходной.», and no holidays without a calendar.
    assert holidays_of(Location(country="Таиланд")) is None          # no calendar: no holidays
    assert date_facts(date(2026, 10, 30), Location(country="Таиланд"))[1:] == []


def test_the_wardrobe_is_the_only_source_of_clothes() -> None:
    worn = [event("08:00", "09:00", "завтрак", outfit="Без футболки,  серебряная цепочка"),
            event("10:00", "12:00", "кафе", outfit="лавандовое худи")]
    errors = wardrobe_errors(worn, [HAWAII, HOME])
    assert len(errors) == 1 and "events[1]" in errors[0] and "лавандовое худи" in errors[0]
    assert wardrobe_errors(worn, []) == []                   # no wardrobe: anything goes
    plan = ('{"events": [' + ",".join(
        f'{{"start": "{h:02d}:00", "end": "{h:02d}:30", "title": "дела", "place": "дома", '
        f'"outfit": "лавандовое худи"}}' for h in range(8, 14)) + "]}")
    parse_day_plan(plan)
    with pytest.raises(PlanRejected, match="не из гардероба"):
        parse_day_plan(plan, [HAWAII, HOME])


def test_the_planner_knows_his_place_and_his_wardrobe() -> None:
    system, user = texts(DIMA_LIFE, gender="male", name="Дмитрий")
    assert "# Где он живёт\nНячанг, Вьетнам; климат: жарко круглый год" in user
    assert "климат: жарко круглый год." in user and ", зима." not in user
    assert "# Гардероб (имя: что надето — где носит)" in user
    assert f"- Гавайская рубашка: {HAWAII.outfit} — кафе, прогулка" in user
    assert "Одевай его только в эти образы" in user
    assert "# Кто он" in user and "# Что он уже рассказывал о себе" in user
    assert "⟨" not in system + user
    assert "Дмитрий" in system


def test_the_planner_prompt_has_no_gender_and_no_marinas_world() -> None:
    for word in ("Андрей", "дочка", "она ", "её ", "устала", "свободна", "Одета была"):
        assert word not in PLANNER_PROMPT, word
    assert "Гардероб" in PLANNER_PROMPT and "климату места" in PLANNER_PROMPT
    _system, user = texts(SEED["life"])                       # Marina: as before, feminine
    assert "# Кто она" in user and "# Где она живёт" not in user and "Гардероб" not in user


def test_her_context_knows_where_she_lives() -> None:
    assert "Где ты живёшь: Нячанг, Вьетнам; климат: жарко круглый год." in routine_block(
        PersonaLife.model_validate({"location": NHA_TRANG.model_dump()}))
    assert not PersonaLife.model_validate({"location": NHA_TRANG.model_dump()}).empty
    assert PersonaLife().empty and Location().empty


def test_without_a_plan_she_wears_her_own_wardrobe() -> None:
    """No coat and scarf in Nha Trang: the scene's default comes from the wardrobe — the home
    look at home only, a cafe or an office get the first look for going out."""
    noon = datetime(2026, 12, 24, 12, 0)
    assert wardrobe_outfit([HAWAII, HOME], at_home=True) == HOME.outfit
    assert wardrobe_outfit([HAWAII, HOME], at_home=False) == HAWAII.outfit
    assert wardrobe_outfit([HOME], at_home=False) == HOME.outfit        # the only one there is
    assert wardrobe_outfit([], at_home=True) == ""
    assert default_outfit(noon, False, BusyLevel.FREE, [HAWAII, HOME]) == HAWAII.outfit
    assert "coat" in default_outfit(noon, False, BusyLevel.FREE)        # no wardrobe: as before
