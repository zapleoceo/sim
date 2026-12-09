"""Lossless JSON for model input: preserve field/list order and every character of values."""
from __future__ import annotations

import json
from typing import Any


def prompt_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
