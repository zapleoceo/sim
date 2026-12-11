"""Offline regressions: room layout and physically possible light are separate decisions."""

import json
import unittest

from sim.services.frame_critic import UNREADABLE, critic_messages, parse_frame_verdict

BASE = {"ok": True, "interior_ok": True, "anchors": ["window at right"]}


CASES = [
    ({"light_ok": True, "light_evidence": "right window; opposite cheek in shadow"}, True),
    ({"light_ok": False, "light_evidence": "key comes through a solid dark wall"}, False),
    ({"light_ok": True, "light_evidence": " "}, False),
    ({"light_ok": True, "light_evidence": "Не знаю."}, False),
    ({"light_ok": True, "light_evidence": "Неподтверждённый источник справа"}, False),
    ({"light_ok": True, "light_evidence": "Источник света не подтверждён"}, False),
    ({"light_ok": True, "light_evidence": "Right window, but not confirmed"}, False),
    ({"light_ok": True, "light_evidence": "Could not identify the light source"}, False),
    ({"light_ok": True, "light_evidence": "Cannot be determined from the view"}, False),
    ({"light_ok": True, "light_evidence": "Unknown"}, False),
    ({"light_ok": True, "light_evidence": "Right window; the left wall has no lamp"}, True),
    ({}, False),
    ({"light_ok": "true", "light_evidence": "window"}, False),
    ({"light_ok": None, "light_evidence": "unknown"}, False),
    ({"light_ok": True, "light_evidence": "window", "anchors": []}, False),
    ({"light_ok": True, "light_evidence": "window", "interior_ok": False}, False),
]


class TestVenueLight(unittest.TestCase):
    def test_venue_light_verdict(self):
        for extra, expected in CASES:
            with self.subTest(extra=extra):
                verdict = parse_frame_verdict(
                    json.dumps(BASE | extra), strict=True, check_light=True,
                )
                self.assertIs(verdict.ok, expected)


def test_ordinary_and_home_keep_the_old_schema():
    assert parse_frame_verdict(json.dumps(BASE), strict=True).ok
    assert parse_frame_verdict("{}", strict=True, check_light=True).reason == UNREADABLE
    assert parse_frame_verdict("garbled").ok


def test_only_explicit_venue_gets_light_check():
    args = {"asked": "photo", "task": "portrait", "frame": (b"x", "image/png"),
            "rooms": [(b"z", "image/png")], "interior": "set"}

    def prompt(venue, lighting):
        msgs = critic_messages("check", **args, venue=venue, lighting=lighting)
        return "\n".join(part.text for msg in msgs for part in msg.parts if part.text)

    assert "light_ok" in prompt(True, "window at right")
    assert "window at right" in prompt(True, "window at right")
    assert "light_ok" not in prompt(True, "")
    assert "light_ok" not in prompt(False, "unused")
    assert "unused" not in prompt(False, "unused")
