"""Faces in the camera's 160x120 colour frames: YuNet (OpenCV Zoo, MIT) on onnxruntime,
decoded in numpy. The camera sends RGB565 (link/camera_protocol.py); rgb565_to_bgr turns
it into the BGR array YuNet wants. The model file is downloaded once into
%LOCALAPPDATA%\\desk-buddy\\models and checked against a fixed SHA-256 every time it's
found or fetched."""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.request import urlopen

import numpy as np

from desk_buddy.config import app_data_dir

log = logging.getLogger(__name__)

MODEL_NAME = "face_detection_yunet_2023mar.onnx"
MODEL_URL = (
    "https://github.com/opencv/opencv_zoo/raw/refs/heads/main/models/face_detection_yunet/"
    + MODEL_NAME
)
# Not published upstream: taken from the file downloaded on 2026-12-13 (232,589 bytes).
MODEL_SHA256 = "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4"
MAX_MODEL_BYTES = 1_000_000
DOWNLOAD_TIMEOUT_S = 30

FRAME_W, FRAME_H = 160, 120
STRIDES = (8, 16, 32)
THRESHOLD = 0.6
NMS_IOU = 0.3

Opener = Callable[..., Any]  # urllib.request.urlopen(url, timeout=...)


class ModelError(Exception):
    """The face model couldn't be found or downloaded. The message says why."""


@dataclass(frozen=True)
class Face:
    """A face box in 160x120 frame coordinates (top-left corner, size)."""

    x: float
    y: float
    w: float
    h: float
    score: float


def default_models_dir() -> Path:
    """%LOCALAPPDATA%\\desk-buddy\\models."""
    return app_data_dir() / "models"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def find_model(models_dir: str | Path | None = None, opener: Opener = urlopen) -> Path:
    """The model's path, downloading it if it's missing or doesn't match MODEL_SHA256."""
    folder = Path(models_dir) if models_dir is not None else default_models_dir()
    path = folder / MODEL_NAME
    if path.is_file() and _sha256(path) == MODEL_SHA256:
        return path
    log.info("Downloading the face model (about 230 KB)…")
    folder.mkdir(parents=True, exist_ok=True)
    temp: Path | None = None
    try:
        with opener(MODEL_URL, timeout=DOWNLOAD_TIMEOUT_S) as response:
            data = response.read(MAX_MODEL_BYTES + 1)
        if len(data) > MAX_MODEL_BYTES:
            raise ModelError("Couldn't get the face model: the download is too large")
        if hashlib.sha256(data).hexdigest() != MODEL_SHA256:
            raise ModelError("Couldn't get the face model: the download doesn't match its hash")
        # A name of its own, so two calls at once never write the same temp file.
        with tempfile.NamedTemporaryFile(
            dir=folder, prefix=".download-", suffix=".onnx", delete=False
        ) as out:
            temp = Path(out.name)
            out.write(data)
        os.replace(temp, path)
    except ModelError:
        _remove(path)
        raise
    except Exception as exc:
        _remove(path)
        raise ModelError(f"Couldn't get the face model: {exc}") from exc
    finally:
        if temp is not None:
            _remove(temp)
    return path


def _remove(path: Path) -> None:
    """Best effort: a locked file must never replace the error being raised."""
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)


def rgb565_to_bgr(data: bytes, width: int = FRAME_W, height: int = FRAME_H) -> np.ndarray:
    """A big-endian RGB565 picture (two bytes a pixel, high byte first) as a (height,
    width, 3) uint8 BGR array, each channel stretched to 0-255 by repeating its top bits
    (a 5-bit 31 and a 6-bit 63 both become 255)."""
    if len(data) != width * height * 2:
        raise ValueError(
            f"expected {width * height * 2} bytes for {width}x{height}, got {len(data)}"
        )
    v = np.frombuffer(data, ">u2").reshape(height, width)
    r = (v >> 11).astype(np.uint8)
    g = ((v >> 5) & 0x3F).astype(np.uint8)
    b = (v & 0x1F).astype(np.uint8)
    out = np.empty((height, width, 3), np.uint8)
    out[..., 0] = (b << 3) | (b >> 2)
    out[..., 1] = (g << 2) | (g >> 4)
    out[..., 2] = (r << 3) | (r >> 2)
    return out


def fit_input(bgr: np.ndarray, shape: Sequence[Any]) -> tuple[np.ndarray, int]:
    """The (120, 160, 3) BGR frame as the model's NCHW float32 input (B, G, R planes,
    0-255, no normalisation: what YuNet wants), and the whole factor it was scaled up by.
    A fixed input size gets the largest factor that fits (np.repeat, blocky), padded with
    zeros at the bottom and right; a dynamic one gets the frame as is, padded to multiples
    of 32."""
    if np.ndim(bgr) != 3 or bgr.shape != (FRAME_H, FRAME_W, 3):
        raise ValueError(
            f"expected a {FRAME_W}x{FRAME_H} BGR frame of shape "
            f"{(FRAME_H, FRAME_W, 3)}, got {np.shape(bgr)}"
        )
    height, width = shape[2], shape[3]
    if isinstance(height, int) != isinstance(width, int):
        raise ValueError(f"model input {shape} has one fixed and one dynamic dimension")
    if isinstance(height, int) and isinstance(width, int):
        scale = min(width // FRAME_W, height // FRAME_H)
        if scale < 1:
            raise ValueError(f"model input {width}x{height} is smaller than the frame")
        pad_h, pad_w = height, width
    else:
        scale = 1
        pad_h, pad_w = -(-FRAME_H // 32) * 32, -(-FRAME_W // 32) * 32
    big = np.repeat(np.repeat(bgr, scale, axis=0), scale, axis=1)
    tensor = np.zeros((1, 3, pad_h, pad_w), np.float32)
    tensor[0, :, : big.shape[0], : big.shape[1]] = big.transpose(2, 0, 1)
    return tensor, scale


def decode(
    outputs: Mapping[str, np.ndarray],
    pad_w: int,
    pad_h: int,
    threshold: float = THRESHOLD,
    scale: int = 1,
) -> list[Face]:
    """Faces from YuNet's raw outputs (before NMS), as OpenCV's face_detect.cpp does it.

    The 2023mar model gives cls_{s} and obj_{s} as (1, N, 1) and bbox_{s} as (1, N, 4),
    N = (pad_h / s) * (pad_w / s) cells in row-major order, for s in 8, 16 and 32
    (also kps_{s}, (1, N, 10), not needed here). Its input is fixed at (1, 3, 640, 640),
    so a frame is scaled up 4 times (640x480) and padded at the bottom."""
    faces: list[Face] = []
    for s in STRIDES:
        cols, rows = pad_w // s, pad_h // s
        cls = np.clip(np.asarray(outputs[f"cls_{s}"]).reshape(-1), 0.0, 1.0)
        obj = np.clip(np.asarray(outputs[f"obj_{s}"]).reshape(-1), 0.0, 1.0)
        bbox = np.asarray(outputs[f"bbox_{s}"]).reshape(-1, 4)
        if not len(cls) == len(obj) == len(bbox) == cols * rows:
            raise ValueError(f"stride {s}: outputs don't match {cols}x{rows} cells")
        score = np.sqrt(cls * obj)
        idx = np.flatnonzero(score >= threshold)
        if idx.size == 0:
            continue
        r, c = np.divmod(idx, cols)
        b = bbox[idx].astype(np.float64)
        cx = (c + b[:, 0]) * s
        cy = (r + b[:, 1]) * s
        w = np.exp(b[:, 2]) * s
        h = np.exp(b[:, 3]) * s
        for i in range(idx.size):
            faces.append(
                Face(
                    float((cx[i] - w[i] / 2) / scale),
                    float((cy[i] - h[i] / 2) / scale),
                    float(w[i] / scale),
                    float(h[i] / scale),
                    float(score[idx[i]]),
                )
            )
    return faces


def _iou(a: Face, b: Face) -> float:
    left, top = max(a.x, b.x), max(a.y, b.y)
    right, bottom = min(a.x + a.w, b.x + b.w), min(a.y + a.h, b.y + b.h)
    inter = max(0.0, right - left) * max(0.0, bottom - top)
    union = a.w * a.h + b.w * b.h - inter
    return inter / union if union > 0 else 0.0


def nms(faces: Sequence[Face], iou: float = NMS_IOU) -> list[Face]:
    """Greedy non-maximum suppression: best score first, dropping boxes that overlap a
    kept one by more than iou."""
    kept: list[Face] = []
    for face in sorted(faces, key=lambda f: f.score, reverse=True):
        if all(_iou(face, k) <= iou for k in kept):
            kept.append(face)
    return kept


class FaceDetector:
    """YuNet on one CPU thread. detect() is blocking; call it from one thread at a time."""

    def __init__(self, path: str | Path) -> None:
        import onnxruntime as ort

        options = ort.SessionOptions()
        options.intra_op_num_threads = 1
        self._session = ort.InferenceSession(
            str(path), sess_options=options, providers=["CPUExecutionProvider"]
        )
        model_input = self._session.get_inputs()[0]
        self._input = model_input.name
        self._shape = list(model_input.shape)
        self._names = [o.name for o in self._session.get_outputs()]

    def detect(self, bgr: np.ndarray) -> list[Face]:
        """Faces in a (120, 160, 3) uint8 BGR frame (rgb565_to_bgr), largest first."""
        if bgr.shape != (FRAME_H, FRAME_W, 3):
            raise ValueError(
                f"expected a {FRAME_W}x{FRAME_H} BGR frame of shape "
                f"{(FRAME_H, FRAME_W, 3)}, got {bgr.shape}"
            )
        if bgr.dtype != np.uint8:
            raise ValueError(f"expected a uint8 frame, got {bgr.dtype}")
        tensor, scale = fit_input(bgr, self._shape)
        results = self._session.run(self._names, {self._input: tensor})
        outputs = dict(zip(self._names, results, strict=True))
        pad_h, pad_w = tensor.shape[2], tensor.shape[3]
        faces = nms(decode(outputs, pad_w, pad_h, scale=scale))
        return sorted(faces, key=lambda f: f.w * f.h, reverse=True)
