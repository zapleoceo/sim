"""Date facts for the daily planner, computed by code: weekday, the season or her climate, and the
public holidays of the country she lives in (docs/persona-life.md, «Место и климат»).

The calendar is chosen by `life.location.country`: Germany (Saxony, where Marina lives — and the
default for a persona without a place) or Vietnam (Nha Trang, СимДима). Another country gets no
holidays. A climate written in the location replaces the northern seasons, which made a
«winter» December with a hoodie in tropical Nha Trang (2026-12-06). Small static tables; Easter
is computed (anonymous Gregorian algorithm), the lunar Vietnamese days come from a table."""
from __future__ import annotations

from collections.abc import Callable
from datetime import date, timedelta

from sim.domain.life import Location
from sim.services.context.facts import WEEKDAYS, human_date

SEASONS = ("зима", "зима", "весна", "весна", "весна", "лето", "лето", "лето", "осень", "осень",
           "осень", "зима")
# (month, day) -> name: fixed public holidays of Germany + Saxony, and notable days.
FIXED_HOLIDAYS: dict[tuple[int, int], str] = {
    (1, 1): "Новый год (праздник, магазины закрыты)",
    (5, 1): "День труда (праздник, магазины закрыты)",
    (10, 3): "День германского единства (праздник, магазины закрыты)",
    (10, 31): "День Реформации (праздник в Саксонии, магазины закрыты)",
    (12, 24): "Сочельник (магазины до обеда)",
    (12, 25): "Рождество (праздник, магазины закрыты)",
    (12, 26): "второй день Рождества (праздник, магазины закрыты)",
    (12, 31): "канун Нового года",
}
# Days after Easter Sunday -> name.
EASTER_HOLIDAYS: dict[int, str] = {
    -2: "Страстная пятница (праздник, магазины закрыты)",
    0: "Пасха",
    1: "Пасхальный понедельник (праздник, магазины закрыты)",
    39: "Вознесение (праздник, магазины закрыты)",
    49: "Троица",
    50: "Духов понедельник (праздник, магазины закрыты)",
}
REPENTANCE_DAY = "День покаяния и молитвы (праздник в Саксонии, магазины закрыты)"

# Vietnam: fixed public holidays and notable days.
VN_FIXED_HOLIDAYS: dict[tuple[int, int], str] = {
    (1, 1): "Новый год (выходной)",
    (4, 30): "День освобождения Юга (выходной)",
    (5, 1): "День труда (выходной)",
    (9, 2): "День независимости (выходной)",
    (12, 24): "Сочельник (в городе украшения, людно)",
    (12, 25): "Рождество (не выходной, но в городе праздник)",
    (12, 31): "канун Нового года",
}
# Lunar days by year: Tết (the lunar new year, days off around it) and Hung Kings' day.
# Add the next years before they come (a year without an entry has no Tết line).
VN_TET: dict[int, date] = {2026: date(2026, 2, 17), 2027: date(2027, 2, 6)}
VN_HUNG_KINGS: dict[int, date] = {2026: date(2026, 4, 26), 2027: date(2027, 4, 16)}
TET_DAYS = range(-1, 4)          # New Year's Eve and the first days: the city stops


def easter(year: int) -> date:
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    m = (32 + 2 * e + 2 * i - h - k) % 7
    n = (a + 11 * h + 22 * m) // 451
    month, day = divmod(h + m - 7 * n + 114, 31)
    return date(year, month, day + 1)


def repentance_day(year: int) -> date:
    """Buß- und Bettag: the Wednesday before 23 November."""
    last = date(year, 11, 22)
    return last - timedelta(days=(last.weekday() - 2) % 7)


def holiday(day: date) -> str | None:
    """A holiday of Germany / Saxony."""
    if name := FIXED_HOLIDAYS.get((day.month, day.day)):
        return name
    if name := EASTER_HOLIDAYS.get((day - easter(day.year)).days):
        return name
    if day == repentance_day(day.year):
        return REPENTANCE_DAY
    return None


def vietnam_holiday(day: date) -> str | None:
    tet = VN_TET.get(day.year)
    if tet is not None and (day - tet).days in TET_DAYS:
        offset = (day - tet).days
        return ("канун Тета, вьетнамского Нового года (всё закрывается, семьи вместе)"
                if offset < 0 else f"Тет, вьетнамский Новый год, {offset + 1}-й день "
                                   "(выходные, многое закрыто, фейерверки)")
    if day == VN_HUNG_KINGS.get(day.year):
        return "День королей Хунгов (выходной)"
    return VN_FIXED_HOLIDAYS.get((day.month, day.day))


Holidays = Callable[[date], str | None]
# Lower-case country names and codes -> its holidays.
CALENDARS: dict[str, Holidays] = {
    **dict.fromkeys(("germany", "германия", "de", "deutschland"), holiday),
    **dict.fromkeys(("vietnam", "вьетнам", "vn", "viet nam"), vietnam_holiday),
}


def holidays_of(location: Location | None) -> Holidays | None:
    """The holidays of her country; Germany without a place (Marina's default), none for a
    country without a calendar."""
    if location is None or not location.country.strip():
        return holiday
    return CALENDARS.get(location.country.strip().lower())


def season(day: date) -> str:
    return SEASONS[day.month - 1]


def date_facts(day: date, location: Location | None = None) -> list[str]:
    """Lines about the planned day for the planner: her climate instead of the northern season
    when the location gives one."""
    weather = (f"климат: {location.climate.strip()}" if location and location.climate.strip()
               else season(day))
    lines = [f"{WEEKDAYS[day.weekday()]}, {human_date(day)}, {weather}."]
    if day.weekday() >= 5:
        lines.append("Выходной.")
    if (holidays := holidays_of(location)) is not None:
        if name := holidays(day):
            lines.append(f"Сегодня: {name}.")
        if name := holidays(day + timedelta(days=1)):
            lines.append(f"Завтра: {name}.")
    return lines

