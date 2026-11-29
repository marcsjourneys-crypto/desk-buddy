"""The page's behaviour, run in node (skipped when node isn't on PATH, like the geometry
check): the Animator's snap paths (eyes.js) and the Eyes tab's pure parts (eyes_tab.js):
the preview queue with a fake api and clock, the merge of a fresh library and the error
routing. The cases are in fixtures/eyes_tab_behaviour.js."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from desk_buddy.dashboard import STATIC_DIR

SCRIPT = Path(__file__).parent / "fixtures" / "eyes_tab_behaviour.js"
CASES = re.findall(r"^cases\.(\w+) = ", SCRIPT.read_text(encoding="utf-8"), re.MULTILINE)


def test_the_cases_are_found():
    assert len(CASES) >= 12
    for needed in (
        "first_set_snaps_a_shape",
        "first_set_snaps_an_animation",
        "a_later_set_blends_but_a_snap_on_a_steady_shape_jumps",
        "a_snap_retunes_the_same_animation_in_place",
        "a_snap_that_changes_kind_takes_the_normal_way",
        "a_stop_goes_after_the_preview_on_its_way",
        "a_preview_queued_before_a_stop_is_never_sent",
        "a_pose_preview_posts_its_own_path_and_key",
        "a_pose_stop_goes_to_its_own_path",
        "the_default_preview_still_posts_a_look",
        "merge_head_takes_the_saved_poses_when_not_edited",
        "merge_head_keeps_edits_and_moves_revert_to_the_new_save",
    ):
        assert needed in CASES


@pytest.mark.parametrize("case", CASES)
def test_in_node(case):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node isn't on PATH, so the page's behaviour wasn't run (optional)")
    done = subprocess.run(
        [node, str(SCRIPT), str(STATIC_DIR / "eyes.js"), str(STATIC_DIR / "eyes_tab.js"), case],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert done.returncode == 0 and done.stdout == "ok", done.stderr
