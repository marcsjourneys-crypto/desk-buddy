"""The camera hub, the /camera route (a real uvicorn on 127.0.0.1, port 0) and the fake camera."""

import asyncio
import contextlib
import json
import logging
import threading
import time

import pytest

from desk_buddy.camera import (
    KEEP_SNAPSHOTS,
    MAX_FRAMES_PER_SECOND,
    MAX_PENDING,
    CameraHub,
    CameraLink,
    CameraTimeout,
    CameraUnavailable,
    Snapshot,
)
from desk_buddy.camera import MAX_OUTBOX as CAMERA_OUTBOX
from desk_buddy.events import EventBus
from desk_buddy.fake_camera import FakeCamera
from desk_buddy.fake_robot import FakeRobot
from desk_buddy.link.camera_protocol import MAX_ID, RGB565_BYTES, CameraHello, Frame
from desk_buddy.link.switch import DeviceSwitch
from desk_buddy.server import (
    CLOSE_BAD_TOKEN,
    CLOSE_NO_HELLO,
    CLOSE_REPLACED,
    MAX_AUTH_FAILURES,
    create_app,
    start_server,
)

ROBOT_TOKEN = "r" * 20
CAMERA_TOKEN = "c" * 20
JPEG = b"\xff\xd8" + b"picture" * 10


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


class Clock:
    def __init__(self, now=100.0):
        self.now = now

    def __call__(self):
        return self.now


class FakeLink:
    """Stands in for CameraLink in the hub's own tests."""

    def __init__(self, sensor="fake"):
        self.sensor = sensor
        self.sent = []
        self.closed = False

    def send(self, text):
        self.sent.append(json.loads(text))


@contextlib.asynccontextmanager
async def running(
    *,
    token=ROBOT_TOKEN,
    camera_token=CAMERA_TOKEN,
    hub=None,
    hello_timeout=5.0,
    clock=time.monotonic,
):
    hub = hub if hub is not None else CameraHub()
    app = create_app(
        token=token,
        switch=DeviceSwitch(NullMic(), NullPlayer()),
        events=asyncio.Queue(),
        current_state=lambda: "idle",
        hello_timeout=hello_timeout,
        clock=clock,
        camera_token=camera_token,
        camera=hub,
    )
    server = await start_server(app, "127.0.0.1", 0)
    try:
        yield f"ws://127.0.0.1:{server.port}", hub
    finally:
        await asyncio.wait_for(server.stop(), 5)


async def until(check, timeout=2.0):
    async with asyncio.timeout(timeout):
        while not check():
            await asyncio.sleep(0.005)


async def connected_camera(base, hub, token=CAMERA_TOKEN):
    camera = FakeCamera(f"{base}/camera", token)
    await camera.connect()
    assert await camera.recv() == {"type": "welcome", "flip": False, "rotate": False}
    assert await camera.recv() == {"type": "stream", "on": False}
    await until(lambda: hub.connected)
    return camera


# --- The route ---


def test_a_good_hello_gets_welcome_then_stream_and_set_stream_reaches_it():
    async def run():
        bus = EventBus()
        async with running(hub=CameraHub(bus)) as (base, hub):
            camera = await connected_camera(base, hub)
            assert hub.sensor == "fake"
            hub.set_stream(True)
            assert await camera.recv() == {"type": "stream", "on": True}
            hub.set_config(True, False)
            assert await camera.recv() == {"type": "config", "flip": True, "rotate": False}
            await camera.close()
            await until(lambda: not hub.connected)
        assert [e for e in bus.recent() if e["type"] == "camera"] == []  # keep=False

    asyncio.run(run())


def test_a_camera_that_connects_later_gets_the_current_wishes():
    async def run():
        hub = CameraHub()
        hub.set_stream(True)
        hub.set_config(False, True)
        async with running(hub=hub) as (base, hub):
            camera = FakeCamera(f"{base}/camera", CAMERA_TOKEN)
            await camera.connect()
            assert await camera.recv() == {"type": "welcome", "flip": False, "rotate": True}
            assert await camera.recv() == {"type": "stream", "on": True}
            await camera.close()

    asyncio.run(run())


def test_a_bad_token_is_refused_and_the_ip_is_blocked_after_five():
    async def run():
        async with running() as (base, hub):
            for _ in range(MAX_AUTH_FAILURES):
                camera = FakeCamera(f"{base}/camera", "x" * 20)
                await camera.connect()
                assert await camera.recv() is None
                assert camera.close_code == CLOSE_BAD_TOKEN
            # Blocked now: even the right token is refused, and the robot's route too.
            camera = FakeCamera(f"{base}/camera", CAMERA_TOKEN)
            await camera.connect()
            assert await camera.recv() is None
            assert camera.close_code == CLOSE_BAD_TOKEN
            robot = FakeRobot(f"{base}/robot", ROBOT_TOKEN)
            await robot.connect(hello=False)
            assert await robot.recv() is None
            assert robot.close_code == CLOSE_BAD_TOKEN
            assert not hub.connected

    asyncio.run(run())


def test_no_hello_is_refused_with_4002():
    async def run():
        async with running(hello_timeout=0.2) as (base, hub):
            camera = FakeCamera(f"{base}/camera", CAMERA_TOKEN)
            await camera.connect(hello=False)
            assert await camera.recv() is None
            assert camera.close_code == CLOSE_NO_HELLO

    asyncio.run(run())


def test_the_robots_hello_is_not_a_cameras():
    async def run():
        async with running() as (base, hub):
            camera = FakeCamera(f"{base}/camera", CAMERA_TOKEN)
            await camera.connect(hello=False)
            await camera.send_text('{"type": "hello", "token": 5}')
            assert await camera.recv() is None
            assert camera.close_code == CLOSE_NO_HELLO

    asyncio.run(run())


def test_a_second_camera_replaces_the_first():
    async def run():
        async with running() as (base, hub):
            first = await connected_camera(base, hub)
            second = FakeCamera(f"{base}/camera", CAMERA_TOKEN, sensor="second")
            await second.connect()
            assert (await second.recv())["type"] == "welcome"
            assert await first.recv() is None
            assert first.close_code == CLOSE_REPLACED
            await until(lambda: hub.sensor == "second")
            assert hub.connected  # the old one's teardown didn't detach the new one
            await second.close()
            await until(lambda: not hub.connected)

    asyncio.run(run())


def test_with_only_the_camera_token_the_robot_is_refused():
    async def run():
        async with running(token="") as (base, hub):
            robot = FakeRobot(f"{base}/robot", ROBOT_TOKEN)
            await robot.connect()
            assert await robot.recv() is None
            assert robot.close_code == CLOSE_BAD_TOKEN
            camera = await connected_camera(base, hub)
            await camera.close()

    asyncio.run(run())


@pytest.mark.parametrize("hub_given", [True, False])
def test_without_a_camera_token_or_hub_the_camera_is_refused(hub_given):
    async def run():
        app = create_app(
            token=ROBOT_TOKEN,
            switch=DeviceSwitch(NullMic(), NullPlayer()),
            events=asyncio.Queue(),
            current_state=lambda: "idle",
            camera_token="" if hub_given else CAMERA_TOKEN,
            camera=CameraHub() if hub_given else None,
        )
        server = await start_server(app, "127.0.0.1", 0)
        try:
            camera = FakeCamera(f"ws://127.0.0.1:{server.port}/camera", CAMERA_TOKEN)
            await camera.connect()
            assert await camera.recv() is None
            assert camera.close_code == CLOSE_BAD_TOKEN
        finally:
            await asyncio.wait_for(server.stop(), 5)

    asyncio.run(run())


def test_presence_frames_reach_on_frame_only_while_streaming_and_bad_ones_are_dropped():
    async def run():
        frames = []
        hub = CameraHub(on_frame=lambda pixels, now: frames.append(pixels))
        async with running(hub=hub) as (base, hub):
            camera = await connected_camera(base, hub)
            hub.set_stream(True)
            assert await camera.recv() == {"type": "stream", "on": True}
            await camera.send_rgb565(bytes(RGB565_BYTES - 1))  # wrong size: dropped
            await camera.send_text("not json")  # bad: dropped, the link stays
            await camera.send_rgb565(b"\x07" * RGB565_BYTES)
            await until(lambda: frames)
            assert frames == [b"\x07" * RGB565_BYTES]
            await camera.close()

    asyncio.run(run())


def test_a_snapshot_round_trip_through_the_route():
    async def run():
        async with running() as (base, hub):
            camera = await connected_camera(base, hub)
            camera.auto_snapshot(JPEG)
            shot = await hub.snapshot(timeout=2)
            assert shot == Snapshot(1, JPEG)
            assert hub.get(1) == JPEG
            assert await camera.recv() == {"type": "snapshot", "id": 1}
            await camera.close()

    asyncio.run(run())


def test_snapshot_failed_is_a_timeout():
    async def run():
        async with running() as (base, hub):
            camera = await connected_camera(base, hub)
            task = asyncio.create_task(hub.snapshot(timeout=2))
            assert await camera.recv() == {"type": "snapshot", "id": 1}
            await camera.send_text('{"type": "snapshot_failed", "id": 1}')
            with pytest.raises(CameraTimeout):
                await task
            assert hub.get(1) is None
            await camera.close()

    asyncio.run(run())


def test_no_reply_is_a_timeout_and_a_late_one_is_dropped():
    async def run():
        async with running() as (base, hub):
            camera = await connected_camera(base, hub)
            with pytest.raises(CameraTimeout):
                await hub.snapshot(timeout=0.1)
            await camera.send_jpeg(1, JPEG)  # too late
            camera.auto_snapshot(JPEG)
            assert await hub.snapshot(timeout=2) == Snapshot(2, JPEG)
            assert hub.get(1) is None
            await camera.close()

    asyncio.run(run())


def test_a_camera_that_goes_fails_the_waiting_snapshot():
    async def run():
        async with running() as (base, hub):
            camera = await connected_camera(base, hub)
            task = asyncio.create_task(hub.snapshot(timeout=5))
            assert (await camera.recv())["type"] == "snapshot"
            await camera.close()
            with pytest.raises(CameraUnavailable):
                await task

    asyncio.run(run())


def test_snapshot_threadsafe_from_another_thread():
    async def run():
        async with running() as (base, hub):
            camera = await connected_camera(base, hub)
            camera.auto_snapshot(JPEG)
            loop = asyncio.get_running_loop()
            shot = await asyncio.to_thread(hub.snapshot_threadsafe, loop, 2.0)
            assert shot == Snapshot(1, JPEG)
            await camera.close()
            await until(lambda: not hub.connected)
            with pytest.raises(CameraUnavailable):
                await asyncio.to_thread(hub.snapshot_threadsafe, loop, 0.5)

    asyncio.run(run())


def test_the_token_never_reaches_the_log(caplog):
    planted = "PLANTED-camera-token-1234"
    wrong = "PLANTED-wrong-token-5678"

    async def run():
        async with running(camera_token=planted) as (base, hub):
            camera = FakeCamera(f"{base}/camera", wrong)
            await camera.connect()
            assert await camera.recv() is None
            camera = FakeCamera(f"{base}/camera", planted)
            await camera.connect()
            await until(lambda: hub.connected)
            await camera.send_text("bad")
            await camera.send_rgb565(b"short")
            await camera.close()
            await until(lambda: not hub.connected)

    caplog.set_level(logging.DEBUG)
    asyncio.run(run())
    assert "Camera refused: bad token" in caplog.text
    assert "Camera connected" in caplog.text
    assert planted not in caplog.text
    assert wrong not in caplog.text


# --- The hub on its own ---


def rgb(byte=0):
    return Frame("rgb565", 0, 160, 120, bytes([byte]) * RGB565_BYTES)


def jpeg(id_, data=JPEG):
    return Frame("jpeg", id_, 640, 480, data)


def test_presence_frames_are_limited_to_ten_a_second(caplog):
    clock = Clock()
    got = []
    hub = CameraHub(clock=clock, on_frame=lambda pixels, now: got.append(now))
    link = FakeLink()
    hub.attach(link)
    hub.on_binary(link, rgb())
    assert got == []  # not streaming
    hub.set_stream(True)
    for _ in range(MAX_FRAMES_PER_SECOND + 1):
        hub.on_binary(link, rgb())
    assert len(got) == MAX_FRAMES_PER_SECOND
    assert "Camera frame flood: dropping" in caplog.text
    clock.now += 1.0
    hub.on_binary(link, rgb())
    assert len(got) == MAX_FRAMES_PER_SECOND + 1
    hub.set_stream(False)
    clock.now += 1.0
    hub.on_binary(link, rgb())
    assert len(got) == MAX_FRAMES_PER_SECOND + 1


def test_a_failing_frame_hook_never_raises():
    def boom(pixels, now):
        raise RuntimeError("boom")

    hub = CameraHub(on_frame=boom)
    link = FakeLink()
    hub.attach(link)
    hub.set_stream(True)
    hub.on_binary(link, rgb())  # logged, not raised


def test_no_camera_is_unavailable():
    async def run():
        with pytest.raises(CameraUnavailable):
            await CameraHub().snapshot()

    asyncio.run(run())


async def answer(hub, link, data=JPEG):
    """Take a snapshot, answering it as the camera would."""
    task = asyncio.create_task(hub.snapshot(timeout=1))
    await asyncio.sleep(0)
    request = link.sent[-1]
    assert request["type"] == "snapshot"
    hub.on_binary(link, jpeg(request["id"], data))
    return await task


def test_a_jpeg_nobody_asked_for_is_dropped_and_the_last_five_are_kept():
    async def run():
        hub = CameraHub()
        link = FakeLink()
        hub.attach(link)
        hub.on_binary(link, jpeg(7))
        assert hub.get(7) is None
        shots = [await answer(hub, link, JPEG + bytes([n])) for n in range(KEEP_SNAPSHOTS + 2)]
        assert [s.id for s in shots] == list(range(1, KEEP_SNAPSHOTS + 3))
        assert hub.get(1) is None and hub.get(2) is None
        for shot in shots[2:]:
            assert hub.get(shot.id) == shot.jpeg

    asyncio.run(run())


def test_snapshot_ids_wrap_after_65535():
    async def run():
        hub = CameraHub()
        link = FakeLink()
        hub.attach(link)
        hub._next_id = MAX_ID
        assert (await answer(hub, link)).id == MAX_ID
        assert (await answer(hub, link)).id == 1

    asyncio.run(run())


def test_a_replaced_link_fails_its_waiting_snapshot_and_its_teardown_changes_nothing():
    async def run():
        hub = CameraHub()
        old, new = FakeLink("old"), FakeLink("new")
        hub.attach(old)
        task = asyncio.create_task(hub.snapshot(timeout=1))
        await asyncio.sleep(0)
        assert hub.attach(new) is old
        with pytest.raises(CameraUnavailable):
            await task
        assert hub.detach(old) is False
        assert hub.sensor == "new"
        assert hub.detach(new) is True
        assert not hub.connected

    asyncio.run(run())


def test_snapshot_threadsafe_with_a_closed_loop_is_unavailable():
    loop = asyncio.new_event_loop()
    loop.close()
    with pytest.raises(CameraUnavailable):
        CameraHub().snapshot_threadsafe(loop)


def test_on_frame_runs_on_the_loop_thread():
    async def run():
        threads = []
        hub = CameraHub(on_frame=lambda pixels, now: threads.append(threading.get_ident()))
        async with running(hub=hub) as (base, hub):
            camera = await connected_camera(base, hub)
            hub.set_stream(True)
            await camera.recv()
            await camera.send_rgb565()
            await until(lambda: threads)
            assert threads == [threading.get_ident()]
            await camera.close()

    asyncio.run(run())


# --- Hardening ---


class FakeWs:
    def __init__(self):
        self.closed_with = None

    async def send_text(self, text):
        pass

    async def close(self, code=1000):
        self.closed_with = code


def test_frames_from_a_link_that_isnt_attached_are_ignored():
    async def run():
        got = []
        hub = CameraHub(on_frame=lambda pixels, now: got.append(pixels))
        old, new = FakeLink("old"), FakeLink("new")
        hub.attach(new)
        hub.set_stream(True)
        hub.on_binary(old, rgb())
        assert got == []
        task = asyncio.create_task(hub.snapshot(timeout=1))
        await asyncio.sleep(0)
        id_ = new.sent[-1]["id"]
        hub.on_snapshot_failed(old, id_)  # ignored
        hub.on_binary(old, jpeg(id_))  # ignored
        assert not task.done()
        hub.on_binary(new, jpeg(id_))
        assert (await task).id == id_

    asyncio.run(run())


def test_a_closed_link_is_unavailable():
    async def run():
        hub = CameraHub()
        link = FakeLink()
        link.closed = True
        hub.attach(link)
        with pytest.raises(CameraUnavailable):
            await hub.snapshot()

    asyncio.run(run())


def test_at_most_four_snapshots_wait_at_once():
    async def run():
        hub = CameraHub()
        hub.attach(FakeLink())
        tasks = [asyncio.create_task(hub.snapshot(timeout=1)) for _ in range(MAX_PENDING)]
        await asyncio.sleep(0)
        with pytest.raises(CameraUnavailable, match="busy"):
            await hub.snapshot(timeout=1)
        hub.detach(hub._link)
        for task in tasks:
            with pytest.raises(CameraUnavailable):
                await task

    asyncio.run(run())


def test_outbox_overflow_closes_the_link_and_fails_the_waiting_snapshot():
    async def run():
        hub = CameraHub()
        ws = FakeWs()
        link = CameraLink(ws, asyncio.get_running_loop(), CameraHello("t"))
        hub.attach(link)  # welcome and stream: two queued, no sender running
        task = asyncio.create_task(hub.snapshot(timeout=5))
        for _ in range(CAMERA_OUTBOX):
            link.send('{"type": "stream", "on": false}')
        await until(lambda: ws.closed_with is not None)
        assert ws.closed_with == 1011 and link.closed
        assert hub.detach(link)  # as the route does once the link closes
        with pytest.raises(CameraUnavailable):
            await task

    asyncio.run(run())


def test_snapshot_threadsafe_on_the_hubs_own_loop_is_refused():
    async def run():
        hub = CameraHub()
        with pytest.raises(RuntimeError):
            hub.snapshot_threadsafe(asyncio.get_running_loop())

    asyncio.run(run())


def test_snapshot_threadsafe_when_the_loop_doesnt_answer_leaves_nothing_waiting():
    class SlowLink(FakeLink):
        def send(self, text):
            super().send(text)
            if '"snapshot"' in text:
                time.sleep(1.3)  # blocks the loop past timeout + 1

    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    try:
        hub = CameraHub()
        asyncio.run_coroutine_threadsafe(_attach(hub, SlowLink()), loop).result(2)
        with pytest.raises(CameraTimeout):
            hub.snapshot_threadsafe(loop, timeout=0.05)
        # Once the loop runs again, the cancelled request cleans up after itself.
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0.05), loop).result(3)
        assert hub._pending == {}
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(2)
        loop.close()


async def _attach(hub, link):
    hub.attach(link)


def test_the_camera_event_is_not_kept():
    bus = EventBus()
    hub = CameraHub(bus)
    hub.attach(FakeLink())
    assert [e for e in bus.recent() if e["type"] == "camera"] == []


def test_on_detach_runs_when_the_camera_goes_but_not_for_a_replaced_link():
    gone = []
    hub = CameraHub(on_detach=lambda: gone.append(hub.connected))
    first, second = FakeLink(), FakeLink()
    hub.attach(first)
    hub.attach(second)  # replaced: not a detach
    assert hub.detach(first) is False
    assert gone == []
    assert hub.detach(second) is True
    assert gone == [False]  # after the hub forgot it


def test_a_failing_on_detach_never_raises(caplog):
    def boom():
        raise RuntimeError("boom")

    hub = CameraHub(on_detach=boom)
    link = FakeLink()
    hub.attach(link)
    assert hub.detach(link) is True
    assert not hub.connected
    assert "detach hook failed" in caplog.text
