"""The timer and pomodoro tools: input checks, the hand-off to the loop, the Live tab's
action events and the schemas. A real Timers on a fake clock; nothing sleeps for real."""

import asyncio
import concurrent.futures
import logging
import math
import threading
import time

import pytest

import desk_buddy.tools.timers as timers_tools
from desk_buddy.timers import Timers
from desk_buddy.tools.registry import ToolError, ToolRegistry
from desk_buddy.tools.timers import NO_ANSWER, TimerTools, call_on_loop


class FakeClock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


class Handle:
    def cancel(self):
        pass


class Bus:
    def __init__(self):
        self.events = []

    def publish(self, kind, **fields):
        self.events.append((kind, fields))


class Rig:
    def __init__(self):
        self.clock = FakeClock()
        self.alerts = []
        self.timers = Timers(
            clock=self.clock, call_later=lambda delay, fn: Handle(), on_alert=self.alerts.append
        )
        self.bus = Bus()
        self.posted = 0

        def post(fn):
            self.posted += 1
            return fn()

        self.tools = TimerTools(self.timers, post=post, bus=self.bus)

    def actions(self):
        return [(f["tool"], f["args"], f["outcome"]) for kind, f in self.bus.events]


@pytest.fixture
def rig():
    return Rig()


# --- the timer ---


def test_timer_set_check_cancel(rig):
    t = rig.tools
    assert t.timer("set", 15, "pasta") == "Set a 15-minute pasta timer."
    assert t.timer("check", 0, "") == "15 minutes left on the 15-minute pasta timer."
    assert t.timer("cancel", 0, "") == "Cancelled the 15-minute pasta timer."
    assert t.timer("cancel", 0, "") == "No timer was running."
    assert t.timer("check", 0, "") == "No timer is running."
    assert rig.posted == 5


def test_timer_minutes_are_turned_into_whole_seconds(rig):
    t = rig.tools
    assert t.timer("set", 1.5, "") == "Set a timer for 1 minute 30 seconds."
    assert t.timer("set", 1440, "").endswith("Set a 24-hour timer.")
    assert t.timer("set", 0.5, "egg").endswith("Set a 30-second egg timer.")
    assert t.timer("set", 0.01, "").endswith("Set a 1-second timer.")  # 0.6 s rounds to 1


@pytest.mark.parametrize(
    "minutes", [0, -1, 1440.01, math.nan, math.inf, -math.inf, True, "5", None]
)
def test_timer_refuses_bad_minutes(rig, minutes):
    with pytest.raises(ToolError, match="minutes must be"):
        rig.tools.timer("set", minutes, "")
    assert rig.posted == 0


def test_timer_refuses_a_length_that_rounds_to_nothing(rig):
    with pytest.raises(ToolError, match="at least 1 second"):
        rig.tools.timer("set", 0.004, "")
    assert rig.posted == 0


def test_timer_cleans_the_label(rig):
    assert rig.tools.timer("set", 1, "  pasta   sauce ") == "Set a 1-minute pasta sauce timer."
    assert rig.timers.chest_state().timer[2] == "pasta sauce"
    assert rig.tools.timer("set", 1, "   ").endswith("Set a 1-minute timer.")


@pytest.mark.parametrize("label", ["x" * 21, "crème", "<b>", "a\nb", "a\tb", 5, None])
def test_timer_refuses_bad_labels(rig, label):
    with pytest.raises(ToolError, match="label must be"):
        rig.tools.timer("set", 5, label)
    assert rig.posted == 0


def test_check_and_cancel_ignore_minutes_and_label(rig):
    rig.tools.timer("set", 5, "")
    assert rig.tools.timer("check", math.nan, "<b>") == "5 minutes left on the 5-minute timer."
    assert rig.tools.timer("cancel", -1, "x" * 50) == "Cancelled the 5-minute timer."


@pytest.mark.parametrize("action", ["start", "", "SET", None])
def test_timer_refuses_unknown_actions(rig, action):
    with pytest.raises(ToolError, match="action must be set, check or cancel"):
        rig.tools.timer(action, 5, "")
    assert rig.posted == 0


# --- the pomodoro ---


def test_pomodoro_every_action(rig):
    p = rig.tools.pomodoro
    assert p("start", 0, 0, 0, 0) == "Started a pomodoro: work for 25 minutes, round 1 of 4."
    assert p("check", 0, 0, 0, 0) == "Work, round 1 of 4: 25 minutes left."
    assert p("pause", 0, 0, 0, 0) == "Paused with 25 minutes left."
    assert p("resume", 0, 0, 0, 0) == "Resumed: 25 minutes of work left."
    assert p("skip", 0, 0, 0, 0) == "Skipped to the break: 5 minutes."
    assert p("stop", 0, 0, 0, 0) == "Stopped the pomodoro."
    assert p("stop", 0, 0, 0, 0) == "No pomodoro was running."


def test_pomodoro_custom_lengths(rig):
    p = rig.tools.pomodoro
    assert p("start", 50, 10, 0, 2) == "Started a pomodoro: work for 50 minutes, round 1 of 2."
    p("skip", 0, 0, 0, 0)
    assert p("check", 0, 0, 0, 0) == "Break, round 1 of 2: 10 minutes left."
    p("skip", 0, 0, 0, 0)
    p("skip", 0, 0, 0, 0)
    assert p("check", 0, 0, 0, 0) == "Long break, round 2 of 2: 15 minutes left."


@pytest.mark.parametrize(
    ("name", "low", "high", "default"),
    [
        ("work", 1, 120, 25),
        ("short_break", 1, 60, 5),
        ("long_break", 1, 60, 15),
        ("rounds", 2, 8, 4),
    ],
)
def test_pomodoro_range_edges(rig, name, low, high, default):
    def start(value):
        lengths = {"work": 0, "short_break": 0, "long_break": 0, "rounds": 0, name: value}
        return rig.tools.pomodoro("start", **lengths)

    assert start(low).startswith("Started")
    assert start(high).startswith("Restarted")
    for bad in (low - 1 if low > 1 else -1, high + 1, True, 2.0, "5", None):
        with pytest.raises(ToolError) as caught:
            start(bad)
        unit = " of minutes" if name != "rounds" else ""
        assert str(caught.value) == (
            f"{name} must be a whole number{unit} from {low} to {high} (0 for {default})."
        )


def test_pomodoro_zero_and_one_are_refused_for_rounds_but_zero_is_the_default(rig):
    assert rig.tools.pomodoro("start", 0, 0, 0, 0).endswith("round 1 of 4.")
    with pytest.raises(ToolError):
        rig.tools.pomodoro("start", 0, 0, 0, 1)


def test_pomodoro_non_start_actions_ignore_the_lengths(rig):
    p = rig.tools.pomodoro
    p("start", 0, 0, 0, 0)
    assert p("pause", 999, -1, True, "x") == "Paused with 25 minutes left."
    assert p("check", None, None, None, None).endswith("It's paused.")


@pytest.mark.parametrize("action", ["begin", "", "Start", None])
def test_pomodoro_refuses_unknown_actions(rig, action):
    with pytest.raises(ToolError, match="action must be start, pause, resume, skip, stop or check"):
        rig.tools.pomodoro(action, 0, 0, 0, 0)
    assert rig.posted == 0


# --- the Live tab ---


def test_every_call_publishes_an_action_event(rig):
    rig.tools.timer("set", 15, "pasta")
    rig.tools.timer("set", 1.5, "")
    rig.tools.timer("check", 0, "")
    rig.tools.pomodoro("start", 0, 0, 0, 0)
    rig.tools.pomodoro("start", 50, 10, 20, 3)
    rig.tools.pomodoro("pause", 7, 7, 7, 7)
    with pytest.raises(ToolError):
        rig.tools.timer("set", 2000, "pasta")
    with pytest.raises(ToolError):
        rig.tools.pomodoro("start", 500, 0, 0, 0)
    assert rig.actions() == [
        ("timer", "set 15 min pasta", "ok"),
        ("timer", "set 1.5 min", "ok"),
        ("timer", "check", "ok"),
        ("pomodoro", "start 25/5/15 x4", "ok"),
        ("pomodoro", "start 50/10/20 x3", "ok"),
        ("pomodoro", "pause", "ok"),
        ("timer", "set 2000 min pasta", "refused"),
        ("pomodoro", "start 500/5/15 x4", "refused"),
    ]
    kinds = {kind for kind, _ in rig.bus.events}
    assert kinds == {"action"}
    assert rig.bus.events[0][1]["result"] == "Set a 15-minute pasta timer."


def test_refused_args_stay_short_and_on_one_line(rig):
    with pytest.raises(ToolError):
        rig.tools.timer("set", 5, "a\nb" + "x" * 100)
    with pytest.raises(ToolError):
        rig.tools.timer("x" * 100, 5, "")
    args = [a for _, a, _ in rig.actions()]
    assert all("\n" not in a and len(a) <= 60 for a in args)


def test_no_answer_from_the_loop_is_a_failed_action():
    bus = Bus()

    def post(fn):
        raise ToolError(NO_ANSWER)

    tools = TimerTools(Timers(call_later=lambda d, f: Handle()), post=post, bus=bus)
    with pytest.raises(ToolError, match=NO_ANSWER):
        tools.timer("check", 0, "")
    assert bus.events[0][1]["outcome"] == "failed"


def test_no_bus_is_fine():
    tools = TimerTools(Timers(call_later=lambda d, f: Handle()), post=lambda fn: fn())
    assert tools.timer("check", 0, "") == "No timer is running."


def test_timers_never_go_through_the_action_guard(rig, caplog):
    import inspect

    assert "guard" not in inspect.signature(TimerTools).parameters
    registry = ToolRegistry(rig.tools.tools())
    with caplog.at_level(logging.INFO):
        assert not registry.run("timer", {"action": "set", "minutes": 5, "label": ""}).is_error
        assert registry.run("timer", {"action": "set", "minutes": -5, "label": ""}).is_error
    assert "Action:" not in caplog.text


# --- the schemas ---


def test_schemas_are_strict_with_every_property_required(rig):
    tools = {t.name: t for t in rig.tools.tools()}
    assert list(tools) == ["timer", "pomodoro"]
    for tool in tools.values():
        assert tool.strict
        schema = tool.input_schema
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) == set(schema["properties"])
        for prop in schema["properties"].values():
            assert isinstance(prop["type"], str) and "anyOf" not in prop
            assert prop["type"] != "null"
    timer = tools["timer"].input_schema["properties"]
    assert timer["action"]["enum"] == ["set", "check", "cancel"]
    assert timer["minutes"]["type"] == "number"
    assert timer["label"]["type"] == "string"
    pomodoro = tools["pomodoro"].input_schema["properties"]
    assert pomodoro["action"]["enum"] == ["start", "pause", "resume", "skip", "stop", "check"]
    for name in ("work", "short_break", "long_break", "rounds"):
        assert pomodoro[name]["type"] == "integer"
    assert list(tools["timer"].input_schema["properties"]) == ["action", "minutes", "label"]


def test_descriptions_say_the_rules(rig):
    timer, pomodoro = (t.description for t in rig.tools.tools())
    assert "1.5" in timer and "1440" in timer and '""' in timer and "chime" in timer
    assert "20" in timer and "letters, digits and spaces" in timer
    assert "25" in pomodoro and "0 means the default" in pomodoro and "chime" in pomodoro


# --- call_on_loop ---


@pytest.fixture
def loop_thread():
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    yield loop, thread
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)
    loop.close()


def test_call_on_loop_runs_fn_on_the_loops_thread(loop_thread):
    loop, thread = loop_thread
    post = call_on_loop(loop)
    seen = []

    def fn():
        seen.append(threading.get_ident())
        return "done"

    assert post(fn) == "done"
    assert seen == [thread.ident] != [threading.get_ident()]


def test_call_on_loop_passes_a_tool_error_back(loop_thread):
    post = call_on_loop(loop_thread[0])

    def fn():
        raise ToolError("nope")

    with pytest.raises(ToolError, match="nope"):
        post(fn)


def test_call_on_loop_times_out_when_the_loop_is_blocked(loop_thread):
    loop, _ = loop_thread
    release = threading.Event()
    loop.call_soon_threadsafe(release.wait, 5)  # blocks the loop
    ran = []
    try:
        with pytest.raises(ToolError) as caught:
            call_on_loop(loop, timeout=0.05)(lambda: ran.append(1) or "x")
        assert str(caught.value) == NO_ANSWER
    finally:
        release.set()
    # A call that timed out never runs later.
    assert call_on_loop(loop)(lambda: "after") == "after"
    assert ran == []


def test_call_on_loop_waits_for_a_call_that_started_before_the_timeout(loop_thread, monkeypatch):
    """Timed out, but the loop had already started fn: its result is returned (a timer
    that was set is never reported as not answered)."""
    loop, _ = loop_thread
    cancel_tried = threading.Event()

    class Future(concurrent.futures.Future):
        def cancel(self):
            cancel_tried.set()
            return super().cancel()

    monkeypatch.setattr(timers_tools.concurrent.futures, "Future", Future)

    def fn():
        assert cancel_tried.wait(5)  # still running when the caller gave up waiting
        return "Set a 15-minute timer."

    assert call_on_loop(loop, timeout=0.05)(fn) == "Set a 15-minute timer."


def test_call_on_loop_gives_up_on_a_started_call_that_never_finishes(loop_thread, monkeypatch):
    """The loop started fn but it's stuck: the second wait is bounded too."""
    loop, _ = loop_thread
    release = threading.Event()

    def fn():
        release.wait(5)
        return "late"

    try:
        with pytest.raises(ToolError) as caught:
            call_on_loop(loop, timeout=0.05)(fn)
        assert str(caught.value) == NO_ANSWER
    finally:
        release.set()


class Escape(BaseException):
    pass


def test_call_on_loop_with_fn_raising_a_base_exception_answers_at_once(loop_thread):
    loop, _ = loop_thread

    def fn():
        raise Escape

    started = time.monotonic()
    with pytest.raises(ToolError) as caught:
        call_on_loop(loop, timeout=2)(fn)
    assert str(caught.value) == NO_ANSWER
    assert time.monotonic() - started < 1  # set at once, not left to the timeout


def test_call_on_loop_with_a_closed_loop():
    loop = asyncio.new_event_loop()
    loop.close()
    with pytest.raises(ToolError) as caught:
        call_on_loop(loop)(lambda: "x")
    assert str(caught.value) == NO_ANSWER


def test_call_on_loop_on_the_loops_own_thread_calls_directly():
    async def main():
        post = call_on_loop(asyncio.get_running_loop(), timeout=0.01)
        return post(lambda: threading.get_ident())

    assert asyncio.run(main()) == threading.get_ident()
