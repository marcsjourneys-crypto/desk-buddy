"""Presence: is the user at the desk, and where is their face?

Presence turns the face detector's results (vision.Face boxes in the camera's 160x120
colour frames) into a PresenceView and calls on_change(view) whenever `here` or the gaze
changes. It is pure apart from its injected clock (the default `now`) and not thread-safe:
everything is called on the event loop. PresenceRunner runs the detector on a worker
thread and hands each result back to the loop.

The states (`here`):

- None, unknown: no camera, the camera switch off, or frames but no decision yet. Never
  treated as away. reset() goes back to it.
- True, here: more than half of the frames in the last WINDOW seconds, and at least 2,
  have a face. It stays True through brief dropouts, until no face has been seen for
  `away_after` seconds.
- False, away: no face for `away_after` seconds, checked on every frame and by tick(now)
  (called every second, so away happens even when frames stop). After unknown, frames with
  no face become away only `away_after` after the first frame, never at once, so a camera
  that starts with the user absent sleeps after `away_after` like any other absence.

`arrived_after` is set only on the change from away to here: the seconds since the last
face seen before the user went away (or since the first frame, if no face was ever seen).
A lone face while away (a false detection) neither brings the user back nor shortens it.
The first "here" after unknown has no arrived_after, so CARL never greets at startup.
wants_greeting(view) says whether the absence was at least `greet_after` (0 = never).

The gaze is gaze_offset() of the moving average of the largest face's centre over the
last GAZE_FRAMES frames with a face, rounded to 0.1 px: the offset the look driver adds
to the look's own gaze_x/gaze_y. It is None when no face was seen for GAZE_HOLD seconds
(the eyes ease back), and the average starts afresh after that.

The sign of gaze_y: in the eye maths (firmware eye_model.h and dashboard eyes.js) the
eye's centre is drawn at `SC + gaze_y` in screen coordinates, so positive gaze_y moves
the pupils down (the happy preset's +20 "nudges it down"). A face low in the picture
(cy > 60) gives a positive gy, so CARL looks down at it.
"""

from __future__ import annotations

import logging
import threading
from collections import deque
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Protocol

import numpy as np

from desk_buddy.vision import FRAME_H, FRAME_W, Face, rgb565_to_bgr

log = logging.getLogger(__name__)

WINDOW = 1.0  # seconds of frames that decide "here"
MIN_FACE_FRAMES = 2  # and at least this many of them with a face
GAZE_FRAMES = 3  # the gaze averages the largest face's centre over this many frames
# Seconds without a face before the gaze is None: one dropped frame at 4/s keeps it.
GAZE_HOLD = 0.75
GAZE_MAX = 40.0  # px: the gaze offset at the frame's edge
GAZE_DECIMALS = 1  # gaze compared (and reported) rounded to 0.1 px


@dataclass(frozen=True)
class PresenceView:
    """here: True, False (away) or None (unknown). gaze: (gx, gy), the offset in px to add
    to the look's gaze_x/gaze_y (see gaze_offset), or None with no face lately.
    arrived_after: the absence in seconds, only on the change from away to here."""

    here: bool | None
    gaze: tuple[float, float] | None
    arrived_after: float | None


UNKNOWN = PresenceView(here=None, gaze=None, arrived_after=None)


def gaze_offset(cx: float, cy: float) -> tuple[float, float]:
    """A face centre in the 160x120 frame -> the eyes' gaze offset in px, each within
    +-GAZE_MAX. Mirrored left-right: the user on the picture's right is on CARL's right,
    so he looks to his right, the screen's left (negative gaze_x). Positive gaze_y moves
    the pupils down, so a face low in the picture makes him look down."""
    nx = (cx - FRAME_W / 2) / (FRAME_W / 2)
    ny = (cy - FRAME_H / 2) / (FRAME_H / 2)
    return _clamp(-GAZE_MAX * nx), _clamp(GAZE_MAX * ny)


def _clamp(v: float) -> float:
    return max(-GAZE_MAX, min(GAZE_MAX, v)) + 0.0  # + 0.0: never -0.0


class Presence:
    def __init__(
        self,
        *,
        clock: Callable[[], float],
        away_after: float,
        greet_after: float,
        on_change: Callable[[PresenceView], None],
    ) -> None:
        self._clock = clock
        self._away_after = away_after
        self._greet_after = greet_after
        self._on_change = on_change
        self._view = UNKNOWN
        self._gen = 0
        self._clear()

    def _clear(self) -> None:
        self._here: bool | None = None
        self._frames: deque[tuple[float, bool]] = deque()  # (time, had a face)
        self._centres: deque[tuple[float, float]] = deque(maxlen=GAZE_FRAMES)
        self._started: float | None = None  # the first frame since unknown
        self._last_face: float | None = None
        self._absent_since: float | None = None  # set on going away

    @property
    def view(self) -> PresenceView:
        return self._view

    @property
    def generation(self) -> int:
        """Goes up on every reset(), so a detection started before it can be dropped."""
        return self._gen

    def configure(self, away_after: float, greet_after: float) -> None:
        """New settings; the next frame or tick applies them."""
        self._away_after = away_after
        self._greet_after = greet_after

    def wants_greeting(self, view: PresenceView) -> bool:
        """Whether this view is an arrival after at least greet_after away (0 = never)."""
        return (
            self._greet_after > 0
            and view.arrived_after is not None
            and view.arrived_after >= self._greet_after
        )

    def reset(self) -> None:
        """Unknown again: the camera went or was switched off. Results of detections
        started before it are dropped (see generation)."""
        self._gen += 1
        self._clear()
        self._publish(UNKNOWN)

    def feed(self, faces: Sequence[Face], now: float | None = None) -> None:
        """One frame's faces, largest first (FaceDetector.detect's order). `now` is the
        frame's arrival time on the same clock as tick()'s (the loop's monotonic time)."""
        now = self._clock() if now is None else now
        if self._started is None:
            self._started = now
        self._check_away(now)
        if faces:
            if self._last_face is None or now - self._last_face >= GAZE_HOLD:
                self._centres.clear()
            f = faces[0]
            self._centres.append((f.x + f.w / 2, f.y + f.h / 2))
            self._last_face = now
        self._frames.append((now, bool(faces)))
        while self._frames and self._frames[0][0] <= now - WINDOW:
            self._frames.popleft()
        arrived_after = None
        with_face = sum(1 for _, had in self._frames if had)
        if (
            self._here is not True
            and with_face >= MIN_FACE_FRAMES
            and with_face * 2 > len(self._frames)
        ):
            if self._here is False and self._absent_since is not None:
                arrived_after = now - self._absent_since
            self._here = True
        self._publish(self._make_view(now, arrived_after))

    def tick(self, now: float | None = None) -> None:
        """Called every second: away and the gaze lapse happen even with no frames. `now`
        is on the same clock as feed()'s."""
        now = self._clock() if now is None else now
        if self._started is None:
            return
        self._check_away(now)
        self._publish(self._make_view(now, None))

    def _check_away(self, now: float) -> None:
        if self._here is False or self._started is None:
            return
        since = self._last_face if self._last_face is not None else self._started
        if now - since >= self._away_after:
            self._here = False
            self._absent_since = since

    def _make_view(self, now: float, arrived_after: float | None) -> PresenceView:
        gaze = None
        if self._centres and self._last_face is not None and now - self._last_face < GAZE_HOLD:
            cx = sum(c[0] for c in self._centres) / len(self._centres)
            cy = sum(c[1] for c in self._centres) / len(self._centres)
            gx, gy = gaze_offset(cx, cy)
            gaze = (round(gx, GAZE_DECIMALS) + 0.0, round(gy, GAZE_DECIMALS) + 0.0)
        return PresenceView(here=self._here, gaze=gaze, arrived_after=arrived_after)

    def _publish(self, view: PresenceView) -> None:
        if (view.here, view.gaze) == (self._view.here, self._view.gaze):
            return
        self._view = view
        try:
            self._on_change(view)
        except Exception:
            log.exception("Presence: on_change failed")


class Detector(Protocol):
    def detect(self, bgr: np.ndarray) -> list[Face]: ...


class PresenceRunner:
    """Runs the detector on one worker thread. submit() is called on the loop with the
    camera's RGB565 bytes, turned into BGR on the worker (rgb565_to_bgr); a frame
    that arrives while the last is still being processed is dropped. Each result goes back
    to the loop with loop.call_soon_threadsafe and is fed there only if presence.reset()
    hasn't been called since the frame was submitted and the runner isn't closed, so a
    late result never revives a camera that was switched off. Once the loop is closed
    results are dropped silently. A detector failure skips the frame and is logged once
    per kind of exception."""

    def __init__(self, detector: Detector, presence: Presence, loop: Any) -> None:
        self._detector = detector
        self._presence = presence
        self._loop = loop
        self._busy = threading.Lock()
        self._closed = False
        self._failed: set[str] = set()
        self._future: Future[None] | None = None
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="presence")

    def submit(self, pixels: bytes, now: float) -> None:
        if self._closed or not self._busy.acquire(blocking=False):
            return
        gen = self._presence.generation
        try:
            self._future = self._pool.submit(self._work, gen, pixels, now)
        except RuntimeError:  # the pool was shut down
            self._busy.release()

    def _work(self, gen: int, pixels: bytes, now: float) -> None:
        # The worker is free again before the result is posted: the loop may feed it and
        # hand over the next frame at once, which must not find the worker still busy.
        try:
            faces = self._detector.detect(rgb565_to_bgr(pixels))
        except Exception as e:
            self._busy.release()
            kind = type(e).__name__
            if kind not in self._failed:
                self._failed.add(kind)
                log.warning(
                    "Presence: the face detector failed (%s: %s); frame skipped",
                    kind,
                    str(e)[:200],
                )
            return
        except BaseException:
            self._busy.release()
            raise
        self._busy.release()
        if self._closed:
            return
        try:
            # _feed_if still drops it if a reset or close() came after the submit.
            self._loop.call_soon_threadsafe(self._feed_if, gen, faces, now)
        except RuntimeError:  # the loop is closed
            pass

    def _feed_if(self, gen: int, faces: list[Face], now: float) -> None:
        """On the loop: feeds the result unless a reset or close() came after its submit."""
        if self._closed or gen != self._presence.generation:
            return
        self._presence.feed(faces, now)

    def close(self) -> None:
        """Stops taking frames; a detection in flight finishes and its result is dropped."""
        self._closed = True
        # One worker and submit() refuses while busy, so nothing is ever queued: the
        # cancel only matters in theory (a cancelled job would never release _busy, but
        # the runner is closed by then).
        self._pool.shutdown(wait=False, cancel_futures=True)

    def _wait_idle(self, timeout: float = 5.0) -> None:
        """Tests: wait for the frame in flight, if any."""
        if self._future is not None:
            self._future.result(timeout)
