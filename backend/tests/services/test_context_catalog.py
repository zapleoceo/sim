"""The reply catalog is part of the model prompt. Keep its text and old imports stable."""
from datetime import UTC, datetime

import pytest

from sim.db.models import MediaAsset
from sim.domain.enums import MediaKind
from sim.services.context import builder, catalog


def test_builder_exposes_the_same_catalog() -> None:
    assert builder.catalog_text is catalog.catalog_text
    assert builder.KIND_WORDS is catalog.KIND_WORDS


def test_empty_catalog() -> None:
    assert catalog.catalog_text([], [], "UTC") == (
        "Можно отправить (ещё не отправляла в этот чат):\n- ничего"
    )


@pytest.mark.parametrize(("gender", "verb"), [("female", "отправляла"), ("male", "отправлял")])
def test_catalog_separates_choices_from_history(gender: str, verb: str) -> None:
    photo = MediaAsset(id=7, kind=MediaKind.PHOTO, caption=" Утро\n у моря ",
                       description="другая подпись", tags=["лето", "пляж"])
    clip = MediaAsset(id=9, kind=MediaKind.VIDEO, caption="", description="",
                      file_name="вечер.mp4", tags=[])
    sent = MediaAsset(id=11, kind=MediaKind.VIDEO, caption="", description="Закат\nна море")
    at = datetime(2026, 12, 15, 18, 5, tzinfo=UTC)
    assert catalog.catalog_text([photo, clip], [(sent, at)], "Asia/Ho_Chi_Minh", gender) == (
        f"Можно отправить (ещё не {verb} в этот чат):\n"
        "- id 7 · фото · Утро у моря · теги: лето, пляж\n"
        "- id 9 · видео · вечер.mp4\n"
        f"Уже {verb} в этот чат (повторно не отправлять):\n"
        "- видео «Закат на море» — 16.12 01:05"
    )


def test_only_sent_media_hides_id_and_file_name() -> None:
    sent = MediaAsset(id=5, kind=MediaKind.PHOTO, caption="", description="", file_name="a.jpg")
    at = datetime(2026, 12, 15, 18, 5, tzinfo=UTC)
    assert catalog.catalog_text([], [(sent, at)], "UTC") == (
        "Можно отправить (ещё не отправляла в этот чат):\n- ничего\n"
        "Уже отправляла в этот чат (повторно не отправлять):\n"
        "- фото «без подписи» — 15.12 18:05"
    )
