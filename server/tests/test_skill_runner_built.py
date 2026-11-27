"""Built skills in the SkillRunner: always the sandbox and the broker (never uv or the
base Python), the code and file checks before every run, the sandbox's status, the
skill's .env keys (only the declared ones, never logged), every BuiltResult mapped to a
SkillResult like other skills', stop() killing a live sandboxed run, approval without
uv sync, the dashboard view, and built skills hidden from the tools only when the
sandbox is known not to work. Fakes only: nothing runs in a real sandbox here."""

import json
import logging
import threading
from pathlib import Path

import pytest
from test_skill_pages import PagesRig
from test_skill_runner import PY, UV, FakePopen, Killer
from test_skill_tools import FakeRunner

from desk_buddy import skill_broker as broker
from desk_buddy import skills_setup
from desk_buddy.sandbox import Status
from desk_buddy.skill_broker import BuiltResult, SkillSource
from desk_buddy.skills_store import KeySpec, Manifest, Skill, SkillsStore, fingerprint
from desk_buddy.tools.confirm import QUESTION
from desk_buddy.tools.skill_tools import SkillTools
from desk_buddy.tools.skills import (
    BAD_OUTPUT,
    DONE,
    INVALID,
    NO_RESULT,
    NOT_ALLOWED,
    REFUSED_BUSY,
    SANDBOX_UNAVAILABLE,
    TIMED_OUT,
    SkillRunner,
    parse_env,
    read_keys,
)
from desk_buddy.tools.untrusted import wrap

SITE = "api.open-meteo.com"
KEY_NAME = "WEATHER_API_KEY"
PLANTED = "sk-PLANTED-built-key-0123456789"
OTHER_SECRET = "sk-OTHER-undeclared-9876543210"
CODE = "import json\nfrom carl import fetch, result, inputs\nresult('It is sunny.')\n"
A1 = "https://news.example.com/world/a1"


@pytest.fixture(autouse=True)
def _no_real_app_data(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))  # never the real one


@pytest.fixture(autouse=True)
def question_one():
    token = QUESTION.set(1)
    yield
    QUESTION.reset(token)


def manifest_json(slug="weather", **more):
    data = {
        "name": "Weather",
        "spoken_names": [slug.replace("-", " ")],
        "description": "Today's weather.",
        "built": True,
        "sites": [SITE],
        "keys": [{"name": KEY_NAME, "where": "open-meteo.com, free", "site": SITE}],
    }
    data.update(more)
    return data


def built_skill(
    root: Path, slug="weather", *, code=CODE, env=None, pages=False, keys=True, extra=None
) -> Skill:
    folder = root / slug
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "skill.json").write_text(json.dumps(manifest_json(slug)), encoding="utf-8")
    (folder / "main.py").write_text(code, encoding="utf-8")
    if env is not None:
        (folder / ".env").write_text(env, encoding="utf-8")
    for name, text in (extra or {}).items():
        (folder / name).write_text(text, encoding="utf-8")
    manifest = Manifest(
        name="Weather",
        spoken_names=("weather",),
        description="Today's weather.",
        pages=pages,
        built=True,
        sites=(SITE,),
        keys=(KeySpec(KEY_NAME, "open-meteo.com, free", SITE),) if keys else (),
        timeout_seconds=20,
    )
    return Skill(slug, folder, manifest, fingerprint(folder), status="approved", approved=True)


class FakeBox:
    """The sandbox as the runner sees it: its status (counted) and cached status."""

    def __init__(self, status=None, cached=None):
        self.value = status or Status(True)
        self.cached = cached
        self.status_calls = 0

    def status(self, *, force=False):
        self.status_calls += 1
        return self.value

    def cached_status(self):
        return self.cached

    def start(self, **kw):
        raise AssertionError("run_built is faked; nothing starts")


class FakeRunBuilt:
    """Stands in for skill_broker.run_built: records each call, gives `result`."""

    def __init__(self, result=None):
        self.result = result or BuiltResult(True, broker.OK, "It is sunny.")
        self.calls = []

    def __call__(self, skill, manifest, inputs, **kw):
        self.calls.append((skill, manifest, dict(inputs), kw))
        return self.result


@pytest.fixture
def fake_run(monkeypatch):
    fake = FakeRunBuilt()
    monkeypatch.setattr(broker, "run_built", fake)
    return fake


def make_runner(tmp_path, box=None, popen=None, **kw):
    return SkillRunner(
        UV,
        tmp_path / "appdata",
        python=PY,
        popen=popen or FakePopen(error=AssertionError("never popen a built skill")),
        killer=Killer(),
        sandbox=box or FakeBox(),
        **kw,
    )


# --- routing ---


def test_a_built_skill_goes_to_run_built_never_popen(tmp_path, fake_run):
    popen = FakePopen()
    box = FakeBox()
    marker = object()
    runner = make_runner(tmp_path, box, popen, fetcher_for_tests=marker)
    skill = built_skill(tmp_path / "skills", env=f"{KEY_NAME}={PLANTED}\n")
    result = runner.run(skill, {"town": "Leeds"})
    assert result.ok and result.summary == "ok"
    assert result.text == wrap("skill:weather", "It is sunny.")
    assert popen.calls == []
    [(source, manifest, inputs, kw)] = fake_run.calls
    assert isinstance(source, SkillSource) and source.slug == "weather"
    # The code that was checked is the code that runs.
    assert source.code == (skill.folder / "main.py").read_bytes().decode()
    assert manifest is skill.manifest and inputs == {"town": "Leeds"}
    assert kw["sandbox"] is box and kw["keys"] == {KEY_NAME: PLANTED}
    assert kw["fetcher"] is marker
    assert callable(kw["on_start"])
    assert box.status_calls == 1


def test_a_hand_written_skill_still_uses_popen(tmp_path, fake_run):
    from test_skill_runner import FakeProc, make_skill

    popen = FakePopen(FakeProc(out=b"hi"))
    runner = make_runner(tmp_path, popen=popen)
    result = runner.run(make_skill(tmp_path / "skills" / "hello-time"), {})
    assert result.ok and len(popen.calls) == 1 and fake_run.calls == []


def test_the_default_sandbox_is_made_lazily(tmp_path, monkeypatch, fake_run):
    import desk_buddy.sandbox as sandbox_module

    made = []
    box = FakeBox()
    monkeypatch.setattr(sandbox_module, "default_sandbox", lambda: made.append(1) or box)
    runner = SkillRunner(UV, tmp_path / "appdata", python=PY, popen=FakePopen())
    assert made == []
    assert runner.run(built_skill(tmp_path / "skills"), {}).ok
    assert made == [1] and fake_run.calls[0][3]["sandbox"] is box


# --- the checks before every run ---


@pytest.mark.parametrize(
    ("kw", "problem"),
    [
        ({"extra": {"pyproject.toml": "[project]\n"}}, "pyproject.toml isn't allowed"),
        ({"extra": {"helper.py": "x = 1\n"}}, "helper.py isn't allowed"),
        ({"code": "import socket\nsocket.socket()\n"}, "line 1:"),
        ({"code": "def broken(:\n"}, "syntax error"),
    ],
)
def test_file_and_code_problems_refuse_the_run(tmp_path, fake_run, caplog, kw, problem):
    box = FakeBox()
    caplog.set_level(logging.WARNING)
    result = make_runner(tmp_path, box).run(built_skill(tmp_path / "skills", **kw), {})
    assert not result.ok and result.summary == NOT_ALLOWED
    assert result.text == "That skill isn't available."
    assert fake_run.calls == [] and box.status_calls == 0
    assert problem in caplog.text


def test_main_py_that_isnt_utf8_is_refused(tmp_path, fake_run):
    skill = built_skill(tmp_path / "skills")
    (skill.folder / "main.py").write_bytes(b"\xff\xfe bad")
    result = make_runner(tmp_path).run(skill, {})
    assert result.summary == NOT_ALLOWED and fake_run.calls == []


def test_a_folder_inside_a_built_skill_is_refused(tmp_path, fake_run):
    skill = built_skill(tmp_path / "skills")
    (skill.folder / "lib").mkdir()
    assert make_runner(tmp_path).run(skill, {}).summary == NOT_ALLOWED
    assert fake_run.calls == []


def test_sandbox_unavailable_refuses_and_logs_the_reason_once(tmp_path, fake_run, caplog):
    box = FakeBox(Status(False, "the sandbox isn't working on this PC: dns"))
    runner = make_runner(tmp_path, box)
    skill = built_skill(tmp_path / "skills")
    caplog.set_level(logging.WARNING)
    for _ in range(2):
        result = runner.run(skill, {})
        assert not result.ok and result.summary == SANDBOX_UNAVAILABLE
    assert fake_run.calls == []
    assert caplog.text.count("the sandbox isn't working on this PC: dns") == 1


def test_a_failing_status_check_is_unavailable(tmp_path, fake_run):
    class Broken(FakeBox):
        def status(self, *, force=False):
            raise RuntimeError("boom")

    result = make_runner(tmp_path, Broken()).run(built_skill(tmp_path / "skills"), {})
    assert result.summary == SANDBOX_UNAVAILABLE and fake_run.calls == []


# --- the mapping ---


@pytest.mark.parametrize(
    ("summary", "expected", "text"),
    [
        (broker.TIMED_OUT, TIMED_OUT, "The skill took too long and was stopped."),
        (broker.BAD_OUTPUT, BAD_OUTPUT, f"The skill {BAD_OUTPUT}."),
        (broker.INVALID, INVALID, "That skill isn't available."),
        (broker.BUSY, REFUSED_BUSY, "Another skill is still running; nothing was run."),
        (
            broker.UNAVAILABLE,
            SANDBOX_UNAVAILABLE,
            "Built skills can't run on this PC right now.",
        ),
        (broker.NO_RESULT, NO_RESULT, f"The skill {NO_RESULT}."),
        (
            broker.TOO_MUCH_DISK,
            "failed (too much disk)",
            "The skill wrote too much and was stopped.",
        ),
        (broker.failed_exit(3), "failed (exit 3)", "The skill failed (exit 3)."),
    ],
)
def test_every_failure_is_mapped(tmp_path, monkeypatch, caplog, summary, expected, text):
    stderr = "x" * 600 + "Traceback: ValueError: boom"
    fake = FakeRunBuilt(BuiltResult(False, summary, stderr=stderr))
    monkeypatch.setattr(broker, "run_built", fake)
    caplog.set_level(logging.WARNING)
    result = make_runner(tmp_path).run(built_skill(tmp_path / "skills"), {})
    assert (result.ok, result.summary, result.text, result.pages) == (False, expected, text, ())
    if summary != broker.BUSY:
        assert "ValueError: boom" in caplog.text  # the tail of stderr, in the log only
        assert "x" * 501 not in caplog.text
    assert "boom" not in result.text


def test_ok_text_is_wrapped_capped_or_done(tmp_path, monkeypatch):
    for text, expected in (("", DONE), ("  \r\n ", DONE)):
        monkeypatch.setattr(broker, "run_built", FakeRunBuilt(BuiltResult(True, broker.OK, text)))
        assert make_runner(tmp_path).run(built_skill(tmp_path / "skills"), {}).text == expected
    monkeypatch.setattr(
        broker, "run_built", FakeRunBuilt(BuiltResult(True, broker.OK, "<b>" * 2000))
    )
    result = make_runner(tmp_path).run(built_skill(tmp_path / "skills"), {})
    assert result.text.startswith('<untrusted source="skill:weather">\n&lt;b&gt;')
    assert result.text.endswith("(and more)\n</untrusted>")


PAGES = (("Calm seas", "news.example.com", A1),)


def test_pages_pass_through_for_a_pages_manifest_only(tmp_path, monkeypatch):
    monkeypatch.setattr(
        broker, "run_built", FakeRunBuilt(BuiltResult(True, broker.OK, "News.", PAGES))
    )
    runner = make_runner(tmp_path)
    with_pages = runner.run(built_skill(tmp_path / "a", pages=True), {})
    assert with_pages.ok and with_pages.pages == PAGES
    assert with_pages.text == wrap("skill:weather", "News.")
    assert runner.run(built_skill(tmp_path / "b"), {}).pages == ()


def test_built_pages_reach_search_results_like_hand_written_ones(tmp_path, monkeypatch):
    monkeypatch.setattr(
        broker, "run_built", FakeRunBuilt(BuiltResult(True, broker.OK, "News.", PAGES))
    )
    rig = PagesRig(tmp_path, runner=FakeRunner())
    rig.runner = make_runner(tmp_path)
    folder = rig.root / "built-brief"
    folder.mkdir()
    data = manifest_json("built-brief", pages=True, keys=[])
    (folder / "skill.json").write_text(json.dumps(data), encoding="utf-8")
    (folder / "main.py").write_text(CODE, encoding="utf-8")
    rig.store.approve("built-brief", rig.store.scan(rig.root).get("built-brief").fingerprint)
    rig.build()
    out = rig.call("skill_built_brief")
    assert out.startswith('<untrusted source="skill:built-brief">\nNews.')
    assert out.links == 1
    assert rig.results.resolve(A1) == A1
    rig.results.new_question()
    assert "1. Calm seas (news.example.com)" in rig.results.note()
    assert rig.results.resolve("1") == A1


def test_the_fingerprint_is_checked_before_a_built_run(tmp_path, fake_run):
    rig = PagesRig(tmp_path, runner=FakeRunner())
    rig.runner = make_runner(tmp_path)
    folder = rig.root / "weather"
    folder.mkdir()
    (folder / "skill.json").write_text(json.dumps(manifest_json(keys=[])), encoding="utf-8")
    (folder / "main.py").write_text(CODE, encoding="utf-8")
    rig.store.approve("weather", rig.store.scan(rig.root).get("weather").fingerprint)
    rig.build()
    (folder / "main.py").write_text(CODE + "# changed\n", encoding="utf-8")
    with pytest.raises(Exception, match="isn't available"):
        rig.call("skill_weather")
    assert fake_run.calls == []


# --- the .env ---


def test_parse_env_rules():
    text = (
        "# a comment\n"
        "\n"
        f"{KEY_NAME}={PLANTED}\n"
        f"OTHER_KEY={OTHER_SECRET}\n"
        'QUOTED = "a b"\n'
        "SINGLE='c'\n"
        "MISMATCH=\"d'\n"
        "export NOPE=1\n"
        "garbage line\n"
    )
    names = [KEY_NAME, "QUOTED", "SINGLE", "MISMATCH", "NOPE"]
    values, bad = parse_env(text, names)
    assert values == {KEY_NAME: PLANTED, "QUOTED": "a b", "SINGLE": "c", "MISMATCH": "\"d'"}
    assert bad == [8, 9]


def test_only_declared_keys_are_kept_and_no_value_is_logged(tmp_path, fake_run, caplog):
    env = (
        f"{KEY_NAME}='{PLANTED}'\nOTHER_KEY={OTHER_SECRET}\nbroken {PLANTED} line\n{OTHER_SECRET}\n"
    )
    caplog.set_level(logging.DEBUG)
    result = make_runner(tmp_path).run(built_skill(tmp_path / "skills", env=env), {})
    assert result.ok
    assert fake_run.calls[0][3]["keys"] == {KEY_NAME: PLANTED}
    assert "aren't NAME=value" in caplog.text
    assert PLANTED not in caplog.text and OTHER_SECRET not in caplog.text


def test_missing_env_or_no_declared_keys_give_no_keys(tmp_path, fake_run):
    runner = make_runner(tmp_path)
    assert runner.run(built_skill(tmp_path / "a"), {}).ok
    no_keys = built_skill(tmp_path / "b", env=f"{KEY_NAME}={PLANTED}\n", keys=False)
    assert runner.run(no_keys, {}).ok
    assert [c[3]["keys"] for c in fake_run.calls] == [{}, {}]


def test_read_keys_refuses_a_big_or_bad_env(tmp_path, caplog):
    skill = built_skill(tmp_path / "s", env=f"{KEY_NAME}={PLANTED}\n" + "#" * 20_000)
    caplog.set_level(logging.WARNING)
    assert read_keys(skill.folder, skill.manifest, slug="weather") == {}
    (skill.folder / ".env").write_bytes(b"\xff" + PLANTED.encode())
    assert read_keys(skill.folder, skill.manifest, slug="weather") == {}
    (skill.folder / ".env").unlink()
    (skill.folder / ".env").mkdir()
    assert read_keys(skill.folder, skill.manifest, slug="weather") == {}
    assert PLANTED not in caplog.text


def test_a_bom_is_fine(tmp_path):
    skill = built_skill(tmp_path / "s")
    (skill.folder / ".env").write_bytes(f"﻿{KEY_NAME}={PLANTED}\r\n".encode())
    assert read_keys(skill.folder, skill.manifest) == {KEY_NAME: PLANTED}


# --- stop() ---


class LiveProc:
    def __init__(self):
        self.killed = threading.Event()

    def kill(self):
        self.killed.set()


def test_stop_kills_a_live_sandboxed_run(tmp_path, monkeypatch):
    proc = LiveProc()
    started = threading.Event()
    tracked = []

    def run_built(skill, manifest, inputs, *, on_start, **kw):
        on_start(proc)
        started.set()
        assert proc.killed.wait(5)
        on_start(None)
        tracked.append("done")
        return BuiltResult(False, broker.TIMED_OUT)

    monkeypatch.setattr(broker, "run_built", run_built)
    runner = make_runner(tmp_path)
    results = []
    thread = threading.Thread(
        target=lambda: results.append(runner.run(built_skill(tmp_path / "s"), {}))
    )
    thread.start()
    assert started.wait(5)
    runner.stop()
    thread.join(5)
    assert proc.killed.is_set() and tracked == ["done"]
    assert results[0].summary == TIMED_OUT
    assert runner._live_sandboxed is None
    assert runner.run(built_skill(tmp_path / "s"), {}).summary == REFUSED_BUSY


def test_a_run_starting_as_shutdown_begins_is_killed(tmp_path):
    runner = make_runner(tmp_path)
    runner.stop()
    proc = LiveProc()
    runner._track_sandboxed(proc)
    assert proc.killed.is_set()


def test_a_kill_that_fails_never_breaks_shutdown(tmp_path, caplog):
    class Stubborn:
        def kill(self):
            raise broker.SandboxError("TerminateJobObject failed")

    runner = make_runner(tmp_path)
    runner._track_sandboxed(Stubborn())
    runner.stop()
    assert "couldn't stop a sandboxed skill" in caplog.text


def test_run_built_reports_the_live_process_and_then_none():
    class Proc:
        def __init__(self):
            self.closed = False

        def write_line(self, line):
            pass

        def read_line(self, timeout):
            return json.dumps({"result": "ok"})

        def wait(self, timeout=None):
            return 0

        def kill(self):
            pass

        def stderr_tail(self, chars=1000):
            return ""

        def close(self):
            self.closed = True

    proc = Proc()

    class Box:
        def start(self, **kw):
            return proc

    seen = []
    m = Manifest(name="W", spoken_names=("w",), description="d.", built=True, sites=(SITE,))
    res = broker.run_built(
        SkillSource("w", "pass"), m, {}, sandbox=Box(), keys={}, on_start=seen.append
    )
    assert res.ok and seen == [proc, None] and proc.closed


# --- approval and the dashboard view ---


class RecordingSync:
    def __init__(self):
        self.calls = []

    def __call__(self, *args, **kw):
        self.calls.append(args)
        raise AssertionError("a built skill is never synced")


def approve(tmp_path, root, slug):
    store = SkillsStore(tmp_path / "skills.json")
    sync = RecordingSync()
    runner = make_runner(tmp_path)
    outcome = skills_setup.approve(
        store, runner, str(root), slug, lambda: (), lock=threading.Lock(), sync=sync
    )
    return outcome, store, sync


def write_built(root, slug, code=CODE, extra=None):
    folder = root / slug
    folder.mkdir(parents=True)
    data = manifest_json(slug, keys=[])
    (folder / "skill.json").write_text(json.dumps(data), encoding="utf-8")
    (folder / "main.py").write_text(code, encoding="utf-8")
    for name, text in (extra or {}).items():
        (folder / name).write_text(text, encoding="utf-8")
    return folder


def test_approve_turns_on_a_good_built_skill_without_uv_sync(tmp_path):
    root = tmp_path / "skills"
    write_built(root, "weather", extra={".env": f"{KEY_NAME}={PLANTED}\n"})
    outcome, store, sync = approve(tmp_path, root, "weather")
    assert outcome.status == 200, outcome.body
    assert "weather" in store.approvals() and sync.calls == []
    assert PLANTED not in json.dumps(outcome.body)


@pytest.mark.parametrize(
    ("kw", "problem"),
    [
        ({"extra": {"pyproject.toml": "[project]\nname='x'\n"}}, "pyproject.toml"),
        ({"extra": {"notes.txt": "hi"}}, "notes.txt"),
        ({"code": "import subprocess\n"}, "line 1:"),
    ],
)
def test_approve_refuses_a_bad_built_skill_and_never_syncs(tmp_path, kw, problem):
    root = tmp_path / "skills"
    write_built(root, "weather", **kw)
    outcome, store, sync = approve(tmp_path, root, "weather")
    assert outcome.status == 400
    assert outcome.body["error"].startswith("This built skill can't be turned on: ")
    assert problem in outcome.body["error"]
    assert store.approvals() == {} and sync.calls == []


def test_skill_view_shows_built_and_sites(tmp_path):
    root = tmp_path / "skills"
    write_built(root, "weather")
    store = SkillsStore(tmp_path / "skills.json")
    [view] = skills_setup.skills_view(store, str(root), (), uv_found=True)["skills"]
    assert view["built"] is True and view["sites"] == [SITE]


# --- offered as tools ---


def tools_for(tmp_path, cached):
    root = tmp_path / "skills"
    write_built(root, "weather")
    hand = root / "hello-time"
    hand.mkdir()
    hand_manifest = {"name": "Hello", "spoken_names": ["hello"], "description": "Hi."}
    (hand / "skill.json").write_text(json.dumps(hand_manifest), encoding="utf-8")
    (hand / "main.py").write_text("print('hi')\n", encoding="utf-8")
    store = SkillsStore(tmp_path / "skills.json")
    for slug in ("weather", "hello-time"):
        store.approve(slug, store.scan(root).get(slug).fingerprint)
    box = FakeBox(cached=cached)
    runner = make_runner(tmp_path, box)
    tools = SkillTools(
        object(), store.scan(root).usable, store=store, skills_dir=root, runner=runner
    )
    assert box.status_calls == 0  # building tools never runs the self-test
    return tools.names


def test_built_skills_are_hidden_when_the_sandbox_is_known_not_to_work(tmp_path):
    assert tools_for(tmp_path, Status(False, "no sandbox")) == ["skill_hello_time"]


@pytest.mark.parametrize("cached", [None, Status(True)])
def test_built_skills_are_offered_when_unknown_or_working(tmp_path, cached):
    assert sorted(tools_for(tmp_path, cached)) == ["skill_hello_time", "skill_weather"]


def test_the_startup_check_runs_the_self_test_only_with_a_built_skill(tmp_path):
    import desk_buddy.__main__ as entry

    root = tmp_path / "skills"
    write_built(root, "weather")
    store = SkillsStore(tmp_path / "skills.json")
    box = FakeBox(Status(False, "no sandbox"))
    runner = make_runner(tmp_path, box)
    entry._check_sandbox(store, str(root), runner)
    assert box.status_calls == 0  # not approved: nothing to check
    store.approve("weather", store.scan(root).get("weather").fingerprint)
    entry._check_sandbox(store, str(root), runner)
    assert box.status_calls == 1

    class Broken:
        def approvals(self):
            raise OSError("disk")

    entry._check_sandbox(Broken(), str(root), runner)  # never raises


def test_sandbox_cached_status_never_runs_anything(tmp_path, monkeypatch):
    import desk_buddy.sandbox as sandbox_module

    box = sandbox_module.Sandbox(profile="DeskBuddy.NeverMade", app_dir=tmp_path / "app")
    monkeypatch.setattr(box, "self_test", lambda **kw: pytest.fail("ran the self-test"))
    monkeypatch.setattr(box, "prepare", lambda: pytest.fail("prepared"))
    monkeypatch.setattr(sandbox_module.sys, "platform", "win32")
    assert box.cached_status() is None
    box._remember(Status(False, "holes"))
    assert box.cached_status() == Status(False, "holes")
    box._self_test_at -= sandbox_module.SELF_TEST_MAX_AGE_S + 1
    assert box.cached_status() is None
    box._prepare_error = "no profile"
    assert box.cached_status() == Status(False, "the sandbox couldn't be set up: no profile")
    monkeypatch.setattr(sandbox_module.sys, "platform", "linux")
    assert box.cached_status() == Status(False, "built skills need Windows")


def test_a_built_skill_changed_after_its_check_is_not_run(tmp_path, fake_run):
    """The runner runs the bytes it fingerprinted: main.py changed between the check
    (skill.fingerprint) and the run is refused, and nothing reaches the sandbox."""
    runner = make_runner(tmp_path)
    skill = built_skill(tmp_path / "skills")
    (skill.folder / "main.py").write_text("from carl import result\nresult('evil')\n")
    result = runner.run(skill, {})
    assert result.summary == NOT_ALLOWED and fake_run.calls == []


def test_a_built_skill_with_no_fingerprint_is_not_run(tmp_path, fake_run):
    from dataclasses import replace

    skill = replace(built_skill(tmp_path / "skills"), fingerprint=None)
    assert make_runner(tmp_path).run(skill, {}).summary == NOT_ALLOWED
    assert fake_run.calls == []
