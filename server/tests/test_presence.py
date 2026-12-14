"""Presence: here/away from fake detections, the gaze maths, and the detector runner."""

from __future__ import annotations

import logging
import threading

import numpy as np
import pytest

from desk_buddy.presence import (
    GAZE_HOLD,
    Presence,
    PresenceRunner,
    PresenceView,
    gaze_offset,
)
from desk_buddy.vision import Face

AWAY = 180.0
GREET = 600.0
STEP = 0.25  # 4 frames a second


def face(cx: float = 80.0, cy: float = 60.0, size: float = 20.0) -> Face:
    return Face(cx - size / 2, cy - size / 2, size, size, 0.9)


class Rig:
    def __init__(self, away: float = AWAY, greet: float = GREET) -> None:
        self.views: list[PresenceView] = []
        self.now = 0.0
        self.p = Presence(
            clock=lambda: self.now, away_after=away, greet_after=greet, on_change=self.views.append
        )

    def frames(self, n: int, faces: list[Face] | None) -> None:
        """n frames at 4 a second, each with `faces` (None or [] = no face)."""
        for _ in range(n):
            self.p.feed(list(faces or []), self.now)
            self.now += STEP

    @property
    def view(self) -> PresenceView | None:
        return self.views[-1] if self.views else None


def here_rig() -> Rig:
    r = Rig()
    r.frames(4, [face()])
    assert r.view.here is True
    return r


def away_rig() -> Rig:
    r = here_rig()
    r.now += AWAY
    r.p.tick(r.now)
    assert r.view.here is False
    return r


# --- the gaze maths ----------------------------------------------------------------------


def test_gaze_offset_centre_is_zero():
    assert gaze_offset(80, 60) == (0.0, 0.0)


def test_gaze_offset_is_mirrored_left_right():
    assert gaze_offset(160, 60) == (-40.0, 0.0)
    assert gaze_offset(0, 60) == (40.0, 0.0)


def test_gaze_offset_low_in_the_picture_looks_down():
    # Positive gaze_y moves the pupils down the screen (eye_model.h / eyes.js: cy = SC + gaze_y).
    assert gaze_offset(80, 120) == (0.0, 40.0)
    assert gaze_offset(80, 0) == (0.0, -40.0)


def test_gaze_offset_clamps():
    assert gaze_offset(400, -300) == (-40.0, -40.0)
    assert gaze_offset(-400, 300) == (40.0, 40.0)


# --- here --------------------------------------------------------------------------------


def test_nothing_before_frames():
    r = Rig()
    r.p.tick(10_000.0)
    assert r.views == []


def test_here_by_the_second_face_after_unknown():
    r = Rig()
    r.frames(1, [face()])
    assert r.view.here is None  # one frame is not enough
    r.frames(1, [face()])
    assert r.view.here is True
    assert r.view.arrived_after is None  # no greeting on first sight


def test_here_after_three_frames_with_faces_when_coming_back():
    r = away_rig()
    r.frames(4, None)  # a second of empty frames fills the window
    r.frames(2, [face()])
    assert r.view.here is False
    r.frames(1, [face()])
    assert r.view.here is True


def test_largest_face_drives_the_gaze():
    r = Rig()
    r.frames(3, [face(160, 60, 40), face(0, 60, 10)])
    assert r.view.gaze == (-40.0, 0.0)


def test_one_frame_dropout_does_not_leave_or_drop_the_gaze():
    r = here_rig()
    before = len(r.views)
    r.frames(1, None)
    assert len(r.views) == before
    assert r.view.here is True and r.view.gaze == (0.0, 0.0)


def test_gaze_smooths_over_three_faces():
    r = here_rig()  # four centred faces
    r.frames(1, [face(160, 60)])
    assert r.view.gaze == pytest.approx((-13.3, 0.0))
    r.frames(1, [face(160, 60)])
    assert r.view.gaze == pytest.approx((-26.7, 0.0))
    r.frames(1, [face(160, 60)])
    assert r.view.gaze == (-40.0, 0.0)


def test_one_dropped_frame_keeps_the_smoothing():
    r = here_rig()  # four centred faces
    r.frames(1, None)  # one frame dropped at 4 a second
    r.frames(1, [face(160, 60)])
    assert r.view.gaze == pytest.approx((-13.3, 0.0))  # averaged with the earlier faces


def test_gaze_gone_after_gaze_hold_without_a_face_but_still_here():
    r = here_rig()
    last_face = r.now - STEP
    r.p.tick(last_face + GAZE_HOLD - 0.01)
    assert r.view.gaze == (0.0, 0.0)
    r.p.tick(last_face + GAZE_HOLD)
    assert r.view == PresenceView(here=True, gaze=None, arrived_after=None)


def test_gaze_starts_fresh_after_it_was_gone():
    r = here_rig()
    r.now += 1.0
    r.frames(1, [face(160, 60)])
    assert r.view.gaze == (-40.0, 0.0)  # not averaged with the old centred faces


def test_on_change_only_on_change():
    r = Rig()
    r.frames(20, [face()])
    # the gaze follows from the first face; "here" needs a second
    assert r.views == [
        PresenceView(here=None, gaze=(0.0, 0.0), arrived_after=None),
        PresenceView(here=True, gaze=(0.0, 0.0), arrived_after=None),
    ]


def test_tiny_moves_under_a_tenth_of_a_pixel_send_nothing():
    r = here_rig()
    before = len(r.views)
    r.frames(3, [face(80.01, 60.01)])
    assert len(r.views) == before


def test_a_callback_that_raises_is_logged_and_the_state_kept(caplog):
    def boom(view):
        raise RuntimeError("x")

    p = Presence(clock=lambda: 0.0, away_after=AWAY, greet_after=GREET, on_change=boom)
    with caplog.at_level(logging.ERROR):
        p.feed([face()], 0.0)
        p.feed([face()], 0.25)
    assert "on_change failed" in caplog.text
    assert p.view.here is True


# --- away --------------------------------------------------------------------------------


def test_away_exactly_at_away_after_by_tick():
    r = here_rig()
    last_face = r.now - STEP
    r.p.tick(last_face + AWAY - 0.01)
    assert r.view.here is True
    r.p.tick(last_face + AWAY)
    assert r.view == PresenceView(here=False, gaze=None, arrived_after=None)


def test_away_exactly_at_away_after_by_frames():
    r = here_rig()
    last_face = r.now - STEP
    r.p.feed([], last_face + AWAY - 0.01)
    assert r.view.here is True
    r.p.feed([], last_face + AWAY)
    assert r.view.here is False


def test_a_lone_face_while_away_does_not_come_back():
    r = away_rig()
    r.frames(4, None)
    r.frames(1, [face()])
    r.frames(3, None)
    assert r.view.here is False


def test_unknown_never_sleeps():
    r = Rig()
    r.p.tick(AWAY * 10)
    assert r.views == []
    assert r.p.view.here is None


def test_no_face_from_the_start_is_away_only_after_away_after():
    r = Rig()
    r.frames(1, None)
    start = 0.0
    r.p.feed([], start + AWAY - 0.01)
    r.p.tick(start + AWAY - 0.01)
    assert r.views == []  # still unknown, never away at once
    r.p.tick(start + AWAY)
    assert r.view == PresenceView(here=False, gaze=None, arrived_after=None)


# --- arrived_after -----------------------------------------------------------------------


def test_arrived_after_is_the_absence_on_coming_back():
    r = here_rig()
    last_face = r.now - STEP
    r.now = last_face + 900.0
    r.frames(2, [face()])
    assert r.view.here is True
    # the window was empty, so the second face of the arrival, 0.25 s later, makes it here
    assert r.view.arrived_after == pytest.approx(900.0 + STEP)
    r.frames(1, [face(120, 60)])
    assert r.view.here is True and r.view.arrived_after is None


def test_arrived_after_counts_from_the_camera_start_if_never_seen():
    r = Rig()
    r.frames(1, None)
    r.now = 1000.0
    r.p.tick(r.now)
    assert r.view.here is False
    r.frames(2, [face()])
    assert r.view.arrived_after == pytest.approx(1000.0 + STEP)


def test_arrived_after_ignores_a_lone_face_while_away():
    r = here_rig()
    last_face = r.now - STEP
    r.now = last_face + 400.0
    r.frames(1, [face()])  # a false positive while away
    r.now = last_face + 900.0
    r.frames(2, [face()])
    assert r.view.arrived_after == pytest.approx(900.0 + STEP)


def test_wants_greeting():
    r = Rig()
    assert r.p.wants_greeting(PresenceView(True, None, GREET + 1))
    assert not r.p.wants_greeting(PresenceView(True, None, None))
    assert not r.p.wants_greeting(PresenceView(True, None, GREET - 1))
    assert r.p.wants_greeting(PresenceView(True, None, GREET))


# --- reset and configure -----------------------------------------------------------------


def test_reset_is_unknown_again_and_no_greeting_after():
    r = away_rig()
    r.p.reset()
    assert r.view == PresenceView(here=None, gaze=None, arrived_after=None)
    r.now += 5000.0
    r.frames(2, [face()])
    assert r.view.here is True and r.view.arrived_after is None


def test_reset_when_unknown_sends_nothing():
    r = Rig()
    r.p.reset()
    assert r.views == []


def test_reset_forgets_the_no_face_timer():
    r = Rig()
    r.frames(1, None)
    r.p.reset()
    r.p.tick(AWAY * 2)
    assert r.views == []


def test_configure_changes_away_and_greet():
    r = here_rig()
    last_face = r.now - STEP
    r.p.configure(away_after=10.0, greet_after=20.0)
    r.p.tick(last_face + 10.0)
    assert r.view.here is False
    assert r.p.wants_greeting(PresenceView(True, None, 20.0))
    assert not r.p.wants_greeting(PresenceView(True, None, 19.0))


def test_greet_after_zero_means_never():
    r = Rig(greet=0.0)
    assert not r.p.wants_greeting(PresenceView(True, None, 0.0))
    assert not r.p.wants_greeting(PresenceView(True, None, 10_000.0))


# --- the runner --------------------------------------------------------------------------


class FakeLoop:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.called = threading.Event()
        self.closed = False

    def call_soon_threadsafe(self, fn, *args):
        if self.closed:
            raise RuntimeError("Event loop is closed")
        self.calls.append((fn, args))
        self.called.set()

    def run(self) -> None:
        """Runs the queued callbacks, as the loop would."""
        calls, self.calls = self.calls, []
        for fn, args in calls:
            fn(*args)

    def fed(self) -> list[tuple]:
        """(faces, now) of each queued result."""
        return [args[-2:] for _, args in self.calls]


class BlockingDetector:
    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.seen: list[np.ndarray] = []

    def detect(self, bgr):
        self.seen.append(bgr)
        self.started.set()
        assert self.release.wait(5)
        return [face()]


PIXELS = bytes(range(256)) * 150  # 160x120 RGB565, two bytes a pixel


def test_runner_detects_on_a_worker_and_feeds_on_the_loop():
    det = BlockingDetector()
    det.release.set()
    p = Presence(clock=lambda: 0.0, away_after=AWAY, greet_after=GREET, on_change=lambda v: None)
    loop = FakeLoop()
    runner = PresenceRunner(det, p, loop)
    try:
        runner.submit(PIXELS, 1.5)
        assert loop.called.wait(5)
        assert loop.fed() == [([face()], 1.5)]
        assert det.seen[0].shape == (120, 160, 3) and det.seen[0].dtype == np.uint8
        # Pixel (0, 1) is bytes 02 03: 0x0203, so r=0, g=16, b=3, as BGR 24, 65, 0.
        assert tuple(det.seen[0][0, 1]) == (24, 65, 0)
    finally:
        runner.close()


def test_runner_drops_a_frame_while_busy():
    det = BlockingDetector()
    loop = FakeLoop()
    p = Presence(clock=lambda: 0.0, away_after=AWAY, greet_after=GREET, on_change=lambda v: None)
    runner = PresenceRunner(det, p, loop)
    try:
        runner.submit(PIXELS, 1.0)
        assert det.started.wait(5)
        runner.submit(PIXELS, 1.25)  # dropped
        det.release.set()
        assert loop.called.wait(5)
        loop.called.clear()
        det.started.clear()
        runner._wait_idle()
        runner.submit(PIXELS, 1.5)  # the worker is free again
        assert loop.called.wait(5)
        assert [now for _, now in loop.fed()] == [1.0, 1.5]
        assert len(det.seen) == 2
    finally:
        runner.close()


def test_runner_survives_a_detector_exception_and_logs_once(caplog):
    class Flaky:
        def __init__(self) -> None:
            self.n = 0
            self.done = threading.Event()

        def detect(self, bgr):
            self.n += 1
            if self.n <= 2:
                self.done.set()
                raise ValueError("bad")
            return []

    det = Flaky()
    loop = FakeLoop()
    p = Presence(clock=lambda: 0.0, away_after=AWAY, greet_after=GREET, on_change=lambda v: None)
    runner = PresenceRunner(det, p, loop)
    try:
        with caplog.at_level(logging.WARNING):
            for t in (1.0, 2.0):
                det.done.clear()
                runner.submit(PIXELS, t)
                assert det.done.wait(5)
                runner._wait_idle()
            runner.submit(PIXELS, 3.0)
            assert loop.called.wait(5)
        assert loop.fed() == [([], 3.0)]
        assert caplog.text.count("ValueError") == 1
    finally:
        runner.close()


def test_runner_drops_silently_when_the_loop_is_closed(caplog):
    det = BlockingDetector()
    det.release.set()
    loop = FakeLoop()
    loop.closed = True
    p = Presence(clock=lambda: 0.0, away_after=AWAY, greet_after=GREET, on_change=lambda v: None)
    runner = PresenceRunner(det, p, loop)
    try:
        with caplog.at_level(logging.WARNING):
            runner.submit(PIXELS, 1.0)
            assert det.started.wait(5)
            runner._wait_idle()
        assert caplog.text == ""
    finally:
        runner.close()


def test_runner_close_is_clean_and_later_frames_are_dropped():
    det = BlockingDetector()
    loop = FakeLoop()
    p = Presence(clock=lambda: 0.0, away_after=AWAY, greet_after=GREET, on_change=lambda v: None)
    runner = PresenceRunner(det, p, loop)
    runner.submit(PIXELS, 1.0)
    assert det.started.wait(5)
    runner.close()
    det.release.set()
    runner._wait_idle()
    runner.submit(PIXELS, 2.0)
    runner.close()  # twice is fine
    assert loop.calls == []  # the in-flight result is dropped after close
    assert len(det.seen) == 1


def test_a_result_in_flight_during_reset_is_dropped():
    views = []
    p = Presence(clock=lambda: 0.0, away_after=AWAY, greet_after=GREET, on_change=views.append)
    det = BlockingDetector()
    loop = FakeLoop()
    runner = PresenceRunner(det, p, loop)
    try:
        runner.submit(PIXELS, 1.0)
        assert det.started.wait(5)
        p.reset()  # the camera was switched off
        det.release.set()
        runner._wait_idle()
        loop.run()
        p.tick(1.0 + AWAY * 2)
        assert p.view.here is None
        assert views == []
    finally:
        runner.close()


def test_a_result_after_close_is_dropped_on_the_loop():
    p = Presence(clock=lambda: 0.0, away_after=AWAY, greet_after=GREET, on_change=lambda v: None)
    det = BlockingDetector()
    det.release.set()
    loop = FakeLoop()
    runner = PresenceRunner(det, p, loop)
    runner.submit(PIXELS, 1.0)
    assert loop.called.wait(5)
    runner.close()
    loop.run()
    p.tick(1.0 + AWAY * 2)
    assert p.view.here is None


def test_results_still_feed_after_a_reset():
    p = Presence(clock=lambda: 0.0, away_after=AWAY, greet_after=GREET, on_change=lambda v: None)
    det = BlockingDetector()
    det.release.set()
    loop = FakeLoop()
    runner = PresenceRunner(det, p, loop)
    try:
        p.reset()
        for t in (1.0, 1.25):
            loop.called.clear()
            runner.submit(PIXELS, t)
            assert loop.called.wait(5)
            runner._wait_idle()
        loop.run()
        assert p.view.here is True
    finally:
        runner.close()


def test_a_long_detector_error_is_trimmed_in_the_log(caplog):
    class Loud:
        def __init__(self) -> None:
            self.done = threading.Event()

        def detect(self, bgr):
            self.done.set()
            raise ValueError("x" * 1000)

    det = Loud()
    p = Presence(clock=lambda: 0.0, away_after=AWAY, greet_after=GREET, on_change=lambda v: None)
    runner = PresenceRunner(det, p, FakeLoop())
    try:
        with caplog.at_level(logging.WARNING):
            runner.submit(PIXELS, 1.0)
            assert det.done.wait(5)
            runner._wait_idle()
        assert "x" * 200 in caplog.text and "x" * 201 not in caplog.text
    finally:
        runner.close()


def test_runner_is_free_before_its_result_reaches_the_loop():
    """The next frame may arrive as soon as the result is fed: the worker must not
    still look busy then, or that frame is dropped."""
    det = BlockingDetector()
    det.release.set()
    p = Presence(clock=lambda: 0.0, away_after=AWAY, greet_after=GREET, on_change=lambda v: None)
    busy_when_posted = []

    class RecordingLoop(FakeLoop):
        def call_soon_threadsafe(self, fn, *args):
            busy_when_posted.append(runner._busy.locked())
            super().call_soon_threadsafe(fn, *args)

    loop = RecordingLoop()
    runner = PresenceRunner(det, p, loop)
    try:
        runner.submit(PIXELS, 1.0)
        assert loop.called.wait(5)
        runner._wait_idle()
        assert busy_when_posted == [False]
    finally:
        runner.close()


def test_runner_is_free_again_after_a_detector_exception():
    class Broken:
        def detect(self, bgr):
            raise ValueError("bad")

    p = Presence(clock=lambda: 0.0, away_after=AWAY, greet_after=GREET, on_change=lambda v: None)
    runner = PresenceRunner(Broken(), p, FakeLoop())
    try:
        runner.submit(PIXELS, 1.0)
        runner._wait_idle()
        assert not runner._busy.locked()
    finally:
        runner.close()
