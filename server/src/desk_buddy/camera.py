"""The camera board: its link, and the hub that owns the one connected camera.

`CameraHub` is used from the event loop only, except `snapshot_threadsafe` (the tool
thread). It keeps the stream wish and the picture settings, so a camera that connects (or
reconnects) gets them at once; asks for snapshots by id; keeps the last few; and hands the
colour (RGB565) presence frames to `on_frame`, at most MAX_FRAMES_PER_SECOND of them.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import logging
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from typing import Any, NamedTuple

from fastapi import WebSocketDisconnect

from desk_buddy.events import NULL_BUS
from desk_buddy.link import camera_protocol
from desk_buddy.link.camera_protocol import MAX_ID, CameraHello, Frame

log = logging.getLogger(__name__)

MAX_OUTBOX = 16  # the camera gets a few small text messages; more means it isn't reading
CLOSE_TIMEOUT = 2.0  # seconds close() waits for the socket to close
MAX_FRAMES_PER_SECOND = 10  # presence frames handed on; more are dropped
FLOOD_QUIET_SECONDS = 1.0  # a flood is logged again after this long without drops
KEEP_SNAPSHOTS = 5  # the last snapshots, in memory only (the Live tab shows them)
SNAPSHOT_TIMEOUT = 3.0
MAX_PENDING = 4  # snapshots waiting at once; more are refused as busy


class CameraError(Exception):
    """A snapshot couldn't be taken."""


class CameraUnavailable(CameraError):
    """No camera is connected (or it went while a snapshot was waiting)."""


class CameraTimeout(CameraError):
    """The camera didn't answer in time, or said its capture failed."""


class Snapshot(NamedTuple):
    id: int  # the request's id: get(id) finds the picture again (the Live tab)
    jpeg: bytes


class CameraLink:
    """One connected camera. All sends go through one outbox and one sender task, so
    messages keep their order. Like RobotLink's, without the audio."""

    def __init__(self, ws: Any, loop: asyncio.AbstractEventLoop, hello: CameraHello) -> None:
        self._ws = ws
        self._loop = loop
        self._outbox: asyncio.Queue[str | None] = asyncio.Queue()
        self.fw_version = hello.fw_version
        self.sensor = hello.sensor
        self.closed = False
        self._overflowed = False
        self._overflow_close: asyncio.Task[None] | None = None  # kept so it isn't GC'd

    def send(self, text: str) -> None:
        """Queue one JSON text message. Safe from any thread and never blocks. Does
        nothing once the link is closed."""
        if self.closed:
            return
        try:
            self._loop.call_soon_threadsafe(self._enqueue, text)
        except RuntimeError:  # loop already closed during shutdown
            pass

    def _enqueue(self, text: str) -> None:
        """On the event loop. A full outbox means the camera stopped reading: close the
        link (1011) so it reconnects, and drop the message."""
        if self.closed:
            return
        if self._outbox.qsize() >= MAX_OUTBOX:
            if not self._overflowed:
                self._overflowed = True
                log.warning("Camera send queue full (%d items): closing the link", MAX_OUTBOX)
                self._overflow_close = self._loop.create_task(self.close(1011))
            return
        self._outbox.put_nowait(text)

    async def run_sender(self) -> None:
        """Runs until close(). A failed send closes the link (treated as a disconnect)."""
        try:
            while (text := await self._outbox.get()) is not None:
                if self.closed:
                    return
                await self._ws.send_text(text)
        except WebSocketDisconnect as exc:
            log.debug("Send to camera failed, camera disconnected (%s)", exc.code)
            await self.close()
        except Exception as exc:
            if self.closed:
                log.debug("Send to camera failed while closing: %s", exc)
            else:
                log.warning("Send to camera failed: %s", exc)
                await self.close(1011)

    async def close(self, code: int = 1000) -> None:
        """End the sender and close the socket. Safe to call more than once."""
        if self.closed:
            return
        self.closed = True
        self._outbox.put_nowait(None)
        with contextlib.suppress(Exception):  # TimeoutError too: a stalled peer can't hold us
            await asyncio.wait_for(self._ws.close(code=code), CLOSE_TIMEOUT)


class CameraHub:
    """The one connected camera (the newest wins). On the event loop only, except
    snapshot_threadsafe. on_frame(pixels, now) gets each presence frame (160x120 RGB565,
    two bytes a pixel, big-endian) while the stream is on; it runs on the loop and must be quick.
    on_detach() runs on the loop when the camera goes (not when a newer one replaces it)."""

    def __init__(
        self,
        bus: Any = NULL_BUS,
        *,
        clock: Callable[[], float] = time.monotonic,
        on_frame: Callable[[bytes, float], None] | None = None,
        on_detach: Callable[[], None] | None = None,
    ) -> None:
        self._bus = bus
        self._clock = clock
        self._on_frame = on_frame
        self._on_detach = on_detach
        self._link: Any = None
        self._stream = False
        self._flip = False
        self._rotate = False
        self._next_id = 1
        self._pending: dict[int, asyncio.Future[bytes]] = {}
        self._kept: OrderedDict[int, bytes] = OrderedDict()
        self._frame_times: deque[float] = deque()
        self._last_drop: float | None = None

    @property
    def connected(self) -> bool:
        return self._link is not None

    @property
    def sensor(self) -> str:
        return self._link.sensor if self._link is not None else ""

    # --- Links coming and going (the /camera route) ---

    def attach(self, link: Any) -> Any:
        """Make `link` the camera: send it `welcome` (flip, rotate) and `stream`. Returns
        the link it replaces (the route closes it with 4003), or None. Snapshots asked of
        the old one fail with CameraUnavailable."""
        old, self._link = self._link, link
        link.send(camera_protocol.welcome(self._flip, self._rotate))
        link.send(camera_protocol.stream(self._stream))
        if old is not None:
            self._fail_pending()
        self._publish()
        return old

    def detach(self, link: Any) -> bool:
        """Forget `link` if it is still the camera (a replaced link's teardown changes
        nothing). True if it was."""
        if link is not self._link:
            return False
        self._link = None
        self._fail_pending()
        self._publish()
        if self._on_detach is not None:
            try:
                self._on_detach()
            except Exception:
                log.exception("Camera detach hook failed")
        return True

    def _publish(self) -> None:
        try:
            # Not kept: the dashboard reads the camera's state from its status view.
            self._bus.publish("camera", keep=False, connected=self.connected, sensor=self.sensor)
        except Exception:
            log.debug("Camera event not published", exc_info=True)

    # --- What the camera is told ---

    def set_stream(self, on: bool) -> None:
        """Presence frames on or off, now and for every camera that connects later."""
        self._stream = bool(on)
        self._frame_times.clear()
        if self._link is not None:
            self._link.send(camera_protocol.stream(self._stream))

    def set_config(self, flip: bool, rotate: bool) -> None:
        """Mirror and upside down, now and in every later `welcome`."""
        self._flip, self._rotate = bool(flip), bool(rotate)
        if self._link is not None:
            self._link.send(camera_protocol.config(self._flip, self._rotate))

    # --- What the camera sends ---

    def on_binary(self, link: Any, frame: Frame) -> None:
        """A parsed binary frame from `link`; ignored unless it is the attached camera."""
        if link is not self._link:
            return
        if frame.kind == "rgb565":
            self._on_presence_frame(frame.payload)
        elif frame.kind == "jpeg":
            future = self._pending.pop(frame.id, None)
            if future is None or future.done():
                log.debug("Dropped a snapshot nobody asked for (id %d)", frame.id)
                return
            self._keep(frame.id, frame.payload)
            future.set_result(frame.payload)

    def on_snapshot_failed(self, link: Any, id_: int) -> None:
        """snapshot_failed {id} from `link`; ignored unless it is the attached camera."""
        if link is not self._link:
            return
        future = self._pending.pop(id_, None)
        if future is not None and not future.done():
            future.set_exception(CameraTimeout("the camera's capture failed"))

    def _on_presence_frame(self, pixels: bytes) -> None:
        if not self._stream or self._on_frame is None:
            return
        now = self._clock()
        while self._frame_times and self._frame_times[0] <= now - 1.0:
            self._frame_times.popleft()
        if len(self._frame_times) >= MAX_FRAMES_PER_SECOND:
            if self._last_drop is None or now - self._last_drop >= FLOOD_QUIET_SECONDS:
                log.warning("Camera frame flood: dropping")
            self._last_drop = now
            return
        self._frame_times.append(now)
        try:
            self._on_frame(pixels, now)
        except Exception:
            log.exception("Camera frame hook failed")

    # --- Snapshots ---

    async def snapshot(self, timeout: float = SNAPSHOT_TIMEOUT) -> Snapshot:
        """Ask the camera for one JPEG. Raises CameraUnavailable with no camera (or if it
        goes meanwhile), CameraTimeout past `timeout` or when its capture failed."""
        link = self._link
        if link is None or link.closed:
            raise CameraUnavailable("no camera is connected")
        if len(self._pending) >= MAX_PENDING:
            raise CameraUnavailable("busy")
        id_ = self._new_id()
        future: asyncio.Future[bytes] = asyncio.get_running_loop().create_future()
        self._pending[id_] = future
        try:
            link.send(camera_protocol.snapshot(id_))
            try:
                async with asyncio.timeout(timeout):
                    jpeg = await future
            except TimeoutError:
                raise CameraTimeout("the camera didn't answer in time") from None
        finally:
            if self._pending.get(id_) is future:
                del self._pending[id_]
        return Snapshot(id_, jpeg)

    def snapshot_threadsafe(
        self, loop: asyncio.AbstractEventLoop, timeout: float = SNAPSHOT_TIMEOUT
    ) -> Snapshot:
        """snapshot() from another thread (the tool thread). Raises as snapshot() does;
        a loop that doesn't answer within timeout + 1 seconds (busy, or stopped but not
        closed) is a CameraTimeout, and a closed one CameraUnavailable. Called on `loop`
        itself it would block that loop for good: RuntimeError."""
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            raise RuntimeError("snapshot_threadsafe called on the hub's own event loop")
        coro = self.snapshot(timeout)
        try:
            future = asyncio.run_coroutine_threadsafe(coro, loop)
        except RuntimeError:  # the loop is closed
            coro.close()
            raise CameraUnavailable("the event loop is closed") from None
        try:
            return future.result(timeout + 1)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise CameraTimeout("the event loop didn't answer in time") from None
        except concurrent.futures.CancelledError:
            raise CameraUnavailable("the snapshot was cancelled") from None

    def get(self, id_: int) -> bytes | None:
        """A kept snapshot by its id, or None (never taken, or no longer kept)."""
        return self._kept.get(id_)

    def _new_id(self) -> int:
        """1..65535, wrapping, skipping ids still waiting (at most MAX_PENDING)."""
        while True:
            id_ = self._next_id
            self._next_id = id_ % MAX_ID + 1
            if id_ not in self._pending:
                return id_

    def _keep(self, id_: int, jpeg: bytes) -> None:
        self._kept.pop(id_, None)
        self._kept[id_] = jpeg
        while len(self._kept) > KEEP_SNAPSHOTS:
            self._kept.popitem(last=False)

    def _fail_pending(self) -> None:
        pending, self._pending = self._pending, {}
        for future in pending.values():
            if not future.done():
                future.set_exception(CameraUnavailable("the camera went"))
