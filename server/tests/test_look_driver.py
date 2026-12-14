"""The look driver (M9): the look sent only when it changes, the page's look event, the
welcome looks, a save that changes the asleep look, and the preview (refusals, the rate
limit and coalescing, the 60 s cap and every way it ends). A fake switch, clock and
call_later; the welcome order through the real server is in test_server.py."""

import itertools
import logging
import threading
from dataclasses import replace

import pytest

from desk_buddy import expressions as ex
from desk_buddy.expressions import ExpressionStore, default_library
from desk_buddy.look_driver import (
    BUSY,
    FAILED,
    GAZE_INTERVAL,
    GAZE_MS,
    NO_ROBOT,
    PREVIEW_INTERVAL,
    PREVIEW_SECONDS,
    LookDriver,
    loop_call_later,
)
from desk_buddy.loop import State
from desk_buddy.presence import UNKNOWN, PresenceView

LIB = default_library()
NEUTRAL = LIB.look("neutral")
HAPPY = LIB.look("happy")
SAD = LIB.look("sad")
LISTENING = LIB.look("listening")
PONDERING = LIB.look("pondering")
ASLEEP = LIB.look("asleep")
TRY_A = ex.Look("shape", color="#ff0000")
TRY_B = ex.Look("shape", color="#00ff00")
TRY_C = ex.Look("shape", color="#0000ff")


class FakeClock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


class FakeTimers:
    """call_later(delay, fn): run by advance(), in due order."""

    def __init__(self, clock):
        self.clock = clock
        self.pending = []  # (due, seq, fn)
        self.seq = 0

    def __call__(self, delay, fn):
        self.seq += 1
        self.pending.append((self.clock.now + delay, self.seq, fn))

    def advance(self, seconds=0.0):
        end = self.clock.now + seconds
        while True:
            due = sorted(p for p in self.pending if p[0] <= end)
            if not due:
                break
            item = due[0]
            self.pending.remove(item)
            self.clock.now = max(self.clock.now, item[0])
            item[2]()
        self.clock.now = end


class FakeSwitch:
    def __init__(self):
        self.sent = []  # ("look" | "sleep_look", look), only those delivered
        self.fail = False  # sends raise
        self.delivers = True  # False: sends return False (a closing link), nothing sent

    def _send(self, kind, look):
        if self.fail:
            raise RuntimeError("boom")
        if self.delivers:
            self.sent.append((kind, look))
        return self.delivers

    def send_look(self, look):
        return self._send("look", look)

    def send_sleep_look(self, look):
        return self._send("sleep_look", look)

    def take(self):
        sent, self.sent = self.sent, []
        return sent


class FakeBus:
    def __init__(self):
        self.events = []

    def publish(self, type_, *, keep=True, **fields):
        self.events.append((type_, keep, fields))

    def take(self):
        events, self.events = self.events, []
        return events


@pytest.fixture
def store(tmp_path):
    return ExpressionStore(tmp_path / "expressions.json")


@pytest.fixture
def rig(store):
    clock = FakeClock()
    timers = FakeTimers(clock)
    switch, bus = FakeSwitch(), FakeBus()
    driver = LookDriver(store, switch, bus, clock=clock, call_later=timers)
    return driver, switch, bus, timers, clock


def connected(rig, looks=True):
    """A robot attached (after its welcome looks), with nothing sent or published since."""
    driver, switch, bus, timers, _ = rig
    driver.welcome_looks()
    driver.on_robot(True, looks)
    timers.advance()
    switch.take()
    bus.take()
    return rig


def looks_sent(switch):
    return [look for kind, look in switch.take() if kind == "look"]


def save(store, timers, **changes):
    """A save changing built-ins' looks, e.g. asleep=look; the driver's work runs."""
    raw = store.current().to_json()
    for e in raw["expressions"]:
        if e["name"] in changes:
            e["look"] = changes[e["name"]].to_json()
    lib, errors = store.update(raw)
    assert errors == []
    timers.advance()
    return lib


# --- sending only on change ---


def test_a_look_is_sent_only_when_it_changes(rig):
    driver, switch, bus, _, _ = connected(rig)
    driver.on_state(State.IDLE)
    driver.on_emotion("happy")  # idle shows the idle look whatever the emotion
    assert switch.take() == [] and bus.take() == []
    driver.on_state(State.LISTENING)
    driver.on_state(State.LISTENING)
    assert looks_sent(switch) == [LISTENING]
    assert bus.take() == [("look", False, {"look": LISTENING.to_json(), "preview": False})]


def test_every_state_and_emotion(rig):
    driver, switch, _, _, _ = connected(rig)
    driver.on_state(State.LISTENING)
    driver.on_state(State.THINKING)
    driver.on_emotion("sad")
    driver.on_state(State.SPEAKING)
    driver.on_emotion("happy")
    driver.on_emotion("nonsense")  # unknown: neutral
    driver.on_emotion("listening")  # not usable: neutral, which is already shown
    driver.on_state(State.IDLE)
    driver.on_state("asleep")  # anything else: the asleep look
    assert looks_sent(switch) == [LISTENING, PONDERING, SAD, HAPPY, NEUTRAL, ASLEEP]


def test_states_as_plain_text_work_too(rig):
    driver, switch, _, _, _ = connected(rig)
    driver.on_state("listening")
    assert looks_sent(switch) == [LISTENING]


def test_the_page_gets_the_look_with_no_robot(rig):
    driver, switch, bus, _, _ = rig
    driver.on_state(State.LISTENING)
    assert switch.take() == []
    assert bus.take() == [("look", False, {"look": LISTENING.to_json(), "preview": False})]


def test_a_robot_without_looks_gets_nothing(rig):
    driver, switch, bus, timers, _ = rig
    assert driver.welcome_looks() == (ASLEEP, NEUTRAL)
    driver.on_robot(True, False)
    timers.advance()
    assert driver.robot_looks is False
    driver.on_state(State.LISTENING)
    save(driver._store, timers, asleep=TRY_A)
    assert switch.take() == []
    assert driver.preview(TRY_B) == (False, NO_ROBOT)
    assert switch.take() == []


# --- connecting ---


def test_a_robot_that_got_the_welcome_looks_is_not_sent_them_again(rig):
    driver, switch, _, _, _ = rig
    assert driver.welcome_looks() == (ASLEEP, NEUTRAL)
    driver.on_robot(True, True)
    assert driver.robot_looks is True
    assert switch.take() == []


def test_a_change_between_the_welcome_and_the_attach_is_sent(rig, store):
    driver, switch, _, timers, _ = rig
    driver.welcome_looks()
    driver.on_state(State.LISTENING)  # no robot yet: nothing sent
    save(store, timers, asleep=TRY_A)
    assert switch.take() == []
    driver.on_robot(True, True)
    assert switch.take() == [("sleep_look", TRY_A), ("look", LISTENING)]


def test_a_robot_attached_without_a_welcome_gets_both_looks(rig):
    driver, switch, _, _, _ = rig
    driver.on_robot(True, True)
    assert switch.take() == [("sleep_look", ASLEEP), ("look", NEUTRAL)]


def test_a_disconnect_stops_sending_and_a_reconnect_starts_again(rig):
    driver, switch, _, _, _ = connected(rig)
    driver.on_robot(False, False)
    assert driver.robot_looks is False
    driver.on_state(State.LISTENING)
    assert switch.take() == []
    driver.on_robot(True, True)  # no welcome this time: everything is sent
    assert switch.take() == [("sleep_look", ASLEEP), ("look", LISTENING)]


# --- saves ---


def test_a_save_that_changes_the_asleep_look_sends_sleep_look(rig, store):
    driver, switch, _, timers, _ = connected(rig)
    save(store, timers, asleep=TRY_A)
    assert switch.take() == [("sleep_look", TRY_A)]


def test_a_save_that_leaves_the_looks_alone_sends_nothing(rig, store):
    driver, switch, bus, timers, _ = connected(rig)
    save(store, timers, happy=TRY_A)  # happy isn't shown now
    assert switch.take() == [] and bus.take() == []


def test_a_save_that_changes_the_shown_look_sends_it(rig, store):
    driver, switch, bus, timers, _ = connected(rig)
    save(store, timers, neutral=TRY_A)
    assert switch.take() == [("look", TRY_A)]
    assert bus.take() == [("look", False, {"look": TRY_A.to_json(), "preview": False})]
    store.reset_all()
    timers.advance()
    assert switch.take() == [("look", NEUTRAL)]


def test_a_changed_state_mapping_is_followed(rig, store):
    driver, switch, _, timers, _ = connected(rig)
    raw = store.current().to_json()
    raw["states"]["idle"] = "happy"
    store.update(raw)
    timers.advance()
    assert switch.take() == [("look", HAPPY)]


def test_the_store_callback_only_posts_to_the_loop(rig, store):
    """It runs on the writer's thread under the store's notify lock: it must neither send
    nor take the driver's lock, only hand the work to call_later(0, ...)."""
    driver, switch, _, timers, _ = connected(rig)
    with driver._lock:  # if the callback took this lock, the save would hang
        done = threading.Event()

        def write():
            raw = store.current().to_json()
            raw["states"]["idle"] = "happy"
            store.update(raw)
            done.set()

        t = threading.Thread(target=write)
        t.start()
        assert done.wait(5)
        t.join()
    assert switch.take() == []
    assert [p[0] for p in timers.pending] == [timers.clock.now]
    timers.advance()
    assert switch.take() == [("look", HAPPY)]


# --- the preview ---


def test_a_preview_is_refused_without_a_looks_robot(rig):
    driver, switch, _, _, _ = rig
    assert driver.preview(TRY_A) == (False, NO_ROBOT)
    connected(rig, looks=False)
    assert driver.preview(TRY_A) == (False, NO_ROBOT)
    assert switch.take() == []


@pytest.mark.parametrize("state", [State.LISTENING, State.THINKING, State.SPEAKING])
def test_a_preview_is_refused_while_busy(rig, state):
    driver, switch, _, _, _ = connected(rig)
    driver.on_state(state)
    switch.take()
    assert driver.preview(TRY_A) == (False, BUSY)
    assert switch.take() == []


def test_a_bad_preview_look_is_refused(rig):
    driver, switch, _, _, _ = connected(rig)
    ok, error = driver.preview({"kind": "shape"})
    assert ok is False and error.startswith("look ")
    ok, error = driver.preview("nonsense")
    assert ok is False
    assert switch.take() == []


def test_a_preview_mapping_is_checked_and_sent(rig):
    driver, switch, bus, _, _ = connected(rig)
    assert driver.preview(TRY_A.to_json()) == (True, None)
    assert looks_sent(switch) == [TRY_A]
    assert bus.take() == [("look", False, {"look": TRY_A.to_json(), "preview": True})]
    assert driver.previewing


def test_previews_are_limited_to_ten_a_second_and_the_last_is_sent(rig):
    driver, switch, _, timers, _ = connected(rig)
    assert driver.preview(TRY_A) == (True, None)
    timers.advance(0.02)
    assert driver.preview(TRY_B) == (True, None)
    timers.advance(0.02)
    assert driver.preview(TRY_C) == (True, None)  # replaces TRY_B
    assert looks_sent(switch) == [TRY_A]
    timers.advance(PREVIEW_INTERVAL - 0.04 - 0.001)
    assert looks_sent(switch) == []
    timers.advance(0.002)  # 100 ms after TRY_A
    assert looks_sent(switch) == [TRY_C]
    timers.advance(PREVIEW_INTERVAL)
    assert driver.preview(TRY_A) == (True, None)  # 100 ms on: sent at once
    assert looks_sent(switch) == [TRY_A]


def test_a_steady_stream_of_previews_is_sent_at_ten_a_second(rig):
    driver, switch, _, timers, _ = connected(rig)
    looks = [TRY_A, TRY_B, TRY_C]
    for i in range(100):  # a slider moved for one second, every 10 ms
        driver.preview(looks[i % 3])
        timers.advance(0.01)
    timers.advance(1)
    assert 9 <= len(looks_sent(switch)) <= 11


def test_the_same_preview_twice_is_sent_once(rig):
    driver, switch, _, timers, _ = connected(rig)
    driver.preview(TRY_A)
    timers.advance(1)
    driver.preview(TRY_A)
    timers.advance(1)
    assert looks_sent(switch) == [TRY_A]


def test_stop_preview_sends_the_real_look_again(rig):
    driver, switch, bus, timers, _ = connected(rig)
    driver.preview(TRY_A)
    timers.advance(0.01)
    driver.preview(TRY_B)  # waiting for its 100 ms: dropped by the stop
    driver.stop_preview()
    assert not driver.previewing
    timers.advance(1)
    assert looks_sent(switch) == [TRY_A, NEUTRAL]
    assert bus.take()[-1] == ("look", False, {"look": NEUTRAL.to_json(), "preview": False})
    driver.stop_preview()  # nothing to stop: nothing sent
    assert switch.take() == []


def test_leaving_idle_ends_the_preview_at_once(rig):
    driver, switch, _, timers, _ = connected(rig)
    driver.preview(TRY_A)
    driver.on_state(State.LISTENING)  # a wake or a key press
    assert not driver.previewing
    assert looks_sent(switch) == [TRY_A, LISTENING]
    timers.advance(PREVIEW_SECONDS + 1)
    assert switch.take() == []


def test_a_disconnect_ends_the_preview(rig):
    driver, switch, bus, timers, _ = connected(rig)
    driver.preview(TRY_A)
    switch.take()
    bus.take()
    driver.on_robot(False, False)
    assert not driver.previewing
    assert switch.take() == []  # no robot to send it to
    assert bus.take() == [("look", False, {"look": NEUTRAL.to_json(), "preview": False})]


def test_a_new_robot_ends_the_preview(rig):
    driver, switch, _, _, _ = connected(rig)
    driver.preview(TRY_A)
    driver.welcome_looks()
    driver.on_robot(True, True)  # replaced, with no disconnect first
    assert not driver.previewing
    assert looks_sent(switch) == [TRY_A]  # the new robot had the real look in its welcome


def test_a_closed_page_ends_the_preview(rig):
    driver, switch, _, _, _ = connected(rig)
    driver.preview(TRY_A)
    driver.on_page_closed()
    assert not driver.previewing
    assert looks_sent(switch) == [TRY_A, NEUTRAL]
    driver.on_page_closed()  # no preview: nothing
    assert switch.take() == []


def test_the_preview_ends_after_60_seconds_counted_from_the_last_one(rig):
    driver, switch, _, timers, _ = connected(rig)
    driver.preview(TRY_A)
    timers.advance(30)
    driver.preview(TRY_B)  # restarts the 60 s
    timers.advance(PREVIEW_SECONDS - 1)
    assert driver.previewing
    assert looks_sent(switch) == [TRY_A, TRY_B]
    timers.advance(2)
    assert not driver.previewing
    assert looks_sent(switch) == [NEUTRAL]


def test_an_old_cap_timer_never_ends_a_later_preview(rig):
    driver, switch, _, timers, _ = connected(rig)
    driver.preview(TRY_A)
    driver.stop_preview()
    timers.advance(30)
    driver.preview(TRY_B)
    timers.advance(PREVIEW_SECONDS - 1)  # the first preview's 60 s are long gone
    assert driver.previewing
    timers.advance(2)
    assert not driver.previewing


def test_while_previewing_changes_update_the_real_look_silently(rig, store):
    driver, switch, bus, timers, _ = connected(rig)
    driver.preview(TRY_A)
    switch.take()
    bus.take()
    driver.on_emotion("happy")
    driver.on_state(State.IDLE)
    raw = store.current().to_json()
    raw["states"]["idle"] = "sad"
    store.update(raw)
    timers.advance()
    assert switch.take() == [] and bus.take() == []
    driver.stop_preview()
    assert looks_sent(switch) == [SAD]


def test_a_save_during_a_preview_still_sends_a_new_asleep_look(rig, store):
    driver, switch, _, timers, _ = connected(rig)
    driver.preview(TRY_A)
    switch.take()
    save(store, timers, asleep=TRY_B)
    assert switch.take() == [("sleep_look", TRY_B)]
    assert driver.previewing


def test_a_preview_ending_on_the_real_look_sends_it_even_if_it_was_shown_before(rig):
    driver, switch, _, _, _ = connected(rig)
    driver.preview(NEUTRAL)  # the same as the real look: nothing to send
    assert switch.take() == []
    driver.preview(TRY_A)  # within 100 ms: waits
    driver.stop_preview()
    assert switch.take() == []  # TRY_A never went out, so the robot still shows neutral


def test_a_waiting_preview_is_dropped_when_carl_starts_listening(rig):
    driver, switch, _, timers, _ = connected(rig)
    driver.preview(TRY_A)
    driver.preview(TRY_B)  # waits for its 100 ms
    driver.on_state(State.LISTENING)
    assert looks_sent(switch) == [TRY_A, LISTENING]
    timers.advance(PREVIEW_SECONDS + 1)  # its flush and cap timers fire: nothing
    assert switch.take() == []
    assert not driver.previewing


def test_an_old_sessions_timers_never_touch_a_new_preview(rig):
    driver, switch, _, timers, _ = connected(rig)
    driver.preview(TRY_A)
    driver.preview(TRY_B)  # a flush timer for this session
    driver.on_state(State.LISTENING)  # ends it
    driver.on_state(State.IDLE)
    timers.advance(0.05)
    assert driver.preview(TRY_C) == (True, None)  # a new session, sent at once
    assert looks_sent(switch) == [TRY_A, LISTENING, NEUTRAL, TRY_C]
    timers.advance(PREVIEW_INTERVAL)  # the old flush fires: TRY_B must not appear
    assert switch.take() == []
    timers.advance(PREVIEW_SECONDS - 0.13)  # past the old cap, before the new one
    assert driver.previewing
    assert switch.take() == []
    timers.advance(1)
    assert not driver.previewing
    assert looks_sent(switch) == [NEUTRAL]


# --- delivery ---


def test_an_undelivered_look_is_sent_again_later(rig):
    driver, switch, _, _, _ = connected(rig)
    switch.delivers = False
    driver.on_state(State.LISTENING)
    assert switch.take() == []
    switch.delivers = True
    driver.on_emotion("happy")  # the shown look is the same, but it never arrived
    assert looks_sent(switch) == [LISTENING]


def test_an_undelivered_sleep_look_is_sent_again_later(rig, store):
    driver, switch, _, timers, _ = connected(rig)
    switch.delivers = False
    save(store, timers, asleep=TRY_A)
    switch.delivers = True
    driver.on_state(State.LISTENING)
    assert switch.take() == [("sleep_look", TRY_A), ("look", LISTENING)]


def test_a_preview_the_robot_didnt_take_ends_at_once(rig):
    driver, switch, _, timers, _ = connected(rig)
    switch.delivers = False
    assert driver.preview(TRY_A) == (False, NO_ROBOT)
    assert not driver.previewing
    switch.delivers = True
    timers.advance(PREVIEW_SECONDS + 1)
    assert switch.take() == []


def test_a_preview_whose_send_raises_ends_at_once(rig):
    driver, switch, _, _, _ = connected(rig)
    switch.fail = True
    assert driver.preview(TRY_A) == (False, FAILED)
    assert not driver.previewing


def test_a_coalesced_preview_is_accepted_even_if_it_is_not_delivered_later(rig):
    driver, switch, _, timers, _ = connected(rig)
    assert driver.preview(TRY_A) == (True, None)
    switch.delivers = False
    assert driver.preview(TRY_B) == (True, None)
    timers.advance(PREVIEW_INTERVAL)
    assert switch.take() == [("look", TRY_A)]


def test_a_preview_while_the_old_robot_was_attached_is_not_trusted_at_attach(rig):
    """welcome_looks() for the new robot, then a preview reaches the old one, then the
    new robot is attached: its welcome look is stale, so the real look is sent again."""
    driver, switch, _, _, _ = connected(rig)
    assert driver.welcome_looks() == (ASLEEP, NEUTRAL)
    assert driver.preview(TRY_A) == (True, None)  # to the old robot, still attached
    driver.on_robot(True, True)
    sent = switch.take()
    assert ("look", TRY_A) in sent
    assert [look for kind, look in sent if kind == "look"][-1] == NEUTRAL


def test_the_current_look(rig):
    driver, _, _, _, _ = connected(rig)
    assert driver.current_look == {"look": NEUTRAL.to_json(), "preview": False}
    driver.preview(TRY_A)
    assert driver.current_look == {"look": TRY_A.to_json(), "preview": True}
    driver.stop_preview()
    driver.on_state(State.LISTENING)
    assert driver.current_look == {"look": LISTENING.to_json(), "preview": False}


def test_a_save_while_the_driver_is_made_is_followed(store):
    """The callback is added before the library is read, so a save just after the read
    (on another thread) is still followed."""
    clock = FakeClock()
    timers = FakeTimers(clock)
    real_current = store.current

    def current_then_save():
        lib = real_current()
        store.current = real_current
        raw = lib.to_json()
        raw["states"]["idle"] = "happy"
        store.update(raw)
        return lib  # the library from before the save

    store.current = current_then_save
    driver = LookDriver(store, FakeSwitch(), FakeBus(), clock=clock, call_later=timers)
    timers.advance()
    assert driver.current_look["look"] == HAPPY.to_json()


# --- never raising ---


def test_nothing_raises_into_the_caller(rig, caplog):
    driver, switch, bus, timers, _ = connected(rig)
    switch.fail = True
    bus.publish = None  # a broken bus too
    driver.on_state(State.LISTENING)
    driver.on_emotion("happy")
    driver.on_state(State.IDLE)
    assert driver.preview(TRY_A) == (False, "Couldn't show the look.")
    assert not driver.previewing
    driver.stop_preview()
    driver.on_page_closed()
    driver.on_robot(False, False)
    driver.on_robot(True, True)
    assert driver.welcome_looks() == (ASLEEP, NEUTRAL)
    assert "Looks: couldn't send a look" in caplog.text


def test_a_broken_store_snapshot_never_raises(rig, caplog):
    driver, switch, _, _, _ = connected(rig)
    clock, driver._clock = driver._clock, lambda: 1 / 0
    assert driver.preview(TRY_A) == (False, "Couldn't show the look.")
    driver._clock = clock
    driver._lib = None  # as if something went badly wrong
    driver.on_state(State.LISTENING)
    assert driver.welcome_looks() == (ASLEEP, NEUTRAL)  # the built-in defaults
    assert "Looks: LookDriver.on_state failed" in caplog.messages
    assert "Looks: LookDriver.welcome_looks failed" in caplog.messages
    assert switch.take() == []


# --- the thread-safe call_later for the real loop ---


def test_loop_call_later_runs_on_the_loop_from_any_thread():
    import asyncio

    async def run():
        loop = asyncio.get_running_loop()
        call_later = loop_call_later(loop)
        ran = []
        done = asyncio.Event()

        def fn(tag):
            assert threading.current_thread() is threading.main_thread()
            ran.append(tag)
            if len(ran) == 2:
                done.set()

        t = threading.Thread(target=lambda: call_later(0.01, lambda: fn("later")))
        t.start()
        t.join()
        call_later(0, lambda: fn("now"))
        await asyncio.wait_for(done.wait(), 2)
        return ran

    assert asyncio.run(run()) == ["now", "later"]


def test_loop_call_later_after_the_loop_closed_is_harmless(caplog):
    import asyncio

    loop = asyncio.new_event_loop()
    loop.close()
    caplog.set_level(logging.DEBUG)
    loop_call_later(loop)(0, lambda: None)  # no raise


# --- presence: asleep while away, and the gaze ---


def view(here=True, gaze=None, arrived_after=None):
    return PresenceView(here=here, gaze=gaze, arrived_after=arrived_after)


def gazed(look, gx, gy, ms=None):
    """`look` with (gx, gy) added to both eyes' gaze (and `ms`, if given)."""

    def move(p):
        return replace(p, gaze_x=p.gaze_x + gx, gaze_y=p.gaze_y + gy)

    right = move(look.right) if look.right is not None else None
    out = replace(look, left=move(look.left), right=right)
    return replace(out, ms=ms) if ms is not None else out


def test_away_while_idle_shows_the_asleep_look(rig):
    driver, switch, bus, _, _ = connected(rig)
    driver.on_presence(view(here=False))
    assert looks_sent(switch) == [ASLEEP]
    assert bus.take() == [("look", False, {"look": ASLEEP.to_json(), "preview": False})]
    assert driver.current_look == {"look": ASLEEP.to_json(), "preview": False}


def test_away_while_listening_shows_the_listening_look(rig):
    driver, switch, _, _, _ = connected(rig)
    driver.on_presence(view(here=False))
    driver.on_state(State.LISTENING)  # a wake or a key press while away
    driver.on_state(State.SPEAKING)
    driver.on_state(State.IDLE)  # still away: asleep again
    assert looks_sent(switch) == [ASLEEP, LISTENING, NEUTRAL, ASLEEP]


def test_here_again_brings_back_the_idle_look(rig):
    driver, switch, _, _, _ = connected(rig)
    driver.on_presence(view(here=False))
    driver.on_presence(view(here=True, arrived_after=600))
    assert looks_sent(switch) == [ASLEEP, NEUTRAL]


def test_unknown_presence_never_sleeps(rig):
    driver, switch, _, _, _ = connected(rig)
    driver.on_presence(view(here=None))
    driver.on_presence(UNKNOWN)
    assert switch.take() == []
    driver.on_presence(view(here=False))
    driver.on_presence(UNKNOWN)  # the camera went: awake again
    assert looks_sent(switch) == [ASLEEP, NEUTRAL]


def test_a_gaze_moves_both_eyes_the_same_way(rig):
    driver, switch, _, _, _ = connected(rig)
    driver.on_presence(view(gaze=(-20.0, 8.0)))
    sent = looks_sent(switch)
    assert sent == [gazed(NEUTRAL, -20, 8, ms=GAZE_MS)]
    assert sent[0].right is None  # the right eye copies the left's gaze


def test_a_gaze_moves_an_explicit_right_eye_too(rig, store):
    driver, switch, _, timers, _ = connected(rig)
    own = ex.Look(
        "shape",
        left=ex.Params(gaze_x=10, gaze_y=-4),
        right=ex.Params(gaze_x=-6, gaze_y=2, tilt=0.3),
    )
    save(store, timers, neutral=own)
    assert looks_sent(switch) == [own]
    driver.on_presence(view(gaze=(12.0, -8.0)))
    look = looks_sent(switch)[0]
    assert (look.left.gaze_x, look.left.gaze_y) == (22, -12)
    assert (look.right.gaze_x, look.right.gaze_y) == (6, -6)
    assert look.right.tilt == 0.3


def test_the_gaze_is_clamped_to_the_eyes_range(rig, store):
    driver, switch, _, timers, _ = connected(rig)
    own = ex.Look("shape", left=ex.Params(gaze_x=50, gaze_y=-50))
    save(store, timers, neutral=own)
    switch.take()
    driver.on_presence(view(gaze=(40.0, -40.0)))
    look = looks_sent(switch)[0]
    assert (look.left.gaze_x, look.left.gaze_y) == (60, -60)
    assert ex.check_look(look.to_json())[0] == look


def test_the_offset_is_rounded_to_steps_and_the_looks_own_gaze_kept(rig, store):
    driver, switch, _, timers, _ = connected(rig)
    own = ex.Look("shape", left=ex.Params(gaze_x=3, gaze_y=-1))
    save(store, timers, neutral=own)
    switch.take()
    driver.on_presence(view(gaze=(9.0, -10.5)))  # 8, -12
    look = looks_sent(switch)[0]
    assert (look.left.gaze_x, look.left.gaze_y) == (11, -13)
    timers.advance(1)
    driver.on_presence(view(gaze=None))  # no face lately: the look's own gaze
    assert looks_sent(switch) == [replace(own, ms=GAZE_MS)]


def test_animations_are_left_alone(rig, store):
    driver, switch, _, timers, _ = connected(rig)
    raw = store.current().to_json()
    raw["states"]["idle"] = "pondering"
    store.update(raw)
    timers.advance()
    assert looks_sent(switch) == [PONDERING]
    driver.on_presence(view(gaze=(20.0, 20.0)))
    assert switch.take() == []


def test_thinking_keeps_its_own_look(rig):
    driver, switch, _, timers, _ = connected(rig)
    driver.on_presence(view(gaze=(20.0, 20.0)))
    timers.advance(1)
    switch.take()
    driver.on_state(State.THINKING)
    timers.advance(1)
    driver.on_presence(view(gaze=(-20.0, 0.0)))
    assert looks_sent(switch) == [PONDERING]


@pytest.mark.parametrize(
    ("state", "base"), [(State.LISTENING, LISTENING), (State.SPEAKING, NEUTRAL)]
)
def test_listening_and_speaking_follow_too(rig, state, base):
    driver, switch, _, timers, _ = connected(rig)
    driver.on_state(state)
    switch.take()
    timers.advance(1)
    driver.on_presence(view(gaze=(16.0, 0.0)))
    assert looks_sent(switch) == [gazed(base, 16, 0, ms=GAZE_MS)]


def test_changes_under_a_step_send_nothing(rig):
    driver, switch, _, timers, _ = connected(rig)
    driver.on_presence(view(gaze=(1.9, 0.0)))
    timers.advance(1)
    driver.on_presence(view(gaze=(2.1, -2.0)))  # no jitter at a rounding edge
    timers.advance(1)
    driver.on_presence(view(gaze=(-1.9, 3.9)))
    timers.advance(1)
    assert switch.take() == []
    driver.on_presence(view(gaze=(4.2, 0.0)))
    assert looks_sent(switch) == [gazed(NEUTRAL, 4, 0, ms=GAZE_MS)]


def test_at_most_five_gaze_looks_a_second_and_the_newest_last(rig):
    driver, switch, bus, timers, clock = connected(rig)
    times = []
    send_look = switch.send_look

    def timed(look):
        times.append(clock.now)
        return send_look(look)

    switch.send_look = timed
    for i in range(1, 21):  # a new gaze every 50 ms for a second
        driver.on_presence(view(gaze=(float(2 * i), 0.0)))
        timers.advance(0.05)
    timers.advance(1)
    sent = looks_sent(switch)
    assert 2 <= len(sent) <= 6
    assert sent[-1] == gazed(NEUTRAL, 40, 0, ms=GAZE_MS)
    assert len([e for e in bus.take() if e[0] == "look"]) == len(sent)
    assert len(times) == len(sent)
    assert all(b - a >= GAZE_INTERVAL - 1e-9 for a, b in itertools.pairwise(times))


def test_a_held_gaze_is_sent_when_its_interval_is_up(rig):
    driver, switch, _, timers, _ = connected(rig)
    driver.on_presence(view(gaze=(8.0, 0.0)))
    assert looks_sent(switch) == [gazed(NEUTRAL, 8, 0, ms=GAZE_MS)]
    timers.advance(0.05)
    driver.on_presence(view(gaze=(16.0, 0.0)))
    driver.on_presence(view(gaze=(24.0, 0.0)))  # the newest wins
    timers.advance(GAZE_INTERVAL - 0.05 - 0.001)
    assert switch.take() == []
    timers.advance(0.002)
    assert looks_sent(switch) == [gazed(NEUTRAL, 24, 0, ms=GAZE_MS)]


def test_a_state_change_is_sent_at_once_with_its_own_ms(rig):
    driver, switch, _, _, _ = connected(rig)
    driver.on_presence(view(gaze=(8.0, 0.0)))
    driver.on_state(State.LISTENING)  # within 200 ms of the gaze: still at once
    driver.on_emotion("happy")
    driver.on_state(State.SPEAKING)
    assert looks_sent(switch) == [
        gazed(NEUTRAL, 8, 0, ms=GAZE_MS),
        gazed(LISTENING, 8, 0),
        gazed(HAPPY, 8, 0),
    ]


def test_a_here_change_is_sent_at_once(rig):
    driver, switch, _, _, _ = connected(rig)
    driver.on_presence(view(gaze=(8.0, 0.0)))
    driver.on_presence(view(here=False))
    driver.on_presence(view(here=True, gaze=(-8.0, 0.0), arrived_after=600))
    assert looks_sent(switch) == [
        gazed(NEUTRAL, 8, 0, ms=GAZE_MS),
        ASLEEP,
        gazed(NEUTRAL, -8, 0),
    ]


def test_set_follow_off_returns_the_gaze_to_the_looks_own(rig):
    driver, switch, _, timers, _ = connected(rig)
    driver.on_presence(view(gaze=(20.0, -12.0)))
    switch.take()
    driver.set_follow(False)
    assert looks_sent(switch) == [replace(NEUTRAL, ms=GAZE_MS)]
    timers.advance(1)
    driver.on_presence(view(gaze=(-20.0, 0.0)))
    assert switch.take() == []
    driver.set_follow(True)
    assert looks_sent(switch) == [gazed(NEUTRAL, -20, 0, ms=GAZE_MS)]


def test_a_preview_wins_over_the_gaze(rig):
    driver, switch, _, timers, _ = connected(rig)
    driver.preview(TRY_A)
    timers.advance(1)
    driver.on_presence(view(gaze=(20.0, 0.0)))
    timers.advance(1)
    assert looks_sent(switch) == [TRY_A]
    driver.stop_preview()  # the robot showed the preview: the look's own blend
    assert looks_sent(switch) == [gazed(NEUTRAL, 20, 0)]


@pytest.mark.parametrize("welcome", [True, False])
def test_a_new_robot_gets_the_gazed_look_with_its_own_blend(rig, welcome):
    driver, switch, _, _, _ = connected(rig)
    driver.on_presence(view(gaze=(20.0, 0.0)))
    assert looks_sent(switch) == [gazed(NEUTRAL, 20, 0, ms=GAZE_MS)]
    driver.on_robot(False, False)
    if welcome:
        assert driver.welcome_looks() == (ASLEEP, gazed(NEUTRAL, 20, 0))
    driver.on_robot(True, True)
    expected = [] if welcome else [("sleep_look", ASLEEP), ("look", gazed(NEUTRAL, 20, 0))]
    assert switch.take() == expected


def test_presence_with_no_robot_sends_nothing_and_never_raises(rig):
    driver, switch, bus, timers, _ = rig
    driver.on_presence(view(gaze=(20.0, 0.0)))
    timers.advance(0.05)
    driver.on_presence(view(gaze=(-20.0, 0.0)))
    timers.advance(1)
    driver.on_presence(view(here=False))
    assert switch.take() == []
    assert bus.take()[-1] == ("look", False, {"look": ASLEEP.to_json(), "preview": False})


def test_a_bad_gaze_is_ignored(rig):
    driver, switch, _, _, _ = connected(rig)
    driver.on_presence(view(gaze=(float("nan"), 0.0)))
    driver.on_presence(None)  # never raises
    assert switch.take() == []


@pytest.mark.parametrize("gaze", ["xy", (1.0,), (1.0, 2.0, 3.0), ("a", 0.0), (None, 0.0)])
def test_a_malformed_gaze_still_takes_the_here_change(rig, gaze):
    driver, switch, _, _, _ = connected(rig)
    driver.on_presence(view(here=False, gaze=gaze))
    assert looks_sent(switch) == [ASLEEP]
