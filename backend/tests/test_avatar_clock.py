import pytest

from sim.telegram.calls.avatar_clock import AvatarClock, Pose

QUIET = bytes(960)
LOUD = b"\x00\x80" * 480


def test_clock_tracks_audio_without_drift():
    clock = AvatarClock()
    poses = [p for _ in range(100) if (p := clock.played(QUIET))]
    assert poses == [Pose(ms, 0.0) for ms in range(40, 1001, 40)]


def test_peak_survives_until_next_frame_only():
    clock = AvatarClock()
    frames = [LOUD] + [QUIET] * 7
    assert [p for f in frames if (p := clock.played(f))] == [Pose(40, 1.0), Pose(80, 0.0)]


def test_interruption_discards_peak_and_bad_input_does_not_advance():
    clock = AvatarClock()
    clock.played(LOUD)
    assert clock.interrupt() == Pose(10, 0.0)
    with pytest.raises(ValueError):
        clock.played(b"")
    assert [clock.played(QUIET) for _ in range(3)] == [None, None, Pose(40, 0.0)]
