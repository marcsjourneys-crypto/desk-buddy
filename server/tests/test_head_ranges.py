"""The head's ranges match on both sides: expressions.HEAD_RANGES here and head::kRanges in
the firmware's head_pose.h (the pan limit keeps the neck safe)."""

import re
from pathlib import Path

import pytest

from desk_buddy.expressions import HEAD_RANGES

HEADER = Path(__file__).parents[2] / "firmware" / "include" / "head_pose.h"
_LINE = re.compile(r"constexpr Ranges kRanges = \{(.*)\};")
_PAIR = re.compile(r"\{\s*(-?[\d.]+)f?\s*,\s*(-?[\d.]+)f?\s*\}")


def test_firmware_head_ranges_match_the_server():
    if not HEADER.is_file():
        pytest.skip("no firmware checkout next to the server")
    line = _LINE.search(HEADER.read_text(encoding="utf-8"))
    assert line, "head_pose.h has no one-line kRanges"
    pairs = [(float(lo), float(hi)) for lo, hi in _PAIR.findall(line.group(1))]
    expected = [tuple(float(v) for v in HEAD_RANGES[key]) for key in ("pan", "tilt", "speed")]
    assert pairs == expected
    assert list(HEAD_RANGES) == ["pan", "tilt", "speed"]
