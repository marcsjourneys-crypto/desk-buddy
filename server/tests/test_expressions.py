"""The expression library (M9): the look checks, the library checks, the store (atomic
save, a corrupt file, skipped entries, reset), resolve(), and the built-ins pinned to the
firmware's numbers."""

import json
import logging
import math

import pytest

from desk_buddy import expressions as ex
from desk_buddy.expressions import (
    BUILTIN_NAMES,
    BUILTINS,
    CYAN,
    DEFAULT_HEAD,
    DEFAULT_STATES,
    DETAIL_DEFAULTS,
    HEAD_RANGES,
    HEAD_STATES,
    MAX_EXPRESSIONS,
    RANGES,
    ExpressionsChanged,
    ExpressionStore,
    Library,
    Params,
    Pose,
    check_head,
    check_library,
    check_look,
    check_pose,
    default_library,
    expressions_path,
    hints,
    library_version,
    lid_points,
    resolve,
    resolve_pose,
    usable_names,
)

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
ANIM_KINDS = ("thinking", "surprised", "excited")


def params(**changes):
    p = {
        "upper": -1,
        "lower": 1,
        "radius": 70,
        "thickness": 14,
        "gaze_x": 0,
        "gaze_y": 0,
        "tilt": 0,
        "fill": 0,
        "cut": 0,
        "cut_x": 0,
        "cut_y": 0,
    }
    p.update(changes)
    return p


def shape(**changes):
    look = {"kind": "shape", "color": "#2ee6e6", "ms": 300, "blinks": True, "left": params()}
    look.update(changes)
    return look


def anim(kind="thinking", **changes):
    a = {"size": 1, "speed": 1, "detail": DETAIL_DEFAULTS[kind]}
    a.update(changes)
    return {"kind": kind, "color": "#2ee6e6", "anim": a}


def library_json(*extra, states=None):
    lib = default_library().to_json()
    lib["expressions"].extend(extra)
    if states:
        lib["states"].update(states)
    return lib


def entry(name, look=None, hint="a hint", usable=True):
    return {"name": name, "hint": hint, "usable": usable, "look": look or shape()}


def ok(raw):
    look, errors = check_look(raw)
    assert errors == [], errors
    assert look is not None
    return look


def refused(raw):
    look, errors = check_look(raw)
    assert look is None
    assert errors
    return errors


# --- the look ---


def test_a_shape_serialises_to_the_plan_shape():
    assert ok(shape()).to_json() == {
        "kind": "shape",
        "color": "#2ee6e6",
        "ms": 300,
        "blinks": True,
        "left": params(),
        "right": None,
    }


def test_an_animation_serialises_to_the_plan_shape():
    assert ok(anim("surprised")).to_json() == {
        "kind": "surprised",
        "color": "#2ee6e6",
        "anim": {"size": 1, "speed": 1, "detail": 14},
    }


def test_the_round_trip_is_stable():
    for raw in (shape(right=params(tilt=0.3)), anim("excited", size=0.75)):
        once = ok(raw).to_json()
        assert ok(once).to_json() == once


@pytest.mark.parametrize("field", PARAM_FIELDS)
def test_every_param_range_edge(field):
    lo, hi = RANGES[field]
    span = hi - lo
    for side in ("left", "right"):
        for value in (lo, hi):
            ok(shape(**{side: params(**{field: value})}))
        for value in (lo - span * 0.01, hi + span * 0.01):
            errors = refused(shape(**{side: params(**{field: value})}))
            assert errors == [f"look {side} {field}: must be from {lo:g} to {hi:g}."]


def test_ms_range_and_integer():
    assert RANGES["ms"] == (0, 2000)
    ok(shape(ms=0))
    ok(shape(ms=2000))
    assert ok(shape(ms=300.0)).ms == 300
    for value in (-1, 2001, 1.5):
        refused(shape(ms=value))


@pytest.mark.parametrize("key", ["size", "speed"])
def test_anim_size_and_speed_edges(key):
    lo, hi = RANGES[f"anim.{key}"]
    for kind in ANIM_KINDS:
        ok(anim(kind, **{key: lo}))
        ok(anim(kind, **{key: hi}))
        refused(anim(kind, **{key: lo - 0.01}))
        refused(anim(kind, **{key: hi + 0.01}))


@pytest.mark.parametrize("kind", ANIM_KINDS)
def test_anim_detail_edges_per_kind(kind):
    lo, hi = RANGES[f"detail.{kind}"]
    ok(anim(kind, detail=lo))
    ok(anim(kind, detail=hi))
    for value in (lo - 0.01, hi + 0.01):
        assert refused(anim(kind, detail=value)) == [
            f"look anim detail: must be from {lo:g} to {hi:g}."
        ]


def test_the_ranges_match_the_plan():
    assert RANGES == {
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
        "detail.thinking": (0.2, 1.2),
        "detail.surprised": (4, 30),
        "detail.excited": (1.2, 3.5),
    }
    assert DETAIL_DEFAULTS == {"thinking": 0.55, "surprised": 14, "excited": 2.2}


@pytest.mark.parametrize("bad", [True, False, math.nan, math.inf, -math.inf, "1", None, [1]])
def test_numbers_must_be_real_numbers(bad):
    assert refused(shape(left=params(radius=bad))) == ["look left radius: must be a number."]
    refused(shape(ms=bad))
    refused(anim(size=bad))
    refused(anim(detail=bad))


@pytest.mark.parametrize(
    "huge", [10**400, -(10**400), 2**53 + 1], ids=["10**400", "-10**400", "2**53+1"]
)
def test_a_huge_int_is_refused_not_raised(huge):
    assert refused(shape(left=params(radius=huge))) == ["look left radius: must be a number."]
    assert refused(shape(ms=huge)) == ["look ms: must be a number."]


def test_blinks_must_be_a_real_bool():
    for bad in (1, 0, "true", None):
        assert refused(shape(blinks=bad)) == ["look blinks: must be true or false."]


def test_colours():
    assert ok(shape(color="#2EE6E6")).color == "#2ee6e6"
    assert ok({**anim(), "color": "#A0b1C2"}).color == "#a0b1c2"
    for bad in ("2ee6e6", "#2ee6e", "#2ee6e6f", "#gggggg", "cyan", "", 0x2EE6E6, None):
        assert refused(shape(color=bad)) == ["look color: must be a colour like #2ee6e6."]


def test_unknown_keys_are_refused_at_every_level():
    assert "look speed: unknown key." in refused({**shape(), "speed": 1})
    assert refused(shape(left={**params(), "glow": 1})) == ["look left glow: unknown key."]
    assert refused(anim(wobble=1)) == ["look anim wobble: unknown key."]
    assert refused("shape") == ["look: must be an object."]


def test_an_unsafe_unknown_key_is_never_shown():
    for key in ("<b>evil</b>", "Glow", "x" * 21, "a\nb"):
        assert refused({**shape(), key: 1}) == ["look: an unknown key."]
        assert refused({**anim(), key: 1}) == ["look: an unknown key."]


def test_missing_keys_are_refused():
    raw = shape()
    del raw["ms"]
    assert refused(raw) == ["look ms: missing."]
    left = params()
    del left["cut_y"]
    assert refused(shape(left=left)) == ["look left cut_y: missing."]
    a = anim()
    del a["anim"]["speed"]
    assert refused(a) == ["look anim speed: missing."]


def test_unknown_kind():
    assert refused(shape(kind="sparkle")) == [
        "look kind: must be shape, thinking, surprised or excited."
    ]


def test_right_is_optional_and_only_on_a_shape():
    raw = shape()
    assert ok(raw).right is None  # left out
    assert ok(shape(right=None)).right is None
    right = ok(shape(right=params(tilt=-0.2))).right
    assert right == Params(tilt=-0.2)
    assert "look right: only a shape can have a right eye." in refused(
        {**anim(), "right": params()}
    )


def test_anim_is_required_on_an_animation_and_refused_on_a_shape():
    a = anim()
    del a["anim"]
    assert refused(a) == ["look anim: missing."]
    assert "look anim: only an animation has these." in refused(
        {**shape(), "anim": {"size": 1, "speed": 1, "detail": 1}}
    )
    # an animation has no lids, blend time or blinks
    assert "look left: only a shape has these." in refused({**anim(), "left": params()})
    assert "look ms: only a shape has these." in refused({**anim(), "ms": 300})


def test_numbers_are_rounded_so_the_wire_message_stays_small():
    look = ok(shape(left=params(tilt=0.123456789)))
    assert look.left.tilt == 0.1235


def test_the_largest_look_is_under_1kb_on_the_wire():
    long = {k: RANGES[k][0] + 0.12345 for k in PARAM_FIELDS}
    look = ok(shape(color="#abcdef", ms=1999, left=long, right=long))
    msg = json.dumps({"type": "sleep_look", **look.to_json()})
    assert len(msg.encode()) < 1024


# --- the built-ins, pinned to the firmware (eye_model.h presets, eyes.cpp show()) ---

FIRMWARE = {
    # name: (usable, kind, ms, blinks, params or anim)
    "neutral": (True, "shape", 250, True, {}),  # show("idle"), presets::idle()
    "happy": (True, "shape", 250, True, {"upper": -0.6, "lower": -0.6, "gaze_y": 20}),
    "sad": (
        True,
        "shape",
        500,
        True,
        {"upper": -0.55, "lower": 0.55, "tilt": 0.35, "gaze_y": 12},
    ),
    "surprised": (True, "surprised", None, None, {"size": 1, "speed": 1, "detail": 14}),
    "sleepy": (True, "shape", 600, False, {"upper": 0.35, "lower": 0.35}),
    "thinking": (  # show("skeptical")
        True,
        "shape",
        400,
        True,
        {"upper": -0.15, "lower": 0.85, "gaze_y": -10},
    ),
    "curious": (  # show("up"), presets::lookUp() = crescent(0, -28, 0, -0.45)
        True,
        "shape",
        300,
        False,
        {"radius": 62, "gaze_y": -28, "fill": 1, "cut": 0.85, "cut_x": 0, "cut_y": -0.45},
    ),
    "listening": (False, "shape", 150, True, {"radius": 84, "thickness": 12}),
    "pondering": (False, "thinking", None, None, {"size": 1, "speed": 1, "detail": 0.55}),
    "asleep": (False, "shape", 600, False, {"upper": 0.35, "lower": 0.35}),
}


def test_the_built_ins_match_the_firmware():
    assert BUILTIN_NAMES == tuple(FIRMWARE)
    assert [e.name for e in BUILTINS] == list(FIRMWARE)
    for e in BUILTINS:
        usable, kind, ms, blinks, numbers = FIRMWARE[e.name]
        expected = {"kind": kind, "color": CYAN}
        if kind == "shape":
            expected |= {"ms": ms, "blinks": blinks, "left": params(**numbers), "right": None}
        else:
            expected["anim"] = numbers
        assert e.usable is usable, e.name
        assert e.look.to_json() == expected, e.name
    assert CYAN == "#2ee6e6"


def test_the_built_in_hints():
    by_name = {e.name: e.hint for e in BUILTINS}
    assert by_name["neutral"] == "most replies"
    assert by_name["happy"] == "good news, jokes, warmth"
    assert by_name["sad"] == "bad news, sympathy"
    assert by_name["surprised"] == "something unexpected"
    assert by_name["sleepy"] == "late at night, winding down"
    assert by_name["thinking"] == "weighing something up, sceptical"
    assert by_name["curious"] == "questions, wondering"


def test_the_default_library():
    lib = default_library()
    assert DEFAULT_STATES == {
        "idle": "neutral",
        "listening": "listening",
        "thinking": "pondering",
        "asleep": "asleep",
    }
    assert dict(lib.states) == DEFAULT_STATES
    assert usable_names(lib) == [
        "neutral",
        "happy",
        "sad",
        "surprised",
        "sleepy",
        "thinking",
        "curious",
    ]
    assert hints(lib)[0] == ("neutral", "most replies")
    lib2, errors = check_library(lib.to_json())
    assert errors == []
    assert lib2 == lib


# --- the library ---


def lib_ok(raw) -> Library:
    lib, errors = check_library(raw)
    assert errors == [], errors
    assert lib is not None
    return lib


def lib_refused(raw):
    lib, errors = check_library(raw)
    assert lib is None
    assert errors
    return errors


def test_a_new_expression_becomes_usable_in_order():
    lib = lib_ok(library_json(entry("smug"), entry("bored", usable=False), entry("zany")))
    assert usable_names(lib)[-2:] == ["smug", "zany"]
    assert hints(lib)[-1] == ("zany", "a hint")


def test_built_ins_come_first_whatever_the_order_sent():
    raw = library_json(entry("smug"))
    raw["expressions"].reverse()
    lib = lib_ok(raw)
    assert [e.name for e in lib.expressions] == [*BUILTIN_NAMES, "smug"]


@pytest.mark.parametrize("name", ["ab", "a" * 20, "smug"])
def test_good_names(name):
    lib_ok(library_json(entry(name)))


@pytest.mark.parametrize("name", ["a", "a" * 21, "Smug", "smug1", "smu g", "smüg", "", 5, None])
def test_bad_names(name):
    errors = lib_refused(library_json(entry(name)))
    assert any("name: must be 2 to 20 lowercase letters." in e for e in errors)


def test_a_duplicate_name():
    assert lib_refused(library_json(entry("smug"), entry("smug"))) == ["smug name: used twice."]
    assert lib_refused(library_json(entry("happy"))) == ["happy name: used twice."]


def test_at_most_24_expressions():
    own = MAX_EXPRESSIONS - len(BUILTINS)
    names = ["".join(chr(97 + (i // 26)) + chr(97 + i % 26)) + "x" for i in range(own + 1)]
    lib_ok(library_json(*(entry(n) for n in names[:own])))
    assert lib_refused(library_json(*(entry(n) for n in names))) == [
        "expressions: at most 24 expressions."
    ]


def test_a_built_in_cant_be_removed_or_renamed():
    raw = library_json()
    raw["expressions"] = [e for e in raw["expressions"] if e["name"] != "sad"]
    assert lib_refused(raw) == ["sad: a built-in expression can't be removed or renamed."]
    raw = library_json()
    for e in raw["expressions"]:
        if e["name"] == "happy":
            e["name"] = "joyful"
    assert lib_refused(raw) == ["happy: a built-in expression can't be removed or renamed."]


def test_a_built_in_can_be_tuned():
    raw = library_json()
    raw["expressions"][1]["look"] = shape(left=params(radius=50))
    raw["expressions"][1]["hint"] = "glad"
    lib = lib_ok(raw)
    assert lib.get("happy").look.left.radius == 50
    assert lib.get("happy").hint == "glad"


def test_neutral_stays_usable():
    raw = library_json()
    raw["expressions"][0]["usable"] = False
    assert lib_refused(raw) == ["neutral usable: neutral is the default, so it stays usable."]


def test_usable_must_be_a_real_bool():
    assert lib_refused(library_json(entry("smug", usable=1))) == [
        "smug usable: must be true or false."
    ]


def test_an_entry_with_unknown_or_missing_keys():
    assert lib_refused(library_json({**entry("smug"), "tag": "x"})) == ["smug tag: unknown key."]
    e = entry("smug")
    del e["hint"]
    assert lib_refused(library_json(e)) == ["smug hint: missing."]
    assert lib_refused(library_json("smug")) == ["expression 11: must be an object."]


def test_an_entrys_look_errors_name_the_entry():
    assert lib_refused(library_json(entry("smug", shape(left=params(radius=5))))) == [
        "smug left radius: must be from 20 to 90."
    ]


def test_hints():
    lib_ok(library_json(entry("smug", hint="x" * 80)))
    lib_ok(library_json(entry("smug", hint="")))
    assert lib_ok(library_json(entry("smug", hint="  smug  "))).get("smug").hint == "smug"
    assert lib_refused(library_json(entry("smug", hint="x" * 81))) == [
        "smug hint: can be at most 80 characters."
    ]
    assert lib_refused(library_json(entry("smug", hint=3))) == ["smug hint: must be text."]


@pytest.mark.parametrize(
    "char",
    [
        *"{}<>[]",
        *map(chr, (0x0A, 0x0D, 0x09, 0x00, 0x7F, 0x85)),  # Cc
        *map(chr, (0x2028, 0x2029)),  # Zl, Zp
        *map(chr, (0x200B, 0x200E, 0x202E, 0x2066, 0xFEFF)),  # Cf
        chr(0xD800),  # Cs
        chr(0xE000),  # Co, private use
        chr(0x0378),  # Cn, unassigned
    ],
)
def test_hint_characters_refused(char):
    errors = lib_refused(library_json(entry("smug", hint=f"a{char}b")))
    assert len(errors) == 1
    assert errors[0].startswith("smug hint: ")


def test_the_library_shape():
    assert lib_refused([]) == ["library: must be an object."]
    assert "library extra: unknown key." in lib_refused({**library_json(), "extra": 1})
    raw = library_json()
    del raw["states"]
    assert lib_refused(raw) == ["library states: missing."]
    assert lib_refused({**library_json(), "expressions": {}}) == ["expressions: must be a list."]


def test_states():
    lib = lib_ok(library_json(entry("smug"), states={"listening": "smug"}))
    assert lib.states["listening"] == "smug"
    assert lib_refused(library_json(states={"listening": "smug"})) == [
        "states listening: listening uses smug, which isn't in the library."
    ]
    raw = library_json()
    del raw["states"]["idle"]
    assert lib_refused(raw) == ["states idle: missing."]
    raw = library_json(states={"speaking": "happy"})
    assert lib_refused(raw) == ["states speaking: unknown key."]
    for bad in (3, "Bad\nname", "x" * 500, ["neutral"]):
        assert lib_refused(library_json(states={"idle": bad})) == [
            "states idle: idle uses an invalid name, which isn't in the library."
        ]
    assert lib_refused({**library_json(), "states": []}) == ["states: must be an object."]


def test_raw_values_never_reach_error_text():
    evil = "\x1b[31mevil\n" + "x" * 300
    errors = lib_refused({**library_json(entry("smug", {**shape(), evil: 1})), evil: 2})
    errors += lib_refused(library_json({"name": evil, "hint": "", "usable": True}))
    errors += lib_refused(library_json(states={evil: "neutral"}))
    assert errors
    assert all("evil" not in e and "\x1b" not in e for e in errors), errors


def test_library_states_are_read_only():
    lib = default_library()
    with pytest.raises(TypeError):
        lib.states["idle"] = "happy"  # type: ignore[index]
    assert lib == default_library()
    assert lib.to_json()["states"] == dict(DEFAULT_STATES)
    checked = lib_ok(library_json(entry("smug"), states={"idle": "smug"}))
    with pytest.raises(TypeError):
        checked.states["idle"] = "neutral"  # type: ignore[index]


def test_a_state_may_use_an_unusable_expression():
    lib = lib_ok(library_json(entry("bored", usable=False), states={"idle": "bored"}))
    assert resolve(lib, "idle", "neutral", True) == lib.get("bored").look


# --- the store ---


@pytest.fixture
def path(tmp_path):
    return tmp_path / "app" / "expressions.json"


@pytest.fixture
def store(path):
    return ExpressionStore(path)


def test_the_default_path(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert expressions_path() == tmp_path / "desk-buddy" / "expressions.json"
    assert ExpressionStore().path == expressions_path()


def test_defaults_without_a_file(store, path):
    assert store.current() == default_library()
    assert store.error is None
    assert not path.exists()


def test_view(store):
    v = store.view()
    assert v["library"] == default_library().to_json()
    assert v["error"] is None
    assert v["invalid"] == []
    assert v["ranges"]["radius"] == [20, 90]
    assert v["ranges"]["detail.surprised"] == [4, 30]
    assert v["builtins"] == list(BUILTIN_NAMES)
    assert v["limit"] == 24
    json.dumps(v)  # the page gets it as JSON


def test_update_saves_atomically(store, path):
    raw = library_json(entry("smug", hint="Smug"), states={"idle": "smug"})
    lib, errors = store.update(raw)
    assert errors == []
    assert lib == store.current()
    assert json.loads(path.read_text(encoding="utf-8")) == lib.to_json()
    assert [p.name for p in path.parent.iterdir()] == ["expressions.json"]  # no temp left
    assert ExpressionStore(path).current() == lib  # read back after a restart


def test_update_is_all_or_nothing(store, path):
    store.update(library_json(entry("smug")))
    before = path.read_text(encoding="utf-8")
    lib, errors = store.update(library_json(entry("zany", shape(ms=5000))))
    assert lib is None
    assert errors == ["zany ms: must be from 0 to 2000."]
    assert path.read_text(encoding="utf-8") == before
    assert "smug" in usable_names(store.current())


def test_the_view_has_a_version_that_follows_the_library(store, path):
    v1 = store.view()["version"]
    assert isinstance(v1, str) and len(v1) == 64  # a sha256 of the canonical library
    assert v1 == library_version(store.current())
    assert ExpressionStore(path).view()["version"] == v1  # the same library, the same version
    store.update(library_json(entry("smug")))
    v2 = store.view()["version"]
    assert v2 != v1
    store.update(library_json())
    assert store.view()["version"] == v1  # back to the same contents


def test_update_with_the_expected_version_saves(store, path):
    version = store.view()["version"]
    lib, errors = store.update(library_json(entry("smug")), expected_version=version)
    assert errors == [] and lib is not None and lib.get("smug") is not None


def test_update_with_a_stale_version_saves_nothing(store, path):
    stale = store.view()["version"]
    store.update(library_json(entry("smug")))
    before = path.read_text(encoding="utf-8")
    calls = []
    store.on_change.append(lambda old, new: calls.append(new))
    with pytest.raises(ExpressionsChanged):
        store.update(library_json(entry("zany")), expected_version=stale)
    assert path.read_text(encoding="utf-8") == before
    assert store.current().get("zany") is None and calls == []


def test_a_bad_library_is_reported_before_the_version(store):
    lib, errors = store.update(library_json(entry("zany", shape(ms=5000))), expected_version="x")
    assert lib is None and errors == ["zany ms: must be from 0 to 2000."]


def test_a_failed_write_keeps_the_old_library(store, path, monkeypatch):
    def boom(*_):
        raise OSError("disk full")

    monkeypatch.setattr(ex, "write_json_atomic", boom)
    with pytest.raises(OSError):
        store.update(library_json(entry("smug")))
    assert store.current() == default_library()


def test_deleting_an_expression(store):
    store.update(library_json(entry("smug"), entry("zany")))
    lib, errors = store.update(library_json(entry("zany")))
    assert errors == []
    assert "smug" not in usable_names(lib)


def test_deleting_an_expression_a_state_uses_is_refused(store):
    store.update(library_json(entry("smug"), states={"listening": "smug"}))
    raw = library_json(states={"listening": "smug"})  # the page sends its states as they are
    lib, errors = store.update(raw)
    assert lib is None
    assert errors == ["states listening: listening uses smug, which isn't in the library."]
    assert "listening uses smug" in errors[0]
    assert store.current().get("smug") is not None


def test_deleting_a_built_in_is_refused(store):
    raw = library_json()
    raw["expressions"] = raw["expressions"][1:]
    lib, errors = store.update(raw)
    assert lib is None
    assert errors == ["neutral: a built-in expression can't be removed or renamed."]


def test_a_corrupt_file_warns_and_uses_the_defaults(path, caplog):
    path.parent.mkdir(parents=True)
    path.write_text("{not json", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        store = ExpressionStore(path)
    assert store.current() == default_library()
    assert store.error and "expressions.json" in store.error
    assert store.view()["error"] == store.error
    assert any("Expressions:" in r.getMessage() for r in caplog.records)
    lib, errors = store.update(library_json(entry("smug")))  # a save replaces it
    assert errors == []
    assert store.error is None


@pytest.mark.parametrize("content", ["[]", '"x"', '{"expressions": 5, "states": {}}'])
def test_a_file_that_isnt_a_library(path, content):
    path.parent.mkdir(parents=True)
    path.write_text(content, encoding="utf-8")
    store = ExpressionStore(path)
    assert store.current() == default_library()
    assert store.error


def write_raw(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_a_file_with_a_400_digit_radius_is_skipped_not_raised(path):
    raw = library_json(entry("smug"))
    text = json.dumps(raw).replace('"radius": 70', '"radius": ' + "9" * 400, 1)
    write_raw(path, text)
    store = ExpressionStore(path)
    assert store.current().get("neutral") == default_library().get("neutral")
    assert store.current().get("smug") is not None
    assert [i["name"] for i in store.view()["invalid"]] == ["neutral"]


@pytest.mark.parametrize("depth", [60_000, 100_000])
def test_a_deeply_nested_file_is_corrupt(path, depth):
    write_raw(path, "[" * depth)
    store = ExpressionStore(path)
    assert store.current() == default_library()
    assert store.error


def test_a_file_over_64kb_is_corrupt(path):
    raw = library_json(entry("smug", hint=""))
    raw["padding"] = "x" * (64 * 1024)
    write_raw(path, json.dumps(raw))
    store = ExpressionStore(path)
    assert store.current() == default_library()
    assert store.error and "too big" in store.error


def test_a_file_with_repeated_keys_is_corrupt(path):
    text = json.dumps(library_json(entry("smug")))
    write_raw(path, text[:-1] + ', "states": {}}')
    store = ExpressionStore(path)
    assert store.current() == default_library()
    assert store.error


def test_any_failure_while_checking_the_file_uses_the_defaults(path, monkeypatch):
    write_raw(path, json.dumps(library_json(entry("smug"))))

    def boom(*_):
        raise RuntimeError("unforeseen")

    monkeypatch.setattr(ex, "_check_expression", boom)
    store = ExpressionStore(path)
    assert store.current() == default_library()
    assert store.error


def test_invalid_labels_in_the_file_are_never_logged(path, caplog):
    evil = "\x1b[31mevil\n"
    raw = library_json({"name": evil, "hint": "", "usable": True, "look": shape()})
    raw["states"]["idle"] = evil
    write_raw(path, json.dumps(raw))
    with caplog.at_level(logging.WARNING):
        store = ExpressionStore(path)
    assert [i["name"] for i in store.view()["invalid"]] == ["expression 11", "states"]
    text = json.dumps(store.view()) + " ".join(r.getMessage() for r in caplog.records)
    assert "evil" not in text


def test_concurrent_resets_are_never_lost(store, monkeypatch):
    import threading
    import time

    real = ex.write_json_atomic

    def slow(path, data):
        time.sleep(0.002)
        real(path, data)

    monkeypatch.setattr(ex, "write_json_atomic", slow)
    calls = []
    store.on_change.append(lambda old, new: calls.append((old, new)))
    for _ in range(3):
        raw = library_json()
        for e in raw["expressions"]:
            if e["look"]["kind"] == "shape":
                e["look"]["ms"] = 1999
            e["hint"] = "tuned"
        store.update(raw)
        barrier = threading.Barrier(len(BUILTIN_NAMES))

        def reset(name, barrier=barrier):
            barrier.wait()
            store.reset(name)

        threads = [threading.Thread(target=reset, args=(n,)) for n in BUILTIN_NAMES]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert store.current() == default_library()
    # the callbacks came in change order: each one starts where the last one ended
    for (_, before), (after, _) in zip(calls, calls[1:], strict=False):
        assert after == before


def test_an_invalid_entry_is_skipped_and_logged_once(path, caplog):
    raw = library_json(entry("smug"), entry("zany", shape(left=params(radius=500))))
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(raw), encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        store = ExpressionStore(path)
        store.view()
        store.view()
        store.current()
    assert usable_names(store.current())[-1] == "smug"
    assert store.current().get("zany") is None
    assert store.view()["invalid"] == [
        {"name": "zany", "errors": ["zany left radius: must be from 20 to 90."]}
    ]
    assert store.error is None  # the file itself is fine
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "zany" in warnings[0].getMessage()


def test_an_invalid_built_in_falls_back_to_its_default(path):
    raw = library_json()
    raw["expressions"][1]["look"] = shape(ms=-5)  # happy
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(raw), encoding="utf-8")
    store = ExpressionStore(path)
    assert store.current().get("happy") == default_library().get("happy")
    assert [i["name"] for i in store.view()["invalid"]] == ["happy"]


def test_a_missing_built_in_is_filled_from_the_defaults(path):
    raw = library_json(entry("smug"))
    raw["expressions"] = [e for e in raw["expressions"] if e["name"] != "sad"]
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(raw), encoding="utf-8")
    store = ExpressionStore(path)
    lib = store.current()
    assert [e.name for e in lib.expressions] == [*BUILTIN_NAMES, "smug"]
    assert lib.get("sad") == default_library().get("sad")


def test_a_bad_state_in_the_file_falls_back_to_its_default(path):
    raw = library_json(entry("smug", shape(ms=-1)), states={"idle": "smug"})
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(raw), encoding="utf-8")
    store = ExpressionStore(path)
    assert store.current().states["idle"] == "neutral"
    names = [i["name"] for i in store.view()["invalid"]]
    assert names == ["smug", "states"]


def test_extra_entries_in_the_file_past_the_cap_are_skipped(path):
    own = [entry("".join(chr(97 + (i // 26)) + chr(97 + i % 26)) + "x") for i in range(16)]
    raw = library_json(*own)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(raw), encoding="utf-8")
    store = ExpressionStore(path)
    assert len(store.current().expressions) == MAX_EXPRESSIONS
    assert len(store.view()["invalid"]) == 2


def test_reset_one_built_in(store):
    raw = library_json(entry("smug"))
    raw["expressions"][1]["look"] = shape(left=params(radius=50))
    raw["expressions"][1]["hint"] = "glad"
    store.update(raw)
    lib = store.reset("happy")
    assert lib.get("happy") == default_library().get("happy")
    assert lib.get("smug") is not None  # the rest stays
    assert ExpressionStore(store.path).current() == lib  # saved
    with pytest.raises(KeyError):
        store.reset("smug")
    with pytest.raises(KeyError):
        store.reset("nothing")


def test_reset_all(store):
    store.update(library_json(entry("smug"), states={"idle": "smug"}))
    lib = store.reset_all()
    assert lib == default_library()
    assert ExpressionStore(store.path).current() == default_library()


def test_on_change_callbacks(store):
    calls = []
    store.on_change.append(lambda old, new: calls.append((old, new)))
    first = store.current()
    lib, _ = store.update(library_json(entry("smug")))
    assert calls == [(first, lib)]
    store.update(library_json(entry("smug")))  # no change: no call
    assert len(calls) == 1
    store.update(library_json(entry("smug", hint="x")))
    store.reset_all()
    assert len(calls) == 3
    assert calls[-1][1] == default_library()


def test_a_failing_callback_never_breaks_a_save(store, caplog):
    def bad(old, new):
        raise RuntimeError("boom")

    calls = []
    store.on_change.append(bad)
    store.on_change.append(lambda old, new: calls.append(new))
    lib, errors = store.update(library_json(entry("smug")))
    assert errors == []
    assert calls == [lib]


def test_a_callback_can_read_but_never_change_the_store(store, caplog):
    seen, refusals = [], []

    def nested(old, new):
        seen.append(store.current())  # reading is fine
        for write in (
            lambda: store.update(library_json(entry("bored"))),
            lambda: store.reset("happy"),
            store.reset_all,
        ):
            try:
                write()
            except RuntimeError as exc:
                refusals.append(str(exc))

    store.on_change.append(nested)
    lib, _ = store.update(library_json(entry("smug")))
    assert seen == [lib]
    assert refusals == ["change the expression store from inside on_change"] * 3
    assert store.current() == lib
    # The flag is cleared afterwards: the next write works and notifies again.
    store.on_change.clear()
    assert store.reset_all() == default_library()


def test_a_raising_callback_still_clears_the_notifying_flag(store):
    def bad(old, new):
        raise RuntimeError("boom")

    store.on_change.append(bad)
    store.update(library_json(entry("smug")))
    store.on_change.clear()
    assert store.reset_all() == default_library()  # no RuntimeError: the flag was cleared


# --- resolve ---


@pytest.fixture
def lib():
    return lib_ok(
        library_json(
            entry("smug", shape(ms=1)),
            entry("bored", shape(ms=2), usable=False),
            entry("calm", shape(ms=3), usable=False),
            states={"idle": "calm"},
        )
    )


def test_resolve_every_state(lib):
    look = lambda name: lib.get(name).look  # noqa: E731
    assert resolve(lib, "idle", "happy", True) == look("calm")
    assert resolve(lib, "listening", "happy", True) == look("listening")
    assert resolve(lib, "thinking", "happy", True) == look("pondering")
    assert resolve(lib, "speaking", "happy", True) == look("happy")
    assert resolve(lib, "speaking", "smug", True) == look("smug")
    assert resolve(lib, "speaking", "surprised", True).kind == "surprised"
    assert resolve(lib, "sleeping", "happy", True) == look("asleep")
    assert resolve(lib, "", "happy", True) == look("asleep")


def test_resolve_offline_is_asleep(lib):
    for state in ("idle", "listening", "thinking", "speaking"):
        assert resolve(lib, state, "happy", False) == lib.get("asleep").look


def test_resolve_an_unknown_or_unusable_emotion_speaks_as_neutral(lib):
    neutral = lib.get("neutral").look
    assert resolve(lib, "speaking", "grumpy", True) == neutral
    assert resolve(lib, "speaking", "bored", True) == neutral
    assert resolve(lib, "speaking", "listening", True) == neutral
    assert resolve(lib, "speaking", None, True) == neutral


# --- lid_points (the page's drawing, Task 6) ---


def test_lid_points_for_the_default_ring():
    p = Params()
    top = lid_points(p, p.upper)
    assert len(top) == 17
    assert top[0] == pytest.approx((30, 100))
    assert top[8] == pytest.approx((100, 30))  # the top of the ring (screen y grows down)
    assert top[16] == pytest.approx((170, 100))
    bottom = lid_points(p, p.lower)
    assert bottom[8] == pytest.approx((100, 170))


def test_lid_points_tilt_droops_the_left_corner():
    p = Params(radius=40, tilt=0.5)  # small enough that the fit leaves it centred
    pts = lid_points(p, -1)
    assert pts[0] == pytest.approx((100 - 40 * math.cos(0.5), 100 + 40 * math.sin(0.5)))
    for x, y in pts:
        assert math.hypot(x - 100, y - 100) == pytest.approx(40)


def test_lid_points_fit_in_the_sprite_first():
    # radius 90 with a 14 px stroke leaves 2 px of room either way
    pts = lid_points(Params(radius=90, gaze_x=60), -1)
    assert pts[8][0] == pytest.approx(102)
    # happy: both lids bulge up, so gaze_y 20 fits as it is
    happy = Params(upper=-0.6, lower=-0.6, gaze_y=20)
    assert lid_points(happy, -0.6)[8] == pytest.approx((100, 120 - 42))
    # a big ring can't move down: it's clamped back to the centre plus the room left
    pts = lid_points(Params(radius=84, thickness=12, gaze_y=60), 1)
    assert pts[8][1] == pytest.approx(200 - 7)  # 100 - (84 + 7) = 9 px of room


# --- head poses ---


def pose(**changes):
    p = {"pan": 0, "tilt": 0, "speed": 90}
    p.update(changes)
    return p


def head_json(**changes):
    h = {state: DEFAULT_HEAD[state].to_json() for state in HEAD_STATES}
    h.update(changes)
    return h


def pose_ok(raw):
    p, errors = check_pose(raw)
    assert errors == [], errors
    assert p is not None
    return p


def pose_refused(raw):
    p, errors = check_pose(raw)
    assert p is None
    assert errors
    return errors


def test_the_head_ranges_match_the_plan():
    assert HEAD_RANGES == {"pan": (-60, 60), "tilt": (-20, 20), "speed": (20, 180)}
    assert HEAD_STATES == ("idle", "thinking", "speaking", "asleep")
    assert RANGES["tilt"] == (-0.8, 0.8)  # the eyes' tilt is a different thing
    with pytest.raises(TypeError):
        HEAD_RANGES["pan"] = (-90, 90)  # type: ignore[index]


@pytest.mark.parametrize("key", ["pan", "tilt", "speed"])
def test_every_pose_range_edge(key):
    lo, hi = HEAD_RANGES[key]
    span = hi - lo
    for value in (lo, hi):
        assert getattr(pose_ok(pose(**{key: value})), key) == value
    for value in (lo - span * 0.001, hi + span * 0.001):
        assert pose_refused(pose(**{key: value})) == [f"pose {key}: must be from {lo:g} to {hi:g}."]


@pytest.mark.parametrize(
    "bad", [True, False, math.nan, math.inf, -math.inf, "1", None, [1], 10**400, 2**53 + 1]
)
def test_pose_numbers_must_be_real_numbers(bad):
    for key in ("pan", "tilt", "speed"):
        assert pose_refused(pose(**{key: bad})) == [f"pose {key}: must be a number."]


def test_a_pose_needs_every_key_and_no_others():
    for key in ("pan", "tilt", "speed"):
        raw = pose()
        del raw[key]
        assert pose_refused(raw) == [f"pose {key}: missing."]
    assert pose_refused({**pose(), "roll": 3}) == ["pose roll: unknown key."]
    assert pose_refused({**pose(), "\x1bevil": 3}) == ["pose: an unknown key."]
    for bad in (None, [], "pose", 5):
        assert pose_refused(bad) == ["pose: must be an object."]


def test_a_pose_is_rounded_and_serialises_to_the_plan_shape():
    p = pose_ok(pose(pan=10.123456, tilt=-7.00004, speed=90.0))
    assert p == Pose(10.1235, -7.0, 90)
    assert p.to_json() == {"pan": 10.1235, "tilt": -7, "speed": 90}
    assert Pose(1, 2).speed == 90


def test_the_default_head_matches_the_design():
    assert {s: (p.pan, p.tilt, p.speed) for s, p in DEFAULT_HEAD.items()} == {
        "idle": (0, 0, 90),
        "thinking": (10, 8, 90),
        "speaking": (0, 5, 90),
        "asleep": (0, -15, 90),
    }
    assert tuple(DEFAULT_HEAD) == HEAD_STATES
    with pytest.raises(TypeError):
        DEFAULT_HEAD["idle"] = Pose(5, 5)  # type: ignore[index]


def test_check_head():
    head, errors = check_head(head_json(thinking=pose(pan=12)))
    assert errors == []
    assert head["thinking"] == Pose(12, 0, 90)
    assert head["idle"] == DEFAULT_HEAD["idle"]
    raw = head_json()
    del raw["speaking"]
    assert check_head(raw) == (None, ["head speaking: missing."])
    assert check_head(head_json(listening=pose())) == (None, ["head listening: unknown key."])
    assert check_head(head_json(thinking=pose(pan=61))) == (
        None,
        ["head thinking pan: must be from -60 to 60."],
    )
    assert check_head(head_json(idle=[])) == (None, ["head idle: must be an object."])
    assert check_head([]) == (None, ["head: must be an object."])


def test_a_library_without_head_gets_the_default_head():
    raw = library_json()
    del raw["head"]
    lib = lib_ok(raw)
    assert dict(lib.head) == dict(DEFAULT_HEAD)
    assert default_library().head == DEFAULT_HEAD


def test_a_library_with_head_is_checked():
    lib = lib_ok({**library_json(), "head": head_json(asleep=pose(tilt=-20, speed=20))})
    assert lib.head["asleep"] == Pose(0, -20, 20)
    assert lib.to_json()["head"]["asleep"] == {"pan": 0, "tilt": -20, "speed": 20}
    assert lib_refused({**library_json(), "head": head_json(idle=pose(speed=500))}) == [
        "head idle speed: must be from 20 to 180."
    ]
    assert lib_refused({**library_json(), "head": 5}) == ["head: must be an object."]


def test_library_head_is_read_only_and_serialised_in_state_order():
    lib = default_library()
    with pytest.raises(TypeError):
        lib.head["idle"] = Pose(5, 5)  # type: ignore[index]
    assert list(lib.to_json()["head"]) == list(HEAD_STATES)
    assert lib.to_json()["head"] == head_json()


def test_a_file_without_head_gets_the_default_head(path):
    raw = library_json()
    del raw["head"]
    write_raw(path, json.dumps(raw))
    store = ExpressionStore(path)
    assert store.current().head == DEFAULT_HEAD
    assert store.view()["invalid"] == []


def test_a_bad_pose_in_the_file_falls_back_to_its_default(path, caplog):
    raw = library_json()
    raw["head"] = head_json(idle=pose(pan=20), thinking=pose(pan=99), speaking=pose(tilt=3))
    write_raw(path, json.dumps(raw))
    with caplog.at_level(logging.WARNING):
        store = ExpressionStore(path)
        store.view()
        store.view()
    head = store.current().head
    assert head["idle"] == Pose(20, 0, 90)
    assert head["thinking"] == DEFAULT_HEAD["thinking"]
    assert head["speaking"] == Pose(0, 3, 90)
    assert store.view()["invalid"] == [
        {"name": "head", "part": "head", "errors": ["head thinking pan: must be from -60 to 60."]}
    ]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "head thinking pan" in warnings[0].getMessage()


def test_a_head_in_the_file_that_isnt_an_object_gives_the_defaults(path):
    raw = library_json()
    raw["head"] = [1, 2]
    write_raw(path, json.dumps(raw))
    store = ExpressionStore(path)
    assert store.current().head == DEFAULT_HEAD
    assert store.view()["invalid"] == [
        {"name": "head", "part": "head", "errors": ["head: must be an object."]}
    ]


def test_head_problems_are_marked_apart_from_an_expression_called_head(path):
    """`head` is a legal expression name, so the head's problems carry part: head, and an
    expression's (and the states') entries stay as they were, with no part."""
    raw = library_json(entry("head", look={"kind": "wink"}))
    raw["states"]["idle"] = "nope"
    raw["head"] = head_json(idle=pose(pan=99))
    write_raw(path, json.dumps(raw))
    invalid = ExpressionStore(path).view()["invalid"]
    expression, states, head = invalid
    assert expression["name"] == "head" and "part" not in expression
    assert set(expression) == {"name", "errors"} and set(states) == {"name", "errors"}
    assert states["name"] == "states"
    assert head == {
        "name": "head",
        "part": "head",
        "errors": ["head idle pan: must be from -60 to 60."],
    }
    assert [i for i in invalid if i.get("part") == "head"] == [head]


def test_unknown_and_missing_poses_in_the_file_are_listed(path):
    raw = library_json()
    raw["head"] = {"idle": pose(pan=5), "listening": pose()}
    write_raw(path, json.dumps(raw))
    store = ExpressionStore(path)
    head = store.current().head
    assert head["idle"] == Pose(5, 0, 90)
    assert head["asleep"] == DEFAULT_HEAD["asleep"]
    [item] = store.view()["invalid"]
    assert item["name"] == "head"
    assert "head listening: unknown key." in item["errors"]
    assert "head thinking: missing." in item["errors"]


def test_update_without_head_keeps_the_saved_head(store, path):
    store.update({**library_json(), "head": head_json(idle=pose(pan=30))})
    raw = library_json(entry("smug"))
    del raw["head"]
    lib, errors = store.update(raw, expected_version=store.view()["version"])
    assert errors == []
    assert lib.head["idle"] == Pose(30, 0, 90)
    assert lib.get("smug") is not None
    assert ExpressionStore(path).current().head["idle"] == Pose(30, 0, 90)


def test_update_with_head_replaces_it(store, path):
    store.update({**library_json(), "head": head_json(idle=pose(pan=30))})
    lib, _ = store.update({**library_json(), "head": head_json()})
    assert lib.head == DEFAULT_HEAD
    assert ExpressionStore(path).current().head == DEFAULT_HEAD


def test_update_without_head_still_checks_the_version(store):
    stale = store.view()["version"]
    store.update({**library_json(), "head": head_json(idle=pose(pan=30))})
    raw = library_json()
    del raw["head"]
    with pytest.raises(ExpressionsChanged):
        store.update(raw, expected_version=stale)
    assert store.current().head["idle"] == Pose(30, 0, 90)


def test_reset_one_built_in_keeps_the_saved_head(store):
    store.update({**library_json(), "head": head_json(thinking=pose(pan=-40))})
    lib = store.reset("happy")
    assert lib.head["thinking"] == Pose(-40, 0, 90)
    assert ExpressionStore(store.path).current().head["thinking"] == Pose(-40, 0, 90)


def test_reset_all_resets_the_head(store):
    store.update({**library_json(), "head": head_json(thinking=pose(pan=-40))})
    assert store.reset_all().head == DEFAULT_HEAD


def test_a_head_only_change_notifies_and_changes_the_version(store):
    calls = []
    store.on_change.append(lambda old, new: calls.append((old, new)))
    before = store.view()["version"]
    lib, _ = store.update({**library_json(), "head": head_json(asleep=pose(tilt=-10))})
    assert len(calls) == 1
    assert calls[0][1] == lib
    assert store.view()["version"] != before


def test_the_view_has_the_head_ranges_defaults_and_states(store):
    v = store.view()
    assert v["head_ranges"] == {"pan": [-60, 60], "tilt": [-20, 20], "speed": [20, 180]}
    assert v["head_defaults"] == head_json()
    assert v["head_states"] == list(HEAD_STATES)
    assert v["library"]["head"] == head_json()
    json.dumps(v)


def test_resolve_pose():
    lib = lib_ok(
        {
            **library_json(),
            "head": head_json(idle=pose(pan=1), thinking=pose(pan=2), speaking=pose(pan=3)),
        }
    )
    assert resolve_pose(lib, "idle") == Pose(1, 0, 90)
    assert resolve_pose(lib, "thinking") == Pose(2, 0, 90)
    assert resolve_pose(lib, "speaking") == Pose(3, 0, 90)
    assert resolve_pose(lib, "listening") is None
    for state in ("asleep", "sleeping", "", "head"):
        assert resolve_pose(lib, state) == DEFAULT_HEAD["asleep"]
