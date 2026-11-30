import json

import pytest

from desk_buddy import expressions
from desk_buddy.expressions import PARAM_FIELDS
from desk_buddy.link import protocol
from desk_buddy.link.protocol import ProtocolError, parse
from desk_buddy.timers import ChestState


def test_hello():
    msg = parse('{"type": "hello", "token": "t", "fw_version": "0.1"}')
    assert msg.type == "hello"
    assert msg.data == {"token": "t", "fw_version": "0.1", "looks": 0, "poses": 0, "chest": 0}


def test_hello_fw_version_is_optional():
    assert parse('{"type": "hello", "token": "t"}').data["fw_version"] == ""


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        "[1, 2]",
        '{"no": "type"}',
        '{"type": 5}',
        '{"type": "dance"}',
        '{"type": "hello"}',
        '{"type": "hello", "token": 5}',
        '{"type": "hello", "token": ""}',
        '{"type": "hello", "token": "t", "fw_version": 1}',
        '{"type": "button", "action": "sideways"}',
        '{"type": "button"}',
        '{"type": "stats", "data": 5}',
        '{"type": "wake"}',
        '{"type": "wake", "score": "0.9"}',
        '{"type": "wake", "score": true}',
        '{"type": "wake", "score": null}',
        '{"type": "wake", "score": -0.01}',
        '{"type": "wake", "score": 1.01}',
        '{"type": "wake", "score": NaN}',
        '{"type": "wake", "score": Infinity}',
        '{"type": "wake", "score": 1%s}' % ("0" * 400),
    ],
)
def test_bad_messages_raise(text):
    with pytest.raises(ProtocolError):
        parse(text)


def test_deeply_nested_json_raises_protocol_error():
    with pytest.raises(ProtocolError):
        parse("[" * 100_000 + "]" * 100_000)


def test_long_token_is_rejected():
    with pytest.raises(ProtocolError):
        parse('{"type": "hello", "token": "%s"}' % ("x" * 300))


@pytest.mark.parametrize("action", ["down", "up"])
def test_button(action):
    assert parse(f'{{"type": "button", "action": "{action}"}}').data["action"] == action


@pytest.mark.parametrize("kind", ["touch", "stats"])
def test_simple_messages(kind):
    assert parse(f'{{"type": "{kind}"}}').type == kind


def test_stats_keeps_its_data():
    assert parse('{"type": "stats", "data": {"rssi": -60}}').data == {"data": {"rssi": -60}}


def test_error_text_never_contains_the_token():
    with pytest.raises(ProtocolError) as info:
        parse('{"type": "hello", "token": "%s"}' % ("s3cret" * 60))
    assert "s3cret" not in str(info.value)


def test_token_that_is_not_valid_utf8_is_rejected():
    # json.loads accepts a lone surrogate; it can't be encoded for compare_digest.
    with pytest.raises(ProtocolError):
        parse('{"type": "hello", "token": "\\ud800abc"}')


def test_fw_version_that_is_not_valid_utf8_is_sanitized():
    msg = parse('{"type": "hello", "token": "t", "fw_version": "\\ud8001.0"}')
    assert msg.data["fw_version"] == "?1.0"
    msg.data["fw_version"].encode()  # safe to log and encode


def test_hello_repr_masks_the_token():
    msg = parse('{"type": "hello", "token": "s3cret-s3cret-s3cret", "fw_version": "0.1"}')
    text = repr(msg)
    assert "s3cret" not in text
    assert "***" in text and "0.1" in text
    assert msg.data["token"] == "s3cret-s3cret-s3cret"  # masked in repr only


def test_other_message_repr_is_plain():
    assert "down" in repr(parse('{"type": "button", "action": "down"}'))


def test_server_messages():
    assert protocol.welcome() == {"type": "welcome"}
    assert protocol.state("idle") == {"type": "state", "name": "idle"}
    assert protocol.emotion("happy") == {"type": "emotion", "name": "happy"}
    assert protocol.audio_start() == {"type": "audio_start", "rate": 16000}
    assert protocol.audio_end() == {"type": "audio_end"}
    assert protocol.audio_stop() == {"type": "audio_stop"}


@pytest.mark.parametrize(("text", "score"), [("0.99", 0.99), ("0", 0.0), ("1", 1.0)])
def test_wake_keeps_its_score_as_a_float(text, score):
    msg = parse(f'{{"type": "wake", "score": {text}}}')
    assert msg.type == "wake"
    assert msg.data == {"score": score}
    assert isinstance(msg.data["score"], float)


@pytest.mark.parametrize(("enabled", "threshold"), [(True, 0.97), (False, 0.5), (True, 0.99)])
def test_wake_config(enabled, threshold):
    assert protocol.wake_config(enabled, threshold) == {
        "type": "wake_config",
        "enabled": enabled,
        "threshold": threshold,
    }


@pytest.mark.parametrize(
    ("enabled", "threshold"),
    [
        (1, 0.9),
        ("on", 0.9),
        (True, 0.49),
        (True, 1),
        (True, float("nan")),
        (True, "0.9"),
        (True, True),
    ],
)
def test_wake_config_refuses_bad_values(enabled, threshold):
    with pytest.raises(ValueError):
        protocol.wake_config(enabled, threshold)


# --- looks (M9) ---


def test_hello_without_looks_means_0():
    assert parse('{"type": "hello", "token": "t"}').data["looks"] == 0


@pytest.mark.parametrize(
    ("value", "looks"),
    [
        ("1", 1),
        ("2", 1),
        ("1" + "0" * 400, 1),  # a huge int still just means 1
        ("0", 0),
        ("-1", 0),
        ('"1"', 0),  # a string
        ("true", 0),  # a bool is an int in Python, but not here
        ("false", 0),
        ("1.0", 0),  # a float isn't an int
        ("null", 0),
        ("[1]", 0),
    ],
)
def test_hello_looks(value, looks):
    msg = parse('{"type": "hello", "token": "t", "looks": ' + value + "}")
    assert msg.data["looks"] == looks
    assert type(msg.data["looks"]) is int


def test_a_hello_with_an_enormous_looks_number_is_refused():
    # Past Python's 4300-digit limit json raises ValueError, which must be a ProtocolError.
    with pytest.raises(ProtocolError):
        parse('{"type": "hello", "token": "t", "looks": 1' + "0" * 5000 + "}")


def shape_json(**over):
    look = {
        "kind": "shape",
        "color": "#2EE6E6",
        "ms": 300,
        "blinks": True,
        "left": {name: 0 for name in PARAM_FIELDS} | {"radius": 70, "thickness": 14},
        "right": None,
    }
    return look | over


def test_look_from_a_dict_is_checked_and_normalised():
    msg = protocol.look(shape_json())
    assert msg["type"] == "look"
    assert msg["kind"] == "shape"
    assert msg["color"] == "#2ee6e6"  # lowercased by check_look
    assert msg["left"]["radius"] == 70 and msg["right"] is None
    assert set(msg) == {"type", "kind", "color", "ms", "blinks", "left", "right"}


def test_look_and_sleep_look_from_a_look_object():
    look = expressions.BUILTINS[1].look  # happy
    assert protocol.look(look) == {"type": "look", **look.to_json()}
    asleep = expressions.default_library().look("asleep")
    assert protocol.sleep_look(asleep) == {"type": "sleep_look", **asleep.to_json()}


def test_an_animation_look():
    look = {"kind": "thinking", "color": "#ff0000", "anim": {"size": 1, "speed": 2, "detail": 0.5}}
    assert protocol.look(look) == {"type": "look", **look}


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "shape",
        {},
        {"kind": "wobble", "color": "#2ee6e6"},
        shape_json(ms=2001),
        shape_json(color="cyan"),
        shape_json(blinks=1),
        shape_json(extra=1),
        shape_json(left={name: 0 for name in PARAM_FIELDS} | {"radius": 91, "thickness": 14}),
        shape_json(anim={"size": 1, "speed": 1, "detail": 1}),
        {"kind": "thinking", "color": "#2ee6e6"},  # no anim
        {"kind": "thinking", "color": "#2ee6e6", "anim": {"size": 1, "speed": 1, "detail": 9}},
    ],
)
@pytest.mark.parametrize("builder", [protocol.look, protocol.sleep_look])
def test_look_builders_refuse_bad_looks(builder, bad):
    with pytest.raises(ValueError):
        builder(bad)


def test_the_largest_look_fits_in_1_kb():
    """Both eyes, every value at an extreme with 4 decimals: the longest numbers JSON can
    carry after check_look's rounding (the robot's JsonDocument reads up to 1 KB)."""
    eye = {}
    for name in PARAM_FIELDS:
        lo, _hi = expressions.RANGES[name]
        # The most characters: the negative end (or 0.9999 when it can't be negative),
        # with 4 decimals and the most integer digits.
        eye[name] = lo + 0.0001 if lo < 0 else expressions.RANGES[name][1] - 0.0001
    look = shape_json(color="#ABCDEF", ms=2000, blinks=False, left=eye, right=dict(eye))
    for builder in (protocol.look, protocol.sleep_look):
        msg = builder(look)
        assert msg["right"] is not None
        encoded = json.dumps(msg).encode()
        assert len(encoded) < 1024, len(encoded)


# --- poses (head poses) ---


def test_hello_without_poses_means_0():
    assert parse('{"type": "hello", "token": "t"}').data["poses"] == 0


@pytest.mark.parametrize(
    ("value", "poses"),
    [
        ("1", 1),
        ("2", 1),
        ("1" + "0" * 400, 1),
        ("0", 0),
        ("-1", 0),
        ('"1"', 0),
        ("true", 0),
        ("false", 0),
        ("1.0", 0),
        ("null", 0),
        ("[1]", 0),
    ],
)
def test_hello_poses(value, poses):
    msg = parse('{"type": "hello", "token": "t", "poses": ' + value + "}")
    assert msg.data["poses"] == poses
    assert type(msg.data["poses"]) is int


@pytest.mark.parametrize(("looks", "poses"), [(0, 0), (0, 1), (1, 0), (1, 1)])
def test_hello_looks_and_poses_are_independent(looks, poses):
    text = json.dumps({"type": "hello", "token": "t", "looks": looks, "poses": poses})
    msg = parse(text)
    assert (msg.data["looks"], msg.data["poses"]) == (looks, poses)


def test_pose_and_sleep_pose_from_a_dict():
    pose = {"pan": 10, "tilt": 8, "speed": 90}
    assert protocol.pose(pose) == {"type": "pose", "pan": 10, "tilt": 8, "speed": 90}
    assert protocol.sleep_pose(pose) == {"type": "sleep_pose", "pan": 10, "tilt": 8, "speed": 90}


def test_pose_and_sleep_pose_from_a_pose_object():
    thinking = expressions.DEFAULT_HEAD["thinking"]
    assert protocol.pose(thinking) == {"type": "pose", **thinking.to_json()}
    asleep = expressions.DEFAULT_HEAD["asleep"]
    assert protocol.sleep_pose(asleep) == {"type": "sleep_pose", "pan": 0, "tilt": -15, "speed": 90}


def test_a_pose_is_rounded_by_check_pose():
    msg = protocol.pose({"pan": 1.234567, "tilt": -2.5, "speed": 20})
    assert msg == {"type": "pose", "pan": 1.2346, "tilt": -2.5, "speed": 20}


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "pose",
        {},
        {"pan": 0, "tilt": 0},  # a missing key
        {"pan": 61, "tilt": 0, "speed": 90},
        {"pan": 0, "tilt": -21, "speed": 90},
        {"pan": 0, "tilt": 0, "speed": 19},
        {"pan": 0, "tilt": 0, "speed": 181},
        {"pan": True, "tilt": 0, "speed": 90},  # a bool
        {"pan": "0", "tilt": 0, "speed": 90},
        {"pan": float("nan"), "tilt": 0, "speed": 90},
        {"pan": 0, "tilt": 0, "speed": 90, "roll": 0},  # an unknown key
    ],
)
@pytest.mark.parametrize("builder", [protocol.pose, protocol.sleep_pose])
def test_pose_builders_refuse_bad_poses(builder, bad):
    with pytest.raises(ValueError):
        builder(bad)


# --- chest (the timers on the chest display) ---


def test_hello_without_chest_means_0():
    assert parse('{"type": "hello", "token": "t"}').data["chest"] == 0


@pytest.mark.parametrize(
    ("value", "chest"),
    [
        ("1", 1),
        ("2", 1),
        ("0", 0),
        ("-1", 0),
        ('"1"', 0),
        ("true", 0),
        ("1.0", 0),
        ("null", 0),
    ],
)
def test_hello_chest(value, chest):
    msg = parse('{"type": "hello", "token": "t", "chest": ' + value + "}")
    assert msg.data["chest"] == chest
    assert type(msg.data["chest"]) is int


@pytest.mark.parametrize(
    ("looks", "poses", "chest"),
    [(0, 0, 1), (1, 1, 0), (1, 0, 1), (0, 1, 1), (1, 1, 1), (0, 0, 0)],
)
def test_hello_chest_is_independent_of_looks_and_poses(looks, poses, chest):
    text = json.dumps(
        {"type": "hello", "token": "t", "looks": looks, "poses": poses, "chest": chest}
    )
    msg = parse(text)
    assert (msg.data["looks"], msg.data["poses"], msg.data["chest"]) == (looks, poses, chest)


GOOD_TIMER = {"left": 899, "length": 900, "label": "pasta"}
GOOD_POMO = {"left": 1499, "phase": "work", "round": 2, "rounds": 4, "paused": False}


def test_chest_round_trips():
    body = {"timer": GOOD_TIMER, "pomodoro": GOOD_POMO, "flash": "timer"}
    msg = protocol.chest(body)
    assert msg == {"type": "chest", **body}
    assert json.loads(json.dumps(msg)) == msg


def test_chest_from_a_chest_state():
    state = ChestState(timer=(5, 60, ""), pomodoro=(0, "long", 4, 4, True), flash="pomodoro")
    assert protocol.chest(state) == {"type": "chest", **state.to_json()}


@pytest.mark.parametrize(
    "body",
    [
        {"timer": None, "pomodoro": None, "flash": None},
        {"timer": GOOD_TIMER, "pomodoro": None, "flash": None},
        {"timer": None, "pomodoro": GOOD_POMO, "flash": "pomodoro"},
        {},  # every part missing is off
    ],
)
def test_chest_parts_may_be_none(body):
    msg = protocol.chest(body)
    assert msg["type"] == "chest"
    for part in ("timer", "pomodoro", "flash"):
        assert msg[part] == body.get(part)


def test_chest_edges_are_fine():
    timer = {"left": 0, "length": 86400, "label": "a" * 20}
    pomo = {"left": 86400, "phase": "short", "round": 8, "rounds": 8, "paused": True}
    assert protocol.chest({"timer": timer, "pomodoro": pomo, "flash": None})["timer"] == timer
    one = {"left": 1, "length": 1, "label": "Tea 2"}
    assert protocol.chest({"timer": one})["timer"] == one


def _timer(**changes):
    return {"timer": {**GOOD_TIMER, **changes}}


def _pomo(**changes):
    return {"pomodoro": {**GOOD_POMO, **changes}}


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "chest",
        {"timer": None, "extra": 1},  # an unknown key
        {"timer": "pasta"},
        {"timer": [899, 900, "pasta"]},
        _timer(left=-1),
        _timer(left=86401, length=86400),
        _timer(length=0, left=0),
        _timer(length=86401),
        _timer(left=901),  # left > length
        _timer(left=True),  # a bool for an int
        _timer(length=True, left=1),
        _timer(left=899.0),
        _timer(left="899"),
        _timer(label="a" * 21),
        _timer(label="<b>"),
        _timer(label="café"),
        _timer(label="tea\n"),
        _timer(label=None),
        _timer(label=5),
        {"timer": {"left": 1, "length": 2}},  # a missing key
        {"timer": {**GOOD_TIMER, "colour": "red"}},  # an unknown key
        {"pomodoro": "work"},
        _pomo(left=-1),
        _pomo(left=86401),
        _pomo(left=False),
        _pomo(phase="lunch"),
        _pomo(phase=None),
        _pomo(round=0),
        _pomo(round=5),  # round > rounds
        _pomo(rounds=1, round=1),
        _pomo(rounds=9, round=1),
        _pomo(round=True),
        _pomo(rounds=4.0),
        _pomo(paused=0),
        _pomo(paused="false"),
        _pomo(paused=None),
        {"pomodoro": {k: v for k, v in GOOD_POMO.items() if k != "paused"}},
        {"pomodoro": {**GOOD_POMO, "length": 1500}},
        {"flash": "alarm"},
        {"flash": True},
        {"flash": ""},
    ],
)
def test_chest_refuses_bad_bodies(bad):
    with pytest.raises(ValueError, match="^chest: "):
        protocol.chest(bad)
