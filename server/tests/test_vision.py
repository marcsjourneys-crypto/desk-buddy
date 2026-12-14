import hashlib
import io
import math

import numpy as np
import pytest

from desk_buddy import vision
from desk_buddy.link import camera_protocol as cp
from desk_buddy.vision import (
    Face,
    ModelError,
    decode,
    find_model,
    fit_input,
    nms,
    rgb565_to_bgr,
)

GOOD = b"pretend this is an onnx model"


class Opener:
    def __init__(self, data=GOOD):
        self.data, self.calls = data, []

    def __call__(self, url, timeout):
        self.calls.append((url, timeout))
        return io.BytesIO(self.data)


@pytest.fixture(autouse=True)
def good_hash(monkeypatch):
    monkeypatch.setattr(vision, "MODEL_SHA256", hashlib.sha256(GOOD).hexdigest())


def test_find_model_downloads_a_good_file(tmp_path):
    opener = Opener()
    path = find_model(tmp_path / "models", opener=opener)
    assert path == tmp_path / "models" / vision.MODEL_NAME
    assert path.read_bytes() == GOOD
    assert opener.calls == [(vision.MODEL_URL, vision.DOWNLOAD_TIMEOUT_S)]
    assert sorted(p.name for p in path.parent.iterdir()) == [vision.MODEL_NAME]


def test_a_bad_hash_leaves_nothing_behind(tmp_path):
    with pytest.raises(ModelError):
        find_model(tmp_path, opener=Opener(b"something else"))
    assert list(tmp_path.iterdir()) == []


def test_an_oversize_download_is_refused(tmp_path):
    with pytest.raises(ModelError):
        find_model(tmp_path, opener=Opener(b"x" * (vision.MAX_MODEL_BYTES + 1)))
    assert list(tmp_path.iterdir()) == []


def test_a_present_good_file_is_not_downloaded_again(tmp_path):
    (tmp_path / vision.MODEL_NAME).write_bytes(GOOD)
    opener = Opener()
    assert find_model(tmp_path, opener=opener) == tmp_path / vision.MODEL_NAME
    assert opener.calls == []


def test_a_present_bad_file_is_replaced(tmp_path):
    (tmp_path / vision.MODEL_NAME).write_bytes(b"corrupt")
    opener = Opener()
    path = find_model(tmp_path, opener=opener)
    assert path.read_bytes() == GOOD
    assert len(opener.calls) == 1


def test_a_failed_download_is_a_model_error(tmp_path):
    def broken(url, timeout):
        raise OSError("no network")

    with pytest.raises(ModelError):
        find_model(tmp_path, opener=broken)
    assert list(tmp_path.iterdir()) == []


def test_a_locked_bad_file_still_raises_the_model_error(tmp_path, monkeypatch):
    (tmp_path / vision.MODEL_NAME).write_bytes(b"corrupt")
    real_unlink = vision.Path.unlink

    def locked(self, missing_ok=False):
        if self.name == vision.MODEL_NAME:
            raise PermissionError("in use")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(vision.Path, "unlink", locked)
    with pytest.raises(ModelError, match="hash"):
        find_model(tmp_path, opener=Opener(b"something else"))
    with pytest.raises(ModelError, match="no network"):
        find_model(tmp_path, opener=Broken())
    assert sorted(p.name for p in tmp_path.iterdir()) == [vision.MODEL_NAME]


class Broken:
    def __call__(self, url, timeout):
        raise OSError("no network")


def test_each_download_uses_its_own_temp_file(tmp_path, monkeypatch):
    temps = []
    real_replace = vision.os.replace

    def spy(src, dst):
        temps.append(src)
        assert sorted(p.name for p in tmp_path.iterdir()).count(vision.MODEL_NAME) <= 1
        real_replace(src, dst)

    monkeypatch.setattr(vision.os, "replace", spy)
    find_model(tmp_path, opener=Opener())
    (tmp_path / vision.MODEL_NAME).write_bytes(b"corrupt")
    find_model(tmp_path, opener=Opener())
    assert len(temps) == 2 and temps[0] != temps[1]
    assert all(t.parent == tmp_path for t in map(vision.Path, temps))
    assert sorted(p.name for p in tmp_path.iterdir()) == [vision.MODEL_NAME]


def test_the_temp_file_is_removed_when_the_move_fails(tmp_path, monkeypatch):
    def refuse(src, dst):
        raise PermissionError("locked")

    monkeypatch.setattr(vision.os, "replace", refuse)
    with pytest.raises(ModelError):
        find_model(tmp_path, opener=Opener())
    assert list(tmp_path.iterdir()) == []


def test_the_default_folder_is_under_app_data(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    path = find_model(opener=Opener())
    assert path == tmp_path / "desk-buddy" / "models" / vision.MODEL_NAME


def frame():
    """A (120, 160, 3) BGR frame whose three channels all differ."""
    n = np.arange(120 * 160 * 3, dtype=np.uint32).reshape(120, 160, 3)
    return (n * 7 % 251).astype(np.uint8)


def be(*pixels):
    """RGB565 pixels as big-endian bytes."""
    return b"".join(p.to_bytes(2, "big") for p in pixels)


@pytest.mark.parametrize(
    ("pixel", "bgr"),
    [
        (0xF800, (0, 0, 255)),  # red
        (0x07E0, (0, 255, 0)),  # green
        (0x001F, (255, 0, 0)),  # blue
        (0xFFFF, (255, 255, 255)),
        (0x0000, (0, 0, 0)),
        (0x8410, (132, 130, 132)),  # 16, 32, 16 out of 31, 63, 31
        (0x0821, (8, 4, 8)),  # the lowest bit of each channel
    ],
)
def test_rgb565_to_bgr_known_pixels(pixel, bgr):
    out = rgb565_to_bgr(be(pixel), width=1, height=1)
    assert out.dtype == np.uint8 and out.shape == (1, 1, 3)
    assert tuple(int(v) for v in out[0, 0]) == bgr


def test_rgb565_to_bgr_reads_the_high_byte_first():
    # Red is F8 00 on the wire; read little-endian it would be 00 F8, a dim green-blue.
    assert tuple(rgb565_to_bgr(b"\xf8\x00", 1, 1)[0, 0]) == (0, 0, 255)
    assert tuple(rgb565_to_bgr(b"\x00\xf8", 1, 1)[0, 0]) != (0, 0, 255)


def test_rgb565_to_bgr_keeps_rows_and_columns_in_order():
    data = be(0xF800, 0x07E0, 0x001F, 0xFFFF, 0x0000, 0xF800)  # 3 wide, 2 high
    out = rgb565_to_bgr(data, width=3, height=2)
    assert out.shape == (2, 3, 3)
    assert tuple(out[0, 1]) == (0, 255, 0)
    assert tuple(out[1, 0]) == (255, 255, 255)
    assert tuple(out[1, 2]) == (0, 0, 255)


def test_rgb565_to_bgr_defaults_to_the_camera_frame():
    out = rgb565_to_bgr(bytes(38400))
    assert out.shape == (120, 160, 3) and out.dtype == np.uint8 and not out.any()


@pytest.mark.parametrize("size", [0, 19200, 38399, 38401])
def test_rgb565_to_bgr_refuses_the_wrong_length(size):
    with pytest.raises(ValueError):
        rgb565_to_bgr(bytes(size))


def test_fit_input_scales_up_into_a_fixed_shape():
    bgr = frame()
    tensor, scale = fit_input(bgr, [1, 3, 640, 640])
    assert scale == 4
    assert tensor.shape == (1, 3, 640, 640) and tensor.dtype == np.float32
    big = np.repeat(np.repeat(bgr, 4, axis=0), 4, axis=1).astype(np.float32)
    for channel in range(3):  # B, G, R planes, in that order
        assert np.array_equal(tensor[0, channel, :480, :], big[:, :, channel])
    assert not tensor[0, :, 480:, :].any()


def test_fit_input_pads_on_the_right_when_the_width_is_spare():
    tensor, scale = fit_input(frame(), [1, 3, 300, 400])
    assert scale == 2
    assert tensor.shape == (1, 3, 300, 400)
    assert not tensor[0, :, 240:, :].any() and not tensor[0, :, :, 320:].any()


def test_fit_input_pads_a_dynamic_shape_to_multiples_of_32():
    bgr = frame()
    tensor, scale = fit_input(bgr, [1, 3, "height", None])
    assert scale == 1
    assert tensor.shape == (1, 3, 128, 160)
    assert np.array_equal(tensor[0, 2, :120], bgr[:, :, 2].astype(np.float32))
    assert not tensor[0, :, 120:].any()


@pytest.mark.parametrize(
    "frame_shape", [(120, 160), (120, 160, 1), (120, 160, 4), (160, 120, 3), (121, 160, 3)]
)
def test_fit_input_refuses_a_frame_that_isnt_bgr(frame_shape):
    with pytest.raises(ValueError, match="BGR frame"):
        fit_input(np.zeros(frame_shape, np.uint8), [1, 3, 640, 640])


def test_the_frame_size_matches_the_camera_protocol():
    assert (vision.FRAME_W, vision.FRAME_H) == (cp.RGB565_WIDTH, cp.RGB565_HEIGHT)
    assert vision.FRAME_W * vision.FRAME_H * 2 == cp.RGB565_BYTES


@pytest.mark.parametrize("shape", [[1, 3, 640, "width"], [1, 3, None, 640]])
def test_fit_input_refuses_a_half_fixed_shape(shape):
    with pytest.raises(ValueError):
        fit_input(frame(), shape)


def outputs(pad_w, pad_h, hot=None):
    """Zero scores everywhere; hot = (stride, row, col, cls, obj, bbox) lights one cell."""
    out = {}
    for s in vision.STRIDES:
        n = (pad_w // s) * (pad_h // s)
        out[f"cls_{s}"] = np.zeros((1, n, 1), np.float32)
        out[f"obj_{s}"] = np.zeros((1, n, 1), np.float32)
        out[f"bbox_{s}"] = np.zeros((1, n, 4), np.float32)
    if hot is not None:
        s, r, c, cls, obj, bbox = hot
        idx = r * (pad_w // s) + c
        out[f"cls_{s}"][0, idx, 0] = cls
        out[f"obj_{s}"][0, idx, 0] = obj
        out[f"bbox_{s}"][0, idx] = bbox
    return out


def test_decode_places_a_face_from_one_hot_cell():
    bbox = [0.5, 0.25, math.log(4), math.log(2)]
    faces = decode(outputs(640, 640, (16, 10, 20, 0.9, 1.0, bbox)), 640, 640)
    assert len(faces) == 1
    face = faces[0]
    # cx = (20 + 0.5) * 16 = 328, cy = (10 + 0.25) * 16 = 164, w = 64, h = 32
    assert face.x == pytest.approx(296) and face.y == pytest.approx(148)
    assert face.w == pytest.approx(64) and face.h == pytest.approx(32)
    assert face.score == pytest.approx(math.sqrt(0.9))


def test_decode_divides_by_the_scale():
    bbox = [0.5, 0.25, math.log(4), math.log(2)]
    face = decode(outputs(640, 640, (16, 10, 20, 0.9, 1.0, bbox)), 640, 640, scale=4)[0]
    assert (face.x, face.y, face.w, face.h) == pytest.approx((74, 37, 16, 8))


def test_decode_ignores_cells_below_the_threshold_and_clamps():
    assert decode(outputs(160, 128, (8, 3, 4, 0.5, 0.6, [0, 0, 0, 0])), 160, 128) == []
    assert decode(outputs(160, 128), 160, 128) == []
    # cls above 1 is clamped, so the score is sqrt(1 * 0.64) = 0.8
    face = decode(outputs(160, 128, (32, 1, 2, 7.0, 0.64, [0, 0, 0, 0])), 160, 128)[0]
    assert face.score == pytest.approx(0.8)
    assert (face.x, face.y, face.w, face.h) == pytest.approx((48, 16, 32, 32))


def test_nms_keeps_the_best_of_two_overlapping_boxes():
    weak = Face(10, 10, 40, 40, 0.7)
    strong = Face(12, 12, 40, 40, 0.9)
    assert nms([weak, strong]) == [strong]


def test_nms_keeps_boxes_that_dont_overlap():
    a, b = Face(0, 0, 20, 20, 0.7), Face(100, 50, 20, 20, 0.9)
    assert nms([a, b]) == [b, a]
    # a light overlap (IoU 0.14) is kept too
    c = Face(10, 0, 20, 20, 0.8)
    assert len(nms([a, Face(15, 0, 20, 20, 0.8)])) == 2
    assert nms([a, c]) == [c]  # IoU 1/3 > 0.3


class FakeSession:
    def __init__(self, result):
        self.result, self.fed = result, None

    def run(self, names, feed):
        self.fed = feed
        return [self.result[n] for n in names]


def test_detect_runs_the_session_and_sorts_by_area(monkeypatch):
    out = outputs(640, 640, (16, 10, 20, 0.9, 1.0, [0.5, 0.25, math.log(4), math.log(2)]))
    out["cls_32"][0, 0, 0] = out["obj_32"][0, 0, 0] = 1.0
    out["bbox_32"][0, 0] = [3, 3, math.log(3), math.log(3)]  # a bigger box elsewhere
    detector = vision.FaceDetector.__new__(vision.FaceDetector)
    detector._session = FakeSession(out)
    detector._input = "input"
    detector._shape = [1, 3, 640, 640]
    detector._names = list(out)
    faces = detector.detect(np.zeros((120, 160, 3), np.uint8))
    assert detector._session.fed["input"].shape == (1, 3, 640, 640)
    assert [f.w for f in faces] == pytest.approx([24, 16])


@pytest.mark.parametrize("shape", [(120, 160), (120, 161, 3), (160, 120, 3), (120, 160, 4)])
def test_detect_refuses_a_wrong_frame_shape(shape):
    detector = vision.FaceDetector.__new__(vision.FaceDetector)
    with pytest.raises(ValueError, match="BGR"):
        detector.detect(np.zeros(shape, np.uint8))


@pytest.mark.parametrize("dtype", [np.float32, np.int16, np.uint16])
def test_detect_refuses_a_frame_that_isnt_uint8(dtype):
    detector = vision.FaceDetector.__new__(vision.FaceDetector)
    with pytest.raises(ValueError):
        detector.detect(np.zeros((120, 160, 3), dtype))
