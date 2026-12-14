"""Timers: one countdown timer and one pomodoro, which can run at the same time.

Timers holds both on the event loop. It is pure apart from its injected clock and
call_later(delay, fn) (loop.call_later in __main__, which returns a handle with cancel()),
and it is not thread-safe: the tools hand every call to the loop (tools/timers.py).

When the timer ends it is cleared and on_alert(Alert("timer", line)) is called; when a
pomodoro phase ends the next one starts at once, its end counted from the old end (so no
drift builds up), and on_alert(Alert("pomodoro", line)) reports it. Every change calls
on_change(flash): None for the user's own changes, "timer" or "pomodoro" when one ran out.
A callback that raises is logged and never breaks the state. Handles carry a generation,
so a replaced, cancelled or skipped one does nothing, and one that fires early reschedules
the rest.

chest_state() is the robot's view (the chest OLED), always within CHEST_LIMITS since it is
built only from here. The module also has the spoken wording and the chime.
"""

from __future__ import annotations

import functools
import logging
import math
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

import numpy as np

from desk_buddy.audio import SAMPLE_RATE
from desk_buddy.tts import to_pcm16

log = logging.getLogger(__name__)

MAX_TIMER_SECONDS = 86400
LABEL_MAX = 20

POMODORO_DEFAULTS: Mapping[str, int] = MappingProxyType(
    {"work": 25, "short_break": 5, "long_break": 15, "rounds": 4}
)
POMODORO_RANGES: Mapping[str, tuple[int, int]] = MappingProxyType(
    {"work": (1, 120), "short_break": (1, 60), "long_break": (1, 60), "rounds": (2, 8)}
)
# Mirrored in firmware/include/chest_view.h chest::kLimits
CHEST_LIMITS: Mapping[str, Any] = MappingProxyType(
    {"max_left": MAX_TIMER_SECONDS, "label": LABEL_MAX, "rounds": (2, 8)}
)

_LABEL = re.compile(rf"[A-Za-z0-9 ]{{0,{LABEL_MAX}}}")
_SPACES = re.compile(" {2,}")

WORK, SHORT, LONG = "work", "short", "long"

CallLater = Callable[[float, Callable[[], None]], Any]


ALERT_EMOTION = "happy"


@dataclass(frozen=True)
class Alert:
    """A line the voice loop plays once CARL is idle (Orchestrator.queue_alert): by
    default the chime first, and shown as happy. An `optional` alert is only worth
    saying soon (the welcome back): the loop drops it when the user starts talking or
    after a short wait, never puts it back after a reset, and never lets it take the
    place of a follow-up window."""

    kind: str  # "timer", "pomodoro" or loop.WELCOME_KIND
    text: str
    chime: bool = True
    emotion: str = ALERT_EMOTION
    optional: bool = False


@dataclass(frozen=True)
class Lengths:
    """A pomodoro's lengths in minutes (rounds: work rounds before the long break)."""

    work: int = 25
    short_break: int = 5
    long_break: int = 15
    rounds: int = 4

    def check(self) -> None:
        for name, (low, high) in POMODORO_RANGES.items():
            value = getattr(self, name)
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"{name} must be {low}-{high}")

    def minutes(self, phase: str) -> int:
        return {WORK: self.work, SHORT: self.short_break, LONG: self.long_break}[phase]


@dataclass(frozen=True)
class ChestState:
    """What the chest shows: timer (left, length, label), pomodoro (left, phase, round,
    rounds, paused), and the flash ("timer", "pomodoro" or None)."""

    timer: tuple[int, int, str] | None = None
    pomodoro: tuple[int, str, int, int, bool] | None = None
    flash: str | None = None

    def to_json(self) -> dict[str, Any]:
        """The `chest` message's body, without its type."""
        timer = None
        if self.timer is not None:
            left, length, label = self.timer
            timer = {"left": left, "length": length, "label": label}
        pomodoro = None
        if self.pomodoro is not None:
            left, phase, round_, rounds, paused = self.pomodoro
            pomodoro = {
                "left": left,
                "phase": phase,
                "round": round_,
                "rounds": rounds,
                "paused": paused,
            }
        return {"timer": timer, "pomodoro": pomodoro, "flash": self.flash}


# --- wording ---


def _count(n: int, unit: str) -> str:
    return f"{n} {unit}" if n == 1 else f"{n} {unit}s"


def spoken_length(seconds: int) -> str:
    """45 seconds, 14 minutes 30 seconds, 14 minutes (no seconds from 10 minutes up),
    1 hour 29 minutes, 2 hours."""
    seconds = max(0, int(seconds))
    if seconds < 60:
        return _count(seconds, "second")
    if seconds < 3600:
        minutes, rest = divmod(seconds, 60)
        if minutes >= 10 or rest == 0:
            return _count(minutes, "minute")
        return f"{_count(minutes, 'minute')} {_count(rest, 'second')}"
    hours, rest = divmod(seconds, 3600)
    minutes = rest // 60
    if minutes == 0:
        return _count(hours, "hour")
    return f"{_count(hours, 'hour')} {_count(minutes, 'minute')}"


def length_label(seconds: int) -> str:
    """ "30-second" under a minute, "2-hour" for whole hours, "15-minute" or "90-minute"
    for other whole minutes under 2 hours, else "" (the length is then said in full)."""
    if seconds < 60:
        return f"{seconds}-second"
    if seconds % 3600 == 0:
        return f"{seconds // 3600}-hour"
    if seconds % 60 == 0 and seconds < 7200:
        return f"{seconds // 60}-minute"
    return ""


def clean_label(label: str) -> str:
    """The label with its outer spaces trimmed and inner runs of spaces collapsed (only
    spaces: any other whitespace stays, for the label check to refuse)."""
    return _SPACES.sub(" ", label.strip(" "))


def _timer_name(length: int, label: str) -> str:
    return " ".join(w for w in (length_label(length), label, "timer") if w)


def timer_line(length: int, label: str) -> str:
    return f"Your {_timer_name(length, label)} is done."


def _next_phase_text(phase: str, round_: int, rounds: int, lengths: Lengths) -> str:
    if phase == WORK:
        return f"round {round_} of {rounds}"
    return spoken_length(lengths.minutes(phase) * 60)


def phase_line(phase: str, round_: int, rounds: int, lengths: Lengths) -> str:
    """The alert for the phase that just started."""
    text = _next_phase_text(phase, round_, rounds, lengths)
    if phase == WORK:
        return f"Back to work: {text}."
    if phase == SHORT:
        return f"Break time: {text}."
    return f"Long break: {text}."


_PHASE_NAME = {WORK: "Work", SHORT: "Break", LONG: "Long break"}
_PHASE_OF = {WORK: "work", SHORT: "the break", LONG: "the long break"}
_SKIPPED_TO = {WORK: "work", SHORT: "the break", LONG: "the long break"}


# --- the state ---


@dataclass
class _Timer:
    label: str
    length: int
    ends_at: float
    handle: Any = None


@dataclass
class _Pomodoro:
    lengths: Lengths
    phase: str
    round: int
    ends_at: float
    paused_left: float | None = None
    handle: Any = None


def _cancel(handle: Any) -> None:
    if handle is not None:
        handle.cancel()


class Timers:
    """The timer and the pomodoro, on the event loop (see the module docstring)."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        call_later: CallLater,
        on_alert: Callable[[Alert], Any] = lambda a: None,
        on_change: Callable[[str | None], Any] = lambda flash: None,
    ) -> None:
        self._clock = clock
        self._call_later = call_later
        self._on_alert = on_alert
        self._on_change = on_change
        self._timer: _Timer | None = None
        self._pomodoro: _Pomodoro | None = None
        self._timer_gen = 0
        self._phase_gen = 0

    # --- callbacks ---

    def _changed(self, flash: str | None) -> None:
        try:
            self._on_change(flash)
        except Exception:
            log.exception("Timers: on_change failed")

    def _alert(self, alert: Alert) -> None:
        try:
            self._on_alert(alert)
        except Exception:
            log.exception("Timers: on_alert failed")

    # --- the timer ---

    def set_timer(self, seconds: int, label: str) -> str:
        """Sets (or replaces) the timer. seconds 1-86400; label "" or up to 20 ASCII
        letters, digits and spaces once cleaned (clean_label; checked by the tools first;
        ValueError otherwise)."""
        if type(seconds) is not int or not 1 <= seconds <= MAX_TIMER_SECONDS:
            raise ValueError(f"seconds must be 1-{MAX_TIMER_SECONDS}")
        if not isinstance(label, str):
            raise ValueError("bad label")
        label = clean_label(label)
        if not _LABEL.fullmatch(label):
            raise ValueError("bad label")
        old = self._timer
        if old is not None:
            _cancel(old.handle)
        self._timer_gen += 1
        timer = _Timer(label, seconds, self._clock() + seconds)
        self._timer = timer
        self._schedule_timer(timer)
        name = _timer_name(seconds, label)
        text = (
            f"Set a {name}."
            if length_label(seconds)
            else (f"Set a {name} for {spoken_length(seconds)}.")
        )
        if old is not None:
            text = f"Replaced the {_timer_name(old.length, old.label)}. {text}"
        self._changed(None)
        return text

    def check_timer(self) -> str:
        timer = self._timer
        if timer is None:
            return "No timer is running."
        left = spoken_length(self._left(timer.ends_at))
        return f"{left} left on the {_timer_name(timer.length, timer.label)}."

    def cancel_timer(self) -> str:
        timer = self._timer
        if timer is None:
            return "No timer was running."
        _cancel(timer.handle)
        self._timer = None
        self._timer_gen += 1
        self._changed(None)
        return f"Cancelled the {_timer_name(timer.length, timer.label)}."

    def _schedule_timer(self, timer: _Timer) -> None:
        gen = self._timer_gen
        delay = max(0.0, timer.ends_at - self._clock())
        timer.handle = self._call_later(delay, lambda: self._timer_due(gen))

    def _timer_due(self, gen: int) -> None:
        timer = self._timer
        if timer is None or gen != self._timer_gen:
            return
        if self._clock() < timer.ends_at:
            self._schedule_timer(timer)
            return
        self._timer = None
        self._timer_gen += 1
        self._alert(Alert("timer", timer_line(timer.length, timer.label)))
        self._changed("timer")

    # --- the pomodoro ---

    def start_pomodoro(self, lengths: Lengths) -> str:
        """Starts (or restarts) the pomodoro at work, round 1 (ValueError for bad lengths)."""
        lengths.check()
        old = self._pomodoro
        if old is not None:
            _cancel(old.handle)
        self._phase_gen += 1
        pomodoro = _Pomodoro(lengths, WORK, 1, self._clock() + lengths.work * 60)
        self._pomodoro = pomodoro
        self._schedule_phase(pomodoro)
        verb = "Restarted the pomodoro" if old is not None else "Started a pomodoro"
        work = spoken_length(lengths.work * 60)
        self._changed(None)
        return f"{verb}: work for {work}, round 1 of {lengths.rounds}."

    def pause_pomodoro(self) -> str:
        p = self._pomodoro
        if p is None:
            return "No pomodoro is running."
        if p.paused_left is not None:
            return "It's already paused."
        p.paused_left = max(0.0, p.ends_at - self._clock())
        _cancel(p.handle)
        p.handle = None
        self._phase_gen += 1
        self._changed(None)
        return f"Paused with {spoken_length(math.ceil(p.paused_left))} left."

    def resume_pomodoro(self) -> str:
        p = self._pomodoro
        if p is None:
            return "No pomodoro is running."
        if p.paused_left is None:
            return "It isn't paused."
        left = p.paused_left
        p.paused_left = None
        p.ends_at = self._clock() + left
        self._phase_gen += 1
        self._schedule_phase(p)
        self._changed(None)
        return f"Resumed: {spoken_length(math.ceil(left))} of {_PHASE_OF[p.phase]} left."

    def skip_pomodoro(self) -> str:
        """Moves to the next phase as if this one had ended, counted from now; no alert."""
        p = self._pomodoro
        if p is None:
            return "No pomodoro is running."
        _cancel(p.handle)
        p.paused_left = None
        self._advance_phase(p, self._clock())
        self._changed(None)
        text = _next_phase_text(p.phase, p.round, p.lengths.rounds, p.lengths)
        return f"Skipped to {_SKIPPED_TO[p.phase]}: {text}."

    def stop_pomodoro(self) -> str:
        p = self._pomodoro
        if p is None:
            return "No pomodoro was running."
        _cancel(p.handle)
        self._pomodoro = None
        self._phase_gen += 1
        self._changed(None)
        return "Stopped the pomodoro."

    def check_pomodoro(self) -> str:
        p = self._pomodoro
        if p is None:
            return "No pomodoro is running."
        if p.paused_left is not None:
            left = math.ceil(p.paused_left)
        else:
            left = self._left(p.ends_at)
        text = (
            f"{_PHASE_NAME[p.phase]}, round {p.round} of {p.lengths.rounds}: "
            f"{spoken_length(left)} left."
        )
        if p.paused_left is not None:
            text += " It's paused."
        return text

    def _advance_phase(self, p: _Pomodoro, start: float) -> None:
        """The next phase, starting at `start`, scheduled with a new generation."""
        if p.phase == WORK:
            p.phase = LONG if p.round >= p.lengths.rounds else SHORT
        else:
            p.round = p.round + 1 if p.phase == SHORT else 1
            p.phase = WORK
        p.ends_at = start + p.lengths.minutes(p.phase) * 60
        self._phase_gen += 1
        self._schedule_phase(p)

    def _schedule_phase(self, p: _Pomodoro) -> None:
        gen = self._phase_gen
        delay = max(0.0, p.ends_at - self._clock())
        p.handle = self._call_later(delay, lambda: self._phase_due(gen))

    def _phase_due(self, gen: int) -> None:
        p = self._pomodoro
        if p is None or gen != self._phase_gen or p.paused_left is not None:
            return
        if self._clock() < p.ends_at:
            self._schedule_phase(p)
            return
        self._advance_phase(p, p.ends_at)
        self._alert(Alert("pomodoro", phase_line(p.phase, p.round, p.lengths.rounds, p.lengths)))
        self._changed("pomodoro")

    # --- the chest ---

    def _left(self, ends_at: float) -> int:
        """Whole seconds left, rounded up, 0 to MAX_TIMER_SECONDS."""
        return min(max(0, math.ceil(ends_at - self._clock())), MAX_TIMER_SECONDS)

    def chest_state(self, flash: str | None = None) -> ChestState:
        timer = None
        if self._timer is not None:
            t = self._timer
            timer = (min(self._left(t.ends_at), t.length), t.length, t.label)
        pomodoro = None
        if self._pomodoro is not None:
            p = self._pomodoro
            if p.paused_left is not None:
                left = min(max(0, math.ceil(p.paused_left)), MAX_TIMER_SECONDS)
            else:
                left = self._left(p.ends_at)
            pomodoro = (left, p.phase, p.round, p.lengths.rounds, p.paused_left is not None)
        return ChestState(timer=timer, pomodoro=pomodoro, flash=flash)

    def running(self) -> bool:
        return self._timer is not None or self._pomodoro is not None


# --- the chime ---


def _tone(freq: float, seconds: float, rate: int, amplitude: float) -> np.ndarray:
    n = round(seconds * rate)
    t = np.arange(n) / rate
    tone = amplitude * np.sin(2 * np.pi * freq * t)
    fade = round(0.01 * rate)
    ramp = 0.5 - 0.5 * np.cos(np.pi * np.arange(fade) / fade)  # 0 -> just under 1
    tone[:fade] *= ramp
    tone[n - fade :] *= ramp[::-1]
    return tone


@functools.cache
def chime(rate: int = SAMPLE_RATE) -> bytes:
    """A two-tone ding: 880 Hz for 0.25 s, 0.1 s of silence, 1320 Hz for 0.25 s (0.6 s),
    amplitude 0.3 with 10 ms raised-cosine fades, as int16 little-endian PCM."""
    audio = np.concatenate(
        [
            _tone(880, 0.25, rate, 0.3),
            np.zeros(round(0.1 * rate)),
            _tone(1320, 0.25, rate, 0.3),
        ]
    )
    return to_pcm16(audio)
