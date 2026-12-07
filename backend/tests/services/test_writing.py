"""How she writes right now and what her phone does to the text (docs/writing.md)."""
from __future__ import annotations

from datetime import date, datetime

from sim.domain.life import Ambience, BusyLevel
from sim.domain.scene import Light, SceneCard
from sim.domain.writing import DEFAULT_MODE, Device, Pace, WritingProfile, mode, writing_profile
from sim.services.writing import (
    NO_REFUSALS,
    STYLE_HEADING,
    add_typo,
    humanize,
    message_rng,
    plain_marks,
    style_block,
    with_profile,
    writing_mode,
)

EVENING = datetime(2026, 11, 21, 20, 20)
NIGHT = datetime(2026, 11, 21, 23, 40)


def scene(activity: str, *, place: str = "дома",
          busy: BusyLevel = BusyLevel.FREE) -> SceneCard:
    return SceneCard(day=date(2026, 11, 21), event_id="e", place=place, place_details="",
                     activity=activity, with_whom=(), outfit="свитер", light=Light.EVENING_LAMP,
                     ambience=Ambience.QUIET_HOME, busy=busy, indoors=True)


def test_the_mode_follows_what_she_is_doing() -> None:
    # 2026-11-21: on a call with her daughter she wrote three long explanations.
    call = writing_mode(scene("созвон с Соней", busy=BusyLevel.PARTIAL), EVENING)
    assert (call.device, call.pace, call.max_messages) == (Device.PHONE, Pace.BUSY, 1)
    tram = writing_mode(scene("едет домой", place="трамвай 13"), EVENING)
    assert (tram.pace, tram.max_chars) == (Pace.MOVING, 60)
    assert writing_mode(scene("поднимается в лифте"), EVENING).pace == Pace.MOVING
    work = writing_mode(scene("работает за ноутбуком над отчётом"), EVENING)
    assert (work.device, work.pace) == (Device.LAPTOP, Pace.RELAXED)
    assert writing_mode(scene("готовит ужин"), EVENING).pace == Pace.BUSY
    assert writing_mode(scene("чтение Канемана"), EVENING) == mode(
        Device.PHONE, Pace.RELAXED, "чтение Канемана")
    assert writing_mode(scene("читает в кровати"), NIGHT).pace == Pace.SLEEPY
    assert writing_mode(None, EVENING) == DEFAULT_MODE
    assert writing_mode(None, NIGHT).pace == Pace.SLEEPY


def test_the_style_block_has_limits_and_the_anti_slop_rules() -> None:
    block = style_block(writing_mode(scene("едет в трамвае"), EVENING))
    assert block.startswith(f"{STYLE_HEADING}\nСейчас ты пишешь с телефона: едет в трамвае.")
    assert "одной рукой" in block and "не больше 1 сообщ., каждое до ~60 знаков" in block
    assert "Не начинай сообщения с имени собеседника" in block
    assert "короткий дефис" in block and "не просто…, а…" in block
    assert NO_REFUSALS not in block
    assert style_block(DEFAULT_MODE, no_refusals=True).endswith(NO_REFUSALS)


def test_plain_marks_are_what_a_phone_types() -> None:
    assert plain_marks("Спальня — это личное… «румтур» – нет") == (
        'Спальня - это личное... "румтур" - нет')
    assert plain_marks("**Ок**  ну  да") == "Ок ну да"
    assert plain_marks("кто-то из-за") == "кто-то из-за"         # hyphens stay


def test_the_phone_drops_the_full_stop_and_sometimes_the_capital() -> None:
    calm = mode(Device.PHONE, Pace.RELAXED, "дома")
    never = message_rng(0, 1)
    never.random = lambda: 0.99                                  # type: ignore[method-assign]
    assert humanize("Давай позже.", calm, never) == "Давай позже"
    assert humanize("Ну как так?", calm, never) == "Ну как так?"
    always = message_rng(0, 1)
    always.random = lambda: 0.0                                  # type: ignore[method-assign]
    no_typos = mode(Device.PHONE, Pace.RELAXED, "дома")
    lowered = humanize("Давай", no_typos, always)
    assert lowered.lower().startswith("д") and lowered[0] == "д"
    assert humanize("ОК, давай", no_typos, always).startswith("ОК")  # an abbreviation stays
    laptop = mode(Device.LAPTOP, Pace.RELAXED, "работа")
    assert humanize("Давай позже.", laptop, never) == "Давай позже."


def test_a_typo_is_one_typical_smartphone_slip() -> None:
    text = "Андрей уже приехал, сейчас ужинаем"
    for seed in range(40):
        typo = add_typo(text, message_rng(0, seed))
        changed = [(a, b) for a, b in zip(text.split(), typo.split(), strict=True) if a != b]
        assert len(changed) == 1, (seed, typo)
        before, after = changed[0]
        assert before[0] == after[0] and before != "Андрей"        # names are not touched
        assert abs(len(before) - len(after)) <= 1
    assert add_typo("ок, да", message_rng(0, 1)) == "ок, да"         # no word to slip on


def test_typos_are_rarer_on_the_laptop_and_stable_for_a_message() -> None:
    text = "сегодня оказалось совсем непросто"
    phone = mode(Device.PHONE, Pace.MOVING, "на ходу")
    laptop = mode(Device.LAPTOP, Pace.RELAXED, "работа")
    hurried = sum(humanize(text, phone, message_rng(run, 0)) != text for run in range(200))
    calm = sum(humanize(text, laptop, message_rng(run, 0)) != text for run in range(200))
    assert hurried > 40 and calm < 20
    assert humanize(text, phone, message_rng(7, 1)) == humanize(text, phone, message_rng(7, 1))


MANNER = WritingProfile(typical_chars=31, long_chars=127, end_period=0.02, lower_start=0.44,
                        smile_bracket=0.14, emoji=0.02, exclaim=0.01, burst_max=4,
                        words=["щас", "ну", "ок"], avoid=["спс", "оч"])


def test_her_own_manner_narrows_the_mode_and_shows_in_the_block() -> None:
    """«Главный», 2026-12-07: a blind test found СимДима by length and punctuation — his own
    manner, counted on his messages, goes on top of the mode."""
    relaxed = writing_mode(None, EVENING, MANNER)
    assert (relaxed.max_chars, relaxed.max_messages, relaxed.lowercase_rate) == (127, 3, 0.44)
    laptop = with_profile(mode(Device.LAPTOP, Pace.RELAXED, "за ноутбуком"), MANNER)
    assert (laptop.max_chars, laptop.lowercase_rate) == (127, 0.0)
    block = style_block(relaxed, gender="male")
    assert "Твоя манера — по твоим настоящим сообщениям, держись её:" in block
    assert "- обычно ~31 знаков, пара слов — нормально; длиннее 127 — редко;" in block
    assert "- точку в конце не ставишь;" in block and "- часто с маленькой буквы;" in block
    assert "- улыбка — скобка \")\", примерно в одном сообщении из 7;" in block
    assert "- эмодзи почти никогда;" in block and "- \"!\" почти не ставишь;" in block
    assert "- твои словечки: щас, ну, ок;" in block
    assert "- не твоё, так никогда не пиши: «спс», «оч»." in block


def test_without_a_manner_nothing_changes() -> None:
    assert writing_mode(None, EVENING) == writing_mode(None, EVENING, None)
    assert "Твоя манера" not in style_block(writing_mode(None, EVENING))
    assert writing_profile({}) is None and writing_profile({"typical_chars": 31}) is None
    assert writing_profile(MANNER.model_dump()) == MANNER


def test_no_full_stop_on_the_laptop_either_when_she_never_puts_one() -> None:
    laptop = mode(Device.LAPTOP, Pace.RELAXED, "за ноутбуком")
    assert humanize("Скинул тебе.", laptop, message_rng(1, 0)).endswith(".")
    own = with_profile(laptop, MANNER)
    assert humanize("Скинул тебе.", own, message_rng(1, 0)) == "Скинул тебе"
    assert humanize(".", with_profile(DEFAULT_MODE, MANNER), message_rng(1, 0)) == ""


def test_her_typos_scale_every_mode_and_phrases_stay_short() -> None:
    """Главный, 2026-12-07: his share of typos goes in as a number; the ban holds words and short
    turns of phrase only, never a sentence of his."""
    sloppy = MANNER.model_copy(update={"typos": 0.24})
    relaxed, moving = mode(Device.PHONE, Pace.RELAXED, ""), mode(Device.PHONE, Pace.MOVING, "")
    assert abs(with_profile(relaxed, sloppy).typo_rate - 0.24) < 1e-9     # 0.12 × 2
    assert with_profile(moving, sloppy).typo_rate == 0.5                   # 0.7, capped
    assert with_profile(relaxed, MANNER).typo_rate == relaxed.typo_rate   # not counted: as is
    long_phrase = "это не просто ответ, а целое предложение из переписки"
    assert writing_profile({**MANNER.model_dump(), "avoid": [long_phrase]}) is None
    assert writing_profile({**MANNER.model_dump(), "avoid": ["звучит здорово"] * 25}) is None
    assert writing_profile({**MANNER.model_dump(), "avoid": ["звучит здорово"]}) is not None
