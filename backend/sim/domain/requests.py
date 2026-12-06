"""What a client asks for in so many words (docs/reply.md, «Просьбы «пришли / покажи»»).

The owner, 2026-12-06: asked five times «пришли кадр с телека», СимДима answered with a guessing
game, «забей», «я уже умываюсь» — a rule in the prompt did not help: the model held the game
from the chat and its «busy» scene. A direct request for a photo is now checked in code
(sim/services/plan_check.py): a plan without a photo goes back to the model once."""
from __future__ import annotations

import re

# The thing asked for and a word that asks for it, in either order, in one message.
PHOTO_WORDS = r"(?:фот\w*|кадр\w*|селфи|снимо?к\w*|скрин\w*|картинк\w*)"
ASK_WORDS = (r"(?:пришли\w*|присыла\w*|скинь\w*|скинешь|кинь\w*|покажи\w*|показать|отправь\w*|"
             r"сфоткай\w*|сфотографируй\w*|сними\b|жду|нужен|нужна|нужно|хочу|давай|можно)")
PHOTO_REQUEST = re.compile(rf"\b{ASK_WORDS}\b.*\b{PHOTO_WORDS}|\b{PHOTO_WORDS}.*\b{ASK_WORDS}\b",
                           re.IGNORECASE)


def asks_for_photo(text: str) -> bool:
    """«Пришли кадр с телека», «жду кадр», «скинь фотку?» — yes; «красивое фото», «я скинул
    фото» — no."""
    return PHOTO_REQUEST.search(text) is not None
