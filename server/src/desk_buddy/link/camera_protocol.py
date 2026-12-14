"""Camera <-> server messages (docs/plans/2026-12-13-camera-design.md).

Text frames are JSON objects with a "type"; pictures are binary frames: an 8-byte
little-endian header (kind, reserved, id, width, height) and then the data. Parsing never
raises: a bad message is None, and nothing here ever shows the token.

A presence frame (kind 1) is 160x120 colour, RGB565: two bytes a pixel, rows from the top
left, each pixel **big-endian** (high byte first: RRRRRGGG GGGBBBBB), which is how
esp32-camera's RGB565 frame buffers come out. The firmware task must confirm the order on
the real board: the wrong one shows as wrong colours, not as an error. (Changed 2026-12-14
from one gray byte a pixel: YuNet finds faces much better in colour.)
"""

from __future__ import annotations

import json
import re
import struct
from dataclasses import dataclass, field
from typing import Any

# server.py's MAX_FRAME_BYTES, the WebSocket's frame limit (a test checks they match;
# importing server.py here would make a cycle once it imports this module).
FRAME_LIMIT = 64 * 1024
MAX_TOKEN_CHARS = 256
MAX_FW_CHARS = 40
MAX_SENSOR_CHARS = 20
MAX_ID = 65535

HEADER = struct.Struct("<BBHHH")  # kind, reserved (0), id, width, height
KIND_RGB565 = 1
KIND_JPEG = 2
RGB565_WIDTH = 160
RGB565_HEIGHT = 120
RGB565_BYTES = RGB565_WIDTH * RGB565_HEIGHT * 2  # 38400
MAX_JPEG_SIDE = 2048
MAX_JPEG = FRAME_LIMIT - HEADER.size
JPEG_MAGIC = b"\xff\xd8"

_SENSOR = re.compile(r"[A-Za-z0-9_-]*")


@dataclass(frozen=True)
class CameraHello:
    token: str
    fw_version: str = ""
    sensor: str = ""

    def __repr__(self) -> str:  # never show the token in logs
        return f"CameraHello(token='***', fw_version={self.fw_version!r}, sensor={self.sensor!r})"


@dataclass(frozen=True)
class Frame:
    kind: str  # "rgb565" (presence, id 0) or "jpeg" (a snapshot's answer)
    id: int
    width: int
    height: int
    payload: bytes = field(repr=False)


def _object(text: str) -> dict[str, Any] | None:
    try:
        obj = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return obj if isinstance(obj, dict) else None


def _utf8_str(value: Any, limit: int) -> bool:
    if not isinstance(value, str) or len(value) > limit:
        return False
    try:
        value.encode()  # json.loads lets lone surrogates through
    except UnicodeEncodeError:
        return False
    return True


def _id_in(value: Any, low: int) -> bool:
    return type(value) is int and low <= value <= MAX_ID  # never a bool or a float


def parse_hello(text: str) -> CameraHello | None:
    """The camera's first frame: {type: "hello", token, fw_version?, sensor?}."""
    obj = _object(text)
    if obj is None or obj.get("type") != "hello":
        return None
    token = obj.get("token")
    fw = obj.get("fw_version", "")
    sensor = obj.get("sensor", "")
    if not _utf8_str(token, MAX_TOKEN_CHARS) or not token:
        return None
    if not _utf8_str(fw, MAX_FW_CHARS):
        return None
    if not isinstance(sensor, str) or len(sensor) > MAX_SENSOR_CHARS:
        return None
    if not _SENSOR.fullmatch(sensor):
        return None
    return CameraHello(token, fw, sensor)


def parse_text(text: str) -> tuple[str, int] | None:
    """A text frame after the hello: only snapshot_failed {id}."""
    obj = _object(text)
    if obj is None or obj.get("type") != "snapshot_failed":
        return None
    id_ = obj.get("id")
    if not _id_in(id_, 0):
        return None
    return ("snapshot_failed", id_)


def parse_frame(data: bytes | bytearray | memoryview) -> Frame | None:
    """A binary frame: an RGB565 presence frame or a JPEG snapshot, else None."""
    data = bytes(data)
    if len(data) < HEADER.size or len(data) > FRAME_LIMIT:
        return None
    kind, reserved, id_, width, height = HEADER.unpack_from(data)
    payload = data[HEADER.size :]
    if reserved != 0:
        return None
    if kind == KIND_RGB565:
        if id_ != 0 or (width, height) != (RGB565_WIDTH, RGB565_HEIGHT):
            return None
        if len(payload) != RGB565_BYTES:
            return None
        return Frame("rgb565", id_, width, height, payload)
    if kind == KIND_JPEG:
        if id_ == 0 or not 1 <= width <= MAX_JPEG_SIDE or not 1 <= height <= MAX_JPEG_SIDE:
            return None
        if not len(JPEG_MAGIC) <= len(payload) <= MAX_JPEG or not payload.startswith(JPEG_MAGIC):
            return None
        return Frame("jpeg", id_, width, height, payload)
    return None


def _bool(name: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a bool")
    return value


def welcome(flip: bool, rotate: bool) -> str:
    return json.dumps(
        {"type": "welcome", "flip": _bool("flip", flip), "rotate": _bool("rotate", rotate)}
    )


def stream(on: bool) -> str:
    """Presence frames on or off."""
    return json.dumps({"type": "stream", "on": _bool("on", on)})


def snapshot(id_: int) -> str:
    """Ask for one JPEG; the answer carries the same id (1 to 65535)."""
    if not _id_in(id_, 1):
        raise ValueError(f"id must be an integer from 1 to {MAX_ID}")
    return json.dumps({"type": "snapshot", "id": id_})


def config(flip: bool, rotate: bool) -> str:
    return json.dumps(
        {"type": "config", "flip": _bool("flip", flip), "rotate": _bool("rotate", rotate)}
    )
