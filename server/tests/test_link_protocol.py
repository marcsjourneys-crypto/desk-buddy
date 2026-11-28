import json

import pytest

from desk_buddy import expressions
from desk_buddy.expressions import PARAM_FIELDS
from desk_buddy.link import protocol
from desk_buddy.link.protocol import ProtocolError, parse


def test_hello():
    msg = parse('{"type": "hello", "token": "t", "fw_version": "0.1"}')
    assert msg.type == "hello"
    assert msg.data == {"token": "t", "fw_version": "0.1", "looks": 0}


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
