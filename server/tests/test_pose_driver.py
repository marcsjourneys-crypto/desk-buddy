"""The pose driver: the head's pose sent only when it changes (listening sends nothing),
the page's pose event, the welcome poses, a save that changes the asleep pose, and the
preview (refusals, the rate limit and coalescing, the 60 s cap and every way it ends,
including one ended by listening, which sends nothing). A fake switch, clock and
call_later; the welcome order through the real server is in test_server.py."""

import threading

import pytest

from desk_buddy.expressions import DEFAULT_HEAD, ExpressionStore, Pose
from desk_buddy.look_driver import BUSY, PREVIEW_INTERVAL, PREVIEW_SECONDS
from desk_buddy.loop import State
from desk_buddy.pose_driver import FAILED, NO_ROBOT, PoseDriver

IDLE = DEFAULT_HEAD["idle"]
THINKING = DEFAULT_HEAD["thinking"]
SPEAKING = DEFAULT_HEAD["speaking"]
ASLEEP = DEFAULT_HEAD["asleep"]
TRY_A = Pose(30, 10, 60)
TRY_B = Pose(-30, -10, 120)
TRY_C = Pose(45, 0, 90)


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
        self.sent = []  # ("pose" | "sleep_pose", pose), only those delivered
        self.fail = False  # sends raise
        self.delivers = True  # False: sends return False (a closing link), nothing sent

    def _send(self, kind, pose):
        if self.fail:
            raise RuntimeError("boom")
        if self.delivers:
            self.sent.append((kind, pose))
        return self.delivers

    def send_pose(self, pose):
        return self._send("pose", pose)

    def send_sleep_pose(self, pose):
        return self._send("sleep_pose", pose)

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
    driver = PoseDriver(store, switch, bus, clock=clock, call_later=timers)
    return driver, switch, bus, timers, clock


def connected(rig, poses=True):
    """A robot attached (after its welcome poses), with nothing sent or published since."""
    driver, switch, bus, timers, _ = rig
    driver.welcome_poses()
    driver.on_robot(True, poses)
    timers.advance()
    switch.take()
    bus.take()
    return rig


def poses_sent(switch):
    return [pose for kind, pose in switch.take() if kind == "pose"]


def event(pose, preview=False):
    return ("pose", False, {"pose": None if pose is None else pose.to_json(), "preview": preview})


def save(store, timers, **changes):
    """A save changing the head's poses, e.g. asleep=pose; the driver's work runs."""
    raw = store.current().to_json()
    for state, pose in changes.items():
        raw["head"][state] = pose.to_json()
    lib, errors = store.update(raw)
    assert errors == []
    timers.advance()
    return lib


# --- sending only on change ---


def test_a_pose_is_sent_only_when_it_changes(rig):
    driver, switch, bus, _, _ = connected(rig)
    driver.on_state(State.IDLE)
    assert switch.take() == [] and bus.take() == []
    driver.on_state(State.LISTENING)
    driver.on_state(State.THINKING)
    driver.on_state(State.THINKING)
    assert poses_sent(switch) == [THINKING]
    assert bus.take() == [event(None), event(THINKING)]


def test_every_states_pose(rig):
    driver, switch, _, _, _ = connected(rig)
    driver.on_state(State.THINKING)
    driver.on_state(State.SPEAKING)
    driver.on_state(State.IDLE)
    driver.on_state("asleep")
    driver.on_state(State.SPEAKING)
    driver.on_state("nonsense")  # anything else: asleep
    assert poses_sent(switch) == [THINKING, SPEAKING, IDLE, ASLEEP, SPEAKING, ASLEEP]


def test_listening_sends_nothing_and_keeps_what_was_sent(rig):
    driver, switch, _, _, _ = connected(rig)
    driver.on_state(State.LISTENING)
    driver.on_state(State.IDLE)  # the head never moved
    assert switch.take() == []
    driver.on_state(State.SPEAKING)
    driver.on_state("listening")  # a follow-up window: the head stays where it is
    assert poses_sent(switch) == [SPEAKING]
    driver.on_state(State.THINKING)
    assert poses_sent(switch) == [THINKING]


def test_the_page_gets_the_pose_with_no_robot(rig):
    driver, switch, bus, _, _ = rig
    driver.on_state(State.THINKING)
    assert switch.take() == []
    assert bus.take() == [event(THINKING)]


def test_a_robot_without_poses_gets_nothing(rig, store):
    driver, switch, _, timers, _ = rig
    assert driver.welcome_poses() == (ASLEEP, IDLE)
    driver.on_robot(True, False)
    timers.advance()
    assert driver.robot_poses is False
    driver.on_state(State.THINKING)
    save(store, timers, asleep=TRY_A)
    assert switch.take() == []
    assert driver.preview(TRY_B) == (False, NO_ROBOT)
    assert switch.take() == []


# --- connecting ---


def test_a_robot_that_got_the_welcome_poses_is_not_sent_them_again(rig):
    driver, switch, _, _, _ = rig
    assert driver.welcome_poses() == (ASLEEP, IDLE)
    driver.on_robot(True, True)
    assert driver.robot_poses is True
    assert switch.take() == []


def test_the_welcome_while_listening_has_no_pose(rig):
    driver, switch, _, _, _ = rig
    driver.on_state(State.LISTENING)
    assert driver.welcome_poses() == (ASLEEP, None)
    driver.on_robot(True, True)
    assert switch.take() == []
    driver.on_state(State.THINKING)
    assert poses_sent(switch) == [THINKING]


def test_a_change_between_the_welcome_and_the_attach_is_sent(rig, store):
    driver, switch, _, timers, _ = rig
    driver.welcome_poses()
    driver.on_state(State.THINKING)  # no robot yet: nothing sent
    save(store, timers, asleep=TRY_A)
    assert switch.take() == []
    driver.on_robot(True, True)
    assert switch.take() == [("sleep_pose", TRY_A), ("pose", THINKING)]


def test_a_robot_attached_without_a_welcome_gets_both_poses(rig):
    driver, switch, _, _, _ = rig
    driver.on_robot(True, True)
    assert switch.take() == [("sleep_pose", ASLEEP), ("pose", IDLE)]


def test_a_disconnect_stops_sending_and_a_reconnect_starts_again(rig):
    driver, switch, _, _, _ = connected(rig)
    driver.on_robot(False, False)
    assert driver.robot_poses is False
    driver.on_state(State.THINKING)
    assert switch.take() == []
    driver.on_robot(True, True)  # no welcome this time: everything is sent
    assert switch.take() == [("sleep_pose", ASLEEP), ("pose", THINKING)]


def test_a_reconnect_while_listening_sends_only_the_asleep_pose(rig):
    driver, switch, _, _, _ = connected(rig)
    driver.on_robot(False, False)
    driver.on_state(State.LISTENING)
    driver.on_robot(True, True)
    assert switch.take() == [("sleep_pose", ASLEEP)]
    driver.on_state(State.IDLE)  # the new robot's head is wherever it is: send idle
    assert poses_sent(switch) == [IDLE]


# --- saves ---


def test_a_save_that_changes_the_asleep_pose_sends_sleep_pose(rig, store):
    driver, switch, _, timers, _ = connected(rig)
    save(store, timers, asleep=TRY_A)
    assert switch.take() == [("sleep_pose", TRY_A)]


def test_a_save_that_leaves_the_poses_alone_sends_nothing(rig, store):
    driver, switch, bus, timers, _ = connected(rig)
    save(store, timers, thinking=TRY_A)  # thinking isn't shown now
    assert switch.take() == [] and bus.take() == []
    raw = store.current().to_json()
    raw["states"]["idle"] = "happy"  # an eyes-only change
    store.update(raw)
    timers.advance()
    assert switch.take() == [] and bus.take() == []


def test_a_save_that_changes_the_current_states_pose_sends_it(rig, store):
    driver, switch, bus, timers, _ = connected(rig)
    save(store, timers, idle=TRY_A)
    assert switch.take() == [("pose", TRY_A)]
    assert bus.take() == [event(TRY_A)]
    store.reset_all()
    timers.advance()
    assert switch.take() == [("pose", IDLE)]


def test_a_save_while_listening_sends_no_pose(rig, store):
    driver, switch, _, timers, _ = connected(rig)
    driver.on_state(State.LISTENING)
    save(store, timers, idle=TRY_A, asleep=TRY_B)
    assert switch.take() == [("sleep_pose", TRY_B)]


def test_the_store_callback_only_posts_to_the_loop(rig, store):
    """It runs on the writer's thread under the store's notify lock: it must neither send
    nor take the driver's lock, only hand the work to call_later(0, ...)."""
    driver, switch, _, timers, _ = connected(rig)
    with driver._lock:  # if the callback took this lock, the save would hang
        done = threading.Event()

        def write():
            raw = store.current().to_json()
            raw["head"]["idle"] = TRY_A.to_json()
            store.update(raw)
            done.set()

        t = threading.Thread(target=write)
        t.start()
        assert done.wait(5)
        t.join()
    assert switch.take() == []
    assert [p[0] for p in timers.pending] == [timers.clock.now]
    timers.advance()
    assert switch.take() == [("pose", TRY_A)]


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
        raw["head"]["idle"] = TRY_A.to_json()
        store.update(raw)
        return lib  # the library from before the save

    store.current = current_then_save
    switch = FakeSwitch()
    driver = PoseDriver(store, switch, FakeBus(), clock=clock, call_later=timers)
    timers.advance()
    driver.on_robot(True, True)
    assert poses_sent(switch) == [TRY_A]


# --- the preview ---


def test_a_preview_is_refused_without_a_poses_robot(rig):
    driver, switch, _, _, _ = rig
    assert driver.preview(TRY_A) == (False, NO_ROBOT)
    connected(rig, poses=False)
    assert driver.preview(TRY_A) == (False, NO_ROBOT)
    assert switch.take() == []


@pytest.mark.parametrize("state", [State.LISTENING, State.THINKING, State.SPEAKING])
def test_a_preview_is_refused_while_busy(rig, state):
    driver, switch, _, _, _ = connected(rig)
    driver.on_state(state)
    switch.take()
    assert driver.preview(TRY_A) == (False, BUSY)
    assert switch.take() == []


@pytest.mark.parametrize(
    "raw",
    [
        {"pan": 0, "tilt": 0},  # a missing key
        {"pan": 61, "tilt": 0, "speed": 90},  # out of range
        {"pan": True, "tilt": 0, "speed": 90},  # a bool
        {"pan": 0, "tilt": 0, "speed": 90, "roll": 0},  # an unknown key
        "nonsense",
    ],
)
def test_a_bad_preview_pose_is_refused(rig, raw):
    driver, switch, _, _, _ = connected(rig)
    ok, error = driver.preview(raw)
    assert ok is False and error.startswith("pose")
    assert switch.take() == []
    assert not driver.previewing


def test_a_preview_mapping_is_checked_and_sent(rig):
    driver, switch, bus, _, _ = connected(rig)
    assert driver.preview(TRY_A.to_json()) == (True, None)
    assert poses_sent(switch) == [TRY_A]
    assert bus.take() == [event(TRY_A, preview=True)]
    assert driver.previewing


def test_previews_are_limited_to_ten_a_second_and_the_last_is_sent(rig):
    driver, switch, _, timers, _ = connected(rig)
    assert driver.preview(TRY_A) == (True, None)
    timers.advance(0.02)
    assert driver.preview(TRY_B) == (True, None)
    timers.advance(0.02)
    assert driver.preview(TRY_C) == (True, None)  # replaces TRY_B
    assert poses_sent(switch) == [TRY_A]
    timers.advance(PREVIEW_INTERVAL - 0.04 - 0.001)
    assert poses_sent(switch) == []
    timers.advance(0.002)  # 100 ms after TRY_A
    assert poses_sent(switch) == [TRY_C]
    timers.advance(PREVIEW_INTERVAL)
    assert driver.preview(TRY_A) == (True, None)  # 100 ms on: sent at once
    assert poses_sent(switch) == [TRY_A]


def test_a_steady_stream_of_previews_is_sent_at_ten_a_second(rig):
    driver, switch, _, timers, _ = connected(rig)
    poses = [TRY_A, TRY_B, TRY_C]
    for i in range(100):  # a slider moved for one second, every 10 ms
        driver.preview(poses[i % 3])
        timers.advance(0.01)
    timers.advance(1)
    assert 9 <= len(poses_sent(switch)) <= 11


def test_the_same_preview_twice_is_sent_once(rig):
    driver, switch, _, timers, _ = connected(rig)
    driver.preview(TRY_A)
    timers.advance(1)
    driver.preview(TRY_A)
    timers.advance(1)
    assert poses_sent(switch) == [TRY_A]


def test_stop_preview_sends_the_idle_pose_again(rig):
    driver, switch, bus, timers, _ = connected(rig)
    driver.preview(TRY_A)
    timers.advance(0.01)
    driver.preview(TRY_B)  # waiting for its 100 ms: dropped by the stop
    driver.stop_preview()
    assert not driver.previewing
    timers.advance(1)
    assert poses_sent(switch) == [TRY_A, IDLE]
    assert bus.take()[-1] == event(IDLE)
    driver.stop_preview()  # nothing to stop: nothing sent
    assert switch.take() == []


def test_listening_ends_the_preview_and_sends_nothing(rig):
    driver, switch, bus, timers, _ = connected(rig)
    driver.preview(TRY_A)
    bus.take()
    driver.on_state(State.LISTENING)  # a wake or a key press
    assert not driver.previewing
    assert poses_sent(switch) == [TRY_A]  # the head holds the preview pose
    assert bus.take() == [event(None)]
    timers.advance(PREVIEW_SECONDS + 1)
    assert switch.take() == []
    driver.on_state(State.THINKING)  # the question ended: now it moves
    assert poses_sent(switch) == [THINKING]


def test_a_false_wake_after_a_preview_goes_back_to_idle(rig):
    driver, switch, _, _, _ = connected(rig)
    driver.preview(TRY_A)
    driver.on_state(State.LISTENING)
    driver.on_state(State.IDLE)
    assert poses_sent(switch) == [TRY_A, IDLE]


@pytest.mark.parametrize("state", [State.THINKING, State.SPEAKING, "asleep"])
def test_leaving_idle_for_a_pose_state_ends_the_preview_with_that_pose(rig, state):
    driver, switch, _, _, _ = connected(rig)
    driver.preview(TRY_A)
    driver.on_state(state)
    assert not driver.previewing
    want = {State.THINKING: THINKING, State.SPEAKING: SPEAKING, "asleep": ASLEEP}[state]
    assert poses_sent(switch) == [TRY_A, want]


def test_a_disconnect_ends_the_preview(rig):
    driver, switch, bus, _, _ = connected(rig)
    driver.preview(TRY_A)
    switch.take()
    bus.take()
    driver.on_robot(False, False)
    assert not driver.previewing
    assert switch.take() == []  # no robot to send it to
    assert bus.take() == [event(IDLE)]


def test_a_new_robot_ends_the_preview(rig):
    driver, switch, _, _, _ = connected(rig)
    driver.preview(TRY_A)
    driver.welcome_poses()
    driver.on_robot(True, True)  # replaced, with no disconnect first
    assert not driver.previewing
    assert poses_sent(switch) == [TRY_A]  # the new robot had the real pose in its welcome


def test_a_closed_page_ends_the_preview(rig):
    driver, switch, _, _, _ = connected(rig)
    driver.preview(TRY_A)
    driver.on_page_closed()
    assert not driver.previewing
    assert poses_sent(switch) == [TRY_A, IDLE]
    driver.on_page_closed()  # no preview: nothing
    assert switch.take() == []


def test_the_preview_ends_after_60_seconds_counted_from_the_last_one(rig):
    driver, switch, _, timers, _ = connected(rig)
    driver.preview(TRY_A)
    timers.advance(30)
    driver.preview(TRY_B)  # restarts the 60 s
    timers.advance(PREVIEW_SECONDS - 1)
    assert driver.previewing
    assert poses_sent(switch) == [TRY_A, TRY_B]
    timers.advance(2)
    assert not driver.previewing
    assert poses_sent(switch) == [IDLE]


def test_an_old_cap_timer_never_ends_a_later_preview(rig):
    driver, _, _, timers, _ = connected(rig)
    driver.preview(TRY_A)
    driver.stop_preview()
    timers.advance(30)
    driver.preview(TRY_B)
    timers.advance(PREVIEW_SECONDS - 1)  # the first preview's 60 s are long gone
    assert driver.previewing
    timers.advance(2)
    assert not driver.previewing


def test_while_previewing_changes_update_the_real_pose_silently(rig, store):
    driver, switch, bus, timers, _ = connected(rig)
    driver.preview(TRY_A)
    switch.take()
    bus.take()
    driver.on_state(State.IDLE)
    save(store, timers, idle=TRY_C)
    assert switch.take() == [] and bus.take() == []
    driver.stop_preview()
    assert poses_sent(switch) == [TRY_C]


def test_a_save_during_a_preview_still_sends_a_new_asleep_pose(rig, store):
    driver, switch, _, timers, _ = connected(rig)
    driver.preview(TRY_A)
    switch.take()
    save(store, timers, asleep=TRY_B)
    assert switch.take() == [("sleep_pose", TRY_B)]
    assert driver.previewing


def test_a_preview_ending_on_the_real_pose_sends_nothing_new(rig):
    driver, switch, _, _, _ = connected(rig)
    driver.preview(IDLE)  # the same as the real pose: nothing to send
    assert switch.take() == []
    driver.preview(TRY_A)  # within 100 ms: waits
    driver.stop_preview()
    assert switch.take() == []  # TRY_A never went out, so the head is still at idle


def test_a_waiting_preview_is_dropped_when_carl_starts_listening(rig):
    driver, switch, _, timers, _ = connected(rig)
    driver.preview(TRY_A)
    driver.preview(TRY_B)  # waits for its 100 ms
    driver.on_state(State.LISTENING)
    assert poses_sent(switch) == [TRY_A]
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
    assert poses_sent(switch) == [TRY_A, IDLE, TRY_C]
    timers.advance(PREVIEW_INTERVAL)  # the old flush fires: TRY_B must not appear
    assert switch.take() == []
    timers.advance(PREVIEW_SECONDS - 0.13)  # past the old cap, before the new one
    assert driver.previewing
    assert switch.take() == []
    timers.advance(1)
    assert not driver.previewing
    assert poses_sent(switch) == [IDLE]


# --- the page's events ---


def test_the_events_carry_the_preview_flag(rig):
    driver, _, bus, _, _ = connected(rig)
    driver.preview(TRY_A)
    driver.stop_preview()
    driver.preview(IDLE)  # the same pose as the real one, but now a preview
    driver.stop_preview()
    driver.preview(TRY_B)
    driver.on_state(State.LISTENING)  # the server ended it: preview false, pose null
    assert bus.take() == [
        event(TRY_A, preview=True),
        event(IDLE),
        event(IDLE, preview=True),
        event(IDLE),
        event(TRY_B, preview=True),
        event(None),
    ]


# --- delivery ---


def test_an_undelivered_pose_is_sent_again_later(rig):
    driver, switch, _, _, _ = connected(rig)
    switch.delivers = False
    driver.on_state(State.THINKING)
    assert switch.take() == []
    switch.delivers = True
    driver.on_state(State.THINKING)  # the same pose, but it never arrived
    assert poses_sent(switch) == [THINKING]


def test_an_undelivered_sleep_pose_is_sent_again_later(rig, store):
    driver, switch, _, timers, _ = connected(rig)
    switch.delivers = False
    save(store, timers, asleep=TRY_A)
    switch.delivers = True
    driver.on_state(State.THINKING)
    assert switch.take() == [("sleep_pose", TRY_A), ("pose", THINKING)]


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
    assert switch.take() == [("pose", TRY_A)]


def test_a_preview_while_the_old_robot_was_attached_is_not_trusted_at_attach(rig):
    """welcome_poses() for the new robot, then a preview reaches the old one, then the
    new robot is attached: its welcome pose is stale, so the real pose is sent again."""
    driver, switch, _, _, _ = connected(rig)
    assert driver.welcome_poses() == (ASLEEP, IDLE)
    assert driver.preview(TRY_A) == (True, None)  # to the old robot, still attached
    driver.on_robot(True, True)
    sent = switch.take()
    assert ("pose", TRY_A) in sent
    assert [pose for kind, pose in sent if kind == "pose"][-1] == IDLE


# --- never raising ---


def test_nothing_raises_into_the_caller(rig, caplog):
    driver, switch, bus, timers, _ = connected(rig)
    switch.fail = True
    bus.publish = None  # a broken bus too
    driver.on_state(State.THINKING)
    driver.on_state(State.IDLE)
    assert driver.preview(TRY_A) == (False, FAILED)
    assert not driver.previewing
    driver.stop_preview()
    driver.on_page_closed()
    driver.on_robot(False, False)
    driver.on_robot(True, True)
    assert driver.welcome_poses() == (ASLEEP, IDLE)
    assert "Poses: couldn't send a pose" in caplog.text


def test_a_broken_driver_never_raises(rig, caplog):
    driver, switch, _, _, _ = connected(rig)
    clock, driver._clock = driver._clock, lambda: 1 / 0
    assert driver.preview(TRY_A) == (False, FAILED)
    driver._clock = clock
    driver._lib = None  # as if something went badly wrong
    driver.on_state(State.THINKING)
    assert driver.welcome_poses() == (ASLEEP, IDLE)  # the built-in defaults
    assert "Poses: PoseDriver.on_state failed" in caplog.messages
    assert "Poses: PoseDriver.welcome_poses failed" in caplog.messages
    assert not any(m.startswith("Looks:") for m in caplog.messages)
    # Logged under this module's own logger, not look_driver's.
    assert {r.name for r in caplog.records if "failed" in r.getMessage()} == {
        "desk_buddy.pose_driver"
    }
    assert switch.take() == []
