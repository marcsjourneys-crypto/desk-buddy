"""ChestDriver: the timers on the robot's chest display, on a fake clock."""

import logging

from test_timers import FakeClock, FakeTimers

from desk_buddy.chest_driver import RESEND_SECONDS, ChestDriver
from desk_buddy.timers import Lengths, Timers


class Switch:
    """Records send_chest; `delivers` is what it returns, `fails` makes it raise."""

    def __init__(self):
        self.sent = []
        self.delivers = True
        self.fails = None

    def send_chest(self, state):
        if self.fails is not None:
            raise self.fails
        self.sent.append(state.to_json())
        return self.delivers


class Rig:
    def __init__(self):
        self.clock = FakeClock()
        self.later = FakeTimers(self.clock)
        self.switch = Switch()
        self.driver = None
        self.timers = Timers(
            clock=self.clock,
            call_later=self.later,
            on_change=lambda flash: self.driver.changed(flash),
        )
        self.driver = ChestDriver(self.timers, self.switch, call_later=self.later)


def test_nothing_is_sent_with_no_robot():
    rig = Rig()
    rig.timers.set_timer(900, "pasta")
    rig.later.advance(RESEND_SECONDS * 3)
    rig.timers.cancel_timer()
    assert rig.switch.sent == []


def test_nothing_is_sent_to_a_robot_without_chest():
    rig = Rig()
    rig.driver.on_robot(True, False)
    rig.timers.set_timer(900, "pasta")
    rig.later.advance(RESEND_SECONDS * 3)
    assert rig.switch.sent == []


def test_the_attach_sends_the_current_state_without_a_flash():
    rig = Rig()
    rig.timers.set_timer(900, "pasta")
    rig.later.advance(0.5)
    rig.driver.on_robot(True, True)
    assert rig.switch.sent == [
        {"timer": {"left": 900, "length": 900, "label": "pasta"}, "pomodoro": None, "flash": None}
    ]


def test_the_attach_with_nothing_running_clears_the_screen():
    rig = Rig()
    rig.driver.on_robot(True, True)
    assert rig.switch.sent == [{"timer": None, "pomodoro": None, "flash": None}]


def test_a_set_or_cancel_is_sent_at_once():
    rig = Rig()
    rig.driver.on_robot(True, True)
    rig.switch.sent.clear()
    rig.timers.set_timer(60, "")
    rig.timers.start_pomodoro(Lengths())
    rig.timers.cancel_timer()
    assert [s["timer"] is not None for s in rig.switch.sent] == [True, True, False]
    assert rig.switch.sent[-1]["pomodoro"]["phase"] == "work"
    assert all(s["flash"] is None for s in rig.switch.sent)


def test_an_ending_sends_the_flash_once_and_the_next_tick_has_none():
    rig = Rig()
    rig.driver.on_robot(True, True)
    rig.later.advance(10)  # so the phase doesn't end on a tick
    rig.timers.start_pomodoro(Lengths(work=1))
    rig.later.advance(59.9)
    rig.switch.sent.clear()
    rig.later.advance(0.1)
    assert len(rig.switch.sent) == 1
    flashed = rig.switch.sent[0]
    assert flashed["flash"] == "pomodoro"
    assert flashed["pomodoro"]["phase"] == "short"
    rig.switch.sent.clear()
    rig.later.advance(RESEND_SECONDS)
    assert [s["flash"] for s in rig.switch.sent] == [None]


def test_a_timer_that_ends_flashes_with_no_timer_left():
    rig = Rig()
    rig.driver.on_robot(True, True)
    rig.timers.set_timer(10, "tea")
    rig.switch.sent.clear()
    rig.later.advance(10)
    assert rig.switch.sent == [{"timer": None, "pomodoro": None, "flash": "timer"}]


def test_the_tick_sends_only_while_something_runs():
    rig = Rig()
    rig.driver.on_robot(True, True)
    rig.switch.sent.clear()
    rig.later.advance(RESEND_SECONDS * 2)
    assert rig.switch.sent == []  # nothing runs: nothing resent
    rig.timers.set_timer(600, "")
    rig.switch.sent.clear()
    rig.later.advance(RESEND_SECONDS)
    assert len(rig.switch.sent) == 1
    assert rig.switch.sent[0]["timer"]["left"] < 600
    rig.later.advance(RESEND_SECONDS)
    assert len(rig.switch.sent) == 2


def test_the_tick_stops_after_detach_and_an_old_handle_does_nothing():
    rig = Rig()
    rig.timers.set_timer(3600, "")
    rig.driver.on_robot(True, True)
    rig.later.advance(RESEND_SECONDS / 2)
    rig.driver.on_robot(False, False)
    rig.switch.sent.clear()
    rig.later.advance(RESEND_SECONDS * 3)
    rig.timers.cancel_timer()
    assert rig.switch.sent == []
    # Attached again: one resend chain only, not two.
    rig.timers.set_timer(3600, "")
    rig.driver.on_robot(True, True)
    rig.driver.on_robot(True, True)  # a replacing robot
    rig.switch.sent.clear()
    rig.later.advance(RESEND_SECONDS)
    assert len(rig.switch.sent) == 1


def test_an_undelivered_send_is_fine():
    rig = Rig()
    rig.switch.delivers = False  # a closing link
    rig.driver.on_robot(True, True)
    rig.timers.set_timer(60, "")
    rig.later.advance(RESEND_SECONDS)
    assert len(rig.switch.sent) == 3


def test_a_raising_switch_is_logged_once_per_kind_not_raised(caplog):
    rig = Rig()
    rig.switch.fails = ValueError("chest: bad")
    with caplog.at_level(logging.WARNING, logger="desk_buddy.chest_driver"):
        rig.driver.on_robot(True, True)
        rig.timers.set_timer(600, "pasta")
        rig.later.advance(RESEND_SECONDS * 2)
        rig.switch.fails = RuntimeError("boom")
        rig.timers.cancel_timer()
        rig.timers.set_timer(600, "")
    failures = [r for r in caplog.records if r.message.startswith("Chest: couldn't send")]
    assert len(failures) == 2  # one ValueError, one RuntimeError
    assert rig.timers.check_timer().endswith("left on the 10-minute timer.")
    # The resend chain survived the failures.
    rig.switch.fails = None
    rig.later.advance(RESEND_SECONDS)
    assert len(rig.switch.sent) == 1


def test_a_broken_timers_never_raises(caplog):
    class Broken:
        def chest_state(self, flash=None):
            raise RuntimeError("boom")

        def running(self):
            raise RuntimeError("boom")

    clock = FakeClock()
    later = FakeTimers(clock)
    driver = ChestDriver(Broken(), Switch(), call_later=later)
    driver.on_robot(True, True)
    driver.changed("timer")
    later.advance(RESEND_SECONDS * 2)
    assert any(r.message.startswith("Chest:") for r in caplog.records)
