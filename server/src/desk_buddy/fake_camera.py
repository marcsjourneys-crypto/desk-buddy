"""A stand-in camera board: a WebSocket client for tests.

It reads everything CARL sends on a background task, so `auto_snapshot` can answer
snapshots while the test awaits something else; `recv` takes the messages in order.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import Any

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed

from desk_buddy.link.camera_protocol import (
    HEADER,
    KIND_JPEG,
    KIND_RGB565,
    RGB565_BYTES,
    RGB565_HEIGHT,
    RGB565_WIDTH,
)

log = logging.getLogger("desk_buddy.fake_camera")

SNAPSHOT_SIZE = (640, 480)


class FakeCamera:
    def __init__(
        self, url: str, token: str, *, sensor: str = "fake", fw_version: str = "fake-camera"
    ) -> None:
        self.url, self.token, self.sensor, self.fw_version = url, token, sensor, fw_version
        self.ws: ClientConnection | None = None
        self.close_code: int | None = None
        self._inbox: asyncio.Queue[Any] = asyncio.Queue()
        self._reader: asyncio.Task[None] | None = None
        self._auto: bytes | None = None

    async def connect(self, *, hello: bool = True) -> None:
        self.ws = await connect(self.url, max_size=2**16)
        self._reader = asyncio.create_task(self._read())
        if hello:
            await self.send_hello()

    async def send_hello(self) -> None:
        """A refused camera (a blocked IP) may be closed before its hello goes: recv()
        then shows the close."""
        hello = {
            "type": "hello",
            "token": self.token,
            "fw_version": self.fw_version,
            "sensor": self.sensor,
        }
        with contextlib.suppress(ConnectionClosed):
            await self.send_text(json.dumps(hello))

    def auto_snapshot(self, data: bytes | None) -> None:
        """Answer every `snapshot` with this JPEG from now on (None: stop answering)."""
        self._auto = data

    async def send_text(self, text: str) -> None:
        await self.ws.send(text)

    async def send_bytes(self, data: bytes) -> None:
        await self.ws.send(data)

    async def send_rgb565(self, pixels: bytes = bytes(RGB565_BYTES)) -> None:
        """A presence frame (160x120 RGB565, two bytes a pixel, big-endian). Any length is
        sent as given."""
        header = HEADER.pack(KIND_RGB565, 0, 0, RGB565_WIDTH, RGB565_HEIGHT)
        await self.send_bytes(header + pixels)

    async def send_jpeg(self, id_: int, data: bytes, size: tuple[int, int] = SNAPSHOT_SIZE) -> None:
        await self.send_bytes(HEADER.pack(KIND_JPEG, 0, id_, *size) + data)

    async def recv(self, timeout: float | None = 5.0) -> dict[str, Any] | None:
        """The next message from CARL as a dict, or None once closed. Raises TimeoutError
        if nothing arrives within `timeout` seconds (None: wait)."""
        msg = await asyncio.wait_for(self._inbox.get(), timeout)
        if msg is None:
            self._inbox.put_nowait(None)  # every later recv() sees the close too
        return msg

    async def close(self) -> None:
        if self.ws is not None:
            await self.ws.close()
        if self._reader is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._reader, 2)

    async def _read(self) -> None:
        try:
            while True:
                try:
                    frame = await self.ws.recv()
                except ConnectionClosed as exc:
                    self.close_code = exc.rcvd.code if exc.rcvd else None
                    return
                try:
                    msg = json.loads(frame)
                except (TypeError, ValueError):
                    log.warning("Ignored a bad frame from CARL (not JSON)")
                    continue
                if not isinstance(msg, dict):
                    continue
                if msg.get("type") == "snapshot" and self._auto is not None:
                    with contextlib.suppress(ConnectionClosed):
                        await self.send_jpeg(msg.get("id", 0), self._auto)
                self._inbox.put_nowait(msg)
        finally:
            self._inbox.put_nowait(None)  # the close, for recv()
