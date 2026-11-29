"""The head's pose: worked out on the server from CARL's state and sent to the robot.

PoseDriver is LookDriver's sibling (look_driver.py) for the pan and tilt servos. It holds
CARL's state and the expression library, and works out the pose with
expressions.resolve_pose(): idle, thinking and speaking their own pose, anything else
asleep, and listening None, which means "send nothing and keep what was sent", so the
head holds still while the mic streams (idle -> listening -> idle never moves it, and
listening -> thinking sends the thinking pose). It sends `pose` to a robot that announced
`"poses": 1` only when the pose changes, and publishes a `pose` event (not kept in the
history) for the dashboard: {pose: the pose shown or None, preview: bool}, whenever that
pair changes. A save that changes the asleep pose sends `sleep_pose`. The welcome poses
(sleep_pose, then the pose, or None while listening) go out from server.py through
welcome_poses(), and on_robot() follows robots as they come and go. Only poses the switch
says it delivered count as sent, so an undelivered one is tried again.

The preview (the Eyes tab's "Move on robot") has the eye preview's rules: only while CARL
is idle with a poses robot connected, at most 10 a second (a later one within 100 ms waits
and only the newest is sent when the 100 ms are up), for at most 60 s after the last one.
It ends when the state leaves idle, the robot goes or is replaced, stop_preview() is
called, the 60 s run out or a dashboard page closes. The real pose is then sent again,
except when the state is listening: then nothing is sent and the head keeps the preview
pose until the thinking pose comes. While it runs, state and library changes update the
real pose silently.

Threads: as LookDriver. Every method is thread-safe (one lock), quick, and never raises.
The store's on_change callback runs on the writer's thread under the store's notify lock,
so it takes no lock and sends nothing: it only hands the work to call_later(0, ...), which
must be thread-safe (look_driver.loop_call_later() makes one for the event loop). The
driver never calls the store's writers.
"""

from __future__ import annotations

import functools
import logging
import math
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any, Protocol

from desk_buddy.events import NULL_BUS
from desk_buddy.expressions import (
    ExpressionStore,
    Library,
    Pose,
    check_pose,
    default_library,
    resolve_pose,
)
from desk_buddy.look_driver import (
    BUSY,
    PREVIEW_INTERVAL,
    PREVIEW_SECONDS,
    CallLater,
    _never_raises,
)

log = logging.getLogger(__name__)

NO_ROBOT = "Connect the robot to move its head."
FAILED = "Couldn't move the head."
__all__ = ["BUSY", "FAILED", "NO_ROBOT", "PoseDriver", "PoseSwitch"]

_UNSET: Any = object()  # nothing published yet


class PoseSwitch(Protocol):
    def send_pose(self, pose: Pose) -> bool: ...
    def send_sleep_pose(self, pose: Pose) -> bool: ...


def _default_welcome() -> tuple[Pose, Pose | None]:
    lib = default_library()
    return lib.head["asleep"], resolve_pose(lib, "idle")


class PoseDriver:
    def __init__(
        self,
        store: ExpressionStore,
        switch: PoseSwitch,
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
        self._robot = False  # a robot that takes poses is attached
        # (asleep, pose, _delivered then) in a robot's welcome. Trusted at on_robot only
        # if nothing was delivered since: else the old robot got a newer pose meanwhile.
        self._welcomed: tuple[Pose, Pose | None, int] | None = None
        self._delivered = 0  # poses and sleep_poses delivered, ever
        self._sent: Pose | None = None  # the last pose the robot was sent (None: unknown)
        self._sleep_sent: Pose | None = None  # ...and the last asleep pose
        self._published: Any = _UNSET  # the last (pose, previewing) the pages were told
        # The preview: a session number (bumped at every start and end, so old timers
        # do nothing), the pose shown, the newest one waiting for its 100 ms, and when.
        self._session = 0
        self._preview: Pose | None = None
        self._waiting: Pose | None = None
        self._flush_due = False  # a timer will send _waiting
        self._last_preview = 0.0
        self._deadline = 0.0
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
    def on_robot(self, connected: bool, poses: bool) -> None:
        """A robot was attached (call it right after switch.attach, with whether its hello
        announced poses) or went away. Either ends a preview."""
        with self._lock:
            welcomed, self._welcomed = self._welcomed, None
            self._robot = bool(connected and poses)
            if self._robot and welcomed is not None and welcomed[2] == self._delivered:
                self._sleep_sent, self._sent, _ = welcomed
            else:  # unknown: send both again
                self._sleep_sent = self._sent = None
            if self._preview is not None:
                self._end_preview()
            else:
                self._refresh()

    @_never_raises(_default_welcome)
    def welcome_poses(self) -> tuple[Pose, Pose | None]:
        """(the asleep pose, the pose to take now, or None while listening) for a robot's
        welcome: create_app's `poses` hook. The next on_robot(True, ...) counts them as
        sent."""
        with self._lock:
            asleep, pose = self._asleep(), self._real()
            self._welcomed = (asleep, pose, self._delivered)
            return asleep, pose

    def _on_store_change(self, old: Library, new: Library) -> None:
        """On the writer's thread, under the store's notify lock: no lock, no sending."""
        try:
            self._call_later(0, functools.partial(self._library_changed, new))
        except Exception:
            log.exception("Poses: couldn't follow a library change")

    @_never_raises()
    def _library_changed(self, new: Library) -> None:
        with self._lock:
            self._lib = new
            self._refresh()

    # --- the preview ---

    @property
    def robot_poses(self) -> bool:
        """Whether a robot that takes poses is attached."""
        with self._lock:
            return self._robot

    @property
    def previewing(self) -> bool:
        with self._lock:
            return self._preview is not None

    def preview(self, pose: Pose | Mapping[str, Any]) -> tuple[bool, str | None]:
        """Move the head to `pose` for now: (True, None), or (False, why not). A pose
        sent at once that the robot didn't take ends the preview (NO_ROBOT, or FAILED if
        sending raised); a coalesced one is (True, None), as it's sent later."""
        try:
            if not isinstance(pose, Pose):
                checked, errors = check_pose(pose)
                if checked is None:
                    return False, " ".join(errors)
                pose = checked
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
                    self._preview, self._waiting = pose, None
                    self._last_preview = now
                    try:
                        delivered = self._refresh(strict=True)
                    except Exception:
                        log.exception("Poses: preview failed")
                        self._end_preview()
                        return False, FAILED
                    if delivered is False:  # the robot is going: no preview
                        self._end_preview()
                        return False, NO_ROBOT
                else:  # sent within the last 100 ms: only the newest waits
                    self._waiting = pose
                    if not self._flush_due:
                        self._flush_due = True
                        self._schedule(PREVIEW_INTERVAL - since, self._flush, self._session)
            return True, None
        except Exception:
            log.exception("Poses: preview failed")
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
        """Ends the preview and sends the real pose, which is nothing while listening."""
        self._session += 1
        self._preview = self._waiting = None
        self._flush_due = False
        self._refresh()

    def _asleep(self) -> Pose:
        return self._lib.head["asleep"]

    def _real(self) -> Pose | None:
        # Always online: the driver only sends to a linked robot, and a robot with no link
        # takes its own asleep pose (the saved sleep_pose).
        return resolve_pose(self._lib, self._state)

    def _refresh(self, *, strict: bool = False) -> bool | None:
        """Send and publish what changed: the asleep pose, then the pose shown (nothing
        for None). Only a delivered pose counts as sent, so an undelivered one is tried
        again next time. Returns whether the shown pose was delivered (None: nothing to
        send). With `strict`, a failing send of the shown pose raises instead of being
        logged."""
        shown = self._preview if self._preview is not None else self._real()
        delivered: bool | None = None
        if self._robot:
            asleep = self._asleep()
            if asleep != self._sleep_sent and self._send(self._switch.send_sleep_pose, asleep):
                self._sleep_sent = asleep
            if shown is not None and shown != self._sent:
                delivered = self._send(self._switch.send_pose, shown, strict=strict)
                if delivered:
                    self._sent = shown
        self._publish(shown)
        return delivered

    def _publish(self, shown: Pose | None) -> None:
        now = (shown, self._preview is not None)
        if now != self._published:
            self._published = now
            try:
                self._bus.publish(
                    "pose",
                    keep=False,
                    pose=None if shown is None else shown.to_json(),
                    preview=now[1],
                )
            except Exception:
                log.exception("Poses: couldn't publish the pose")

    def _send(self, send: Callable[[Pose], bool], pose: Pose, *, strict: bool = False) -> bool:
        """The switch's own answer: False when nothing was delivered (no robot, an older
        one, or a closing link). A failure is logged and counts as not delivered (raised
        with `strict`)."""
        try:
            delivered = bool(send(pose))
        except Exception:
            if strict:
                raise
            log.exception("Poses: couldn't send a pose")
            return False
        if delivered:
            self._delivered += 1
        return delivered
