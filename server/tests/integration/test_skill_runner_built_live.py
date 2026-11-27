"""A built skill end to end through SkillRunner.run in the real AppContainer sandbox: the
runner checks the files and code, runs the self-test, reads the declared key from the
skill's .env and runs it with the broker, which fetches from a loopback test server
(under a made-up public name, through the runner's test-only fetcher). Free (no API
calls). Run with:

    uv run pytest -m integration tests/integration/test_skill_runner_built_live.py

A temporary profile (DeskBuddy.RunnerTest) and app folder are removed at the end."""

import json
import logging
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from desk_buddy import skill_broker as sb
from desk_buddy.sandbox import Sandbox
from desk_buddy.skills_store import inspect_skill
from desk_buddy.tools.skills import NOT_ALLOWED, TIMED_OUT, SkillRunner

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(sys.platform != "win32", reason="Windows only"),
]

TEST_PROFILE = "DeskBuddy.RunnerTest"
SITE = "carl-test.example.com"
KEY = "sk-RUNNER-LIVE-PLANTED-24680"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        body = json.dumps({"path": self.path, "key": self.headers.get("X-Api-Key")}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture(scope="module")
def port():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd.server_address[1]
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture(scope="module")
def box(tmp_path_factory):
    sandbox = Sandbox(profile=TEST_PROFILE, app_dir=tmp_path_factory.mktemp("runner-app"))
    try:
        yield sandbox
    finally:
        sandbox.remove()


@pytest.fixture
def runner(box, tmp_path):
    # Test only: a loopback server under a made-up public name.
    fetcher = sb.Fetcher(
        resolver=lambda h, p: ["127.0.0.1"], ip_allowed=lambda ip: True, any_port=True
    )
    return SkillRunner("unused-uv.exe", tmp_path / "app", sandbox=box, fetcher_for_tests=fetcher)


def write_skill(root, code, slug="live-weather", timeout=20):
    folder = root / slug
    folder.mkdir(parents=True)
    manifest = {
        "name": "Live weather",
        "spoken_names": ["live weather"],
        "description": "A live test skill.",
        "built": True,
        "sites": [SITE],
        "keys": [{"name": "LIVE_API_KEY", "where": "the test", "site": SITE}],
        "timeout_seconds": timeout,
        "inputs": {"choices": {"town": {"options": ["leeds", "york"], "default": "leeds"}}},
    }
    (folder / "skill.json").write_text(json.dumps(manifest), encoding="utf-8")
    (folder / "main.py").write_text(code, encoding="utf-8")
    (folder / ".env").write_text(f"LIVE_API_KEY={KEY}\nOTHER=nope\n", encoding="utf-8")
    skill = inspect_skill(folder)
    assert skill.valid, skill.errors
    return skill


def test_a_built_skill_runs_through_the_runner_in_the_sandbox(runner, port, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    code = f"""
import json
from carl import fetch, result, inputs
keyed = fetch("http://{SITE}:{port}/w", {{"X-Api-Key": "{{{{LIVE_API_KEY}}}}"}})
page = fetch("http://{SITE}:{port}/w?town=" + inputs["town"])
data = json.loads(page["text"])
result("Weather for " + data["path"] + " with " + str(data["key"]) + "; " + keyed["error"])
"""
    skill = write_skill(tmp_path / "skills", code)
    result = runner.run(skill, {"town": "york"})
    assert result.ok, (result.summary, caplog.text[-2000:])
    assert result.text == (
        '<untrusted source="skill:live-weather">\n'
        "Weather for /w?town=york with None; keys only go over https\n</untrusted>"
    )
    assert KEY not in result.text and KEY not in caplog.text
    assert f"live-weather fetched {SITE} -> 200" in caplog.text


def test_a_direct_socket_and_reading_files_fail_inside(runner, port, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP-SECRET", encoding="utf-8")
    # The code check (advice) would refuse `import socket`; this gets past it, and the
    # sandbox must still block it at run time.
    code = f"""
from carl import result
socket = __import__("so" + "cket")
out = []
try:
    socket.create_connection(("127.0.0.1", {port}), timeout=2).close()
    out.append("socket reached")
except OSError:
    out.append("socket blocked")
try:
    out.append(open({str(secret)!r}).read())
except OSError:
    out.append("file blocked")
result(" ".join(out))
"""
    result = runner.run(write_skill(tmp_path / "skills", code), {})
    assert result.ok, result.summary
    assert "socket blocked file blocked" in result.text
    assert "TOP-SECRET" not in result.text


def test_bad_code_never_starts_and_stop_kills_a_live_run(runner, tmp_path):
    bad = write_skill(tmp_path / "bad", "import subprocess\n")
    assert runner.run(bad, {}).summary == NOT_ALLOWED

    slow = write_skill(tmp_path / "slow", "import time\ntime.sleep(60)\n", timeout=60)
    results = []
    thread = threading.Thread(target=lambda: results.append(runner.run(slow, {})))
    started = time.monotonic()
    thread.start()
    deadline = time.monotonic() + 20
    while runner._live_sandboxed is None and time.monotonic() < deadline:
        time.sleep(0.05)
    assert runner._live_sandboxed is not None
    runner.stop()
    thread.join(15)
    assert not thread.is_alive() and time.monotonic() - started < 30
    [result] = results
    assert not result.ok and result.summary != TIMED_OUT
    assert result.summary.startswith("failed (exit ")  # killed, not timed out
    assert runner._live_sandboxed is None
