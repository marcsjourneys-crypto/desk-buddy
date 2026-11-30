"""The chest display: the timers sent to a robot that announced `"chest": 1`.

ChestDriver is the drivers' sibling (look_driver.py, pose_driver.py) for the chest OLED.
It sends `chest` (Timers.chest_state()) to the attached robot:

- on every change (Timers' on_change): with flash "timer" or "pomodoro" once, when one
  ran out, else None. A flash that wasn't delivered (no robot) isn't retried;
- every RESEND_SECONDS (30 s) while a timer or a pomodoro runs, with flash None, so the
  robot's own countdown never drifts far;
- right after a robot is attached (on_robot, from server.py's hook with no await since
  the welcome, so it comes right after `state`), with flash None. Sending the current
  state again on attach is harmless, so nothing tracks what a robot was sent.

Threads: everything runs on the event loop (Timers lives there, and server.py calls
on_robot there), so there is no lock. call_later is loop.call_later (its handle's cancel()
is used; a stale tick is also ignored by its session number). Every method is quick and
never raises into the voice loop or Timers: a send that raises is logged once per kind of
failure.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from typing import Any, Protocol

from desk_buddy.look_driver import _never_raises
from desk_buddy.timers import ChestState, Timers

log = logging.getLogger(__name__)

RESEND_SECONDS = 30.0

__all__ = ["RESEND_SECONDS", "ChestDriver", "ChestSwitch"]


class ChestSwitch(Protocol):
    def send_chest(self, state: ChestState | Mapping[str, Any]) -> bool: ...


class ChestDriver:
    LOG_PREFIX = "Chest"

    def __init__(
        self,
        timers: Timers,
        switch: ChestSwitch,
        *,
        call_later: Callable[[float, Callable[[], None]], Any],
    ) -> None:
        self._timers = timers
        self._switch = switch
        self._call_later = call_later
        self._robot = False  # a robot that takes chest is attached
        self._session = 0  # bumped at every attach and detach: old ticks do nothing
        self._handle: Any = None
        self._failures: set[str] = set()  # the kinds of send failure already logged

    @_never_raises()
    def changed(self, flash: str | None) -> None:
        """Timers' on_change: the timers changed (flash: what just ran out, or None)."""
        if self._robot:
            self._send(flash)

    @_never_raises()
    def on_robot(self, connected: bool, chest: bool) -> None:
        """A robot was attached (right after switch.attach, with whether its hello
        announced chest) or went away."""
        self._session += 1
        self._cancel()
        self._robot = bool(connected and chest)
        if self._robot:
            self._schedule()
            self._send(None)

    @_never_raises()
    def _tick(self, session: int) -> None:
        if session != self._session or not self._robot:
            return
        self._schedule()  # first, so a failure below never ends the resends
        if self._timers.running():
            self._send(None)

    def _schedule(self) -> None:
        session = self._session
        self._handle = self._call_later(RESEND_SECONDS, lambda: self._tick(session))

    def _cancel(self) -> None:
        handle, self._handle = self._handle, None
        if handle is not None:
            try:
                handle.cancel()
            except Exception:
                log.debug("Chest: couldn't cancel a tick", exc_info=True)

    def _send(self, flash: str | None) -> None:
        """Whether it was delivered doesn't matter: the next change, tick or attach sends
        the state again (a flash is sent once only)."""
        try:
            self._switch.send_chest(self._timers.chest_state(flash))
        except Exception as exc:
            kind = type(exc).__name__
            if kind not in self._failures:
                self._failures.add(kind)
                log.warning("Chest: couldn't send the timers (%s)", kind, exc_info=True)
