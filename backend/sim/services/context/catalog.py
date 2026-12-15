"""Render the available and previously sent media for a reply, in the persona's local time."""
from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime

from sim.db.models import MediaAsset
from sim.domain.enums import MediaKind
from sim.domain.grammar import gendered
from sim.services.context.facts import stamp
from sim.services.context.render import one_line

KIND_WORDS = {MediaKind.PHOTO: "фото", MediaKind.VIDEO: "видео"}


def catalog_text(available: Iterable[MediaAsset], sent: Iterable[tuple[MediaAsset, datetime]],
                 tz: str, gender: str = "female") -> str:
    lines = [gendered("Можно отправить (ещё не ⟨отправляла|отправлял⟩ в этот чат):", gender)]
    offer = [
        f"- id {asset.id} · {KIND_WORDS.get(asset.kind, 'медиа')} · "
        f"{one_line(asset.caption or asset.description or asset.file_name) or 'без подписи'}"
        + (f" · теги: {', '.join(asset.tags)}" if asset.tags else "")
        for asset in available
    ]
    lines.extend(offer or ["- ничего"])
    sent_lines = [
        f"- {KIND_WORDS.get(asset.kind, 'медиа')} "
        f"«{one_line(asset.caption or asset.description) or 'без подписи'}» — {stamp(at, tz)}"
        for asset, at in sent
    ]
    if sent_lines:
        lines.append(gendered("Уже ⟨отправляла|отправлял⟩ в этот чат (повторно не отправлять):",
                              gender))
        lines.extend(sent_lines)
    return "\n".join(lines)
