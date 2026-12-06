"""Her grammatical gender in the rules (sim/domain/grammar.py, docs/context.md «Род персонажа»)."""
from __future__ import annotations

import pytest

from sim.domain.grammar import MARKER, both_forms, gendered, is_male, self_gender_line
from sim.services.context.instructions import CALL_OUT_RULES, CALL_RULES, FORMAT_RULES

RULE = "Ты ⟨сама набрала|сам набрал⟩ его: ты ⟨свободна|свободен⟩. {topic}"


@pytest.mark.parametrize(("gender", "male"), [
    ("male", True), (" Male ", True), ("female", False), ("", False), (None, False),
    ("other", False),
])
def test_only_male_reads_as_a_man(gender: str | None, male: bool) -> None:
    assert is_male(gender) is male


def test_the_markers_keep_the_persona_form() -> None:
    assert gendered(RULE, "female") == "Ты сама набрала его: ты свободна. {topic}"
    assert gendered(RULE, "male") == "Ты сам набрал его: ты свободен. {topic}"
    assert both_forms(RULE) == "Ты сама набрала/сам набрал его: ты свободна/свободен. {topic}"
    assert gendered("без пометок [фото] {x} a|b", "male") == "без пометок [фото] {x} a|b"


def test_the_gender_fact() -> None:
    assert self_gender_line("male").startswith("Ты мужчина: о себе всегда говори в мужском роде")
    assert self_gender_line("female").startswith("Ты женщина: о себе всегда говори в женском")


@pytest.mark.parametrize("rules", [FORMAT_RULES, CALL_RULES, CALL_OUT_RULES])
def test_every_marker_in_the_rules_is_whole(rules: str) -> None:
    """A broken marker would reach the model as is: after resolving, no bracket is left."""
    assert MARKER.search(rules)
    for gender in ("male", "female"):
        assert "⟨" not in gendered(rules, gender) and "⟩" not in gendered(rules, gender)
    assert "⟨" not in both_forms(rules)
