"""Her grammatical gender in the texts the models read (docs/context.md, «Род персонажа»).

The fixed rules (sim/services/context/instructions.py) speak to the persona in the second person,
and Russian marks the gender of «ты» in past-tense verbs and short adjectives («ты занята» /
«ты занят»). Such words are written as one marker with both forms, feminine first:
`⟨занята|занят⟩`; `gendered` keeps the form of the persona's `gender`. A male persona read
rules written for Marina and called himself «скинула» on a call (2026-12-06).

The marker brackets (U+27E8, U+27E9) never occur in prompts, chats or JSON, so a text without
markers passes through unchanged."""
from __future__ import annotations

import re

MALE = "male"
MARKER = re.compile(r"⟨([^|⟨⟩]*)\|([^|⟨⟩]*)⟩")


def is_male(gender: str | None) -> bool:
    return (gender or "").strip().lower() == MALE


def gendered(text: str, gender: str | None) -> str:
    """`text` with every `⟨female|male⟩` marker replaced by the form of `gender`; anything but
    «male» reads as female, the persona default."""
    form = 2 if is_male(gender) else 1
    return MARKER.sub(lambda match: match.group(form), text)


def both_forms(text: str) -> str:
    """For people reading the rules (the agent cards): `⟨занята|занят⟩` -> «занята/занят»."""
    return MARKER.sub(lambda match: f"{match.group(1)}/{match.group(2)}", text)


def self_gender_line(gender: str | None) -> str:
    """The fact the models get first: how she speaks about herself."""
    if is_male(gender):
        return ("Ты мужчина: о себе всегда говори в мужском роде («я сделал», «я занят», "
                "«я скинул»).")
    return ("Ты женщина: о себе всегда говори в женском роде («я сделала», «я занята», "
            "«я скинула»).")
