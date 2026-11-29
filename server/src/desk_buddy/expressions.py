"""CARL's expression library (M9), saved in %LOCALAPPDATA%\\desk-buddy\\expressions.json.

An expression is a name (also its emotion tag), a one-line hint for CARL, whether CARL may
use it, and a look: a shape (the firmware's eye::Params, one per eye) or one of the three
animations. The four states (idle, listening, thinking, asleep) each name an expression.
The built-ins copy the firmware's looks exactly (eye_model.h presets, eyes.cpp show(),
looks.h), can be tuned but never removed or renamed, and reset to their defaults.

resolve() turns a state and an emotion into the look to show, by looks.h's rules.
The library also holds the head's poses (pan, tilt, speed) for idle, thinking, speaking
and asleep; resolve_pose() turns a state into one, or None for listening (hold still).
lid_points() is drawLid's geometry, for the page's drawing to be tested against.

A corrupt file only warns (the defaults are used); a saved entry that fails its checks is
skipped and listed in view()["invalid"]; a save replaces the whole library atomically.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import math
import re
import threading
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

from desk_buddy.config import app_data_dir
from desk_buddy.settings_store import write_json_atomic

log = logging.getLogger(__name__)

CYAN = "#2ee6e6"
MAX_EXPRESSIONS = 24  # the usable ones all go into the prompt
MAX_HINT = 80
SHAPE = "shape"
ANIMATIONS = ("thinking", "surprised", "excited")
KINDS = (SHAPE, *ANIMATIONS)
STATES = ("idle", "listening", "thinking", "asleep")
PARAM_FIELDS = (
    "upper",
    "lower",
    "radius",
    "thickness",
    "gaze_x",
    "gaze_y",
    "tilt",
    "fill",
    "cut",
    "cut_x",
    "cut_y",
)
ANIM_FIELDS = ("size", "speed", "detail")

# Mirrored in firmware/include/eye_model.h kRanges. `detail` depends on the animation.
RANGES: Mapping[str, tuple[float, float]] = MappingProxyType(
    {
        "upper": (-1, 1),
        "lower": (-1, 1),
        "radius": (20, 90),
        "thickness": (2, 30),
        "gaze_x": (-60, 60),
        "gaze_y": (-60, 60),
        "tilt": (-0.8, 0.8),
        "fill": (0, 1),
        "cut": (0, 1),
        "cut_x": (-1, 1),
        "cut_y": (-1, 1),
        "ms": (0, 2000),
        "anim.size": (0.5, 1.25),
        "anim.speed": (0.25, 3),
        "detail.thinking": (0.2, 1.2),  # the outer gap, rad; the inner is detail * 0.7/0.55
        "detail.surprised": (4, 30),  # ray length, px
        "detail.excited": (1.2, 3.5),  # pinch
    }
)
DETAIL_DEFAULTS: Mapping[str, float] = MappingProxyType(
    {"thinking": 0.55, "surprised": 14, "excited": 2.2}
)
# The head (the pan and tilt servos): a pose per state; listening has none (it holds still).
HEAD_STATES = ("idle", "thinking", "speaking", "asleep")
POSE_FIELDS = ("pan", "tilt", "speed")
# Mirrored in firmware/include/head_pose.h head::kRanges. Degrees, and the speed in deg/s.
HEAD_RANGES: Mapping[str, tuple[float, float]] = MappingProxyType(
    {"pan": (-60, 60), "tilt": (-20, 20), "speed": (20, 180)}
)
_DIGITS = 4  # numbers are rounded so a look stays well under 1 KB on the wire
_NAME = re.compile(r"[a-z]{2,20}")
_COLOR = re.compile(r"#[0-9a-fA-F]{6}")
_HINT_REFUSED = frozenset("{}<>[]")  # [ ] so a hint can't look like a tag
# Cc, Cf and Cs, plus line and paragraph separators (what plain_line drops or breaks on),
# private-use and unassigned characters.
_HINT_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})
_MAX_INT = 2**53  # larger ints aren't exact as floats (and math.isfinite would overflow)
_SAFE_KEY = re.compile(r"[a-z_]{1,20}")  # a key shown in an error as it is
MAX_FILE = 64 * 1024

SPRITE_CENTER = 100  # eyes.cpp kSpriteCenter: the 200 px sprite
SEGMENTS = 16  # eyes.cpp kSegments


# --- the look ---


def _num(x: float) -> float | int:
    return int(x) if float(x).is_integer() else x


@dataclass(frozen=True)
class Params:
    """One eye, as the firmware's eye::Params (eye_model.h); the defaults are its own."""

    upper: float = -1
    lower: float = 1
    radius: float = 70
    thickness: float = 14
    gaze_x: float = 0
    gaze_y: float = 0
    tilt: float = 0
    fill: float = 0
    cut: float = 0
    cut_x: float = 0
    cut_y: float = 0

    def to_json(self) -> dict[str, float | int]:
        return {name: _num(getattr(self, name)) for name in PARAM_FIELDS}


@dataclass(frozen=True)
class Anim:
    """One of the three animations' settings: size and speed (1 = as today), and detail."""

    size: float
    speed: float
    detail: float

    def to_json(self) -> dict[str, float | int]:
        return {name: _num(getattr(self, name)) for name in ANIM_FIELDS}


@dataclass(frozen=True)
class Look:
    """A shape (kind "shape": ms, blinks, left, right) or an animation (anim)."""

    kind: str
    color: str = CYAN
    ms: int = 250
    blinks: bool = True
    left: Params = field(default_factory=Params)
    right: Params | None = None  # None: the right eye mirrors the left
    anim: Anim | None = None

    def to_json(self) -> dict[str, Any]:
        if self.kind == SHAPE:
            return {
                "kind": self.kind,
                "color": self.color,
                "ms": self.ms,
                "blinks": self.blinks,
                "left": self.left.to_json(),
                "right": self.right.to_json() if self.right else None,
            }
        assert self.anim is not None
        return {"kind": self.kind, "color": self.color, "anim": self.anim.to_json()}


def _shape(ms: int = 250, blinks: bool = True, **params: float) -> Look:
    return Look(SHAPE, ms=ms, blinks=blinks, left=Params(**params))


def _animation(kind: str) -> Look:
    return Look(kind, anim=Anim(1, 1, DETAIL_DEFAULTS[kind]))


def _is_number(value: Any) -> bool:
    """A real number, never raising: no bool, an int only up to 2**53, a float only finite."""
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return abs(value) <= _MAX_INT
    return isinstance(value, float) and math.isfinite(value)


def _range_error(where: str, key: str, ranges: Mapping[str, tuple[float, float]] = RANGES) -> str:
    lo, hi = ranges[key]
    return f"{where}: must be from {lo:g} to {hi:g}."


def _check_number(
    raw: Mapping[str, Any],
    key: str,
    where: str,
    range_key: str,
    errors: list[str],
    *,
    ranges: Mapping[str, tuple[float, float]] = RANGES,
) -> float | None:
    if key not in raw:
        errors.append(f"{where}: missing.")
        return None
    value = raw[key]
    if not _is_number(value):
        errors.append(f"{where}: must be a number.")
        return None
    lo, hi = ranges[range_key]
    if not lo <= value <= hi:
        errors.append(_range_error(where, range_key, ranges))
        return None
    return round(float(value), _DIGITS)


def _unknown(raw: Mapping[str, Any], allowed: Sequence[str], where: str) -> list[str]:
    """One sentence per unknown key; a key is shown only if it's plainly safe to show."""
    return [
        f"{where} {key}: unknown key."
        if isinstance(key, str) and _SAFE_KEY.fullmatch(key)
        else f"{where}: an unknown key."
        for key in raw
        if key not in allowed
    ]


def _shown(name: Any) -> str:
    """A name for error text and logs: as it is only if it's a valid name."""
    return name if isinstance(name, str) and _NAME.fullmatch(name) else "an invalid name"


def _check_params(raw: Any, where: str, errors: list[str]) -> Params | None:
    if not isinstance(raw, Mapping):
        errors.append(f"{where}: must be an object.")
        return None
    before = len(errors)
    errors.extend(_unknown(raw, PARAM_FIELDS, where))
    values = {
        name: _check_number(raw, name, f"{where} {name}", name, errors) for name in PARAM_FIELDS
    }
    if len(errors) > before:
        return None
    return Params(**values)  # type: ignore[arg-type]


def _check_anim(raw: Any, kind: str, where: str, errors: list[str]) -> Anim | None:
    if not isinstance(raw, Mapping):
        errors.append(f"{where}: must be an object.")
        return None
    before = len(errors)
    errors.extend(_unknown(raw, ANIM_FIELDS, where))
    size = _check_number(raw, "size", f"{where} size", "anim.size", errors)
    speed = _check_number(raw, "speed", f"{where} speed", "anim.speed", errors)
    detail = _check_number(raw, "detail", f"{where} detail", f"detail.{kind}", errors)
    if len(errors) > before:
        return None
    return Anim(size, speed, detail)  # type: ignore[arg-type]


def check_look(raw: Any, where: str = "look") -> tuple[Look | None, list[str]]:
    """A look from JSON: (the look, []) or (None, one "where: problem" sentence each)."""
    if not isinstance(raw, Mapping):
        return None, [f"{where}: must be an object."]
    errors: list[str] = []
    kind = raw.get("kind")
    if "kind" not in raw:
        return None, [f"{where} kind: missing."]
    if kind not in KINDS:
        return None, [f"{where} kind: must be shape, thinking, surprised or excited."]
    shape_keys = ("ms", "blinks", "left", "right")
    allowed = ("kind", "color", *shape_keys) if kind == SHAPE else ("kind", "color", "anim")
    for key in raw:
        if key in allowed:
            continue
        if key == "right":
            errors.append(f"{where} right: only a shape can have a right eye.")
        elif key in shape_keys:
            errors.append(f"{where} {key}: only a shape has these.")
        elif key == "anim":
            errors.append(f"{where} anim: only an animation has these.")
        else:
            errors.extend(_unknown({key: None}, (), where))

    color = raw.get("color")
    if "color" not in raw:
        errors.append(f"{where} color: missing.")
    elif not isinstance(color, str) or not _COLOR.fullmatch(color):
        errors.append(f"{where} color: must be a colour like {CYAN}.")

    if kind != SHAPE:
        if "anim" not in raw:
            errors.append(f"{where} anim: missing.")
            return None, errors
        anim = _check_anim(raw["anim"], kind, f"{where} anim", errors)
        if errors or anim is None:
            return None, errors
        return Look(kind, color=color.lower(), anim=anim), []

    ms: int | None = None
    if "ms" not in raw:
        errors.append(f"{where} ms: missing.")
    elif not _is_number(raw["ms"]):
        errors.append(f"{where} ms: must be a number.")
    elif not float(raw["ms"]).is_integer():
        errors.append(f"{where} ms: must be a whole number.")
    elif not RANGES["ms"][0] <= raw["ms"] <= RANGES["ms"][1]:
        errors.append(_range_error(f"{where} ms", "ms"))
    else:
        ms = int(raw["ms"])
    blinks = raw.get("blinks")
    if "blinks" not in raw:
        errors.append(f"{where} blinks: missing.")
    elif not isinstance(blinks, bool):
        errors.append(f"{where} blinks: must be true or false.")
    left = None
    if "left" not in raw:
        errors.append(f"{where} left: missing.")
    else:
        left = _check_params(raw["left"], f"{where} left", errors)
    right = None
    if raw.get("right") is not None:
        right = _check_params(raw["right"], f"{where} right", errors)
    if errors or ms is None or left is None:
        return None, errors
    return Look(SHAPE, color=color.lower(), ms=ms, blinks=blinks, left=left, right=right), []


# --- the head's poses ---


@dataclass(frozen=True)
class Pose:
    """Where the head points: pan and tilt in degrees, and the eased move's top speed."""

    pan: float
    tilt: float
    speed: float = 90

    def to_json(self) -> dict[str, float | int]:
        return {name: _num(getattr(self, name)) for name in POSE_FIELDS}


DEFAULT_HEAD: Mapping[str, Pose] = MappingProxyType(
    {
        "idle": Pose(0, 0),
        "thinking": Pose(10, 8),
        "speaking": Pose(0, 5),
        "asleep": Pose(0, -15),  # the droop
    }
)
assert tuple(DEFAULT_HEAD) == HEAD_STATES


def check_pose(raw: Any, where: str = "pose") -> tuple[Pose | None, list[str]]:
    """A pose from JSON: (the pose, []) or (None, one "where: problem" sentence each)."""
    if not isinstance(raw, Mapping):
        return None, [f"{where}: must be an object."]
    errors = _unknown(raw, POSE_FIELDS, where)
    values = {
        name: _check_number(raw, name, f"{where} {name}", name, errors, ranges=HEAD_RANGES)
        for name in POSE_FIELDS
    }
    if errors:
        return None, errors
    return Pose(**values), []  # type: ignore[arg-type]


def _check_poses(raw: Mapping[str, Any], where: str) -> tuple[dict[str, Pose], list[str]]:
    """Each state's pose that passes, and every problem (unknown, missing or bad)."""
    errors = _unknown(raw, HEAD_STATES, where)
    poses: dict[str, Pose] = {}
    for state in HEAD_STATES:
        if state not in raw:
            errors.append(f"{where} {state}: missing.")
            continue
        p, problems = check_pose(raw[state], f"{where} {state}")
        errors.extend(problems)
        if p is not None:
            poses[state] = p
    return poses, errors


def check_head(raw: Any, where: str = "head") -> tuple[dict[str, Pose] | None, list[str]]:
    """The four states' poses from JSON: (the poses, []) or (None, the problems)."""
    if not isinstance(raw, Mapping):
        return None, [f"{where}: must be an object."]
    poses, errors = _check_poses(raw, where)
    if errors:
        return None, errors
    return poses, []


# --- expressions and the library ---


@dataclass(frozen=True)
class Expression:
    name: str
    hint: str
    usable: bool
    look: Look

    def to_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "hint": self.hint,
            "usable": self.usable,
            "look": self.look.to_json(),
        }


@dataclass(frozen=True)
class Library:
    expressions: tuple[Expression, ...]
    states: Mapping[str, str]  # each of STATES -> an expression's name; read-only
    head: Mapping[str, Pose] = field(default_factory=lambda: dict(DEFAULT_HEAD))  # read-only

    def __post_init__(self) -> None:
        # Copies behind read-only views (mappingproxies compare by their contents).
        object.__setattr__(self, "states", MappingProxyType(dict(self.states)))
        object.__setattr__(self, "head", MappingProxyType(dict(self.head)))

    def get(self, name: Any) -> Expression | None:
        for e in self.expressions:
            if e.name == name:
                return e
        return None

    def look(self, name: str) -> Look:
        e = self.get(name)
        if e is None:  # never for a checked library: states name existing expressions
            raise KeyError(name)
        return e.look

    def to_json(self) -> dict[str, Any]:
        return {
            "expressions": [e.to_json() for e in self.expressions],
            "states": {state: self.states[state] for state in STATES},
            "head": {state: self.head[state].to_json() for state in HEAD_STATES},
        }


# The firmware's looks, exactly: eyes.cpp show() gives ms and blinks (250 and true unless
# it sets them), eye_model.h presets:: the numbers.
BUILTINS: tuple[Expression, ...] = (
    Expression("neutral", "most replies", True, _shape()),  # show("idle")
    Expression(
        "happy", "good news, jokes, warmth", True, _shape(upper=-0.6, lower=-0.6, gaze_y=20)
    ),
    Expression(
        "sad",
        "bad news, sympathy",
        True,
        _shape(500, upper=-0.55, lower=0.55, tilt=0.35, gaze_y=12),
    ),
    Expression("surprised", "something unexpected", True, _animation("surprised")),
    Expression(
        "sleepy", "late at night, winding down", True, _shape(600, False, upper=0.35, lower=0.35)
    ),
    Expression(  # show("skeptical")
        "thinking",
        "weighing something up, sceptical",
        True,
        _shape(400, upper=-0.15, lower=0.85, gaze_y=-10),
    ),
    Expression(  # show("up"): presets::lookUp() = crescent(0, -28, 0, -0.45)
        "curious",
        "questions, wondering",
        True,
        _shape(300, False, radius=62, gaze_y=-28, fill=1, cut=0.85, cut_x=0, cut_y=-0.45),
    ),
    Expression(  # show("listening"): presets::surprised()
        "listening", "the listening look", False, _shape(150, radius=84, thickness=12)
    ),
    Expression("pondering", "the thinking animation", False, _animation("thinking")),
    Expression(  # show("sleep")
        "asleep", "the sleeping look", False, _shape(600, False, upper=0.35, lower=0.35)
    ),
)
BUILTIN_NAMES: tuple[str, ...] = tuple(e.name for e in BUILTINS)
_BUILTIN = {e.name: e for e in BUILTINS}
DEFAULT_STATES: Mapping[str, str] = MappingProxyType(
    {"idle": "neutral", "listening": "listening", "thinking": "pondering", "asleep": "asleep"}
)
assert tuple(DEFAULT_STATES) == STATES


def default_library() -> Library:
    return Library(BUILTINS, dict(DEFAULT_STATES))


def _check_hint(value: Any, where: str) -> tuple[str | None, str | None]:
    if not isinstance(value, str):
        return None, f"{where}: must be text."
    text = value.strip()
    if len(text) > MAX_HINT:
        return None, f"{where}: can be at most {MAX_HINT} characters."
    if any(c in _HINT_REFUSED or unicodedata.category(c) in _HINT_CATEGORIES for c in text):
        return None, f"{where}: must be one plain line, without {{ }} < > or control characters."
    return text, None


def _check_expression(raw: Any, index: int) -> tuple[Expression | None, list[str]]:
    """One entry; `index` (from 1) names it while its name is unknown."""
    where = f"expression {index}"
    if not isinstance(raw, Mapping):
        return None, [f"{where}: must be an object."]
    name = raw.get("name")
    errors: list[str] = []
    if isinstance(name, str) and _NAME.fullmatch(name):
        where = name
    else:
        errors.append(f"{where} name: must be 2 to 20 lowercase letters.")
    errors.extend(_unknown(raw, ("name", "hint", "usable", "look"), where))
    for key in ("hint", "usable", "look"):
        if key not in raw:
            errors.append(f"{where} {key}: missing.")
    hint = None
    if "hint" in raw:
        hint, problem = _check_hint(raw["hint"], f"{where} hint")
        if problem:
            errors.append(problem)
    usable = raw.get("usable")
    if "usable" in raw and not isinstance(usable, bool):
        errors.append(f"{where} usable: must be true or false.")
    elif name == "neutral" and usable is False:
        errors.append(f"{where} usable: neutral is the default, so it stays usable.")
    look = None
    if "look" in raw:
        look, problems = check_look(raw["look"], where)
        errors.extend(problems)
    if errors or look is None or hint is None:
        return None, errors
    return Expression(name, hint, usable, look), []  # type: ignore[arg-type]


def _ordered(entries: Sequence[Expression]) -> tuple[Expression, ...]:
    """Built-ins first, in BUILTINS order; then the rest as given."""
    by_name = {e.name: e for e in entries}
    own = [e for e in entries if e.name not in _BUILTIN]
    return (*(by_name[n] for n in BUILTIN_NAMES if n in by_name), *own)


def _check_states(raw: Any, names: set[str]) -> tuple[dict[str, str], list[str]]:
    if not isinstance(raw, Mapping):
        return {}, ["states: must be an object."]
    errors = _unknown(raw, STATES, "states")
    states: dict[str, str] = {}
    for state in STATES:
        if state not in raw:
            errors.append(f"states {state}: missing.")
        elif not isinstance(raw[state], str) or raw[state] not in names:
            errors.append(
                f"states {state}: {state} uses {_shown(raw[state])}, which isn't in the library."
            )
        else:
            states[state] = raw[state]
    return states, errors


def check_library(raw: Any) -> tuple[Library | None, list[str]]:
    """A whole library from JSON, {"expressions": [...], "states": {...}, "head": {...}}:
    (the library, []) or (None, one "where: problem" sentence each). Every built-in must be
    there; `head` is optional (the default poses without it)."""
    if not isinstance(raw, Mapping):
        return None, ["library: must be an object."]
    errors = _unknown(raw, ("expressions", "states", "head"), "library")
    for key in ("expressions", "states"):
        if key not in raw:
            errors.append(f"library {key}: missing.")
    if errors:
        return None, errors
    items = raw["expressions"]
    if not isinstance(items, list):
        return None, ["expressions: must be a list."]
    if len(items) > MAX_EXPRESSIONS:
        return None, [f"expressions: at most {MAX_EXPRESSIONS} expressions."]
    entries: list[Expression] = []
    seen: set[str] = set()
    for i, item in enumerate(items, 1):
        e, problems = _check_expression(item, i)
        errors.extend(problems)
        if e is None:
            continue
        if e.name in seen:
            errors.append(f"{e.name} name: used twice.")
            continue
        seen.add(e.name)
        entries.append(e)
    named = {
        item.get("name")
        for item in items
        if isinstance(item, Mapping) and isinstance(item.get("name"), str)
    }
    for name in BUILTIN_NAMES:
        if name not in named:
            errors.append(f"{name}: a built-in expression can't be removed or renamed.")
    # Against every name given (and the built-ins, reported above if missing), so a bad
    # entry isn't reported twice.
    states, problems = _check_states(raw["states"], named | set(BUILTIN_NAMES))
    errors.extend(problems)
    head: Mapping[str, Pose] | None = DEFAULT_HEAD
    if "head" in raw:
        head, problems = check_head(raw["head"])
        errors.extend(problems)
    if errors or head is None:
        return None, errors
    return Library(_ordered(entries), states, head), []


def library_version(lib: Library) -> str:
    """A version for the page's lost-update check: the sha256 of the canonical library
    (the same contents give the same version, after a restart too)."""
    text = json.dumps(lib.to_json(), sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(text.encode("ascii")).hexdigest()


class ExpressionsChanged(Exception):
    """update(expected_version=...) found a newer library: nothing was saved."""


def usable_names(lib: Library) -> list[str]:
    """The emotion tags CARL may use, in order."""
    return [e.name for e in lib.expressions if e.usable]


def hints(lib: Library) -> list[tuple[str, str]]:
    """(name, hint) for each usable expression, in order: the prompt's tag list."""
    return [(e.name, e.hint) for e in lib.expressions if e.usable]


def resolve(lib: Library, state: str, emotion: str | None, online: bool) -> Look:
    """The look to show (looks.h's rules): asleep with no link; speaking shows the reply's
    emotion if it's usable, else neutral; idle, listening and thinking their state's
    expression; anything else asleep."""
    if not online:
        return lib.look(lib.states["asleep"])
    if state == "speaking":
        e = lib.get(emotion)
        return e.look if e is not None and e.usable else lib.look("neutral")
    if state in ("idle", "listening", "thinking"):
        return lib.look(lib.states[state])
    return lib.look(lib.states["asleep"])


def resolve_pose(lib: Library, state: str) -> Pose | None:
    """The head's pose for a state: idle, thinking and speaking their own; listening None
    (send nothing: the head holds still while the mic listens); anything else asleep."""
    if state == "listening":
        return None
    if state in ("idle", "thinking", "speaking"):
        return lib.head[state]
    return lib.head["asleep"]


# --- the geometry (eyes.cpp), for the page's drawing ---


def fit_in_sprite(p: Params) -> Params:
    """eyes.cpp fitInSprite: moves the gaze back so the whole shape, stroke included,
    stays inside the 200 px sprite."""
    w = p.thickness / 2 + 1
    t = p.radius * abs(math.sin(p.tilt))
    max_x = max(0.0, SPRITE_CENTER - p.radius - w)
    gaze_x = min(max(p.gaze_x, -max_x), max_x)
    up = -min(0.0, min(p.upper, p.lower)) * p.radius + w + t  # above the centre
    down = max(0.0, max(p.upper, p.lower)) * p.radius + w + t  # below it
    gaze_y = min(max(p.gaze_y, up - SPRITE_CENTER), SPRITE_CENTER - down)
    return Params(**{**p.__dict__, "gaze_x": gaze_x, "gaze_y": gaze_y})


def lid_points(params: Params, bulge: float) -> list[tuple[float, float]]:
    """eyes.cpp drawLid's 17 points (16 segments) in sprite coordinates, from the left
    corner to the right, after fit_in_sprite. A positive tilt turns the lid anticlockwise
    on screen (the left corner goes down). The second eye's tilt is mirrored by the
    caller, as draw() does."""
    p = fit_in_sprite(params)
    cx = SPRITE_CENTER + p.gaze_x
    cy = SPRITE_CENTER + p.gaze_y
    c, s = math.cos(p.tilt), math.sin(p.tilt)
    points = []
    for i in range(SEGMENTS + 1):
        th = math.pi * (1 - i / SEGMENTS)
        dx = p.radius * math.cos(th)
        dy = bulge * p.radius * math.sin(th)  # screen y grows downwards
        points.append((cx + dx * c + dy * s, cy - dx * s + dy * c))
    return points


# --- the store ---


def _no_repeats(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """json's object_pairs_hook: a key given twice makes the file corrupt."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("a repeated key")  # never the key itself: it's unchecked
        result[key] = value
    return result


def expressions_path() -> Path:
    return app_data_dir() / "expressions.json"


class ExpressionStore:
    """The saved library. Thread-safe.

    `on_change` callbacks get (old, new) after every save that changed it, in change
    order, outside the store's lock but on the writer's thread and while the notify lock
    is held. One that raises is logged and skipped. The rules for a callback:
    - be quick and never block; never wait on another thread or the event loop (to reach
      the loop, use loop.call_soon_threadsafe and return);
    - it may read the store but never change it: a write from inside a callback raises
      RuntimeError;
    - never take a lock that is also held around calls to the store's writers (update,
      reset, reset_all), or the two can deadlock.
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or expressions_path()
        self._lock = threading.Lock()
        # Taken before _lock and held while the callbacks run, so they keep change order.
        self._notify = threading.Lock()
        self._local = threading.local()  # .notifying: this thread is running the callbacks
        self._library = default_library()
        self._invalid: list[dict[str, Any]] = []
        self.error: str | None = None
        self.on_change: list[Callable[[Library, Library], None]] = []
        self._read()

    def current(self) -> Library:
        with self._lock:
            return self._library

    def view(self) -> dict[str, Any]:
        with self._lock:
            lib, invalid, error = self._library, list(self._invalid), self.error
        return {
            "library": lib.to_json(),
            "error": error,
            "invalid": invalid,
            "ranges": {key: list(r) for key, r in RANGES.items()},
            "builtins": list(BUILTIN_NAMES),
            "limit": MAX_EXPRESSIONS,
            "version": library_version(lib),
            "head_ranges": {key: list(r) for key, r in HEAD_RANGES.items()},
            "head_defaults": {state: DEFAULT_HEAD[state].to_json() for state in HEAD_STATES},
            "head_states": list(HEAD_STATES),
        }

    def update(
        self, raw: Any, expected_version: str | None = None
    ) -> tuple[Library | None, list[str]]:
        """Replaces the whole library, all or nothing. Leaving an expression out deletes
        it (refused for a built-in, or one a state uses). With `expected_version` (from
        view()), raises ExpressionsChanged and saves nothing if the library has changed
        since: checked and saved under the store's lock, so no other change slips in.
        Without `head`, the saved head poses are kept."""
        lib, errors = check_library(raw)
        if lib is None:
            return None, errors
        keep_head = isinstance(raw, Mapping) and "head" not in raw

        def make(old: Library) -> Library:
            if expected_version is not None and library_version(old) != expected_version:
                raise ExpressionsChanged
            return dataclasses.replace(lib, head=old.head) if keep_head else lib

        return self._replace(make), []

    def reset(self, name: str) -> Library:
        """One built-in back to its default (KeyError for any other name)."""
        default = _BUILTIN[name]  # KeyError for an unknown or own expression
        return self._replace(
            lambda old: Library(
                tuple(default if e.name == name else e for e in old.expressions),
                old.states,
                old.head,
            )
        )

    def reset_all(self) -> Library:
        """The whole library back to the built-ins and the default states."""
        return self._replace(lambda _old: default_library())

    # --- internals ---

    def _replace(self, make: Callable[[Library], Library]) -> Library:
        """Makes the new library from the current one and saves it in one critical
        section, so no concurrent change is lost. The callbacks then run outside the
        store's lock but under the notify lock, taken first, so they see the changes in
        the order they were made. A callback can't change the store (RuntimeError)."""
        if getattr(self._local, "notifying", False):
            raise RuntimeError("change the expression store from inside on_change")
        with self._notify:
            with self._lock:
                old = self._library
                lib = make(old)
                write_json_atomic(self.path, lib.to_json())
                self._library = lib
                self._invalid = []
                self.error = None
            if old != lib:
                self._local.notifying = True
                try:
                    for callback in list(self.on_change):
                        try:
                            callback(old, lib)
                        except Exception:
                            log.exception("Expressions: a change listener failed")
                finally:
                    self._local.notifying = False
        return lib

    def _read(self) -> None:
        """Nothing in the file may stop startup: any failure warns and keeps the defaults."""
        try:
            with self.path.open("rb") as f:
                data = f.read(MAX_FILE + 1)
        except FileNotFoundError:
            return
        except OSError as exc:
            self._warn(
                f"{self.path.name} couldn't be read ({type(exc).__name__}); using the defaults"
            )
            return
        if len(data) > MAX_FILE:
            self._warn(
                f"{self.path.name} is too big (over {MAX_FILE // 1024} KB); using the defaults"
            )
            return
        try:
            raw = json.loads(data.decode("utf-8"), object_pairs_hook=_no_repeats)
        except (ValueError, RecursionError) as exc:  # UnicodeDecodeError is a ValueError
            self._warn(
                f"{self.path.name} couldn't be read ({type(exc).__name__}); using the defaults"
            )
            return
        if not isinstance(raw, dict) or not isinstance(raw.get("expressions"), list):
            self._warn(f"{self.path.name} isn't an expression library; using the defaults")
            return
        try:
            library, invalid = self._load(raw)
        except Exception as exc:
            self._warn(
                f"{self.path.name} couldn't be checked ({type(exc).__name__}); using the defaults"
            )
            return
        self._library, self._invalid = library, invalid
        if invalid:
            skipped = "; ".join(p for item in invalid for p in item["errors"])
            log.warning("Expressions: %s: skipped %s", self.path.name, skipped)

    @staticmethod
    def _load(raw: dict[str, Any]) -> tuple[Library, list[dict[str, Any]]]:
        """The file's library, skipping what fails its checks (listed as invalid)."""
        invalid: list[dict[str, Any]] = []
        entries: dict[str, Expression] = {}
        for i, item in enumerate(raw["expressions"], 1):
            e, problems = _check_expression(item, i)
            name = item.get("name") if isinstance(item, dict) else None
            label = name if isinstance(name, str) and _NAME.fullmatch(name) else f"expression {i}"
            if e is not None and e.name in entries:
                e, problems = None, [f"{e.name} name: used twice."]
            elif e is not None and e.name not in _BUILTIN:
                own = sum(1 for n in entries if n not in _BUILTIN)
                if own >= MAX_EXPRESSIONS - len(BUILTINS):
                    e, problems = None, [f"{e.name}: past the limit of {MAX_EXPRESSIONS}."]
            if e is None:
                invalid.append({"name": label, "errors": problems})
                continue
            entries[e.name] = e
        for builtin in BUILTINS:  # a missing or skipped built-in: its default
            entries.setdefault(builtin.name, builtin)
        states, problems = _check_states(raw.get("states"), set(entries))
        for state in STATES:
            states.setdefault(state, DEFAULT_STATES[state])
        if problems:
            invalid.append({"name": "states", "errors": problems})
        head: dict[str, Pose] = {}
        if "head" in raw:  # a file without head gets the defaults, and that's not a problem
            if isinstance(raw["head"], Mapping):
                head, problems = _check_poses(raw["head"], "head")
            else:
                problems = ["head: must be an object."]
            if problems:  # `part` marks it: `head` is also a legal expression name
                invalid.append({"name": "head", "part": "head", "errors": problems})
        for state in HEAD_STATES:  # a missing or bad pose: its default
            head.setdefault(state, DEFAULT_HEAD[state])
        return Library(_ordered(list(entries.values())), states, head), invalid

    def _warn(self, message: str) -> None:
        self.error = message
        log.warning("Expressions: %s", message)
