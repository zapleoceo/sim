from datetime import UTC, datetime

from sim.domain.agent_prompts import MEMORY_PROMPT, PASSPORT_PROMPT
from sim.domain.memory import Digest
from sim.domain.passport import (
    PassportUpdate,
    apply_edit,
    merge_passports,
    merge_update,
    passport_of,
    stored,
)
from sim.services.frame_critic import critic_messages
from sim.services.passport import dialog_excerpt


def test_passport_overflow_keeps_leading_facts_and_other_fields():
    update = PassportUpdate(
        text="Обещание: пятница\n" + "повтор\n" * 2100 + "Условие: без звонка", name="Тест")
    assert update.text == "Обещание: пятница\nповтор\nУсловие: без звонка"
    assert update.name == "Тест"
    assert len(PassportUpdate(text="а" * 11000).text) == 10000


def test_dialog_excerpt_has_marker_and_latest_lines():
    lines = [str(i) for i in range(205)]
    assert dialog_excerpt(lines[:200]) == lines[:200]
    excerpt = dialog_excerpt(lines)
    assert len(excerpt) == 200
    assert excerpt[0] == "[Пропущено ранних строк: 6]"
    assert excerpt[1:] == lines[6:]


def test_chronicle_overflow_does_not_discard_summary():
    facts = [f"подтверждённый факт {i}" for i in range(33)]
    digest = Digest(summary="Согласовали пятницу", facts=[facts[0], *facts])
    assert digest.summary == "Согласовали пятницу"
    assert digest.facts == facts[:30]


def test_critic_is_explicitly_not_given_a_face_reference():
    messages = critic_messages("Проверь кадр", asked="", task="комната",
                               frame=(b"frame", "image/png"), rooms=[(b"room", "image/png")])
    system = messages[0].parts[0].text
    assert "не оценивай сходство или личность персонажа" in system
    assert "похожи на известных актёров" in system
    assert "Не опознавай людей и не называй имён" in system
    assert [p.data for p in messages[1].parts if p.data] == [b"frame", b"room"]


def test_legacy_passport_remains_intact_until_a_new_valid_update():
    old_text = "Имя: Алиса\n" + "старые сведения " * 670 + "\nОбещание: встреча 15.01"
    assert 10000 < len(old_text) < 12000
    old = passport_of({"text": old_text, "name": "Алиса"})
    assert stored(old)["text"] == old_text
    edited = apply_edit(old, {"city": "Тест"}, datetime.now(UTC))
    assert stored(edited)["text"] == old_text
    assert apply_edit(old, {"text": old_text}, datetime.now(UTC)).text == old_text
    fresh = PassportUpdate(text="Имя: Алиса\n" + "\n".join(
        f"повторная деталь {'а' * 100}{chr(0x400 + i)}" for i in range(110)
    ) + "\nОбещание: встреча 15.01, сумма 500")
    merged = merge_update(old, fresh, datetime.now(UTC))
    assert len(merged.text) <= 10000
    assert "Имя: Алиса" in merged.text
    assert "Обещание: встреча 15.01, сумма 500" in merged.text

def test_oversized_priority_line_is_not_discarded_for_filler():
    update = PassportUpdate(text="Обещание: встреча 15.01, сумма 500. " + "а" * 10100
                            + "\nок\nИмя: Алиса")
    assert len(update.text) <= 10000
    assert "Обещание: встреча 15.01, сумма 500." in update.text
    assert "Имя: Алиса" in update.text
    assert "…" in update.text


def test_priority_at_tail_of_oversized_line_survives():
    update = PassportUpdate(text="Подробно рассказал: " + "обычная деталь " * 750
                            + "Обещание: встреча 15.01, сумма 500.\nок")
    assert len(update.text) <= 10000
    assert "Обещание: встреча 15.01, сумма 500." in update.text


def test_specific_commitment_outranks_numbered_filler():
    text = "Обещание: встреча 15.01, сумма 500. " + "а" * 10100
    text += "\n" + "\n".join(f"{i}. обычная деталь " + "б" * 90 for i in range(100))
    update = PassportUpdate(text=text)
    assert len(update.text) <= 10000
    assert "Обещание: встреча 15.01, сумма 500." in update.text


def test_merging_empty_or_identical_passport_preserves_legacy_text():
    old = passport_of({"text": "Имя: Алиса\n" + "старые сведения " * 670
                       + "\nОбещание: встреча 15.01"})
    assert len(old.text) > 10000
    now = datetime.now(UTC)
    assert merge_passports(old, passport_of({}), now).text == old.text
    assert merge_passports(passport_of({}), old, now).text == old.text
    assert merge_passports(old, old, now).text == old.text


def test_memory_prompt_limits_match_runtime_contract():
    passport = " ".join(PASSPORT_PROMPT.split())
    assert "12000" not in passport
    assert ("Текст до 10 000 символов. Если не помещается, сначала сократи общие слова "
            "и повторы, потом старые мелочи; имена, даты, суммы, обещания и договорённости "
            "не удаляй.") in passport
    assert ("facts — не больше 30 строк, самое полезное первым. Важное обязательно назови "
            "и в summary: персонаж читает только его.") in " ".join(MEMORY_PROMPT.split())
