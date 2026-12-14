"""The camera's look tool: results, events, and when build_tools offers it."""

import asyncio
import logging
import threading

import pytest

from desk_buddy.camera import CameraHub, CameraTimeout, CameraUnavailable, Snapshot
from desk_buddy.config import Settings
from desk_buddy.events import EventBus
from desk_buddy.tools import build_tools
from desk_buddy.tools.camera import NO_ANSWER, OFF, TAKEN, CameraTools
from desk_buddy.tools.registry import ToolImage

JPEG = b"\xff\xd8\xff\xe0" + b"picture-bytes" * 10


class FakeHub:
    def __init__(self, connected=True, result=None, error=None):
        self.connected = connected
        self._result = result if result is not None else Snapshot(7, JPEG)
        self._error = error
        self.calls = []

    def snapshot_threadsafe(self, loop, timeout):
        self.calls.append((loop, timeout))
        if self._error is not None:
            raise self._error
        return self._result


class RecordingBus:
    def __init__(self):
        self.events = []

    def publish(self, type_, *, keep=True, **fields):
        self.events.append((type_, keep, fields))


LOOP = object()  # never used by the fake hub


def tools(hub, bus=None, enabled=lambda: True):
    return CameraTools(hub, LOOP, bus, enabled)


def test_look_is_one_strict_tool_with_no_inputs():
    (tool,) = tools(FakeHub()).tools()
    assert tool.name == "look"
    assert tool.strict
    assert tool.input_schema == {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }


def test_a_picture_goes_back_with_its_text_and_the_live_tab_gets_its_id():
    hub, bus = FakeHub(), RecordingBus()
    result = tools(hub, bus).look()
    assert result == (TAKEN, ToolImage("image/jpeg", JPEG))
    assert result[0] == "Here is the picture."
    assert hub.calls == [(LOOP, 3.0)]
    assert bus.events == [
        (
            "action",
            True,
            {"tool": "look", "args": "", "result": "ok", "outcome": "ok", "snapshot_id": 7},
        ),
        ("snapshot", True, {"snapshot_id": 7}),
    ]


def test_with_the_switch_off_no_picture_is_taken_and_the_look_is_refused():
    hub, bus = FakeHub(), RecordingBus()
    assert tools(hub, bus, enabled=lambda: False).look() == OFF == "The camera is off."
    assert hub.calls == []
    assert bus.events == [
        ("action", True, {"tool": "look", "args": "", "result": OFF, "outcome": "refused"})
    ]


def test_a_switch_that_cant_be_read_counts_as_off():
    def broken():
        raise RuntimeError("settings gone")

    hub = FakeHub()
    assert tools(hub, enabled=broken).look() == OFF
    assert hub.calls == []


FAILED = ("action", True, {"tool": "look", "args": "", "result": NO_ANSWER, "outcome": "failed"})


@pytest.mark.parametrize("error", [CameraUnavailable("no camera"), CameraTimeout("slow")])
def test_no_camera_or_no_answer_is_a_plain_sentence_and_a_failed_look(error, caplog):
    caplog.set_level(logging.INFO, logger="desk_buddy.tools.camera")
    bus = RecordingBus()
    assert tools(FakeHub(error=error), bus).look() == NO_ANSWER == "The camera didn't answer."
    assert bus.events == [FAILED]
    assert f"no snapshot ({type(error).__name__})" in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_an_unexpected_snapshot_error_is_logged_as_an_error_and_never_raises(caplog):
    bus = RecordingBus()
    assert tools(FakeHub(error=RuntimeError("on the loop")), bus).look() == NO_ANSWER
    assert bus.events == [FAILED]
    (record,) = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert record.getMessage() == "Camera: snapshot failed unexpectedly"
    assert record.exc_info is not None


def test_a_broken_bus_never_costs_the_picture():
    class Broken:
        def publish(self, *a, **k):
            raise RuntimeError("bus down")

    assert tools(FakeHub(), Broken()).look() == (TAKEN, ToolImage("image/jpeg", JPEG))


def test_no_picture_bytes_reach_any_event():
    bus = EventBus()
    tools(FakeHub(), bus).look()
    tools(FakeHub(), bus, enabled=lambda: False).look()
    tools(FakeHub(error=CameraTimeout("slow")), bus).look()
    tools(FakeHub(error=RuntimeError("boom")), bus).look()
    text = repr(bus.recent())
    assert "picture-bytes" not in text and "ffd8" not in text and "\\xff" not in text
    assert [e["type"] for e in bus.recent()] == ["action", "snapshot", "action", "action", "action"]


def test_with_the_real_hub_and_no_camera_the_camera_didnt_answer():
    hub = CameraHub()
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    try:
        camera = CameraTools(hub, loop, None, lambda: True)
        assert not camera.connected
        assert camera.look() == NO_ANSWER
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(5)
        loop.close()


def test_the_registry_runs_look_into_an_outcome_with_the_picture():
    registry = build_tools(Settings(anthropic_api_key="k", camera=True), camera=tools(FakeHub()))
    outcome = registry.run("look", {})
    assert not outcome.is_error and outcome.done
    assert outcome.text == TAKEN
    assert outcome.image == ToolImage("image/jpeg", JPEG)


@pytest.mark.parametrize(
    ("switch", "connected", "offered"),
    [(True, True, True), (True, False, False), (False, True, False), (False, False, False)],
)
def test_look_is_offered_only_with_the_switch_on_and_a_camera_connected(switch, connected, offered):
    settings = Settings(anthropic_api_key="k", camera=switch)
    registry = build_tools(settings, camera=tools(FakeHub(connected=connected)))
    assert ("look" in registry) is offered
    assert "look" not in build_tools(settings)


def test_look_is_offered_with_computer_control_off():
    settings = Settings(anthropic_api_key="k", camera=True)
    assert not settings.computer_control
    assert "look" in build_tools(settings, camera=tools(FakeHub()))


def test_a_hub_that_cant_say_whether_it_is_connected_counts_as_not_connected(caplog):
    class Broken(FakeHub):
        @property
        def connected(self):
            raise RuntimeError("gone")

        @connected.setter
        def connected(self, value):
            pass

    caplog.set_level(logging.DEBUG, logger="desk_buddy.tools.camera")
    settings = Settings(anthropic_api_key="k", camera=True)
    assert "look" not in build_tools(settings, camera=tools(Broken()))
    (record,) = [r for r in caplog.records if r.name == "desk_buddy.tools.camera"]
    assert record.levelno == logging.DEBUG and record.exc_info is not None


def test_look_comes_right_after_the_timers():
    from desk_buddy.timers import Timers
    from desk_buddy.tools.timers import TimerTools

    settings = Settings(anthropic_api_key="k", camera=True)
    timers = TimerTools(Timers(call_later=lambda delay, fn: None), post=lambda fn: fn())
    registry = build_tools(settings, timers=timers, camera=tools(FakeHub()))
    assert registry.names() == ["timer", "pomodoro", "look"]


def test_tool_image_repr_never_shows_the_bytes():
    assert "picture-bytes" not in repr(ToolImage("image/jpeg", JPEG))
