"""The camera link's messages: the hello, snapshot_failed, binary frames and the builders."""

from __future__ import annotations

import json

import pytest

from desk_buddy import server
from desk_buddy.link import camera_protocol as cp

TOKEN = "camera-token-0123456789"


def hello(**fields) -> str:
    return json.dumps({"type": "hello", "token": TOKEN, **fields})


def frame(kind=2, reserved=0, id_=7, width=640, height=480, payload=b"\xff\xd8jpeg") -> bytes:
    return cp.HEADER.pack(kind, reserved, id_, width, height) + payload


RGB = bytes(range(256)) * 150  # 38400 bytes: 160x120 RGB565


def rgb(id_=0, width=160, height=120, payload=RGB) -> bytes:
    return frame(1, 0, id_, width, height, payload)


# --- hello ---


def test_hello_good():
    h = cp.parse_hello(hello(fw_version="0.1.0-cam", sensor="GC2145", extra=[1, 2]))
    assert h == cp.CameraHello(token=TOKEN, fw_version="0.1.0-cam", sensor="GC2145")


def test_hello_defaults():
    assert cp.parse_hello(hello()) == cp.CameraHello(token=TOKEN, fw_version="", sensor="")


def test_hello_limits_at_the_edge():
    h = cp.parse_hello(
        json.dumps(
            {"type": "hello", "token": "t" * 256, "fw_version": "v" * 40, "sensor": "a-_9" * 5}
        )
    )
    assert h is not None and len(h.token) == 256


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        "{",
        "[1, 2]",
        '"hello"',
        "null",
        json.dumps({"token": TOKEN}),
        json.dumps({"type": "welcome", "token": TOKEN}),
        json.dumps({"type": 1, "token": TOKEN}),
        json.dumps({"type": "hello"}),
        json.dumps({"type": "hello", "token": ""}),
        json.dumps({"type": "hello", "token": 12345}),
        json.dumps({"type": "hello", "token": "t" * 257}),
        '{"type": "hello", "token": "abc\\ud800"}',  # a lone surrogate is not UTF-8
        hello(fw_version="v" * 41),
        hello(fw_version=1),
        hello(fw_version=None),
        '{"type": "hello", "token": "abcdef", "fw_version": "\\ud800"}',
        hello(sensor="s" * 21),
        hello(sensor="GC 2145"),
        hello(sensor="cam/1"),
        hello(sensor="cåm"),
        hello(sensor="gc\n"),
        hello(sensor=7),
        "[" * 100_000,  # deep nesting: RecursionError, not a crash
    ],
)
def test_hello_bad(text):
    assert cp.parse_hello(text) is None


def test_hello_repr_masks_the_token():
    h = cp.parse_hello(hello(fw_version="1", sensor="x"))
    assert TOKEN not in repr(h)
    assert "***" in repr(h)
    assert TOKEN not in str(h)


# --- text ---


@pytest.mark.parametrize("id_", [0, 1, 65535])
def test_snapshot_failed_good(id_):
    assert cp.parse_text(json.dumps({"type": "snapshot_failed", "id": id_})) == (
        "snapshot_failed",
        id_,
    )


@pytest.mark.parametrize(
    "text",
    [
        json.dumps({"type": "snapshot_failed"}),
        json.dumps({"type": "snapshot_failed", "id": -1}),
        json.dumps({"type": "snapshot_failed", "id": 65536}),
        json.dumps({"type": "snapshot_failed", "id": True}),
        json.dumps({"type": "snapshot_failed", "id": 3.0}),
        json.dumps({"type": "snapshot_failed", "id": "3"}),
        json.dumps({"type": "snapshot_failed", "id": None}),
        json.dumps({"type": "hello", "token": TOKEN}),
        json.dumps({"type": "stats", "id": 1}),
        json.dumps({"id": 1}),
        "[1]",
        "not json",
        "",
    ],
)
def test_text_bad(text):
    assert cp.parse_text(text) is None


# --- frames ---


def test_jpeg_good():
    f = cp.parse_frame(frame())
    assert f == cp.Frame(kind="jpeg", id=7, width=640, height=480, payload=b"\xff\xd8jpeg")


def test_jpeg_edges():
    assert cp.parse_frame(frame(id_=1, width=1, height=1, payload=b"\xff\xd8")) is not None
    big = b"\xff\xd8" + bytes(cp.MAX_JPEG - 2)
    f = cp.parse_frame(frame(id_=65535, width=2048, height=2048, payload=big))
    assert f is not None and len(f.payload) == cp.MAX_JPEG


def test_rgb565_good():
    assert cp.KIND_RGB565 == 1
    assert cp.RGB565_BYTES == len(RGB) == 38400
    f = cp.parse_frame(rgb())
    assert f is not None
    assert (f.kind, f.id, f.width, f.height, f.payload) == ("rgb565", 0, 160, 120, RGB)


def test_rgb565_frame_fits_the_frame_limit():
    assert len(rgb()) <= cp.FRAME_LIMIT


def test_frame_repr_leaves_out_the_payload():
    assert len(repr(cp.parse_frame(rgb()))) < 200


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"\x02\x00\x07\x00\x80",  # a short header
        cp.HEADER.pack(2, 0, 7, 640, 480),  # a header with no payload
        frame(kind=0),
        frame(kind=3),
        frame(kind=255),
        frame(reserved=1),
        frame(id_=0),  # jpeg ids start at 1
        frame(width=0),
        frame(height=0),
        frame(width=2049),
        frame(height=2049),
        frame(payload=b"\xff"),  # too short
        frame(payload=b"\x89PNG"),  # wrong magic
        frame(payload=b"\xd8\xff"),
        frame(payload=b"\xff\xd8" + bytes(cp.MAX_JPEG - 1)),  # oversize
        rgb(payload=RGB[:-1]),  # 38399 bytes
        rgb(payload=RGB + b"\x00"),
        rgb(payload=RGB[:19200]),  # the old gray size
        rgb(payload=b""),
        rgb(id_=1),
        rgb(width=120, height=160),
        rgb(width=161),
        rgb(height=119),
        frame(1, 1, 0, 160, 120, RGB),  # reserved on a presence frame
    ],
)
def test_frame_bad(data):
    assert cp.parse_frame(data) is None


def test_frame_accepts_a_memoryview_and_bytearray():
    assert cp.parse_frame(bytearray(frame())) is not None
    assert cp.parse_frame(memoryview(rgb())).payload == RGB


def test_frame_limit_matches_the_server():
    assert cp.FRAME_LIMIT == server.MAX_FRAME_BYTES
    assert cp.MAX_JPEG == server.MAX_FRAME_BYTES - cp.HEADER.size
    assert cp.HEADER.size == 8


# --- builders ---


def test_builders_exact_json():
    assert cp.welcome(True, False) == '{"type": "welcome", "flip": true, "rotate": false}'
    assert cp.stream(True) == '{"type": "stream", "on": true}'
    assert cp.stream(False) == '{"type": "stream", "on": false}'
    assert cp.snapshot(42) == '{"type": "snapshot", "id": 42}'
    assert cp.config(False, True) == '{"type": "config", "flip": false, "rotate": true}'


@pytest.mark.parametrize(
    "call",
    [
        lambda: cp.welcome(1, False),
        lambda: cp.config(False, "yes"),
        lambda: cp.stream(1),
        lambda: cp.snapshot(0),
        lambda: cp.snapshot(65536),
        lambda: cp.snapshot(True),
        lambda: cp.snapshot(1.0),
    ],
)
def test_builders_refuse_bad_values(call):
    with pytest.raises(ValueError):
        call()
