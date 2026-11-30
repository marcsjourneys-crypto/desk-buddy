"""The chest's limits match on both sides: timers.CHEST_LIMITS here and chest::kLimits in
the firmware's chest_view.h (the robot refuses a chest message outside them)."""

import re
from pathlib import Path

import pytest

HEADER = Path(__file__).parents[2] / "firmware" / "include" / "chest_view.h"
_LINE = re.compile(r"constexpr Limits kLimits = \{([^}]*)\};")


def test_firmware_chest_limits_match_the_server():
    if not HEADER.is_file():
        pytest.skip("no firmware checkout next to the server")
    # timers.py comes with the server's timers task; until then there's nothing to compare.
    timers = pytest.importorskip("desk_buddy.timers")
    line = _LINE.search(HEADER.read_text(encoding="utf-8"))
    assert line, "chest_view.h has no one-line kLimits"
    numbers = [int(v) for v in re.findall(r"\d+", line.group(1))]
    limits = timers.CHEST_LIMITS
    assert list(limits) == ["max_left", "label", "rounds"]
    assert numbers == [limits["max_left"], limits["label"], *limits["rounds"]]
