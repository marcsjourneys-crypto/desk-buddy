"""The fetch broker: the loader and the `carl` helper, every fetch rule, and the run's
results. The loop runs against a fake sandbox process; real connections go to a loopback
HTTP server under a made-up public name, with a test-only resolver and IP check. Nothing
here reaches the internet."""

from __future__ import annotations

import io
import json
import logging
from datetime import UTC, datetime, timedelta, timezone

import pytest

from desk_buddy import skill_broker as sb
from desk_buddy.sandbox import SandboxBusy, SandboxError, SandboxProtocolError
from desk_buddy.skills_store import KeySpec, Manifest

SITE = "carl-test.example"
OTHER = "other-test.example"
KEY = "sk-PLANTED-0123456789abcdef"
KEY_NAME = "TEST_API_KEY"


def manifest(**kw) -> Manifest:
    base = dict(
        name="Test",
        spoken_names=("test",),
        description="A test skill.",
        recipe=True,
        sites=(SITE, OTHER),
        keys=(KeySpec(KEY_NAME, "the test site", SITE),),
        timeout_seconds=30,
    )
    base.update(kw)
    return Manifest(**base)


PH = "{{" + KEY_NAME + "}}"


# --- the bootstrap, as a unit ---


def make_carl(m=None, replies=(), exit_codes=None):
    ns = {"__name__": "__test__"}
    exec(compile(sb.BOOT, "<boot>", "exec"), ns)
    out = io.StringIO()
    inp = io.StringIO("".join(json.dumps(r) + "\n" for r in replies))
    codes = [] if exit_codes is None else exit_codes
    carl = ns["_make_carl"](m or {}, inp, out, codes.append)
    return carl, out, codes


def test_the_loader_is_one_line():
    assert "\n" not in sb.LOADER and "\r" not in sb.LOADER and "\0" not in sb.LOADER
    compile(sb.LOADER, "<loader>", "exec")


def test_boot_does_nothing_when_not_run_as_carl():
    ns = {"__name__": "__test__"}
    exec(compile(sb.BOOT, "<boot>", "exec"), ns)
    assert "carl" not in ns


def test_carl_module_exposes_inputs_config_now():
    m = {"inputs": {"town": "Leeds"}, "config": {"units": "c"}, "now": {"tz": "GMT"}}
    carl, _, _ = make_carl(m)
    assert carl.inputs == {"town": "Leeds"}
    assert carl.config == {"units": "c"}
    assert carl.now == {"tz": "GMT"}
    assert set(carl.__all__) == {"fetch", "result", "inputs", "config", "now"}


def test_carl_module_bad_fields_become_empty_dicts():
    carl, _, _ = make_carl({"inputs": [1], "config": "x"})
    assert carl.inputs == {} and carl.config == {} and carl.now == {}


def test_fetch_writes_a_request_and_reads_the_reply():
    carl, out, _ = make_carl(replies=[{"status": 200, "text": "hi"}])
    assert carl.fetch("https://x.example/a", {"Accept": "text/plain"}) == {
        "status": 200,
        "text": "hi",
    }
    assert json.loads(out.getvalue()) == {
        "fetch": "https://x.example/a",
        "headers": {"Accept": "text/plain"},
    }


def test_fetch_checks_its_arguments_without_writing():
    carl, out, _ = make_carl()
    assert "error" in carl.fetch(42)
    assert "error" in carl.fetch("https://x.example", {"a": 1})
    assert "error" in carl.fetch("https://x.example", ["nope"])
    assert out.getvalue() == ""


def test_fetch_with_no_answer_or_junk():
    carl, _, _ = make_carl()
    assert carl.fetch("https://x.example") == {"error": "CARL didn't answer"}
    ns = {"__name__": "__test__"}
    exec(compile(sb.BOOT, "<boot>", "exec"), ns)
    carl = ns["_make_carl"]({}, io.StringIO("not json\n[1]\n"), io.StringIO(), lambda c: None)
    assert "error" in carl.fetch("https://x.example")
    assert "error" in carl.fetch("https://x.example")


def test_result_writes_once_and_finishes():
    carl, out, codes = make_carl()
    carl.result("It's sunny.")
    carl.result("again")
    assert out.getvalue() == json.dumps({"result": "It's sunny."}) + "\n"
    assert codes == [0]
    assert "error" in carl.fetch("https://x.example")  # after the result


def test_result_that_isnt_json_raises_in_the_skill():
    carl, out, codes = make_carl()
    with pytest.raises(TypeError):
        carl.result(object())
    assert out.getvalue() == "" and codes == []
    carl.result({"text": "t", "pages": []})
    assert json.loads(out.getvalue()) == {"result": {"text": "t", "pages": []}}


def test_a_result_with_the_key_at_the_cut():
    text = "y" * (sb.STDOUT_READ_LIMIT - 5) + KEY
    res, _, _ = run([json.dumps({"result": text})])
    assert res.text == ("y" * (sb.STDOUT_READ_LIMIT - 5) + PH)[: sb.STDOUT_READ_LIMIT]
    assert "sk-" not in res.text


# --- the run, against a fake sandbox ---


class FakeProc:
    def __init__(self, script, exit_code=0, stderr="", timed_out=False):
        self.script = list(script)
        self.writes: list[str] = []
        self.exit_code = exit_code
        self.stderr = stderr
        self.timed_out = timed_out
        self.killed = False
        self.closed = False

    def write_line(self, line):
        assert "\n" not in line
        self.writes.append(line)

    def read_line(self, timeout):
        if not self.script:
            return None
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            return item(self)
        return item

    def wait(self, timeout=None):
        return self.exit_code

    def kill(self):
        self.killed = True

    def stderr_tail(self, chars=1000):
        return self.stderr[-chars:]

    def close(self):
        self.closed = True


class FakeSandbox:
    def __init__(self, proc=None, error=None):
        self.proc = proc
        self.error = error
        self.calls = []

    def start(self, *, loader=sb.LOADER, timeout=None):
        self.calls.append((loader, timeout))
        if self.error:
            raise self.error
        return self.proc


class FakeFetcher(sb.Fetcher):
    def __init__(self):
        super().__init__()
        self.urls = []

    def fetch(self, url, headers, *, sites, deadline, before_hop=None):
        self.urls.append((url, dict(headers)))
        return sb.Fetched(200, "text/plain", b"page text", False, url, SITE, False)


def source(code="pass", config=None):
    return sb.SkillSource("test-skill", code, config or {})


def run(script, m=None, keys=None, fetcher=None, **proc_kw):
    proc = FakeProc(script, **proc_kw)
    box = FakeSandbox(proc)
    fixed = datetime(2026, 11, 27, 9, 30, tzinfo=timezone(timedelta(hours=1), "CET"))
    res = sb.run_built(
        source("print('hi')", {"units": "c"}),
        m or manifest(),
        {"town": "Leeds"},
        sandbox=box,
        keys={KEY_NAME: KEY} if keys is None else keys,
        fetcher=fetcher or FakeFetcher(),
        clock=lambda: fixed,
    )
    return res, proc, box


def test_the_first_line_and_the_loader():
    res, proc, box = run([json.dumps({"result": "ok"})])
    assert box.calls == [(sb.LOADER, 30.0)]
    first = json.loads(proc.writes[0])
    assert first["boot"] == sb.BOOT and first["code"] == "print('hi')"
    assert first["inputs"] == {"town": "Leeds"} and first["config"] == {"units": "c"}
    assert first["now"] == {
        "local": "2026-11-27T09:30:00+01:00",
        "tz": "CET",
        "utc_offset_minutes": 60,
    }
    assert KEY not in proc.writes[0]
    assert proc.closed


def test_now_info_for_naive_and_utc():
    info = sb.now_info(lambda: datetime(2026, 1, 1, 12, 0, tzinfo=UTC))
    assert info == {"local": "2026-01-01T12:00:00+00:00", "tz": "UTC", "utc_offset_minutes": 0}
    assert set(sb.now_info()) == {"local", "tz", "utc_offset_minutes"}


def test_a_plain_result():
    res, _, _ = run([json.dumps({"result": "It's 12 degrees."})])
    assert res == sb.BuiltResult(True, sb.OK, "It's 12 degrees.", exit_code=0)


def test_a_long_result_is_cut():
    res, _, _ = run([json.dumps({"result": "x" * 50_000})])
    assert res.ok and len(res.text) == sb.STDOUT_READ_LIMIT


def test_a_result_that_isnt_text_is_bad_output():
    res, _, _ = run([json.dumps({"result": {"text": "t", "pages": []}})])
    assert not res.ok and res.summary == sb.BAD_OUTPUT


def test_a_pages_result():
    value = {
        "text": "Three headlines.",
        "pages": [
            {"title": "One\u200b", "url": "https://news.example.com/1"},
            {"title": "Local", "url": "http://127.0.0.1/x"},
            {"title": "Three", "url": "https://news.example.com/3"},
        ],
    }
    news = manifest(pages=True, sites=(SITE, "news.example.com"))
    res, _, _ = run([json.dumps({"result": value})], m=news)
    assert res.ok and res.text == "Three headlines."
    assert res.pages == (
        ("One", "news.example.com", "https://news.example.com/1"),
        ("", "", ""),
        ("Three", "news.example.com", "https://news.example.com/3"),
    )


def test_built_pages_only_from_the_card_and_never_with_a_key(caplog):
    value = {
        "text": "Links.",
        "pages": [
            {"title": "Off the card", "url": "https://elsewhere.example.com/1"},
            {"title": f"Mine {KEY}", "url": f"https://{SITE}/2"},
            {"title": "With the key", "url": f"https://{SITE}/3?k={KEY}"},
            {"title": "Trailing dot", "url": f"https://{SITE.upper()}./4"},
            {"title": "Last, off", "url": "https://elsewhere.example.com/5"},
        ],
    }
    res, _, _ = run([json.dumps({"result": value})], m=manifest(pages=True))
    assert res.ok
    assert res.pages == (
        ("", "", ""),
        (f"Mine {PH}", SITE, f"https://{SITE}/2"),
        ("", "", ""),
        ("Trailing dot", f"{SITE}.", f"https://{SITE.upper()}./4"),
    )
    assert "dropped 3 pages" in caplog.text
    assert KEY not in caplog.text


@pytest.mark.parametrize(
    "value",
    [
        "just text",
        {"text": "t"},
        {"text": "t", "pages": [], "extra": 1},
        {"text": 1, "pages": []},
        {"text": "t", "pages": [{"title": "a"}]},
        {"text": "t" * 70_000, "pages": []},
    ],
)
def test_bad_pages_results(value):
    res, _, _ = run([json.dumps({"result": value})], m=manifest(pages=True))
    assert not res.ok and res.summary == sb.BAD_OUTPUT


def test_fetches_are_served_and_stray_lines_ignored(caplog):
    caplog.set_level(logging.DEBUG, logger="desk_buddy.skill_broker")
    fetcher = FakeFetcher()
    script = [
        "some junk the skill printed",
        "more junk",
        json.dumps({"fetch": f"https://{SITE}/a", "headers": {}}),
        json.dumps({"fetch": f"https://{SITE}/b"}),
        json.dumps({"other": 1}),
        "[1, 2]",
        json.dumps({"result": "done", "x": 1}),  # not a result: ignored
        json.dumps({"result": "done"}),
    ]
    res, proc, _ = run(script, fetcher=fetcher)
    assert res.ok and res.text == "done" and res.fetches == 2
    assert [u for u, _ in fetcher.urls] == [f"https://{SITE}/a", f"https://{SITE}/b"]
    replies = [json.loads(w) for w in proc.writes[1:]]
    assert replies == [
        {
            "status": 200,
            "text": "page text",
            "content_type": "text/plain",
            "url": f"https://{SITE}/a",
        },
        {
            "status": 200,
            "text": "page text",
            "content_type": "text/plain",
            "url": f"https://{SITE}/b",
        },
    ]
    assert caplog.text.count("isn't for CARL") == 1


def test_a_bad_fetch_message_gets_an_error_reply():
    res, proc, _ = run(
        [json.dumps({"fetch": 5}), json.dumps({"fetch": "x", "headers": "no"}), None]
    )
    assert [json.loads(w) for w in proc.writes[1:]] == [
        {"error": "the address must be text"},
        {"error": "headers must be a dict of text names and text values"},
    ]
    assert res.summary == sb.NO_RESULT


def test_stray_prints_are_never_the_result():
    res, _, _ = run(["It's sunny", None], exit_code=0)
    assert not res.ok and res.summary == sb.NO_RESULT


def test_no_output_at_all_is_no_result():
    res, _, _ = run([None], exit_code=0, stderr="")
    assert res.summary == sb.NO_RESULT and res.exit_code == 0


def test_a_crash_is_failed_exit_with_stderr_for_the_log():
    res, _, _ = run([None], exit_code=1, stderr="Traceback ... NameError")
    assert res == sb.BuiltResult(
        False, "failed (exit 1)", exit_code=1, stderr="Traceback ... NameError"
    )


def test_a_read_timeout_kills_and_is_timed_out():
    res, proc, _ = run([TimeoutError()])
    assert res.summary == sb.TIMED_OUT and proc.killed


def test_the_watchdog_ending_the_run_is_timed_out():
    res, _, _ = run([None], exit_code=9, timed_out=True)
    assert res.summary == sb.TIMED_OUT


def test_overflow_is_bad_output():
    res, _, _ = run([SandboxProtocolError("too much")])
    assert res.summary == sb.BAD_OUTPUT


def test_sandbox_busy_or_unavailable():
    m = manifest()
    busy = sb.run_built(source(), m, {}, sandbox=FakeSandbox(error=SandboxBusy("busy")), keys={})
    assert busy.summary == sb.BUSY
    down = sb.run_built(
        source(), m, {}, sandbox=FakeSandbox(error=SandboxError("no Windows")), keys={}
    )
    assert down.summary == sb.UNAVAILABLE and not down.ok


def test_a_write_to_an_ended_process_is_fine():
    class Ended(FakeProc):
        def write_line(self, line):
            raise SandboxError("stopped")

    proc = Ended([None], exit_code=3)
    res = sb.run_built(source(), manifest(), {}, sandbox=FakeSandbox(proc), keys={})
    assert res.summary == "failed (exit 3)"


def test_load_source(tmp_path):
    (tmp_path / "main.py").write_bytes(b"print(1)\n")
    src = sb.load_source(tmp_path)
    assert src == sb.SkillSource(tmp_path.name, "print(1)\n", {})
    (tmp_path / "config.json").write_text('{"units": "c"}', encoding="utf-8")
    assert sb.load_source(tmp_path, "s").config == {"units": "c"}
    (tmp_path / "config.json").write_text("[1]", encoding="utf-8")
    with pytest.raises(ValueError):
        sb.load_source(tmp_path)
    (tmp_path / "config.json").write_text("{", encoding="utf-8")
    with pytest.raises(ValueError):
        sb.load_source(tmp_path)
    (tmp_path / "config.json").unlink()
    (tmp_path / "main.py").write_bytes(b"\xff\xfe")
    with pytest.raises(ValueError):
        sb.load_source(tmp_path)


def test_an_unreadable_skill_is_invalid(tmp_path):
    res = sb.run_built(tmp_path, manifest(), {}, sandbox=FakeSandbox(FakeProc([])), keys={})
    assert res.summary == sb.INVALID


def test_the_key_is_scrubbed_from_results_and_logs(caplog):
    caplog.set_level(logging.DEBUG)

    class Echo(FakeFetcher):
        def fetch(self, url, headers, **kw):
            return sb.Fetched(200, "text/plain", f"echo {KEY}".encode(), False, url, SITE, False)

    script = [
        json.dumps({"fetch": f"https://{SITE}/?k={{{{{KEY_NAME}}}}}"}),
        lambda p: f"junk {KEY}",  # can't happen (it never gets the key), but scrubbed
        json.dumps({"result": f"the key is {KEY}"}),
    ]
    res, proc, _ = run(script, fetcher=Echo())
    assert KEY not in res.text and KEY not in "".join(proc.writes) and KEY not in caplog.text


def test_the_stderr_tail_is_scrubbed():
    res, _, _ = run([None], exit_code=1, stderr=f"Traceback: echoed {KEY} and done")
    assert res.stderr == "Traceback: echoed {{TEST_API_KEY}} and done"
    bad, _, _ = run([json.dumps({"result": 5})], stderr=f"x {KEY}")
    assert bad.summary == sb.BAD_OUTPUT and KEY not in bad.stderr


def test_a_run_stopped_for_disk_is_too_much_disk():
    proc = FakeProc([None], exit_code=9)
    proc.stopped = sb.DISK_STOP
    res = sb.run_built(source(), manifest(), {}, sandbox=FakeSandbox(proc), keys={})
    assert res.summary == sb.TOO_MUCH_DISK and not res.ok
