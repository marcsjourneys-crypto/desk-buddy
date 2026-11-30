"""timer and pomodoro: the user's one countdown timer and one pomodoro, by voice.

They are plain tools, not computer-control actions: they change nothing on the computer,
so they never go through the ActionGuard, need no spoken yes and are offered with
computer control off. Each call is checked here on the tool thread (strict schemas carry
no ranges), then handed to the event loop, where Timers lives, by `post` (call_on_loop in
__main__; the tests pass `lambda fn: fn()`). Every call is shown on the Live tab as an
action event (ok, refused for bad input, failed when the loop didn't answer).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import math
import re
from collections.abc import Callable
from typing import Any

from desk_buddy.timers import (
    LABEL_MAX,
    MAX_TIMER_SECONDS,
    POMODORO_DEFAULTS,
    POMODORO_RANGES,
    Lengths,
    Timers,
    clean_label,
)
from desk_buddy.tools.actions import publish_action
from desk_buddy.tools.registry import Tool, ToolError

Post = Callable[[Callable[[], str]], str]

NO_ANSWER = "The timer didn't answer."
MAX_MINUTES = MAX_TIMER_SECONDS // 60  # 1440, 24 hours

TIMER_ACTIONS = ("set", "check", "cancel")
POMODORO_ACTIONS = ("start", "pause", "resume", "skip", "stop", "check")
LENGTH_NAMES = ("work", "short_break", "long_break", "rounds")

BAD_TIMER_ACTION = "action must be set, check or cancel."
BAD_POMODORO_ACTION = "action must be start, pause, resume, skip, stop or check."
BAD_MINUTES = f"minutes must be a number above 0 and up to {MAX_MINUTES} (24 hours)."
TOO_SHORT = "A timer must be at least 1 second long."
BAD_LABEL = f'label must be "" or 1 to {LABEL_MAX} plain letters, digits and spaces (like "pasta").'

_LABEL = re.compile(rf"[A-Za-z0-9 ]{{0,{LABEL_MAX}}}")
ARGS_PREVIEW = 20  # how much of a refused value the Live tab shows


def call_on_loop(loop: asyncio.AbstractEventLoop, *, timeout: float = 2.0) -> Post:
    """A poster that runs fn on `loop` and returns its result. From another thread it
    schedules fn with call_soon_threadsafe and waits up to `timeout`; on the loop's own
    thread it just calls fn. fn's exception comes back unchanged; a closed loop or a
    timeout is ToolError(NO_ANSWER), and a call that timed out before it started never
    runs later; one the loop had already started is waited for, up to `timeout` again.
    A BaseException from fn is ToolError(NO_ANSWER) here (and still raised on the loop)."""

    def post(fn: Callable[[], str]) -> str:
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            return fn()
        future: concurrent.futures.Future[str] = concurrent.futures.Future()

        def run() -> None:
            if not future.set_running_or_notify_cancel():
                return  # timed out before it started
            try:
                future.set_result(fn())
            except Exception as exc:
                future.set_exception(exc)
            except BaseException:
                future.set_exception(ToolError(NO_ANSWER))
                raise

        try:
            loop.call_soon_threadsafe(run)
        except RuntimeError:  # the loop is closed
            raise ToolError(NO_ANSWER) from None
        try:
            return future.result(timeout)
        except concurrent.futures.TimeoutError:
            if future.cancel():
                raise ToolError(NO_ANSWER) from None
        # The loop already started fn: it should finish soon (it's short), so wait for
        # it, or a timer that was set would be reported as not answered. Bounded too.
        try:
            return future.result(timeout)
        except concurrent.futures.TimeoutError:
            raise ToolError(NO_ANSWER) from None

    return post


def _shown(value: Any) -> str:
    """A value for the Live tab's args: numbers plainly, anything else short, one line."""
    if type(value) in (int, float) and math.isfinite(value):
        return f"{value:g}"
    text = " ".join(str(value).split())
    return text if len(text) <= ARGS_PREVIEW else text[:ARGS_PREVIEW] + "..."


def _seconds(minutes: Any) -> int:
    if type(minutes) not in (int, float) or not math.isfinite(minutes):
        raise ToolError(BAD_MINUTES)
    if not 0 < minutes <= MAX_MINUTES:
        raise ToolError(BAD_MINUTES)
    seconds = round(minutes * 60)
    if seconds < 1:
        raise ToolError(TOO_SHORT)
    return seconds


def _label(label: Any) -> str:
    if not isinstance(label, str):
        raise ToolError(BAD_LABEL)
    label = clean_label(label)
    if not _LABEL.fullmatch(label):
        raise ToolError(BAD_LABEL)
    return label


def _length_error(name: str) -> str:
    low, high = POMODORO_RANGES[name]
    unit = "" if name == "rounds" else " of minutes"
    return (
        f"{name} must be a whole number{unit} from {low} to {high} "
        f"(0 for {POMODORO_DEFAULTS[name]})."
    )


def _lengths(values: dict[str, Any]) -> Lengths:
    checked: dict[str, int] = {}
    for name in LENGTH_NAMES:
        value = values[name]
        if type(value) is not int:
            raise ToolError(_length_error(name))
        if value == 0:
            value = POMODORO_DEFAULTS[name]
        low, high = POMODORO_RANGES[name]
        if not low <= value <= high:
            raise ToolError(_length_error(name))
        checked[name] = value
    return Lengths(**checked)


class TimerTools:
    """The timer and pomodoro tools for one Timers (see the module docstring)."""

    def __init__(self, timers: Timers, *, post: Post, bus: Any = None) -> None:
        self._timers = timers
        self._post = post
        self._bus = bus

    def timer(self, action: str, minutes: float, label: str) -> str:
        if action == "set":
            args = f"set {_shown(minutes)} min"
            cleaned = clean_label(label) if isinstance(label, str) else label
            if cleaned:
                args += f" {_shown(cleaned)}"
        else:
            args = _shown(action)

        def call() -> str:
            if action == "set":
                seconds, name = _seconds(minutes), _label(label)
                return self._post(lambda: self._timers.set_timer(seconds, name))
            if action == "check":
                return self._post(self._timers.check_timer)
            if action == "cancel":
                return self._post(self._timers.cancel_timer)
            raise ToolError(BAD_TIMER_ACTION)

        return self._run("timer", args, call)

    def pomodoro(
        self, action: str, work: int, short_break: int, long_break: int, rounds: int
    ) -> str:
        values = {
            "work": work,
            "short_break": short_break,
            "long_break": long_break,
            "rounds": rounds,
        }
        if action == "start":
            shown = {
                name: _shown(
                    POMODORO_DEFAULTS[name] if value == 0 and type(value) is int else value
                )
                for name, value in values.items()
            }
            args = (
                f"start {shown['work']}/{shown['short_break']}/{shown['long_break']}"
                f" x{shown['rounds']}"
            )
        else:
            args = _shown(action)
        timers = self._timers
        simple = {
            "pause": timers.pause_pomodoro,
            "resume": timers.resume_pomodoro,
            "skip": timers.skip_pomodoro,
            "stop": timers.stop_pomodoro,
            "check": timers.check_pomodoro,
        }

        def call() -> str:
            if action == "start":
                lengths = _lengths(values)
                return self._post(lambda: timers.start_pomodoro(lengths))
            if isinstance(action, str) and action in simple:
                return self._post(simple[action])
            raise ToolError(BAD_POMODORO_ACTION)

        return self._run("pomodoro", args, call)

    def _run(self, tool: str, args: str, call: Callable[[], str]) -> str:
        try:
            result = call()
        except ToolError as exc:
            outcome = "failed" if str(exc) == NO_ANSWER else "refused"
            publish_action(self._bus, tool, args, str(exc), outcome)
            raise
        except Exception:
            publish_action(self._bus, tool, args, "failed unexpectedly", "failed")
            raise
        publish_action(self._bus, tool, args, result, "ok")
        return result

    def tools(self) -> list[Tool]:
        d = POMODORO_DEFAULTS
        r = POMODORO_RANGES
        return [
            Tool(
                name="timer",
                description=(
                    "The user's one countdown timer, kept on the server: set (replaces a "
                    "running timer), check (the time left) or cancel. It runs alongside the "
                    "pomodoro. minutes: the length, for set only: above 0 and up to "
                    f"{MAX_MINUTES} (24 hours); it may be fractional (90 seconds is 1.5), "
                    'and you convert phrases like "an hour and a half" (90) yourself; 0 for '
                    "check and cancel. label: what the timer is for, 1 to "
                    f'{LABEL_MAX} plain letters, digits and spaces (like "pasta"), or "" for '
                    "none. When time is up the server plays a chime and announces it itself."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": list(TIMER_ACTIONS)},
                        "minutes": {
                            "type": "number",
                            "description": f"For set: above 0, up to {MAX_MINUTES}. Else 0.",
                        },
                        "label": {
                            "type": "string",
                            "description": 'For set: like "pasta", or "" for none. Else "".',
                        },
                    },
                    "required": ["action", "minutes", "label"],
                    "additionalProperties": False,
                },
                func=self.timer,
            ),
            Tool(
                name="pomodoro",
                description=(
                    "The user's one pomodoro, kept on the server: work and break phases "
                    "that move on by themselves until stopped, with a long break after "
                    "every few work rounds. It runs alongside the timer. start (restarts a "
                    "running one), pause, resume, skip (to the next phase), stop, or check "
                    "(the phase, round and time left). work, short_break and long_break "
                    "are minutes, and rounds is how many work rounds come before the long "
                    "break. They are used only by start, and 0 means the default: work "
                    f"{d['work']} ({r['work'][0]} to {r['work'][1]}), short_break "
                    f"{d['short_break']} ({r['short_break'][0]} to {r['short_break'][1]}), "
                    f"long_break {d['long_break']} ({r['long_break'][0]} to "
                    f"{r['long_break'][1]}), rounds {d['rounds']} ({r['rounds'][0]} to "
                    f"{r['rounds'][1]}). Give 0 for each one the user didn't name, and 0 "
                    "for all four with the other actions. When a phase ends the server "
                    "plays a chime and announces the next one itself."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": list(POMODORO_ACTIONS)},
                        **{
                            name: {
                                "type": "integer",
                                "description": (
                                    f"For start: {r[name][0]} to {r[name][1]}, or 0 for "
                                    f"{d[name]}. Else 0."
                                ),
                            }
                            for name in LENGTH_NAMES
                        },
                    },
                    "required": ["action", *LENGTH_NAMES],
                    "additionalProperties": False,
                },
                func=self.pomodoro,
            ),
        ]
