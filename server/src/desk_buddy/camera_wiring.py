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
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from desk_buddy.camera import CameraHub
from desk_buddy.config import Settings
from desk_buddy.events import NULL_BUS
from desk_buddy.presence import Detector, Presence, PresenceRunner, PresenceView
from desk_buddy.vision import FaceDetector, find_model

log = logging.getLogger(__name__)

MINUTE = 60.0  # the settings are in minutes; presence counts seconds
TICK_SECONDS = 1.0  # presence.tick: away happens even when frames stop
LOAD_DEADLINE = 60.0  # seconds the face model's download and load may take in all


class LookTarget(Protocol):
    """What the wiring needs of the look driver."""

    def set_follow(self, on: bool) -> None: ...

    def on_presence(self, view: PresenceView) -> None: ...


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
    `cancel_welcome` are the orchestrator's, looked up when called (it is made later).
    The detector arrives later, from load_in_background (or attach_detector): startup
    never waits for the model, and until it comes presence is off."""

    def __init__(
        self,
        settings: Callable[[], Settings],
        *,
        loop: asyncio.AbstractEventLoop,
        look_driver: LookTarget,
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
        self._load_task: asyncio.Task[None] | None = None
        # The last view's `here`: only there to spot the change to away.
        self._here: bool | None = None

    @property
    def presence_on(self) -> bool:
        """Whether a face detector loaded (presence can work at all)."""
        return self.runner is not None

    def start(self) -> None:
        """On the loop: the settings as they are now go to the hub and the look driver (the
        stream only once a detector is attached)."""
        s = self._settings()
        self._look_driver.set_follow(s.eyes_follow)
        self.hub.set_config(s.camera_flip, s.camera_rotate)
        self.hub.set_stream(self._wants_stream(s))

    def attach_detector(self, detector: Detector | None) -> None:
        """On the loop: the face detector has loaded (None: it didn't, and presence stays
        off). Makes the runner, asks a camera for the stream if the switch is on, and
        starts the tick."""
        if self._stopped or detector is None:
            return
        if self.runner is not None:
            self.runner.close()
        self.runner = PresenceRunner(detector, self.presence, self._loop)
        s = self._settings()
        self.hub.set_stream(self._wants_stream(s))
        log.info("Presence: %s", "on" if s.camera else "off (the camera switch is off)")
        if self._tick_handle is None:
            self._schedule_tick()

    def load_in_background(
        self, load: Callable[[], Detector | None] = load_detector, deadline: float = LOAD_DEADLINE
    ) -> None:
        """On the loop: load the detector on a thread of its own and attach it when it
        comes. Past `deadline` the result is ignored (one warning) and presence stays off;
        the thread is a daemon, so a hung download never holds up shutdown."""
        self._load_task = self._loop.create_task(self._load(load, deadline))

    async def _load(self, load: Callable[[], Detector | None], deadline: float) -> None:
        done: asyncio.Future[Detector | None] = self._loop.create_future()

        def settle(result: Detector | None, error: BaseException | None) -> None:
            if done.done():
                return
            if error is not None:
                done.set_exception(error)
            else:
                done.set_result(result)

        def work() -> None:
            result, error = None, None
            try:
                result = load()
            except BaseException as exc:  # handed to the loop, never lost
                error = exc
            try:
                self._loop.call_soon_threadsafe(settle, result, error)
            except RuntimeError:  # the loop is closed: shutting down
                pass

        threading.Thread(target=work, name="face-model", daemon=True).start()
        try:
            detector = await asyncio.wait_for(done, deadline)
        except TimeoutError:
            log.warning("Presence: off (the face model took more than %.0f s to load)", deadline)
            return
        except Exception as exc:
            log.warning("Presence: off (the face detector didn't load: %s)", str(exc)[:300])
            return
        self.attach_detector(detector)

    def stop(self) -> None:
        """At shutdown: the model's load is abandoned, the tick ends and the detector
        takes no more frames."""
        self._stopped = True
        if self._load_task is not None:
            self._load_task.cancel()
            self._load_task = None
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
