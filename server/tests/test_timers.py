"""The timers' state: the countdown timer, the pomodoro's phases, the chest's view, the
wording helpers and the chime. A fake clock and call_later; nothing sleeps for real."""

import logging

import numpy as np
import pytest

from desk_buddy.audio import BYTES_PER_SECOND
from desk_buddy.timers import (
    CHEST_LIMITS,
    MAX_TIMER_SECONDS,
    POMODORO_DEFAULTS,
    POMODORO_RANGES,
    Alert,
    ChestState,
    Lengths,
    Timers,
    chime,
    length_label,
    phase_line,
    spoken_length,
    timer_line,
)


class FakeClock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


class Handle:
    def __init__(self):
        self.cancelled = False

    def cancel(self):
        self.cancelled = True


class FakeTimers:
    """call_later(delay, fn) -> a handle with cancel(): run by advance(), in due order,
    including callbacks scheduled while advancing."""

    def __init__(self, clock):
        self.clock = clock
        self.pending = []  # (due, seq, fn, handle)
        self.seq = 0

    def __call__(self, delay, fn):
        self.seq += 1
        handle = Handle()
        self.pending.append((self.clock.now + delay, self.seq, fn, handle))
        return handle

    def live(self):
        return [p for p in self.pending if not p[3].cancelled]

    def advance(self, seconds=0.0):
        end = self.clock.now + seconds
        while True:
            due = sorted((p for p in self.pending if p[0] <= end), key=lambda p: p[:2])
            if not due:
                break
            item = due[0]
            self.pending.remove(item)
            if item[3].cancelled:
                continue
            self.clock.now = max(self.clock.now, item[0])
            item[2]()
        self.clock.now = end


class Rig:
    def __init__(self):
        self.clock = FakeClock()
        self.call_later = FakeTimers(self.clock)
        self.alerts = []
        self.changes = []
        self.timers = Timers(
            clock=self.clock,
            call_later=self.call_later,
            on_alert=self.alerts.append,
            on_change=self.changes.append,
        )

    def advance(self, seconds):
        self.call_later.advance(seconds)


@pytest.fixture
def rig():
    return Rig()


# --- constants ---


def test_constants():
    assert MAX_TIMER_SECONDS == 86400
    assert dict(POMODORO_DEFAULTS) == {"work": 25, "short_break": 5, "long_break": 15, "rounds": 4}
    assert POMODORO_RANGES["work"] == (1, 120)
    assert POMODORO_RANGES["rounds"] == (2, 8)
    assert CHEST_LIMITS["max_left"] == 86400
    assert CHEST_LIMITS["label"] == 20
    assert CHEST_LIMITS["rounds"] == (2, 8)
    with pytest.raises(TypeError):
        POMODORO_DEFAULTS["work"] = 1  # type: ignore[index]
    assert Lengths() == Lengths(**POMODORO_DEFAULTS)


# --- the timer ---


def test_set_check_cancel_with_label(rig):
    t = rig.timers
    assert t.set_timer(900, "pasta") == "Set a 15-minute pasta timer."
    assert t.running()
    rig.advance(30)
    assert t.check_timer() == "14 minutes left on the 15-minute pasta timer."
    rig.advance(600)
    assert t.check_timer() == "4 minutes 30 seconds left on the 15-minute pasta timer."
    assert t.cancel_timer() == "Cancelled the 15-minute pasta timer."
    assert not t.running()
    assert t.check_timer() == "No timer is running."
    assert t.cancel_timer() == "No timer was running."
    assert rig.changes == [None, None]
    rig.advance(2000)
    assert rig.alerts == []


def test_set_without_label_and_odd_length(rig):
    t = rig.timers
    assert t.set_timer(600, "") == "Set a 10-minute timer."
    assert t.check_timer() == "10 minutes left on the 10-minute timer."
    assert t.set_timer(90, "") == (
        "Replaced the 10-minute timer. Set a timer for 1 minute 30 seconds."
    )
    assert t.check_timer() == "1 minute 30 seconds left on the timer."
    assert t.set_timer(30, "egg") == "Replaced the timer. Set a 30-second egg timer."


def test_set_replaces_and_names_the_old_one(rig):
    t = rig.timers
    t.set_timer(600, "tea")
    assert t.set_timer(900, "pasta") == (
        "Replaced the 10-minute tea timer. Set a 15-minute pasta timer."
    )
    rig.advance(600)
    assert rig.alerts == []  # the tea timer's handle is stale
    rig.advance(300)
    assert rig.alerts == [Alert("timer", "Your 15-minute pasta timer is done.")]


def test_set_refuses_bad_values(rig):
    t = rig.timers
    for seconds, label in [(0, ""), (86401, ""), (60, "x" * 21), (60, "pâté"), (60, "a\nb")]:
        with pytest.raises(ValueError):
            t.set_timer(seconds, label)
    assert not t.running()
    assert rig.changes == []


def test_timer_ends_at_the_right_moment(rig):
    t = rig.timers
    t.set_timer(900, "pasta")
    rig.changes.clear()
    rig.advance(899.9)
    assert rig.alerts == []
    assert t.running()
    rig.advance(0.1)
    assert rig.alerts == [Alert("timer", "Your 15-minute pasta timer is done.")]
    assert not t.running()
    assert t.check_timer() == "No timer is running."
    assert rig.changes == ["timer"]


def test_cancelled_timer_handle_does_nothing(rig):
    t = rig.timers
    t.set_timer(60, "")
    (_, _, fn, _) = rig.call_later.pending[0]
    t.cancel_timer()
    rig.clock.now += 120
    fn()  # a stale handle that fires anyway
    assert rig.alerts == []
    assert rig.changes == [None, None]


def test_early_fire_reschedules_the_rest(rig):
    t = rig.timers
    t.set_timer(60, "")
    (_, _, fn, _) = rig.call_later.pending.pop()
    rig.clock.now += 59.5
    fn()  # fired 0.5 s early
    assert rig.alerts == []
    assert t.running()
    [(due, _, _, _)] = rig.call_later.live()
    assert due == pytest.approx(rig.clock.now + 0.5)
    rig.advance(0.5)
    assert rig.alerts == [Alert("timer", "Your 1-minute timer is done.")]


# --- the pomodoro ---


def test_pomodoro_default_cycle(rig):
    t = rig.timers
    assert t.start_pomodoro(Lengths()) == "Started a pomodoro: work for 25 minutes, round 1 of 4."
    expected = []
    for r in (1, 2, 3):
        rig.advance(25 * 60)
        expected.append(Alert("pomodoro", "Break time: 5 minutes."))
        assert rig.alerts == expected
        assert t.check_pomodoro() == f"Break, round {r} of 4: 5 minutes left."
        rig.advance(5 * 60)
        expected.append(Alert("pomodoro", f"Back to work: round {r + 1} of 4."))
        assert rig.alerts == expected
    rig.advance(25 * 60)
    expected.append(Alert("pomodoro", "Long break: 15 minutes."))
    assert rig.alerts == expected
    assert t.check_pomodoro() == "Long break, round 4 of 4: 15 minutes left."
    rig.advance(15 * 60)
    expected.append(Alert("pomodoro", "Back to work: round 1 of 4."))
    assert rig.alerts == expected
    assert t.check_pomodoro() == "Work, round 1 of 4: 25 minutes left."
    assert rig.changes == [None] + ["pomodoro"] * 8


def test_pomodoro_ends_at_are_chained_without_drift(rig):
    t = rig.timers
    start = rig.clock.now
    t.start_pomodoro(Lengths())
    # Each phase's handle fires a little late; the next phase still counts from the old end.
    total = 0
    for _ in range(8):
        [(due, _, fn, _)] = rig.call_later.live()
        rig.call_later.pending.clear()
        rig.clock.now = due + 0.7
        fn()
        total = due
    [(due, _, _, _)] = rig.call_later.live()
    # 4 work + 3 short + 1 long, then the next work ends 25 minutes after that.
    assert total == pytest.approx(start + (4 * 25 + 3 * 5 + 15) * 60)
    assert due == pytest.approx(start + (4 * 25 + 3 * 5 + 15 + 25) * 60)
    assert len(rig.alerts) == 8


def test_pomodoro_custom_lengths(rig):
    t = rig.timers
    assert t.start_pomodoro(Lengths(work=1, short_break=2, long_break=3, rounds=2)) == (
        "Started a pomodoro: work for 1 minute, round 1 of 2."
    )
    rig.advance(60)
    rig.advance(120)
    rig.advance(60)
    assert [a.text for a in rig.alerts] == [
        "Break time: 2 minutes.",
        "Back to work: round 2 of 2.",
        "Long break: 3 minutes.",
    ]
    rig.advance(180)
    assert rig.alerts[-1].text == "Back to work: round 1 of 2."


def test_pomodoro_refuses_bad_lengths(rig):
    for bad in [
        Lengths(work=0),
        Lengths(work=121),
        Lengths(short_break=61),
        Lengths(long_break=0),
        Lengths(rounds=1),
        Lengths(rounds=9),
    ]:
        with pytest.raises(ValueError):
            rig.timers.start_pomodoro(bad)
    assert not rig.timers.running()


def test_pause_and_resume_keep_the_time(rig):
    t = rig.timers
    t.start_pomodoro(Lengths())
    rig.advance(13 * 60)
    assert t.pause_pomodoro() == "Paused with 12 minutes left."
    assert t.check_pomodoro() == "Work, round 1 of 4: 12 minutes left. It's paused."
    rig.advance(3600)
    assert rig.alerts == []
    assert t.chest_state().pomodoro == (720, "work", 1, 4, True)
    assert t.resume_pomodoro() == "Resumed: 12 minutes of work left."
    rig.advance(12 * 60 - 0.1)
    assert rig.alerts == []
    rig.advance(0.1)
    assert rig.alerts == [Alert("pomodoro", "Break time: 5 minutes.")]
    assert rig.changes == [None, None, None, "pomodoro"]


def test_resume_wording_for_breaks(rig):
    t = rig.timers
    t.start_pomodoro(Lengths(work=1, rounds=2))
    rig.advance(60)
    t.pause_pomodoro()
    assert t.resume_pomodoro() == "Resumed: 5 minutes of the break left."
    rig.advance(5 * 60)
    rig.advance(60)
    t.pause_pomodoro()
    assert t.resume_pomodoro() == "Resumed: 15 minutes of the long break left."


def test_pause_twice_and_resume_when_not_paused(rig):
    t = rig.timers
    t.start_pomodoro(Lengths())
    assert t.resume_pomodoro() == "It isn't paused."
    t.pause_pomodoro()
    assert t.pause_pomodoro() == "It's already paused."
    assert rig.changes == [None, None]


def test_skip_gives_no_alert(rig):
    t = rig.timers
    t.start_pomodoro(Lengths())
    rig.advance(60)
    assert t.skip_pomodoro() == "Skipped to the break: 5 minutes."
    assert rig.alerts == []
    assert rig.changes == [None, None]
    assert t.chest_state().pomodoro == (300, "short", 1, 4, False)
    assert t.skip_pomodoro() == "Skipped to work: round 2 of 4."
    rig.advance(25 * 60 - 1)
    assert rig.alerts == []  # the skipped phases' handles are stale
    rig.advance(1)
    assert [a.text for a in rig.alerts] == ["Break time: 5 minutes."]


def test_skip_to_long_break_and_back(rig):
    t = rig.timers
    t.start_pomodoro(Lengths(rounds=2))
    t.skip_pomodoro()
    t.skip_pomodoro()
    assert t.skip_pomodoro() == "Skipped to the long break: 15 minutes."
    assert t.skip_pomodoro() == "Skipped to work: round 1 of 2."


def test_skip_while_paused_starts_running(rig):
    t = rig.timers
    t.start_pomodoro(Lengths())
    t.pause_pomodoro()
    assert t.skip_pomodoro() == "Skipped to the break: 5 minutes."
    assert t.chest_state().pomodoro == (300, "short", 1, 4, False)
    rig.advance(300)
    assert [a.text for a in rig.alerts] == ["Back to work: round 2 of 4."]


def test_stop_and_actions_with_nothing_running(rig):
    t = rig.timers
    assert t.check_pomodoro() == "No pomodoro is running."
    assert t.pause_pomodoro() == "No pomodoro is running."
    assert t.resume_pomodoro() == "No pomodoro is running."
    assert t.skip_pomodoro() == "No pomodoro is running."
    assert t.stop_pomodoro() == "No pomodoro was running."
    assert rig.changes == []
    t.start_pomodoro(Lengths())
    assert t.stop_pomodoro() == "Stopped the pomodoro."
    assert not t.running()
    rig.advance(3600)
    assert rig.alerts == []
    assert rig.changes == [None, None]


def test_second_start_restarts(rig):
    t = rig.timers
    t.start_pomodoro(Lengths())
    rig.advance(20 * 60)
    assert t.start_pomodoro(Lengths(work=10)) == (
        "Restarted the pomodoro: work for 10 minutes, round 1 of 4."
    )
    rig.advance(5 * 60)
    assert rig.alerts == []  # the first one's handle is stale
    rig.advance(5 * 60)
    assert [a.text for a in rig.alerts] == ["Break time: 5 minutes."]


# --- both at once ---


def test_both_run_independently(rig):
    t = rig.timers
    t.set_timer(600, "tea")
    t.start_pomodoro(Lengths())
    rig.advance(600)
    assert rig.alerts == [Alert("timer", "Your 10-minute tea timer is done.")]
    assert t.check_pomodoro() == "Work, round 1 of 4: 15 minutes left."
    rig.advance(900)
    assert rig.alerts[-1] == Alert("pomodoro", "Break time: 5 minutes.")


def test_both_end_at_the_same_moment(rig):
    t = rig.timers
    t.set_timer(1500, "")
    t.start_pomodoro(Lengths())
    rig.changes.clear()
    rig.advance(1500)
    assert sorted(a.kind for a in rig.alerts) == ["pomodoro", "timer"]
    assert sorted(rig.changes) == ["pomodoro", "timer"]


# --- chest_state ---


def test_chest_left_rounds_up_and_never_goes_negative(rig):
    t = rig.timers
    t.set_timer(60, "pasta")
    assert t.chest_state().timer == (60, 60, "pasta")
    rig.clock.now += 59.6  # 0:00.4 left, the handle not yet run
    assert t.chest_state().timer == (1, 60, "pasta")
    rig.clock.now += 5  # late: the handle still hasn't run
    assert t.chest_state().timer == (0, 60, "pasta")


def test_chest_left_is_capped(rig):
    t = rig.timers
    t.set_timer(MAX_TIMER_SECONDS, "")
    rig.clock.now -= 10  # a clock that stepped back
    assert t.chest_state().timer == (MAX_TIMER_SECONDS, MAX_TIMER_SECONDS, "")


def test_chest_paused_left_is_frozen(rig):
    t = rig.timers
    t.start_pomodoro(Lengths())
    rig.advance(100.5)
    t.pause_pomodoro()
    before = t.chest_state().pomodoro
    rig.advance(1000)
    assert t.chest_state().pomodoro == before == (1400, "work", 1, 4, True)


def test_chest_json_shape(rig):
    t = rig.timers
    t.set_timer(900, "pasta")
    t.start_pomodoro(Lengths())
    rig.advance(1)
    body = t.chest_state(flash="timer").to_json()
    assert body == {
        "timer": {"left": 899, "length": 900, "label": "pasta"},
        "pomodoro": {"left": 1499, "phase": "work", "round": 1, "rounds": 4, "paused": False},
        "flash": "timer",
    }
    assert type(body["timer"]["left"]) is int
    assert type(body["timer"]["length"]) is int
    assert type(body["pomodoro"]["left"]) is int
    assert type(body["pomodoro"]["paused"]) is bool


def test_chest_nothing_running(rig):
    state = rig.timers.chest_state()
    assert state == ChestState(timer=None, pomodoro=None, flash=None)
    assert state.to_json() == {"timer": None, "pomodoro": None, "flash": None}


# --- callbacks ---


def test_raising_callbacks_are_logged_and_harmless(caplog):
    clock = FakeClock()
    call_later = FakeTimers(clock)

    def boom(*_):
        raise RuntimeError("boom")

    t = Timers(clock=clock, call_later=call_later, on_alert=boom, on_change=boom)
    with caplog.at_level(logging.ERROR):
        assert t.set_timer(60, "") == "Set a 1-minute timer."
        t.start_pomodoro(Lengths(work=1))
        call_later.advance(60)
    assert t.check_timer() == "No timer is running."
    assert t.check_pomodoro() == "Break, round 1 of 4: 5 minutes left."
    assert "boom" in caplog.text


def test_default_callbacks():
    clock = FakeClock()
    call_later = FakeTimers(clock)
    t = Timers(clock=clock, call_later=call_later)
    t.set_timer(1, "")
    call_later.advance(1)
    assert not t.running()


# --- wording ---


@pytest.mark.parametrize(
    ("seconds", "text"),
    [
        (1, "1 second"),
        (45, "45 seconds"),
        (60, "1 minute"),
        (61, "1 minute 1 second"),
        (270, "4 minutes 30 seconds"),
        (870, "14 minutes"),
        (599, "9 minutes 59 seconds"),
        (600, "10 minutes"),
        (870 + 600, "24 minutes"),
        (3600, "1 hour"),
        (3600 + 29 * 60 + 59, "1 hour 29 minutes"),
        (7200, "2 hours"),
        (7260, "2 hours 1 minute"),
        (0, "0 seconds"),
    ],
)
def test_spoken_length(seconds, text):
    assert spoken_length(seconds) == text


@pytest.mark.parametrize(
    ("seconds", "text"),
    [
        (900, "15-minute"),
        (60, "1-minute"),
        (30, "30-second"),
        (90, ""),
        (5400, "90-minute"),
        (7140, "119-minute"),
        (3600, "1-hour"),
        (7200, "2-hour"),
        (86400, "24-hour"),
        (9000, ""),  # 2 hours 30 minutes: said in full instead
        (7260, ""),
    ],
)
def test_length_label(seconds, text):
    assert length_label(seconds) == text


def test_hour_long_timers_are_named_in_hours(rig):
    t = rig.timers
    assert t.set_timer(7200, "") == "Set a 2-hour timer."
    assert t.set_timer(86400, "tea") == "Replaced the 2-hour timer. Set a 24-hour tea timer."
    assert t.set_timer(9000, "") == (
        "Replaced the 24-hour tea timer. Set a timer for 2 hours 30 minutes."
    )
    assert timer_line(3600, "") == "Your 1-hour timer is done."
    assert timer_line(9000, "") == "Your timer is done."


def test_labels_are_trimmed_and_their_spaces_collapsed(rig):
    t = rig.timers
    assert t.set_timer(60, "  pasta   sauce ") == "Set a 1-minute pasta sauce timer."
    assert t.chest_state().timer == (60, 60, "pasta sauce")
    assert (
        t.set_timer(60, "    ") == "Replaced the 1-minute pasta sauce timer. Set a 1-minute timer."
    )
    assert t.chest_state().timer == (60, 60, "")
    assert t.set_timer(60, "  " + "x" * 20 + "  ").startswith("Replaced")
    with pytest.raises(ValueError):
        t.set_timer(60, "a\tb")  # only spaces are collapsed


@pytest.mark.parametrize("action", ["pause", "skip", "stop", "restart"])
def test_a_stale_phase_callback_does_nothing(rig, action):
    t = rig.timers
    t.start_pomodoro(Lengths())
    [(due, _, callback, _)] = rig.call_later.live()
    if action == "pause":
        t.pause_pomodoro()
    elif action == "skip":
        t.skip_pomodoro()
    elif action == "stop":
        t.stop_pomodoro()
    else:
        t.start_pomodoro(Lengths())

    def seen():
        pomodoro = t.chest_state().pomodoro
        return (pomodoro and pomodoro[1:], len(rig.changes), len(rig.call_later.live()))

    before = seen()
    rig.clock.now = due + 1  # its moment has come, but it was replaced
    callback()
    assert rig.alerts == []
    assert seen() == before


@pytest.mark.parametrize(
    ("length", "label", "text"),
    [
        (900, "pasta", "Your 15-minute pasta timer is done."),
        (900, "", "Your 15-minute timer is done."),
        (90, "", "Your timer is done."),
        (90, "tea", "Your tea timer is done."),
    ],
)
def test_timer_line(length, label, text):
    assert timer_line(length, label) == text


@pytest.mark.parametrize(
    ("phase", "round_", "rounds", "text"),
    [
        ("short", 1, 4, "Break time: 5 minutes."),
        ("long", 4, 4, "Long break: 15 minutes."),
        ("work", 3, 4, "Back to work: round 3 of 4."),
    ],
)
def test_phase_line(phase, round_, rounds, text):
    assert phase_line(phase, round_, rounds, Lengths()) == text


# --- the chime ---


def test_chime():
    pcm = chime()
    assert len(pcm) == int(0.6 * BYTES_PER_SECOND)
    samples = np.frombuffer(pcm, dtype="<i2")
    assert np.abs(samples).max() <= 0.31 * 32767
    assert np.abs(samples).max() >= 0.29 * 32767
    assert abs(int(samples[0])) < 200
    assert abs(int(samples[-1])) < 200
    assert chime() is pcm
