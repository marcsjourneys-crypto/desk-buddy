"""The FastAPI app (robot WebSocket now, dashboard in M8) and an in-loop uvicorn runner."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import socket
import time
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import uvicorn
from fastapi import FastAPI, WebSocket

from desk_buddy.camera import CameraHub, CameraLink
from desk_buddy.events import NULL_BUS
from desk_buddy.expressions import Look, Pose
from desk_buddy.link import camera_protocol, protocol
from desk_buddy.link.protocol import ProtocolError
from desk_buddy.link.robot import RobotLink
from desk_buddy.link.switch import DeviceSwitch

log = logging.getLogger(__name__)

CLOSE_BAD_TOKEN = 4001
CLOSE_NO_HELLO = 4002
CLOSE_REPLACED = 4003
MAX_FRAME_BYTES = 64 * 1024
PING_SECONDS = 20.0
SHUTDOWN_SECONDS = 5  # bound on uvicorn's graceful shutdown
# Hardening for the LAN: anyone on the Wi-Fi can reach the port.
MAX_AUTH_FAILURES = 5  # bad tokens from one IP within AUTH_WINDOW...
AUTH_WINDOW = 60.0
BLOCK_SECONDS = 60.0  # ...block that IP for this long
MAX_PENDING_HELLOS = 4  # connections waiting for their hello at once, in all
MAX_PENDING_PER_IP = 2  # ...and from one IP, so one host can't take every slot
BUTTON_RATE = 10.0  # button downs per second, with a burst of BUTTON_BURST (ups are free)
BUTTON_BURST = 10
BUTTON_QUIET_SECONDS = 1.0  # a flood is logged again after this long without drops
WAKE_INTERVAL = 2.0  # at most one wake per this many seconds, per connection
BAD_MESSAGE_QUIET_SECONDS = 1.0  # a burst of bad messages is logged once per this long

WakeConfig = tuple[bool, float | None]  # (enabled, threshold or None: the robot's own)


class ServerStartError(Exception):
    """The server could not listen (port in use, bad host)."""


class _AuthThrottle:
    """Bad-token failures per client IP, in memory only."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._failures: dict[str, deque[float]] = {}
        self._blocked_until: dict[str, float] = {}

    def blocked(self, ip: str) -> bool:
        self._prune()
        return ip in self._blocked_until

    def failed(self, ip: str) -> bool:
        """Record a bad token. True if this failure starts a block."""
        now = self._clock()
        failures = self._failures.setdefault(ip, deque())
        failures.append(now)
        self._prune()
        if len(failures) < MAX_AUTH_FAILURES:
            return False
        failures.clear()
        self._blocked_until[ip] = now + BLOCK_SECONDS
        self._prune()
        return True

    def succeeded(self, ip: str) -> None:
        self._failures.pop(ip, None)

    def _prune(self) -> None:
        """Forget old failures and expired blocks, so the dicts can't grow without bound."""
        now = self._clock()
        for ip, until in list(self._blocked_until.items()):
            if until <= now:
                del self._blocked_until[ip]
        for ip, failures in list(self._failures.items()):
            while failures and failures[0] <= now - AUTH_WINDOW:
                failures.popleft()
            if not failures:
                del self._failures[ip]


class _BurstLog:
    """Logs a warning once per burst: again only after `quiet` seconds without one."""

    def __init__(self, clock: Callable[[], float], quiet: float) -> None:
        self._clock = clock
        self._quiet = quiet
        self._last: float | None = None

    def warning(self, msg: str, *args: Any) -> None:
        now = self._clock()
        if self._last is None or now - self._last >= self._quiet:
            log.warning(msg, *args)
        self._last = now


class _WakeLimiter:
    """At most one wake every WAKE_INTERVAL seconds. Logs once per burst of drops, and
    again only after WAKE_INTERVAL without drops."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._last_allowed: float | None = None
        self._last_drop: float | None = None

    def allow(self) -> bool:
        now = self._clock()
        if self._last_allowed is None or now - self._last_allowed >= WAKE_INTERVAL:
            self._last_allowed = now
            return True
        if self._last_drop is None or now - self._last_drop >= WAKE_INTERVAL:
            log.warning("Robot wake flood: dropping")
        self._last_drop = now
        return False


class _ButtonLimiter:
    """A token bucket for button downs: BUTTON_RATE per second, bursts of BUTTON_BURST.
    Logs once per flood, and again only after BUTTON_QUIET_SECONDS without drops."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._tokens = float(BUTTON_BURST)
        self._last = clock()
        self._last_drop: float | None = None

    def allow(self) -> bool:
        now = self._clock()
        self._tokens = min(BUTTON_BURST, self._tokens + (now - self._last) * BUTTON_RATE)
        self._last = now
        if self._tokens >= 1:
            self._tokens -= 1
            return True
        if self._last_drop is None or now - self._last_drop >= BUTTON_QUIET_SECONDS:
            log.warning("Robot button flood: dropping")
        self._last_drop = now
        return False


def create_app(
    *,
    token: str,
    switch: DeviceSwitch,
    events: asyncio.Queue[str],
    current_state: Callable[[], str],
    hello_timeout: float = 5.0,
    clock: Callable[[], float] = time.monotonic,
    on_connect: Callable[[], None] = lambda: None,
    bus: Any = NULL_BUS,
    on_wake: Callable[[float], None] = lambda score: None,
    wake_config: Callable[[], WakeConfig | None] = lambda: None,
    looks: Callable[[], tuple[Look, Look]] | None = None,
    poses: Callable[[], tuple[Pose, Pose | None]] | None = None,
    on_robot: Callable[[bool, bool, bool, bool], None] | None = None,
    camera_token: str = "",
    camera: CameraHub | None = None,
) -> FastAPI:
    """on_connect runs on the event loop each time a robot is attached (CARL greets it).
    Connects and disconnects are published on `bus` for the dashboard.

    on_wake(score) runs on the event loop for each `wake` that passes the rate limit, in
    order with the button events it puts on `events` (the loop subscribes here).
    wake_config() is asked at each connect: (enabled, threshold) is sent to the robot right
    after `welcome`; None sends nothing, so the robot keeps its own NVS settings.
    looks(), if given, is asked at each connect too, only for a robot that announced looks:
    (the asleep look, the look to show) (LookDriver.welcome_looks). poses(), likewise only
    for a robot that announced poses: (the asleep pose, the pose to take, or None while
    listening) (PoseDriver.welcome_poses). The welcome goes out in this order: `welcome`,
    `wake_config`, `sleep_look`, `sleep_pose`, `look`, `pose` (none while listening),
    `state`, then `chest` (sent by on_robot, the chest driver, to a robot that announced
    chest); each robot gets only the looks, poses and chest it announced.
    on_robot(connected, looks, poses, chest), if given, runs on the event loop: (True,
    whether the robot announced looks, poses and chest) right after it is attached, with no
    await since its welcome, so what it sends is queued right after `state`; (False, False,
    False, False) only when the link that goes was still the attached one, so a replaced
    link's teardown never clears its successor.

    `/camera` takes the camera board (camera_token, same hardening and close codes as
    `/robot`, sharing its throttle and half-open cap) and hands it to `camera`, the hub.
    An empty camera_token or no hub refuses every camera with 4001; an empty `token`
    likewise refuses every robot."""
    app = FastAPI(title="Desk Buddy", docs_url=None, redoc_url=None, openapi_url=None)
    expected = token.encode()
    camera_expected = camera_token.encode() if camera is not None else b""
    throttle = _AuthThrottle(clock)
    pending: dict[str, int] = {}  # connections waiting for their hello, per client IP

    def failed(ip: str, who: str = "Robot") -> None:
        if throttle.failed(ip):
            log.warning("%s refused: %s blocked after repeated bad tokens", who, ip)

    async def admit(ws: WebSocket, who: str, parse: Callable[[str], Any]) -> tuple[str, Any]:
        """The steps both routes share before the token check: a blocked IP (4001), the
        half-open cap (4002), and the hello within hello_timeout (4002, counted as a
        failure). Returns (ip, hello), or (ip, None) once the socket has been closed."""
        ip = ws.client.host if ws.client else "unknown"
        if throttle.blocked(ip):
            await ws.accept()
            await _close(ws, CLOSE_BAD_TOKEN)
            return ip, None
        if sum(pending.values()) >= MAX_PENDING_HELLOS or pending.get(ip, 0) >= (
            MAX_PENDING_PER_IP
        ):
            await ws.accept()
            await _close(ws, CLOSE_NO_HELLO)
            log.warning("%s refused: too many pending connections from %s", who, ip)
            return ip, None
        # Counted from before accept(), so a client that sees the handshake is counted.
        pending[ip] = pending.get(ip, 0) + 1
        try:
            await ws.accept()
            hello = await _read_hello(ws, hello_timeout, parse)
        finally:
            pending[ip] -= 1
            if not pending[ip]:
                del pending[ip]
        if hello is None:
            # A missing or malformed hello counts as a failure too, so a host that keeps
            # sockets open without authenticating gets blocked.
            await _close(ws, CLOSE_NO_HELLO)
            log.warning("%s refused: no hello within %.0f s", who, hello_timeout)
            failed(ip, who)
        return ip, hello

    async def token_ok(ws: WebSocket, ip: str, who: str, given: str, wanted: bytes) -> bool:
        """An empty expected token refuses everyone (4001). Bytes, so a non-ASCII token
        can't make compare_digest raise TypeError. Never logs either token."""
        if not wanted or not hmac.compare_digest(given.encode(), wanted):
            await _close(ws, CLOSE_BAD_TOKEN)
            log.warning("%s refused: bad token", who)
            failed(ip, who)
            return False
        throttle.succeeded(ip)
        return True

    @app.websocket("/robot")
    async def robot(ws: WebSocket) -> None:
        ip, hello = await admit(ws, "Robot", _parse_robot_hello)
        if hello is None:
            return
        if not await token_ok(ws, ip, "Robot", hello.data["token"], expected):
            return
        link = RobotLink(
            ws,
            asyncio.get_running_loop(),
            hello.data["fw_version"],
            hello.data["looks"],
            hello.data["poses"],
            hello.data["chest"],
        )
        # Queue welcome and state before attaching, so no state or emotion from the
        # orchestrator can reach the robot ahead of them.
        link.send(protocol.welcome())
        _send_wake_config(link, wake_config)
        _send_welcome_extras(link, looks, poses)
        link.send(protocol.state(current_state()))
        sender = asyncio.create_task(link.run_sender())
        old = switch.attach(link)
        _call_on_robot(on_robot, True, link.looks >= 1, link.poses >= 1, link.chest >= 1)
        events.put_nowait("reset")
        try:
            on_connect()  # after the reset, so whatever it queues comes after it
        except Exception:
            log.exception("Robot connect hook failed")
        try:
            if old is not None:
                log.info("New robot connection replaces the old one")
                await old.close(CLOSE_REPLACED)
            log.info("Robot connected (firmware %r)", link.fw_version or "unknown")
            bus.publish("robot", connected=True, fw_version=link.fw_version)
            await _receive_loop(
                ws,
                link,
                events,
                _ButtonLimiter(clock),
                _WakeLimiter(clock),
                on_wake,
                _BurstLog(clock, BAD_MESSAGE_QUIET_SECONDS),
            )
        finally:
            try:
                await link.close()
                await sender
            finally:
                sender.cancel()  # no-op if it finished; never leak it if we were cancelled
                if switch.detach(link):
                    _call_on_robot(on_robot, False, False, False, False)
                    log.info("Robot disconnected")
                    bus.publish("robot", connected=False, fw_version=link.fw_version)
                    events.put_nowait("reset")

    @app.websocket("/camera")
    async def camera_route(ws: WebSocket) -> None:
        ip, hello = await admit(ws, "Camera", camera_protocol.parse_hello)
        if hello is None:
            return
        if not await token_ok(ws, ip, "Camera", hello.token, camera_expected):
            return
        assert camera is not None  # camera_expected is empty without a hub
        link = CameraLink(ws, asyncio.get_running_loop(), hello)
        old = camera.attach(link)  # queues welcome and stream first
        sender = asyncio.create_task(link.run_sender())
        try:
            if old is not None:
                log.info("New camera connection replaces the old one")
                await old.close(CLOSE_REPLACED)
            log.info(
                "Camera connected (firmware %r, sensor %r)",
                link.fw_version or "unknown",
                link.sensor or "unknown",
            )
            await _camera_receive_loop(
                ws, link, camera, _BurstLog(clock, BAD_MESSAGE_QUIET_SECONDS)
            )
        finally:
            try:
                await link.close()
                await sender
            finally:
                sender.cancel()
                if camera.detach(link):
                    log.info("Camera disconnected")

    return app


def _send_wake_config(link: RobotLink, wake_config: Callable[[], WakeConfig | None]) -> None:
    """Never fatal: a broken hook or a bad value only skips the message."""
    try:
        config = wake_config()
        if config is not None:
            link.send_wake_config(*config)
    except Exception:
        log.exception("Couldn't send the wake word settings to the robot")


def _call_on_robot(
    on_robot: Callable[[bool, bool, bool, bool], None] | None,
    connected: bool,
    looks: bool,
    poses: bool,
    chest: bool,
) -> None:
    """Never fatal, like _send_wake_config."""
    if on_robot is None:
        return
    try:
        on_robot(connected, looks, poses, chest)
    except Exception:
        log.exception("Robot looks, poses and chest hook failed")


def _ask(hook: Callable[[], tuple[Any, Any]] | None, announced: int, what: str) -> tuple:
    """(asleep, now) from a welcome hook, or (None, None): no hook, a robot that didn't
    announce it (the hook isn't asked), or a hook that failed (logged)."""
    if hook is None or announced < 1:
        return None, None
    try:
        asleep, now = hook()
    except Exception:
        log.exception("Couldn't work out the robot's %s", what)
        return None, None
    return asleep, now


def _send_welcome_extras(
    link: RobotLink,
    looks: Callable[[], tuple[Look, Look]] | None,
    poses: Callable[[], tuple[Pose, Pose | None]] | None,
) -> None:
    """sleep_look, sleep_pose, look, pose: each only to a robot that announced it.
    Never fatal: a broken hook skips its own two messages, a bad value only its own one,
    and a pose of None (listening) sends no `pose`."""
    asleep_look, look = _ask(looks, link.looks, "looks")
    asleep_pose, pose = _ask(poses, link.poses, "poses")
    for send, value, what in (
        (link.send_sleep_look, asleep_look, "look"),
        (link.send_sleep_pose, asleep_pose, "pose"),
        (link.send_look, look, "look"),
        (link.send_pose, pose, "pose"),
    ):
        if value is None:
            continue
        try:
            send(value)
        except Exception:
            log.exception("Couldn't send a %s to the robot", what)


async def _close(ws: WebSocket, code: int) -> None:
    with contextlib.suppress(Exception):  # the robot may already be gone
        await ws.close(code=code)


def _parse_robot_hello(text: str) -> protocol.Message | None:
    try:
        msg = protocol.parse(text)
    except ProtocolError:
        return None
    return msg if msg.type == "hello" else None


async def _read_hello(
    ws: WebSocket, timeout: float, parse: Callable[[str], Any] = _parse_robot_hello
) -> Any:
    """The first frame, parsed by `parse` (None for a bad one), or None: no text frame
    within `timeout`."""
    try:
        async with asyncio.timeout(timeout):
            frame = await ws.receive()
    except TimeoutError:
        return None
    text = frame.get("text")
    if text is None:
        return None
    return parse(text)


async def _camera_receive_loop(
    ws: WebSocket, link: CameraLink, hub: CameraHub, bad_messages: _BurstLog
) -> None:
    """Binary frames are pictures, text frames only snapshot_failed; anything else is
    logged once per burst and ignored."""
    while not link.closed:
        try:
            frame = await ws.receive()
        except Exception:  # socket closed under us (e.g. replaced)
            return
        if frame["type"] == "websocket.disconnect" or link.closed:
            return  # a replaced link must not hand on stale frames
        if (data := frame.get("bytes")) is not None:
            picture = camera_protocol.parse_frame(data)
            if picture is None:
                bad_messages.warning("Ignored a bad frame from the camera (%d bytes)", len(data))
            else:
                hub.on_binary(link, picture)
            continue
        message = camera_protocol.parse_text(frame.get("text") or "")
        if message is None:
            bad_messages.warning("Ignored a bad message from the camera")
        else:
            hub.on_snapshot_failed(link, message[1])


async def _receive_loop(
    ws: WebSocket,
    link: RobotLink,
    events: asyncio.Queue[str],
    buttons: _ButtonLimiter | None = None,
    wakes: _WakeLimiter | None = None,
    on_wake: Callable[[float], None] = lambda score: None,
    bad_messages: _BurstLog | None = None,
) -> None:
    buttons = buttons or _ButtonLimiter(time.monotonic)
    wakes = wakes or _WakeLimiter(time.monotonic)
    bad_messages = bad_messages or _BurstLog(time.monotonic, BAD_MESSAGE_QUIET_SECONDS)
    while not link.closed:
        try:
            frame = await ws.receive()
        except Exception:  # socket closed under us (e.g. replaced)
            return
        if frame["type"] == "websocket.disconnect" or link.closed:
            return  # a replaced link must not push a stale down/up
        if (data := frame.get("bytes")) is not None:
            link.mic.feed(data)
            continue
        try:
            msg = protocol.parse(frame.get("text") or "")
        except ProtocolError as exc:
            bad_messages.warning("Ignored bad message from robot: %s", exc)
            continue
        if msg.type == "button":
            # Only downs are rate-limited. An up always gets through (and costs nothing),
            # so a flood can never leave the mic recording or the orchestrator listening;
            # an up whose down was dropped is ignored, as the orchestrator isn't listening.
            if msg.data["action"] == "down" and not buttons.allow():
                continue
            if msg.data["action"] == "down":
                link.mic.begin()
            else:
                link.mic.end()
            events.put_nowait(msg.data["action"])
        elif msg.type == "wake":
            if not wakes.allow():
                continue
            log.info("Robot: wake (score %.2f)", msg.data["score"])
            try:
                on_wake(msg.data["score"])
            except Exception:
                log.exception("Robot wake hook failed")
        elif msg.type == "stats":
            log.debug("Robot stats: %s", msg.data["data"])
        elif msg.type == "hello":
            log.warning("Ignored a second hello")
        else:
            log.info("Robot %s (not used yet)", msg.type)


class _Server(uvicorn.Server):
    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:  # Desk Buddy owns Ctrl+C, not uvicorn
        yield


@dataclass
class RunningServer:
    server: uvicorn.Server
    task: asyncio.Task[None]
    port: int
    host: str = ""
    name: str = "Robot link"
    stopping: bool = False

    def __post_init__(self) -> None:
        self.task.add_done_callback(self._on_done)

    async def stop(self) -> None:
        self.stopping = True
        self.server.should_exit = True
        await self.task

    def _on_done(self, task: asyncio.Task[None]) -> None:
        if self.stopping:
            return
        if task.cancelled():
            log.error("%s stopped unexpectedly: cancelled", self.name)
        elif (exc := task.exception()) is not None:
            log.error("%s stopped unexpectedly: %s", self.name, exc, exc_info=exc)
        else:
            log.error("%s stopped unexpectedly", self.name)


async def start_server(
    app: FastAPI, host: str, port: int, *, name: str = "Robot link"
) -> RunningServer:
    """Bind first (so a busy port is a clear error), then serve in this event loop."""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    except OSError as exc:
        raise ServerStartError(f"Can't listen on {host}:{port}: {exc}") from exc
    try:
        sock.bind((host, port))
    except OSError as exc:
        sock.close()
        raise ServerStartError(f"Can't listen on {host}:{port}: {exc}") from exc
    config = uvicorn.Config(
        app,
        log_config=None,  # keep Desk Buddy's logging setup; uvicorn logs propagate to it
        log_level="warning",
        lifespan="off",
        ws_max_size=MAX_FRAME_BYTES,
        ws_ping_interval=PING_SECONDS,
        ws_ping_timeout=PING_SECONDS,
        timeout_graceful_shutdown=SHUTDOWN_SECONDS,
    )
    server = _Server(config)
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        while not server.started:
            if task.done():
                task.result()  # re-raise why it stopped
                raise ServerStartError("server stopped during startup")
            await asyncio.sleep(0.01)
    except BaseException:  # failed or cancelled (e.g. Ctrl+C): don't leave it half-running
        task.cancel()
        with contextlib.suppress(BaseException):
            await task
        sock.close()
        raise
    bound_host, bound_port = sock.getsockname()[:2]
    return RunningServer(server, task, bound_port, host=bound_host, name=name)
