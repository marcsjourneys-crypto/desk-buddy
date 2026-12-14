"""The camera's wiring (camera_wiring.py): the hub, presence, a fake face detector, the
real look driver (with a fake switch) and the welcome back, against the real /camera route
with FakeCamera. The hub and presence run on a fake clock; the detector on its worker."""

import asyncio
import contextlib
import dataclasses
import json
import logging

import pytest

from desk_buddy import camera_wiring
from desk_buddy.camera_wiring import MINUTE, CameraWiring, load_detector
from desk_buddy.config import Settings
from desk_buddy.expressions import ExpressionStore, default_library
from desk_buddy.fake_camera import FakeCamera
from desk_buddy.link.camera_protocol import RGB565_BYTES
from desk_buddy.link.switch import DeviceSwitch
from desk_buddy.look_driver import LookDriver, loop_call_later
from desk_buddy.server import create_app, start_server
from desk_buddy.vision import Face

CAMERA_TOKEN = "c" * 20
LIB = default_library()
NEUTRAL = LIB.look("neutral")
ASLEEP = LIB.look("asleep")
FACE = b"\xff" * RGB565_BYTES  # the fake detector sees a face in a white frame...
EMPTY = bytes(RGB565_BYTES)  # ...and none in a black one
SETTINGS = Settings(anthropic_api_key="k", camera=True, presence_away=1, presence_greet_after=2)


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


class FakeDetector:
    """A face on the picture's right (so CARL looks to his right: a negative gaze_x) in a
    white frame, none in a black one."""

    def __init__(self):
        self.calls = 0

    def detect(self, bgr):
        self.calls += 1
        if bgr.any():
            return [Face(x=120, y=45, w=30, h=30, score=0.9)]
        return []


class FakeSwitch:
    def __init__(self):
        self.looks = []

    def send_look(self, look):
        self.looks.append(look)
        return True

    def send_sleep_look(self, look):
        return True


class NullMic:
    def start(self):
        pass

    def stop(self):
        return b""


class NullPlayer:
    def current_token(self):
        return 0

    def play(self, pcm, token):
        pass

    def stop(self):
        pass


class Holder:
    """Stands in for LiveSettings.latest."""

    def __init__(self, settings):
        self.settings = settings

    def __call__(self):
        return self.settings

    def change(self, wiring, **changes):
        old, self.settings = self.settings, dataclasses.replace(self.settings, **changes)
        wiring.on_settings_now(old, self.settings)


class Rig:
    def __init__(self, tmp_path, settings=SETTINGS, detector="fake"):
        self.loop = asyncio.get_running_loop()
        self.clock = Clock()
        self.switch = FakeSwitch()
        self.look_driver = LookDriver(
            ExpressionStore(tmp_path / "expressions.json"),
            self.switch,
            call_later=loop_call_later(self.loop),
        )
        self.look_driver.welcome_looks()
        self.look_driver.on_robot(True, True)
        self.alerts = []
        self.settings = Holder(settings)
        self.wiring = CameraWiring(
            self.settings,
            loop=self.loop,
            look_driver=self.look_driver,
            welcome_back=lambda: self.alerts.append("welcome"),
            cancel_welcome=lambda: self.alerts.append("cancel"),
            clock=self.clock,
        )
        self.detector = FakeDetector() if detector == "fake" else detector
        self.wiring.attach_detector(self.detector)
        self.wiring.start()
        self.fed = 0
        feed = self.wiring.presence.feed

        def counting_feed(faces, now=None):
            self.fed += 1
            feed(faces, now)

        self.wiring.presence.feed = counting_feed  # the runner looks it up per frame
        self.camera = None

    @property
    def hub(self):
        return self.wiring.hub

    @property
    def presence(self):
        return self.wiring.presence

    def last_look(self):
        return self.switch.looks[-1] if self.switch.looks else None

    async def frame(self, pixels, step=0.25):
        """One presence frame, `step` seconds after the last, waited for until it's fed."""
        self.clock.now += step
        want = self.fed + 1
        await self.camera.send_rgb565(pixels)
        await until(lambda: self.fed >= want and not self.wiring.runner._busy.locked())

    async def frames(self, pixels, n):
        for _ in range(n):
            await self.frame(pixels)

    def away_for(self, seconds):
        """Time passes with no frames; the tick notices."""
        self.clock.now += seconds
        self.wiring._tick()


async def until(check, timeout=3.0):
    async with asyncio.timeout(timeout):
        while not check():
            await asyncio.sleep(0.005)


@contextlib.asynccontextmanager
async def running(rig):
    app = create_app(
        token="",
        switch=DeviceSwitch(NullMic(), NullPlayer()),
        events=asyncio.Queue(),
        current_state=lambda: "idle",
        camera_token=CAMERA_TOKEN,
        camera=rig.hub,
    )
    server = await start_server(app, "127.0.0.1", 0)
    try:
        rig.camera = FakeCamera(f"ws://127.0.0.1:{server.port}/camera", CAMERA_TOKEN)
        await rig.camera.connect()
        await until(lambda: rig.hub.connected)
        yield rig
    finally:
        rig.wiring.stop()
        with contextlib.suppress(Exception):
            await rig.camera.close()
        await asyncio.wait_for(server.stop(), 5)


async def messages(camera, n):
    return [await camera.recv() for _ in range(n)]


def run(coro_fn):
    asyncio.run(coro_fn())


# --- the stream ---


def test_switching_the_camera_on_starts_the_stream(tmp_path):
    async def go():
        async with running(Rig(tmp_path, dataclasses.replace(SETTINGS, camera=False))) as rig:
            assert await messages(rig.camera, 2) == [
                {"type": "welcome", "flip": False, "rotate": False},
                {"type": "stream", "on": False},
            ]
            rig.settings.change(rig.wiring, camera=True)
            assert await rig.camera.recv() == {"type": "stream", "on": True}
            rig.settings.change(rig.wiring, camera=False)
            assert await rig.camera.recv() == {"type": "stream", "on": False}

    run(go)


def test_a_camera_on_at_startup_streams_at_once(tmp_path):
    async def go():
        async with running(Rig(tmp_path)) as rig:
            assert (await messages(rig.camera, 2))[1] == {"type": "stream", "on": True}

    run(go)


# --- presence and the eyes ---


def test_faces_make_the_robots_look_follow(tmp_path):
    async def go():
        async with running(Rig(tmp_path)) as rig:
            await rig.frames(FACE, 3)
            assert rig.presence.view.here is True
            look = rig.last_look()
            assert look.kind == "shape"
            assert look.left.gaze_x < NEUTRAL.left.gaze_x  # the face is on CARL's right
            assert rig.alerts == []  # the first "here" is no arrival: no greeting

    run(go)


def test_no_faces_for_away_after_gives_the_asleep_look(tmp_path):
    async def go():
        async with running(Rig(tmp_path)) as rig:
            await rig.frames(FACE, 3)
            rig.away_for(SETTINGS.presence_away * MINUTE - 1)
            assert rig.presence.view.here is True
            rig.away_for(1)
            assert rig.presence.view.here is False
            assert rig.last_look() == ASLEEP
            assert rig.alerts == ["cancel"]  # leaving withdraws any waiting welcome

    run(go)


def test_returning_after_greet_after_queues_the_welcome_back(tmp_path):
    async def go():
        async with running(Rig(tmp_path)) as rig:
            await rig.frames(FACE, 3)
            rig.away_for(SETTINGS.presence_greet_after * MINUTE)  # away, and long enough
            rig.alerts.clear()
            await rig.frames(FACE, 2)
            assert rig.presence.view.here is True
            assert rig.alerts == ["welcome"]
            assert rig.last_look() != ASLEEP

    run(go)


def test_a_short_absence_gets_no_welcome(tmp_path):
    async def go():
        async with running(Rig(tmp_path)) as rig:
            await rig.frames(FACE, 3)
            rig.away_for(SETTINGS.presence_away * MINUTE)  # away, but under greet_after
            rig.alerts.clear()
            await rig.frames(FACE, 2)
            assert rig.presence.view.here is True
            assert rig.alerts == []

    run(go)


def test_leaving_again_cancels_a_waiting_welcome(tmp_path):
    async def go():
        async with running(Rig(tmp_path)) as rig:
            await rig.frames(FACE, 3)
            rig.away_for(SETTINGS.presence_greet_after * MINUTE)
            await rig.frames(FACE, 2)
            rig.alerts.clear()
            await rig.frame(EMPTY)
            rig.away_for(SETTINGS.presence_away * MINUTE)
            assert rig.alerts == ["cancel"]

    run(go)


def test_the_camera_off_resets_presence_and_never_sleeps(tmp_path):
    async def go():
        async with running(Rig(tmp_path)) as rig:
            await rig.frames(FACE, 3)
            rig.away_for(SETTINGS.presence_away * MINUTE)
            assert rig.last_look() == ASLEEP
            rig.settings.change(rig.wiring, camera=False)
            assert rig.presence.view.here is None
            assert rig.last_look() == NEUTRAL
            # Frames that still arrive (the stream's "off" in flight) aren't looked at.
            calls = rig.detector.calls
            await rig.camera.send_rgb565(FACE)
            await asyncio.sleep(0.1)
            assert rig.detector.calls == calls
            rig.away_for(10 * MINUTE)
            assert rig.last_look() == NEUTRAL

    run(go)


def test_the_camera_going_resets_presence(tmp_path):
    async def go():
        async with running(Rig(tmp_path)) as rig:
            await rig.frames(FACE, 3)
            rig.away_for(SETTINGS.presence_away * MINUTE)
            assert rig.last_look() == ASLEEP
            await rig.camera.close()
            await until(lambda: not rig.hub.connected)
            assert rig.presence.view.here is None
            assert rig.last_look() == NEUTRAL

    run(go)


# --- no detector ---


def test_without_a_detector_presence_is_off_and_the_stream_stays_off(tmp_path):
    async def go():
        async with running(Rig(tmp_path, detector=None)) as rig:
            assert not rig.wiring.presence_on
            assert (await messages(rig.camera, 2))[1] == {"type": "stream", "on": False}
            rig.settings.change(rig.wiring, camera_flip=True)  # the other hooks still work
            assert await rig.camera.recv() == {"type": "config", "flip": True, "rotate": False}
            rig.away_for(10 * MINUTE)
            assert rig.presence.view.here is None
            assert rig.switch.looks == []  # nothing changed the eyes

    run(go)


def test_load_detector_returns_none_and_warns_once_on_a_failure(monkeypatch, caplog):
    def broken(models_dir=None):
        raise OSError("no network")

    monkeypatch.setattr(camera_wiring, "find_model", broken)
    with caplog.at_level(logging.WARNING):
        assert load_detector() is None
    assert [r.getMessage() for r in caplog.records] == [
        "Presence: off (the face detector didn't load: no network)"
    ]


def test_load_detector_returns_none_when_the_model_wont_load(monkeypatch, tmp_path, caplog):
    path = tmp_path / "model.onnx"
    path.write_bytes(b"not a model")
    monkeypatch.setattr(camera_wiring, "find_model", lambda models_dir=None: path)
    with caplog.at_level(logging.WARNING):
        assert load_detector() is None
    assert "Presence: off" in caplog.text


# --- the settings hooks ---


class SpyLookDriver:
    def __init__(self):
        self.calls = []

    def set_follow(self, on):
        self.calls.append(("follow", on))

    def on_presence(self, view):
        self.calls.append(("presence", view.here))


class FakeLink:
    def __init__(self):
        self.sent = []
        self.closed = False
        self.sensor = "fake"

    def send(self, text):
        self.sent.append(json.loads(text))


def hooks_rig(settings=SETTINGS):
    driver = SpyLookDriver()
    holder = Holder(settings)
    wiring = CameraWiring(
        holder,
        loop=asyncio.get_running_loop(),
        look_driver=driver,
        welcome_back=lambda: None,
        cancel_welcome=lambda: None,
    )
    wiring.attach_detector(FakeDetector())
    link = FakeLink()
    wiring.hub.attach(link)
    return wiring, holder, driver, link


def test_start_applies_the_initial_settings():
    async def go():
        settings = dataclasses.replace(SETTINGS, eyes_follow=False, camera_rotate=True)
        wiring, _, driver, link = hooks_rig(settings)
        link.sent.clear()
        wiring.start()
        wiring.stop()
        assert wiring._tick_handle is None
        assert driver.calls == [("follow", False)]
        assert link.sent == [
            {"type": "config", "flip": False, "rotate": True},
            {"type": "stream", "on": True},
        ]

    run(go)


def test_the_settings_hooks_apply_at_once():
    async def go():
        wiring, holder, driver, link = hooks_rig()
        link.sent.clear()
        holder.change(wiring, eyes_follow=False)
        assert driver.calls == [("follow", False)]
        holder.change(wiring, camera_flip=True)
        holder.change(wiring, camera_rotate=True)
        assert link.sent == [
            {"type": "config", "flip": True, "rotate": False},
            {"type": "config", "flip": True, "rotate": True},
        ]
        holder.change(wiring, presence_away=5, presence_greet_after=0)
        assert wiring.presence._away_after == 5 * MINUTE
        assert wiring.presence._greet_after == 0
        link.sent.clear()
        holder.change(wiring, tts_speed=1.5)  # not the camera's: nothing
        assert link.sent == []
        wiring.stop()

    run(go)


def test_a_settings_hook_from_another_thread_runs_on_the_loop():
    async def go():
        wiring, holder, driver, _ = hooks_rig()
        old, new = holder.settings, dataclasses.replace(holder.settings, eyes_follow=False)
        await asyncio.to_thread(wiring.on_settings_now, old, new)
        await until(lambda: driver.calls == [("follow", False)])
        wiring.stop()

    run(go)


def test_a_settings_hook_after_the_loop_closed_never_raises():
    loop = asyncio.new_event_loop()
    wiring = CameraWiring(
        Holder(SETTINGS),
        loop=loop,
        look_driver=SpyLookDriver(),
        welcome_back=lambda: None,
        cancel_welcome=lambda: None,
    )
    loop.close()
    wiring.on_settings_now(SETTINGS, dataclasses.replace(SETTINGS, camera=False))


def test_minutes_become_seconds():
    async def go():
        wiring, _, _, _ = hooks_rig(dataclasses.replace(SETTINGS, presence_greet_after=10))
        assert wiring.presence._away_after == 60.0
        assert wiring.presence._greet_after == 600.0
        wiring.stop()

    run(go)


def test_the_tick_runs_every_second_and_stops(monkeypatch):
    monkeypatch.setattr(camera_wiring, "TICK_SECONDS", 0.01)

    async def go():
        wiring, _, _, _ = hooks_rig()
        ticks = []
        wiring.presence.tick = lambda now=None: ticks.append(now)
        wiring.start()  # the tick already runs: attach_detector started it
        await until(lambda: len(ticks) >= 3)
        wiring.stop()
        count = len(ticks)
        await asyncio.sleep(0.05)
        assert len(ticks) == count

    run(go)


@pytest.mark.parametrize("on", [True, False])
def test_frames_reach_the_detector_only_while_the_camera_is_on(on):
    async def go():
        wiring, _, _, _ = hooks_rig(dataclasses.replace(SETTINGS, camera=on))
        wiring.hub.set_stream(True)  # as if the camera's stream were still on
        detector = wiring.runner._detector
        wiring._on_frame(FACE, 1.0)
        wiring.runner._wait_idle()
        assert detector.calls == (1 if on else 0)
        wiring.stop()

    run(go)


# --- the detector loads in the background ---


def test_a_camera_already_connected_gets_the_stream_when_the_detector_arrives(tmp_path):
    async def go():
        async with running(Rig(tmp_path, detector=None)) as rig:
            assert (await messages(rig.camera, 2))[1] == {"type": "stream", "on": False}
            rig.wiring.load_in_background(FakeDetector)
            assert await rig.camera.recv() == {"type": "stream", "on": True}
            assert rig.wiring.presence_on
            await rig.frames(FACE, 3)  # and presence works
            assert rig.presence.view.here is True

    run(go)


def test_a_detector_that_never_arrives_leaves_everything_working(tmp_path, caplog):
    import threading

    release = threading.Event()

    def hangs():
        release.wait(5)
        return FakeDetector()

    async def go():
        async with running(Rig(tmp_path, detector=None)) as rig:
            await messages(rig.camera, 2)
            with caplog.at_level(logging.WARNING):
                rig.wiring.load_in_background(hangs, deadline=0.05)
                await until(lambda: "took more than" in caplog.text)
            release.set()
            await asyncio.sleep(0.1)  # the late result is ignored
            assert not rig.wiring.presence_on
            rig.settings.change(rig.wiring, camera_flip=True)  # the hooks still work
            assert await rig.camera.recv() == {"type": "config", "flip": True, "rotate": False}

    run(go)
    assert caplog.text.count("Presence: off") == 1


def test_a_failed_load_leaves_presence_off():
    async def go():
        wiring, _, _, _ = hooks_rig()
        wiring.runner.close()
        wiring.runner = None

        def broken():
            raise OSError("disk")

        wiring.load_in_background(broken)
        await until(lambda: wiring._load_task.done())
        assert not wiring.presence_on
        wiring.stop()

    run(go)


def test_stop_cancels_a_load_in_flight():
    import threading

    release = threading.Event()

    async def go():
        wiring, _, _, _ = hooks_rig()
        wiring.runner.close()
        wiring.runner = None
        wiring.load_in_background(lambda: release.wait(5) and FakeDetector())
        task = wiring._load_task
        await asyncio.sleep(0)
        wiring.stop()
        release.set()
        await asyncio.sleep(0.1)
        assert task.cancelled()
        assert not wiring.presence_on

    run(go)
