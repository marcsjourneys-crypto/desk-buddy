"""The fetch broker: the loader and the `carl` helper, every fetch rule, and the run's
results. The loop runs against a fake sandbox process; real connections go to a loopback
HTTP server under a made-up public name, with a test-only resolver and IP check. Nothing
here reaches the internet."""

from __future__ import annotations

import io
import json
import logging
import threading
import time
from datetime import UTC, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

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
        built=True,
        sites=(SITE, OTHER),
        keys=(KeySpec(KEY_NAME, "the test site"),),
        timeout_seconds=30,
    )
    base.update(kw)
    return Manifest(**base)


# --- a loopback test server ---


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # quiet
        pass

    def _send(self, status, body=b"", ctype="text/plain; charset=utf-8", headers=()):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Set-Cookie", "secret=never-passed-back")
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        port = self.server.server_address[1]
        path = self.path if self.path.startswith("/echo") else self.path.split("?")[0]
        if path == "/ok":
            self._send(200, "hello from the site ✓".encode())
        elif path == "/latin":
            self._send(200, "café".encode("latin-1"), "text/plain; charset=ISO-8859-1")
        elif path == "/badcharset":
            self._send(200, "naïve".encode(), "text/plain; charset=no-such-charset")
        elif path == "/nocharset":
            self._send(200, "naïve".encode(), "application/json")
        elif path == "/big":
            self._send(200, b"x" * (sb.MAX_BODY + 500_000))
        elif path.startswith("/echo"):
            seen = {k: v for k, v in self.headers.items()}
            body = json.dumps({"path": path, "headers": seen}).encode()
            self._send(200, body, "application/json")
        elif path == "/to-ok":
            self._send(302, headers=[("Location", "/ok")])
        elif path == "/to-other":
            self._send(302, headers=[("Location", f"http://{OTHER}:{port}/echo-other")])
        elif path == "/off-card":
            self._send(302, headers=[("Location", f"http://evil-test.example:{port}/ok")])
        elif path == "/to-userinfo":
            self._send(302, headers=[("Location", f"http://user:pw@{SITE}:{port}/ok")])
        elif path.startswith("/chain/"):
            n = int(path.rsplit("/", 1)[1])
            if n == 0:
                self._send(200, b"end of the chain")
            else:
                self._send(301, headers=[("Location", f"/chain/{n - 1}")])
        elif path == "/slow":
            time.sleep(3)
            self._send(200, b"late")
        else:
            self._send(404, b"not here")


@pytest.fixture(scope="module")
def server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd.server_address[1]
    httpd.shutdown()
    httpd.server_close()


def loopback_resolver(host, port):
    return ["127.0.0.1"]


def loop_fetcher(**kw):
    # Test only: the made-up names go to loopback, and loopback counts as allowed.
    return sb.Fetcher(resolver=loopback_resolver, ip_allowed=lambda ip: True, **kw)


def session(fetcher=None, keys=None, m=None, logger=None, deadline=None):
    return sb.FetchSession(
        "test-skill",
        m or manifest(),
        {KEY_NAME: KEY} if keys is None else keys,
        fetcher or loop_fetcher(),
        deadline=deadline or time.monotonic() + 30,
        logger=logger,
    )


def url(port, path="/ok", host=SITE):
    return f"http://{host}:{port}{path}"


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


# --- the address checks ---


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.1.2.3",
        "192.168.0.1",
        "172.16.0.1",
        "169.254.169.254",
        "100.64.0.1",
        "0.0.0.0",
        "224.0.0.1",
        "240.0.0.1",
        "255.255.255.255",
        "::1",
        "::",
        "fd00::1",
        "fe80::1",
        "fe80::1%12",
        "fec0::1",
        "ff02::1",
        "::ffff:192.168.0.1",
        "::ffff:127.0.0.1",
        "2002:c0a8:0001::1",  # 6to4 of 192.168.0.1
        "64:ff9b::a00:1",  # NAT64 of 10.0.0.1
        "2001:db8::1",
        "not an ip",
    ],
)
def test_non_public_ips_are_refused(address):
    assert not sb.is_public_ip(address)


@pytest.mark.parametrize("address", ["93.184.215.14", "1.1.1.1", "2606:4700:4700::1111"])
def test_public_ips_are_allowed(address):
    assert sb.is_public_ip(address)


def test_check_target_rules():
    t = sb.check_target(f"https://{SITE.upper()}./a/b?q=1#frag", [SITE])
    assert (t.scheme, t.host, t.port, t.path) == ("https", SITE, 443, "/a/b?q=1")
    assert sb.check_target(f"http://{SITE}", [SITE]).path == "/"
    assert sb.check_target(f"https://{SITE}/café", [SITE]).path == "/caf%C3%A9"
    for bad in [
        f"ftp://{SITE}/",
        f"https://user:pw@{SITE}/",
        f"https://{SITE}/" + "a" * sb.MAX_FETCH_URL,
        "https://evil.example/",
        f"https://{SITE}../",
        f"https://{SITE}/a b",
        "",
        None,
    ]:
        with pytest.raises(sb.FetchRefused):
            sb.check_target(bad, [SITE])
    with pytest.raises(sb.FetchRefused) as info:
        sb.check_target("https://evil.example/", [SITE])
    assert info.value.off_card


def test_a_long_address_under_2000_is_fine():
    sb.check_target(f"https://{SITE}/?q=" + "a" * 1500, [SITE])


# --- fetch rules against the loopback server ---


def test_a_plain_fetch(server, caplog):
    caplog.set_level(logging.INFO, logger="desk_buddy.skill_broker")
    reply = session().handle({"fetch": url(server), "headers": {}})
    assert reply == {
        "status": 200,
        "text": "hello from the site ✓",
        "content_type": "text/plain; charset=utf-8",
        "url": url(server),
    }
    assert f"Skills: test-skill fetched {SITE} -> 200" in caplog.text
    assert "over http" in caplog.text  # http is allowed, but noted
    assert "/ok" not in caplog.text  # the host only


def test_a_404_is_a_reply_not_an_error(server):
    reply = session().handle({"fetch": url(server, "/nope")})
    assert reply["status"] == 404 and reply["text"] == "not here"


def test_no_response_header_but_the_content_type_comes_back(server):
    reply = session().handle({"fetch": url(server)})
    assert set(reply) == {"status", "text", "content_type", "url"}
    assert "never-passed-back" not in json.dumps(reply)


def test_a_host_not_on_the_card_is_refused(server, caplog):
    reply = session().handle({"fetch": url(server, host="evil-test.example")})
    assert reply == {"error": "that site isn't on the card"}
    assert "fetch refused (that site isn't on the card)" in caplog.text
    assert "evil-test" not in caplog.text


@pytest.mark.parametrize(
    "address",
    [
        f"https://user:pw@{SITE}/",
        f"https://{SITE}/" + "a" * 2001,
        f"file://{SITE}/c:/x",
        f"https://{SITE}/a\r\nb",
    ],
)
def test_bad_addresses_are_refused(address):
    assert "error" in session().handle({"fetch": address})


@pytest.mark.parametrize(
    "found",
    [["10.0.0.5"], ["fd00::1"], ["::ffff:192.168.1.1"], ["93.184.215.14", "127.0.0.1"], []],
)
def test_a_name_resolving_to_a_private_ip_is_refused(found):
    connected = []

    class NoConnect(sb.Fetcher):
        def _get(self, *a, **kw):
            connected.append(True)
            raise AssertionError("must not connect")

    fetcher = NoConnect(resolver=lambda h, p: list(found))  # the production IP check
    reply = session(fetcher).handle({"fetch": f"https://{SITE}/"})
    assert "error" in reply and not connected


def test_the_connection_goes_to_the_checked_ip(monkeypatch):
    calls = []

    def fake_connect(address, timeout=None, *a, **kw):
        calls.append(address)
        raise ConnectionRefusedError

    monkeypatch.setattr(sb.socket, "create_connection", fake_connect)
    fetcher = sb.Fetcher(resolver=lambda h, p: ["93.184.215.14"])
    reply = session(fetcher).handle({"fetch": f"https://{SITE}/x"})
    assert calls == [("93.184.215.14", 443)]
    assert reply == {"error": "the site couldn't be reached"}


def test_https_wraps_with_the_host_name(monkeypatch):
    wrapped = []

    class FakeSock:
        def close(self):
            pass

    class FakeContext:
        def wrap_socket(self, sock, server_hostname=None):
            wrapped.append(server_hostname)
            raise sb.ssl.SSLCertVerificationError("bad cert")

    monkeypatch.setattr(sb.socket, "create_connection", lambda *a, **kw: FakeSock())
    fetcher = sb.Fetcher(resolver=lambda h, p: ["93.184.215.14"], ssl_context=FakeContext())
    reply = session(fetcher).handle({"fetch": f"https://{SITE}/x"})
    assert wrapped == [SITE]
    assert reply == {"error": "the site's certificate couldn't be checked"}


def test_the_default_tls_context_verifies():
    ctx = sb.Fetcher()._tls
    assert ctx.verify_mode == sb.ssl.CERT_REQUIRED and ctx.check_hostname


def test_a_redirect_on_the_card_is_followed(server):
    reply = session().handle({"fetch": url(server, "/to-ok")})
    assert reply["status"] == 200 and reply["url"] == url(server, "/ok")


def test_a_redirect_off_the_card_is_refused(server):
    reply = session().handle({"fetch": url(server, "/off-card")})
    assert reply == {"error": "redirected to a site that isn't on the card"}


def test_a_redirect_to_a_bad_address_is_refused(server):
    reply = session().handle({"fetch": url(server, "/to-userinfo")})
    assert reply["error"].startswith("redirected to an address that isn't allowed")


def test_redirect_chains(server):
    assert session().handle({"fetch": url(server, "/chain/3")})["text"] == "end of the chain"
    assert session().handle({"fetch": url(server, "/chain/4")}) == {"error": "too many redirects"}


def test_a_redirect_to_a_private_ip_is_refused(server):
    def resolver(host, port):
        return ["127.0.0.1"] if host == SITE else ["10.0.0.1"]

    fetcher = sb.Fetcher(resolver=resolver, ip_allowed=lambda ip: ip == "127.0.0.1")
    reply = session(fetcher).handle({"fetch": url(server, "/to-other")})
    assert reply == {"error": "the site's address isn't public"}


def test_key_headers_are_dropped_when_a_redirect_changes_host(server):
    reply = session().handle(
        {
            "fetch": url(server, "/to-other"),
            "headers": {"X-Api-Key": "{{" + KEY_NAME + "}}", "Accept": "text/plain"},
        }
    )
    seen = json.loads(reply["text"])["headers"]
    assert "X-Api-Key" not in seen and seen["Accept"] == "text/plain"


def test_too_many_fetches(server, caplog):
    s = session()
    for _ in range(sb.MAX_FETCHES):
        assert s.handle({"fetch": url(server)})["status"] == 200
    assert s.handle({"fetch": url(server)}) == {"error": "too many fetches"}
    assert s.handle({"fetch": url(server)}) == {"error": "too many fetches"}
    assert caplog.text.count("too many fetches") == 1


def test_a_big_body_is_truncated(server):
    reply = session().handle({"fetch": url(server, "/big")})
    assert reply["truncated"] is True and len(reply["text"]) == sb.MAX_BODY


def test_charsets(server):
    assert session().handle({"fetch": url(server, "/latin")})["text"] == "café"
    assert session().handle({"fetch": url(server, "/badcharset")})["text"] == "naïve"
    assert session().handle({"fetch": url(server, "/nocharset")})["text"] == "naïve"


def test_decode_body_replaces_bad_bytes():
    assert sb.decode_body(b"a\xffb", "text/plain") == "a\ufffdb"
    assert sb.decode_body(b"abc", "text/plain; charset=rot13") == "abc"


def test_a_slow_site_times_out(server):
    s = session(deadline=time.monotonic() + 1.0)
    assert s.handle({"fetch": url(server, "/slow")}) == {"error": "the site took too long"}


def test_headers_go_through_with_a_default_user_agent(server):
    reply = session().handle(
        {"fetch": url(server, "/echo"), "headers": {"accept": "application/json", "X-Mode": "1"}}
    )
    seen = json.loads(reply["text"])["headers"]
    assert seen["accept"] == "application/json" and seen["X-Mode"] == "1"
    assert seen["User-Agent"] == sb.USER_AGENT
    assert seen["Host"] == f"{SITE}:{server}"
    custom = session().handle({"fetch": url(server, "/echo"), "headers": {"User-Agent": "Mine"}})
    assert json.loads(custom["text"])["headers"]["User-Agent"] == "Mine"


@pytest.mark.parametrize(
    "headers",
    [
        {"Cookie": "a=b"},
        {"Host": "evil.example"},
        {"X-" + "a" * 41: "1"},
        {"Accept": "a\r\nX-Evil: 1"},
        {"Accept": "a\nb"},
        {"Accept": "a\u2028b"},
        {"Accept": "x" * 501},
        {"Accept": "日本"},
        {"Accept": 1},
        {f"X-H{i}": "1" for i in range(11)},
        {"Accept": "a", "ACCEPT": "b"},
        ["Accept"],
    ],
)
def test_bad_headers_are_refused(server, headers):
    assert "error" in session().handle({"fetch": url(server, "/echo"), "headers": headers})


def test_bad_fetch_messages():
    s = session()
    assert "error" in s.handle({"fetch": 42})
    assert "error" in s.handle({"fetch": ""})


# --- keys ---


def test_placeholders_in_the_url_and_headers(server, caplog):
    caplog.set_level(logging.DEBUG)
    ph = "{{" + KEY_NAME + "}}"
    reply = session().handle(
        {
            "fetch": url(server, f"/echo?key={ph}&q=1"),
            "headers": {"Authorization": f"Bearer {ph}"},
        }
    )
    echoed = json.loads(
        reply["text"].replace(ph, KEY)  # the reply was scrubbed; check what the site saw
    )
    assert echoed["path"] == f"/echo?key={KEY}&q=1"
    assert echoed["headers"]["Authorization"] == f"Bearer {KEY}"
    assert KEY not in json.dumps(reply)  # scrubbed from the text and the url
    assert reply["url"] == url(server, f"/echo?key={ph}&q=1")
    assert KEY not in caplog.text


def test_key_values_are_url_quoted():
    key = "a/b?c=d&e#f@evil.example"
    s = session(keys={KEY_NAME: key})
    assert s._url(f"https://{SITE}/?k={{{{{KEY_NAME}}}}}") == (
        f"https://{SITE}/?k=a%2Fb%3Fc%3Dd%26e%23f%40evil.example"
    )


def test_a_placeholder_cant_change_the_host():
    s = session(keys={KEY_NAME: "evil.example"})
    for template in [
        "https://{{" + KEY_NAME + "}}/",
        f"https://x.{SITE}{{{{{KEY_NAME}}}}}/",
        "{{" + KEY_NAME + "}}://" + SITE + "/",
    ]:
        reply = s.handle({"fetch": template})
        assert "error" in reply


def test_undeclared_or_unset_keys(server):
    assert session(keys={}).handle({"fetch": url(server, "/echo?k={{" + KEY_NAME + "}}")}) == {
        "error": f"no key saved for {KEY_NAME}"
    }
    assert session(keys={"OTHER_KEY": "x" * 10}).handle(
        {"fetch": url(server, "/echo?k={{OTHER_KEY}}")}
    ) == {"error": "no key saved for OTHER_KEY"}
    assert session().handle(
        {"fetch": url(server, "/echo"), "headers": {"X-Api-Key": "{{NOPE_KEY}}"}}
    ) == {"error": "no key saved for NOPE_KEY"}


def test_a_key_with_a_line_break_cant_reach_a_header(server):
    s = session(keys={KEY_NAME: "abc\r\nX-Evil: 1"})
    reply = s.handle(
        {"fetch": url(server, "/echo"), "headers": {"X-Api-Key": "{{" + KEY_NAME + "}}"}}
    )
    assert reply == {"error": "a header value must be one line of plain text"}


def test_the_key_never_reaches_logs_or_errors(server, caplog):
    caplog.set_level(logging.DEBUG)
    ph = "{{" + KEY_NAME + "}}"
    s = session()
    replies = [
        s.handle({"fetch": f"https://evil.example/?k={ph}"}),
        s.handle({"fetch": url(server, f"/off-card?k={ph}")}),
        s.handle({"fetch": url(server, "/echo"), "headers": {"X-Api-Key": ph * 30}}),
        s.handle({"fetch": url(server, f"/nope?k={ph}")}),
        s.handle({"fetch": f"http://{SITE}:1/?k={ph}"}),  # nothing listening
    ]
    dumped = json.dumps(replies)
    assert KEY not in dumped and KEY not in caplog.text
    from urllib.parse import quote

    assert quote(KEY, safe="") not in dumped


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

    def fetch(self, url, headers, *, sites, deadline, secret_headers=()):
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
    res, _, _ = run([json.dumps({"result": value})], m=manifest(pages=True))
    assert res.ok and res.text == "Three headlines."
    assert res.pages == (
        ("One", "news.example.com", "https://news.example.com/1"),
        ("", "", ""),
        ("Three", "news.example.com", "https://news.example.com/3"),
    )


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
