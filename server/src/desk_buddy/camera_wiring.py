"""The camera's wiring: the hub, presence, the face detector, the look driver and the
welcome back, tied together for __main__.

Everything here runs on the event loop: the hub's frames and detaches, presence and its
changes, the once-a-second tick, and the settings hooks (posted to the loop if a hook ever
runs on another thread). Only the face detector runs elsewhere, on PresenceRunner's worker
thread, and its model loads off the loop at startup (load_detector). Without a detector
presence is off: the stream stays off, the eyes never sleep for being away and never
follow, and everything else (the look tool, the snapshots) works as usual.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from desk_buddy.camera import CameraHub
from desk_buddy.config import Settings
from desk_buddy.events import NULL_BUS
from desk_buddy.presence import Detector, Presence, PresenceRunner, PresenceView
from desk_buddy.vision import FaceDetector, find_model

log = logging.getLogger(__name__)

MINUTE = 60.0  # the settings are in minutes; presence counts seconds
TICK_SECONDS = 1.0  # presence.tick: away happens even when frames stop


def load_detector(models_dir: str | Path | None = None) -> Detector | None:
    """The face detector, its model downloaded once (find_model checks its hash).
    Blocking: call it off the event loop. None, with one warning, if it can't be had."""
    try:
        return FaceDetector(find_model(models_dir))
    except Exception as exc:
        log.warning("Presence: off (the face detector didn't load: %s)", str(exc)[:300])
        return None


class CameraWiring:
    """Makes the hub and presence, and connects them:

    - frames go to the detector (PresenceRunner) only while CAMERA is on and a detector
      loaded; the stream is asked for only then too;
    - presence changes go to the look driver; an arrival after at least
      PRESENCE_GREET_AFTER away queues the welcome back, and leaving withdraws a waiting one;
    - CAMERA off, or the camera going, resets presence to unknown (never asleep for it);
    - the settings hooks apply CAMERA, EYES_FOLLOW, PRESENCE_* and CAMERA_FLIP/ROTATE at
      once.

    `settings` reads the newest settings (LiveSettings.latest); `welcome_back` and
    `cancel_welcome` are the orchestrator's, looked up when called (it is made later)."""

    def __init__(
        self,
        settings: Callable[[], Settings],
        *,
        loop: asyncio.AbstractEventLoop,
        look_driver: Any,
        welcome_back: Callable[[], None],
        cancel_welcome: Callable[[], None],
        bus: Any = NULL_BUS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._loop = loop
        self._look_driver = look_driver
        self._welcome_back = welcome_back
        self._cancel_welcome = cancel_welcome
        self._clock = clock
        self.hub = CameraHub(bus, clock=clock, on_frame=self._on_frame, on_detach=self._on_detach)
        s = settings()
        self.presence = Presence(
            clock=clock,
            away_after=s.presence_away * MINUTE,
            greet_after=s.presence_greet_after * MINUTE,
            on_change=self._on_change,
        )
        self.runner: PresenceRunner | None = None
        self._tick_handle: asyncio.TimerHandle | None = None
        self._stopped = False
        self._here: bool | None = None  # the last view's `here`

    @property
    def presence_on(self) -> bool:
        """Whether a face detector loaded (presence can work at all)."""
        return self.runner is not None

    def set_detector(self, detector: Detector | None) -> None:
        """The detector load_detector gave (None: presence off). Before start()."""
        if self.runner is not None:
            self.runner.close()
        self.runner = PresenceRunner(detector, self.presence, self._loop) if detector else None

    def start(self) -> None:
        """On the loop: the settings as they are now go to the hub and the look driver, and
        the tick starts (only with a detector)."""
        s = self._settings()
        self._look_driver.set_follow(s.eyes_follow)
        self.hub.set_config(s.camera_flip, s.camera_rotate)
        self.hub.set_stream(self._wants_stream(s))
        if self.runner is not None:
            log.info("Presence: %s", "on" if s.camera else "off (the camera switch is off)")
            self._schedule_tick()

    def stop(self) -> None:
        """At shutdown: the tick ends and the detector takes no more frames."""
        self._stopped = True
        if self._tick_handle is not None:
            self._tick_handle.cancel()
            self._tick_handle = None
        if self.runner is not None:
            self.runner.close()

    # --- the settings hook (LiveSettings.on_now) ---

    def on_settings_now(self, old: Settings, new: Settings) -> None:
        """A dashboard change, applied at once on the event loop."""
        keys = (
            "camera",
            "eyes_follow",
            "presence_away",
            "presence_greet_after",
            "camera_flip",
            "camera_rotate",
        )
        if all(getattr(old, k) == getattr(new, k) for k in keys):
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self._loop:
            self._apply(old, new)
            return
        try:
            self._loop.call_soon_threadsafe(self._apply, old, new)
        except RuntimeError:  # the loop is closed: shutting down
            log.debug("Camera settings not applied: the event loop is closed")

    def _apply(self, old: Settings, new: Settings) -> None:
        if (old.presence_away, old.presence_greet_after) != (
            new.presence_away,
            new.presence_greet_after,
        ):
            self.presence.configure(new.presence_away * MINUTE, new.presence_greet_after * MINUTE)
        if old.eyes_follow != new.eyes_follow:
            self._look_driver.set_follow(new.eyes_follow)
        if (old.camera_flip, old.camera_rotate) != (new.camera_flip, new.camera_rotate):
            self.hub.set_config(new.camera_flip, new.camera_rotate)
        if old.camera != new.camera:
            self.hub.set_stream(self._wants_stream(new))
            if not new.camera:
                self.presence.reset()  # unknown: the eyes never sleep for it
            if self.runner is not None:
                log.info("Presence: %s", "on" if new.camera else "off (the camera switch is off)")

    def _wants_stream(self, settings: Settings) -> bool:
        return bool(settings.camera) and self.runner is not None

    # --- the hub's hooks ---

    def _on_frame(self, pixels: bytes, now: float) -> None:
        if self.runner is not None and self._settings().camera:
            self.runner.submit(pixels, now)

    def _on_detach(self) -> None:
        self.presence.reset()

    # --- presence ---

    def _on_change(self, view: PresenceView) -> None:
        self._look_driver.on_presence(view)  # never raises
        left = view.here is False and self._here is not False
        self._here = view.here
        if left:  # only on the change: a gaze while away isn't leaving again
            self._cancel_welcome()
        elif self.presence.wants_greeting(view):
            self._welcome_back()

    def _schedule_tick(self) -> None:
        if not self._stopped:
            self._tick_handle = self._loop.call_later(TICK_SECONDS, self._tick)

    def _tick(self) -> None:
        try:
            self.presence.tick(self._clock())
        except Exception:
            log.exception("Presence: the tick failed")
        self._schedule_tick()
