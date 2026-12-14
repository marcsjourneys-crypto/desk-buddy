"""The current look (M9): what the eyes show, worked out on the server and sent to the robot.

LookDriver holds CARL's state, the last reply's emotion and the expression library, and
works out the look with expressions.resolve(). It sends `look` to a robot that announced
`"looks": 1` only when the look changes, and publishes a `look` event (not kept in the
history) for the dashboard's eyes. A save that changes the asleep look sends `sleep_look`.
The welcome looks (sleep_look, then look) go out from server.py through welcome_looks(),
and server.py's on_robot hook calls on_robot() as robots come and go. Only looks the
switch says it delivered count as sent, so an undelivered one is tried again.

The preview (the Eyes tab's "Show on robot") shows a look for a while: only while CARL is
idle with a looks robot connected, at most 10 a second (a later one within 100 ms waits
and only the newest is sent when the 100 ms are up), for at most 60 s after the last one.
It ends, and the real look is sent again, when the state leaves idle, the robot goes or is
replaced, stop_preview() is called, the 60 s run out or a dashboard page closes. While it
runs, state, emotion and library changes update the real look silently.

Presence (the camera, through on_presence()): while the user is away (`here` False) and
CARL is idle, the asleep look is shown; anything else (a wake, the key) shows its own look
as usual. `here` None is unknown and never counts as away. While following is on
(set_follow) and a gaze is known, the gaze offset is added to both eyes' gaze_x/gaze_y
(clamped to the eyes' range) of a shape look while idle, listening or speaking; thinking
and the animations keep their own. The offset moves in GAZE_STEP px steps, only once the
gaze has moved a whole step (so jitter sends nothing), and a look whose only change is
the gaze blends over GAZE_MS. Gaze-only changes go out at most every GAZE_INTERVAL (a
later one waits, and only the newest is sent); a change of state, emotion, library,
robot, follow switch or `here` is sent at once.

Threads: every method is thread-safe (one lock), quick, and never raises. The store's
on_change callback runs on the writer's thread under the store's notify lock, so it takes
no lock and sends nothing: it only hands the work to call_later(0, ...), which must be
thread-safe (loop_call_later() makes one for the event loop). The driver never calls the
store's writers.
"""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import logging
import math
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any, Protocol

from desk_buddy.events import NULL_BUS
from desk_buddy.expressions import (
    RANGES,
    SHAPE,
    ExpressionStore,
    Library,
    Look,
    Params,
    check_look,
    default_library,
    resolve,
)

log = logging.getLogger(__name__)

PREVIEW_INTERVAL = 0.1  # seconds between previews sent: at most 10 a second
PREVIEW_SECONDS = 60.0  # a preview ends this long after the last one
NO_ROBOT = "Connect the robot to show a look on it."
BUSY = "CARL is busy; try again when CARL is idle."
FAILED = "Couldn't show the look."
GAZE_INTERVAL = 0.2  # seconds between gaze-only looks: at most 5 a second
GAZE_STEP = 4  # px: the offset moves in whole steps
GAZE_MS = 150  # the blend of a look whose only change is the gaze
GAZE_STATES = frozenset({"idle", "listening", "speaking"})

Offset = tuple[int, int]
Composed = tuple[Look, Offset | None, Look]  # (base, offset applied or None, look shown)

CallLater = Callable[[float, Callable[[], None]], Any]  # thread-safe; the result is unused


class LookSwitch(Protocol):
    def send_look(self, look: Look) -> bool: ...
    def send_sleep_look(self, look: Look) -> bool: ...


def loop_call_later(loop: asyncio.AbstractEventLoop) -> CallLater:
    """A thread-safe call_later for the driver: fn runs on `loop` after `delay` seconds
    (at the loop's next turn for 0). Never raises; after the loop has closed it does
    nothing. Timers can't be cancelled: the driver ignores the stale ones."""

    def call_later(delay: float, fn: Callable[[], None]) -> None:
        def start() -> None:
            if delay > 0:
                loop.call_later(delay, fn)
            else:
                fn()

        try:
            loop.call_soon_threadsafe(start)
        except RuntimeError:  # the loop has closed (shutdown)
            log.debug("Looks: a timer after the loop closed was dropped")

    return call_later


def _never_raises(fallback: Any = None) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Logs and swallows any exception, returning `fallback` (or what it returns, if it's
    callable). The log line's prefix is the class's LOG_PREFIX ("Looks", "Poses"), and it
    goes to the method's own module's logger, as pose_driver.py uses this too."""

    def wrap(method: Callable[..., Any]) -> Callable[..., Any]:
        method_log = logging.getLogger(method.__module__)

        @functools.wraps(method)
        def safe(self: Any, *args: Any) -> Any:
            try:
                return method(self, *args)
            except Exception:
                prefix = getattr(self, "LOG_PREFIX", type(self).__name__)
                method_log.exception("%s: %s failed", prefix, method.__qualname__)
                return fallback() if callable(fallback) else fallback

        return safe

    return wrap


def _default_welcome() -> tuple[Look, Look]:
    lib = default_library()
    return lib.look(lib.states["asleep"]), resolve(lib, "idle", None, True)


class LookDriver:
    LOG_PREFIX = "Looks"

    def __init__(
        self,
        store: ExpressionStore,
        switch: LookSwitch,
        bus: Any = NULL_BUS,
        *,
        clock: Callable[[], float] = time.monotonic,
        call_later: CallLater,
    ) -> None:
        self._store = store
        self._switch = switch
        self._bus = bus
        self._clock = clock
        self._call_later = call_later
        self._lock = threading.Lock()
        self._lib: Library = default_library()  # read from the store below
        self._state = "idle"
        self._emotion: str | None = None
        self._robot = False  # a robot that takes looks is attached
        # (asleep, look, _delivered then, the look's composition) in a robot's welcome.
        # Trusted at on_robot only if nothing was delivered since: else the old robot got
        # a newer look meanwhile.
        self._welcomed: tuple[Look, Look, int, Composed] | None = None
        self._delivered = 0  # looks and sleep_looks delivered, ever
        self._sent: Look | None = None  # the last look the robot was sent
        self._sleep_sent: Look | None = None  # ...and the last asleep look
        self._published: Look | None = None  # the last look the pages were told about
        # The preview: a session number (bumped at every start and end, so old timers
        # do nothing), the look shown, the newest one waiting for its 100 ms, and when.
        self._session = 0
        self._preview: Look | None = None
        self._waiting: Look | None = None
        self._flush_due = False  # a timer will send _waiting
        self._last_preview = 0.0
        self._deadline = 0.0
        # Presence: here (None unknown), the gaze offset in use (None: no gaze), whether
        # to follow it, and the gaze queue (its own session number, the newest gaze
        # waiting for its interval, and when an offset was last taken).
        self._here: bool | None = None
        self._offset: Offset | None = None
        self._follow = True
        self._gaze_session = 0
        self._gaze_waiting: tuple[float, float] | None = None
        self._gaze_due = False  # a timer will take _gaze_waiting
        self._last_gaze = -math.inf
        # (base, offset, look) of the last real look shown: the look's ms is GAZE_MS when
        # only the offset changed since.
        self._last_real: Composed | None = None
        # The callback first, then the read: a save in between is still followed.
        store.on_change.append(self._on_store_change)
        self._lib = store.current()

    # --- inputs ---

    @_never_raises()
    def on_state(self, state: Any) -> None:
        """The loop's state (a State or its text), next to switch.send_state."""
        name = str(getattr(state, "value", state))
        with self._lock:
            self._state = name
            if self._preview is not None and name != "idle":
                self._end_preview()
            else:
                self._refresh()

    @_never_raises()
    def on_emotion(self, name: str) -> None:
        """The reply's emotion, next to switch.send_emotion."""
        with self._lock:
            self._emotion = name
            self._refresh()

    @_never_raises()
    def on_robot(self, connected: bool, looks: bool) -> None:
        """A robot was attached (call it right after switch.attach, with whether its hello
        announced looks) or went away. Either ends a preview."""
        with self._lock:
            welcomed, self._welcomed = self._welcomed, None
            self._robot = bool(connected and looks)
            if self._robot and welcomed is not None and welcomed[2] == self._delivered:
                self._sleep_sent, self._sent, _, self._last_real = welcomed
            else:  # unknown: send both again, with the look's own blend
                self._sleep_sent = self._sent = None
                self._last_real = None
            if self._preview is not None:
                self._end_preview()
            else:
                self._refresh()

    @_never_raises(_default_welcome)
    def welcome_looks(self) -> tuple[Look, Look]:
        """(the asleep look, the look to show now) for a robot's welcome: create_app's
        `looks` hook. The next on_robot(True, ...) counts them as sent."""
        with self._lock:
            # A new robot shows nothing of ours yet: the look's own blend, not GAZE_MS.
            composed = self._compose(fresh=True)
            asleep, look = self._asleep(), composed[2]
            self._welcomed = (asleep, look, self._delivered, composed)
            return asleep, look

    @_never_raises()
    def on_presence(self, view: Any) -> None:
        """A presence.PresenceView: `here` (None unknown) and the gaze offset (or None)."""
        here = view.here if view.here is None else bool(view.here)
        gaze = _checked_gaze(view.gaze)
        with self._lock:
            if here != self._here:  # at once, with the newest gaze
                self._here = here
                self._gaze_session += 1  # a waiting gaze is dropped
                self._gaze_due = False
                self._take_gaze(gaze)
                return
            if self._gaze_due:  # one is waiting for its interval: the newest wins
                self._gaze_waiting = gaze
                return
            if self._target(gaze) == self._offset:
                return
            since = self._clock() - self._last_gaze
            if since >= GAZE_INTERVAL:
                self._take_gaze(gaze)
            else:
                self._gaze_waiting, self._gaze_due = gaze, True
                self._schedule(GAZE_INTERVAL - since, self._gaze_flush, self._gaze_session)

    @_never_raises()
    def set_follow(self, on: bool) -> None:
        """Whether the eyes follow the gaze (the EYES_FOLLOW setting); applies at once."""
        with self._lock:
            self._follow = bool(on)
            self._refresh()

    @_never_raises()
    def _gaze_flush(self, session: int) -> None:
        with self._lock:
            if session != self._gaze_session or not self._gaze_due:
                return
            self._gaze_due = False
            gaze, self._gaze_waiting = self._gaze_waiting, None
            if self._target(gaze) != self._offset:
                self._take_gaze(gaze)

    def _on_store_change(self, old: Library, new: Library) -> None:
        """On the writer's thread, under the store's notify lock: no lock, no sending."""
        try:
            self._call_later(0, functools.partial(self._library_changed, new))
        except Exception:
            log.exception("Looks: couldn't follow a library change")

    @_never_raises()
    def _library_changed(self, new: Library) -> None:
        with self._lock:
            self._lib = new
            self._refresh()

    # --- the preview ---

    @property
    def robot_looks(self) -> bool:
        """Whether a robot that takes looks is attached."""
        with self._lock:
            return self._robot

    @property
    def previewing(self) -> bool:
        with self._lock:
            return self._preview is not None

    def preview(self, look: Look | Mapping[str, Any]) -> tuple[bool, str | None]:
        """Show `look` on the robot for now: (True, None), or (False, why not). A look
        sent at once that the robot didn't take ends the preview (NO_ROBOT, or FAILED if
        sending raised); a coalesced one is (True, None), as it's sent later."""
        try:
            if not isinstance(look, Look):
                checked, errors = check_look(look)
                if checked is None:
                    return False, " ".join(errors)
                look = checked
            with self._lock:
                if not self._robot:
                    return False, NO_ROBOT
                if self._state != "idle":
                    return False, BUSY
                now = self._clock()
                if self._preview is None:  # a new preview
                    self._session += 1
                    self._last_preview = -math.inf  # the first is sent at once
                    self._schedule(PREVIEW_SECONDS, self._cap, self._session)
                self._deadline = now + PREVIEW_SECONDS
                since = now - self._last_preview
                if since >= PREVIEW_INTERVAL:
                    self._preview, self._waiting = look, None
                    self._last_preview = now
                    try:
                        delivered = self._refresh(strict=True)
                    except Exception:
                        log.exception("Looks: preview failed")
                        self._end_preview()
                        return False, FAILED
                    if delivered is False:  # the robot is going: no preview
                        self._end_preview()
                        return False, NO_ROBOT
                else:  # sent within the last 100 ms: only the newest waits
                    self._waiting = look
                    if not self._flush_due:
                        self._flush_due = True
                        self._schedule(PREVIEW_INTERVAL - since, self._flush, self._session)
            return True, None
        except Exception:
            log.exception("Looks: preview failed")
            return False, FAILED

    @_never_raises()
    def stop_preview(self) -> None:
        with self._lock:
            if self._preview is not None:
                self._end_preview()

    @_never_raises()
    def on_page_closed(self) -> None:
        """A dashboard page's event socket closed: its preview can't be stopped by it."""
        self.stop_preview()

    @_never_raises()
    def _flush(self, session: int) -> None:
        with self._lock:
            if session != self._session or self._preview is None:
                return
            self._flush_due = False
            if self._waiting is not None:
                self._preview, self._waiting = self._waiting, None
                self._last_preview = self._clock()
                self._refresh()

    @_never_raises()
    def _cap(self, session: int) -> None:
        with self._lock:
            if session != self._session or self._preview is None:
                return
            left = self._deadline - self._clock()
            if left > 0:  # a later preview moved the end
                self._schedule(left, self._cap, session)
            else:
                self._end_preview()

    # --- internals (called with the lock held) ---

    def _schedule(self, delay: float, fn: Callable[[int], None], session: int) -> None:
        self._call_later(max(0.0, delay), functools.partial(fn, session))

    def _end_preview(self) -> None:
        self._session += 1
        self._preview = self._waiting = None
        self._flush_due = False
        self._last_real = None  # the preview was shown: the real look's own blend
        self._refresh()

    def _asleep(self) -> Look:
        return self._lib.look(self._lib.states["asleep"])

    def _target(self, gaze: tuple[float, float] | None) -> Offset | None:
        """The offset for `gaze`: rounded to GAZE_STEP, but only once it has moved a whole
        step from the offset in use (no offset counts as 0, 0)."""
        if gaze is None:
            return None
        now = self._offset or (0, 0)
        if all(abs(g - o) < GAZE_STEP for g, o in zip(gaze, now, strict=True)):
            return self._offset
        gx, gy = (GAZE_STEP * round(g / GAZE_STEP) for g in gaze)
        return gx, gy

    def _take_gaze(self, gaze: tuple[float, float] | None) -> None:
        self._offset = self._target(gaze)
        self._last_gaze = self._clock()
        self._refresh()

    def _real(self) -> Look:
        return self._compose()[2]

    def _compose(self, *, fresh: bool = False) -> Composed:
        """(the base look, the offset applied to it or None, the look to show). The look
        blends over GAZE_MS when only the offset changed since the last real look shown,
        unless `fresh` (nothing of ours is shown yet)."""
        # Always online: the driver only sends to a linked robot, and a robot with no link
        # shows its own asleep look (the saved sleep_look). The page shows CARL's look
        # whether a robot is connected or not, since CARL also runs on the PC alone.
        if self._state == "idle" and self._here is False:
            return self._asleep(), None, self._asleep()
        base = resolve(self._lib, self._state, self._emotion, True)
        offset = self._offset if self._follow and self._offset != (0, 0) else None
        if base.kind != SHAPE or self._state not in GAZE_STATES:
            offset = None
        last = None if fresh else self._last_real
        if last is not None and last[0] == base and last[1] == offset:
            return last  # nothing changed: the very look shown
        look = base if offset is None else _gazed(base, offset)
        if last is not None and last[0] == base:  # only the gaze changed
            look = dataclasses.replace(look, ms=GAZE_MS)
        return base, offset, look

    def _refresh(self, *, strict: bool = False) -> bool | None:
        """Send and publish what changed: the asleep look, then the look shown. Only a
        delivered look counts as sent, so an undelivered one is tried again next time.
        Returns whether the shown look was delivered (None: nothing to send). With
        `strict`, a failing send of the shown look raises instead of being logged."""
        if self._preview is not None:
            shown = self._preview
        else:
            self._last_real = self._compose()
            shown = self._last_real[2]
        delivered: bool | None = None
        if self._robot:
            asleep = self._asleep()
            if asleep != self._sleep_sent and self._send(self._switch.send_sleep_look, asleep):
                self._sleep_sent = asleep
            if shown != self._sent:
                delivered = self._send(self._switch.send_look, shown, strict=strict)
                if delivered:
                    self._sent = shown
        self._publish(shown)
        return delivered

    @property
    def current_look(self) -> dict[str, Any]:
        """{"look": the look shown now, as JSON, "preview": whether it's a preview}: for
        the dashboard's first load, before any look event."""
        with self._lock:
            shown = self._preview if self._preview is not None else self._real()
            return {"look": shown.to_json(), "preview": self._preview is not None}

    def _publish(self, shown: Look) -> None:
        if shown != self._published:
            self._published = shown
            try:
                self._bus.publish(
                    "look", keep=False, look=shown.to_json(), preview=self._preview is not None
                )
            except Exception:
                log.exception("Looks: couldn't publish the look")

    def _send(self, send: Callable[[Look], bool], look: Look, *, strict: bool = False) -> bool:
        """The switch's own answer: False when nothing was delivered (no robot, an older
        one, or a closing link). A failure is logged and counts as not delivered (raised
        with `strict`)."""
        try:
            delivered = bool(send(look))
        except Exception:
            if strict:
                raise
            log.exception("Looks: couldn't send a look")
            return False
        if delivered:
            self._delivered += 1
        return delivered


def _checked_gaze(gaze: Any) -> tuple[float, float] | None:
    """(gx, gy) as finite floats, else None (no gaze): a malformed gaze never raises, so
    a `here` change in the same view still counts."""
    try:
        gx, gy = (float(g) for g in gaze)
    except (TypeError, ValueError):
        return None
    return (gx, gy) if math.isfinite(gx) and math.isfinite(gy) else None


def _gazed(look: Look, offset: Offset) -> Look:
    """`look` with `offset` added to both eyes' gaze, clamped to the eyes' range. A look
    with no right eye needs only the left: the firmware's right eye copies its gaze."""
    lo_x, hi_x = RANGES["gaze_x"]
    lo_y, hi_y = RANGES["gaze_y"]
    gx, gy = offset

    def move(p: Params) -> Params:
        return dataclasses.replace(
            p,
            gaze_x=min(hi_x, max(lo_x, p.gaze_x + gx)),
            gaze_y=min(hi_y, max(lo_y, p.gaze_y + gy)),
        )

    right = move(look.right) if look.right is not None else None
    return dataclasses.replace(look, left=move(look.left), right=right)
