"""The eye's lid geometry, pinned: firmware/src/eyes.cpp drawLid (after fitInSprite) as
ported to Python (`expressions.lid_points`) and to the page (`dashboard_static/eyes.js`
`CarlEyes.lidPoints`). Both are checked against one fixture, to 0.01 px; the firmware's
own port is checked against the same numbers in its Unity tests.

The fixture, `tests/fixtures/eye_geometry.json`, holds 6 sample looks, each with its 17
points per lid (upper, lower) per eye (left, right). The right eye mirrors the left (only
its tilt negated, as the firmware's eye::rightOf does for eyes.cpp apply()) unless the
look gives `right`, which is used as it is. To make it again after a deliberate change to
the maths (inside `server/`):

    uv run python -c "import json, sys; sys.path.insert(0, 'tests'); \
        import test_eye_geometry as t; print(json.dumps(t.make_fixture(), indent=1))" \
        > tests/fixtures/eye_geometry.json

The page's side runs only when Node is on PATH (it never becomes a dependency): a small
script loads eyes.js with a stub `window` and `document` (no DOM) and prints its points.
"""

import dataclasses
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from desk_buddy.dashboard import STATIC_DIR
from desk_buddy.expressions import Params, check_look, lid_points

FIXTURE = Path(__file__).parent / "fixtures" / "eye_geometry.json"
EYES_JS = STATIC_DIR / "eyes.js"
TOLERANCE = 0.01


def _shape(left, right=None):
    return {"kind": "shape", "color": "#2ee6e6", "ms": 250, "blinks": True,
            "left": {**Params().to_json(), **left},
            "right": None if right is None else {**Params().to_json(), **right}}  # fmt: skip


SAMPLES = {
    "default": _shape({}),
    "happy": _shape({"upper": -0.6, "lower": -0.6, "gaze_y": 20}),
    "sad": _shape({"upper": -0.55, "lower": 0.55, "tilt": 0.35, "gaze_y": 12}),
    "crescent": _shape(
        {"radius": 62, "gaze_x": -28, "fill": 1, "cut": 0.85, "cut_x": 0.45, "cut_y": -0.1}
    ),
    # Off to one side and tilted, far enough that fitInSprite pulls the gaze back.
    "mirrored": _shape(
        {"upper": -0.4, "lower": 0.7, "tilt": 0.3, "gaze_x": 40, "gaze_y": -50, "cut_x": 0.2}
    ),
    "right_differs": _shape(
        {"upper": -0.6, "lower": -0.6, "gaze_y": 20},
        {"upper": 0.08, "lower": 0.08, "tilt": 0.2, "gaze_x": 10},
    ),
}


def side_params(look, side):
    """The params one eye draws: the left's, the right's as given, or the left mirrored."""
    checked, errors = check_look(look)
    assert checked is not None, errors
    if side == 0:
        return checked.left
    if checked.right is not None:
        return checked.right
    return dataclasses.replace(checked.left, tilt=-checked.left.tilt)  # draw(): tilt only


def points_for(look):
    result = {}
    for side, eye in enumerate(("left", "right")):
        p = side_params(look, side)
        result[eye] = {
            lid: [[round(x, 4), round(y, 4)] for x, y in lid_points(p, getattr(p, lid))]
            for lid in ("upper", "lower")
        }
    return result


def make_fixture():
    return {"cases": [{"name": n, "look": look, "points": points_for(look)}
                      for n, look in SAMPLES.items()]}  # fmt: skip


def load_fixture():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def assert_close(got, want, where):
    for eye in ("left", "right"):
        for lid in ("upper", "lower"):
            g, w = got[eye][lid], want[eye][lid]
            assert len(g) == len(w) == 17, f"{where} {eye} {lid}"
            for i, (a, b) in enumerate(zip(g, w, strict=True)):
                assert abs(a[0] - b[0]) <= TOLERANCE and abs(a[1] - b[1]) <= TOLERANCE, (
                    f"{where} {eye} {lid} point {i}: {a} != {b}"
                )


def test_the_fixture_has_the_six_samples():
    cases = load_fixture()["cases"]
    assert [c["name"] for c in cases] == list(SAMPLES)
    for case in cases:
        assert case["look"] == SAMPLES[case["name"]]


def test_python_matches_the_fixture():
    for case in load_fixture()["cases"]:
        assert_close(points_for(case["look"]), case["points"], case["name"])


def test_the_samples_cover_mirroring_clamping_and_a_right_eye():
    by_name = {c["name"]: c["points"] for c in load_fixture()["cases"]}
    # Mirrored: only the tilt turns, so the right eye's points are the left's reflected
    # about the eye's own centre line (the gaze is the same for both eyes).
    left, right = by_name["mirrored"]["left"]["upper"], by_name["mirrored"]["right"]["upper"]
    cx = (left[0][0] + left[-1][0]) / 2  # the corners sit either side of the centre
    for (lx, ly), (rx, ry) in zip(left, reversed(right), strict=True):
        assert abs((2 * cx - lx) - rx) < TOLERANCE and abs(ly - ry) < TOLERANCE
    assert abs(cx - 122) < TOLERANCE  # gaze_x 40, pulled back to 22 by fitInSprite
    # No tilt: both eyes are the same (the crescent's gaze_x isn't negated).
    assert by_name["crescent"]["left"] == by_name["crescent"]["right"]
    # fitInSprite pulled the gaze in: radius 70, stroke 14, so |gaze_x| <= 22.
    assert max(x for x, _ in left) <= 100 + 22 + 70 + TOLERANCE
    # The right eye that differs isn't the mirror of the left.
    differs = by_name["right_differs"]
    assert differs["left"]["upper"] != differs["right"]["upper"]


NODE_SCRIPT = r"""
const fs = require("fs");
const vm = require("vm");
const [eyesPath, fixturePath] = process.argv.slice(2);
const window = {};
const document = { hidden: false, addEventListener() {}, removeEventListener() {} };
vm.runInNewContext(fs.readFileSync(eyesPath, "utf8"), { window, document, Math, Number,
  Object, Array, JSON, console }, { filename: "eyes.js" });
const E = window.CarlEyes;
for (const key of ["drawLook", "lidPoints", "Animator"]) {
  if (typeof E[key] !== "function") throw new Error("CarlEyes." + key + " is missing");
}
const cases = JSON.parse(fs.readFileSync(fixturePath, "utf8")).cases;
const out = {};
for (const c of cases) {
  out[c.name] = {};
  [["left", 0], ["right", 1]].forEach(([eye, side]) => {
    const p = E.sideParams(c.look, side);
    out[c.name][eye] = { upper: E.lidPoints(p, p.upper), lower: E.lidPoints(p, p.lower) };
  });
}
process.stdout.write(JSON.stringify(out));
"""


def test_the_page_matches_the_fixture(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node isn't on PATH, so eyes.js's lidPoints wasn't checked (optional)")
    script = tmp_path / "check_eyes.js"
    script.write_text(NODE_SCRIPT, encoding="utf-8")
    done = subprocess.run(
        [node, str(script), str(EYES_JS), str(FIXTURE)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    got = json.loads(done.stdout)
    for case in load_fixture()["cases"]:
        assert_close(got[case["name"]], case["points"], f"eyes.js {case['name']}")
