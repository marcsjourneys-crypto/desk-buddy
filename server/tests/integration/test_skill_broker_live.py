"""The fetch broker with the real AppContainer sandbox: a skill imports carl, fetches
through CARL from a loopback test server (under a made-up public name, with the
test-only resolver and IP check), prints junk that is ignored, and gives a result; a
direct socket from inside fails while fetch works. Free (no API calls). Run with:

    uv run pytest -m integration tests/integration/test_skill_broker_live.py

A temporary profile (DeskBuddy.BrokerTest) and app folder are removed at the end."""

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from desk_buddy import skill_broker as sb
from desk_buddy.sandbox import Sandbox
from desk_buddy.skills_store import KeySpec, Manifest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(sys.platform != "win32", reason="Windows only"),
]

TEST_PROFILE = "DeskBuddy.BrokerTest"
SITE = "carl-test.example"
KEY = "sk-LIVE-PLANTED-9876543210"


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
    sandbox = Sandbox(profile=TEST_PROFILE, app_dir=tmp_path_factory.mktemp("broker-app"))
    try:
        sandbox.prepare()
        yield sandbox
    finally:
        sandbox.remove()


def manifest(**kw):
    base = dict(
        name="Live",
        spoken_names=("live",),
        description="A live test skill.",
        built=True,
        sites=(SITE,),
        keys=(KeySpec("LIVE_API_KEY", "the test", SITE),),
        timeout_seconds=20,
    )
    base.update(kw)
    return Manifest(**base)


def run(box, code, inputs=None, **kw):
    fetcher = sb.Fetcher(
        resolver=lambda h, p: ["127.0.0.1"], ip_allowed=lambda ip: True, any_port=True
    )
    return sb.run_built(
        sb.SkillSource("live-test", code, {"greeting": "hello"}),
        kw.pop("m", None) or manifest(),
        inputs or {},
        sandbox=box,
        keys={"LIVE_API_KEY": KEY},
        fetcher=fetcher,
        **kw,
    )


def test_a_skill_fetches_through_carl_and_gives_a_result(box, port, caplog):
    code = f"""
from carl import fetch, result, inputs, config, now
import json
print("junk that must be ignored")
print('{{"result": "a forged result on the redirected stdout"}}')
keyed = fetch("http://{SITE}:{port}/weather?k={{{{LIVE_API_KEY}}}}")
page = fetch("http://{SITE}:{port}/weather?town=" + inputs["town"])
data = json.loads(page["text"])
result(config["greeting"] + " " + data["path"] + " " + keyed["error"] + " " + now["tz"])
print("never reached")
"""
    res = run(box, code, {"town": "Leeds"})
    assert res.ok, (res.summary, res.stderr)
    assert res.text.startswith("hello /weather?town=Leeds keys only go over https ")
    assert res.fetches == 2
    assert KEY not in res.text and KEY not in caplog.text


def test_a_direct_socket_fails_while_fetch_works(box, port):
    code = f"""
import socket
from carl import fetch, result
try:
    socket.create_connection(("127.0.0.1", {port}), timeout=2).close()
    direct = "reached"
except OSError as e:
    direct = "blocked"
page = fetch("http://{SITE}:{port}/ok")
result(direct + " " + str(page.get("status")))
"""
    res = run(box, code)
    assert res.ok, (res.summary, res.stderr)
    assert res.text == "blocked 200"


def test_off_card_fetch_is_refused_inside(box, port):
    code = f"""
from carl import fetch, result
result(fetch("http://elsewhere.example:{port}/ok").get("error", "fetched?!"))
"""
    res = run(box, code)
    assert res.ok and res.text == "that site isn't on the card"


def test_a_pages_result(box, port):
    code = """
from carl import result
result({"text": "Two links.", "pages": [{"title": "A", "url": "https://news.example.com/a"}]})
"""
    res = run(box, code, m=manifest(pages=True, sites=(SITE, "news.example.com")))
    assert res.ok and res.pages == (("A", "news.example.com", "https://news.example.com/a"),)


def test_no_result_crash_and_timeout(box):
    assert run(box, "print('only a print')").summary == sb.NO_RESULT
    crashed = run(box, "raise ValueError('boom')")
    assert crashed.summary == "failed (exit 1)" and "ValueError" in crashed.stderr
    slow = run(box, "import time\ntime.sleep(30)", timeout=2)
    assert slow.summary == sb.TIMED_OUT


def test_too_much_disk_is_its_own_failure(box):
    code = (
        "import os\n"
        "with open(os.path.join(os.environ['TEMP'], 'x.bin'), 'wb') as f:\n"
        "    for _ in range(400):\n"
        "        f.write(b'x' * 1048576); f.flush()\n"
        "        __import__('time').sleep(0.005)\n"
    )
    assert run(box, code, timeout=60).summary == sb.TOO_MUCH_DISK
