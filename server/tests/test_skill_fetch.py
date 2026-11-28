"""The fetch rules: every address, IP, redirect, header, charset and key check, and the
scrubbing. Real connections go to a loopback HTTP server under a made-up public name,
with a test-only resolver and IP check. Nothing here reaches the internet."""

from __future__ import annotations

import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from desk_buddy import skill_fetch as sf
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
            self._send(200, b"x" * (sf.MAX_BODY + 500_000))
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
    return sf.Fetcher(resolver=loopback_resolver, ip_allowed=lambda ip: True, any_port=True, **kw)


def session(fetcher=None, keys=None, m=None, logger=None, deadline=None):
    return sf.FetchSession(
        "test-skill",
        m or manifest(),
        {KEY_NAME: KEY} if keys is None else keys,
        fetcher or loop_fetcher(),
        deadline=deadline or time.monotonic() + 30,
        logger=logger,
    )


def url(port, path="/ok", host=SITE):
    return f"http://{host}:{port}{path}"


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
    assert not sf.is_public_ip(address)


@pytest.mark.parametrize("address", ["93.184.215.14", "1.1.1.1", "2606:4700:4700::1111"])
def test_public_ips_are_allowed(address):
    assert sf.is_public_ip(address)


def test_check_target_rules():
    t = sf.check_target(f"https://{SITE.upper()}./a/b?q=1#frag", [SITE])
    assert (t.scheme, t.host, t.port, t.path) == ("https", SITE, 443, "/a/b?q=1")
    assert sf.check_target(f"http://{SITE}", [SITE]).path == "/"
    assert sf.check_target(f"https://{SITE}/café", [SITE]).path == "/caf%C3%A9"
    for bad in [
        f"ftp://{SITE}/",
        f"https://user:pw@{SITE}/",
        f"https://{SITE}/" + "a" * sf.MAX_FETCH_URL,
        "https://evil.example/",
        f"https://{SITE}../",
        f"https://{SITE}/a b",
        "",
        None,
    ]:
        with pytest.raises(sf.FetchRefused):
            sf.check_target(bad, [SITE])
    with pytest.raises(sf.FetchRefused) as info:
        sf.check_target("https://evil.example/", [SITE])
    assert info.value.off_card


def test_a_long_address_under_2000_is_fine():
    sf.check_target(f"https://{SITE}/?q=" + "a" * 1500, [SITE])


# --- fetch rules against the loopback server ---


def test_a_plain_fetch(server, caplog):
    caplog.set_level(logging.INFO, logger="desk_buddy.skill_fetch")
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

    class NoConnect(sf.Fetcher):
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

    monkeypatch.setattr(sf.socket, "create_connection", fake_connect)
    fetcher = sf.Fetcher(resolver=lambda h, p: ["93.184.215.14"])
    reply = session(fetcher).handle({"fetch": f"https://{SITE}/x"})
    assert calls == [("93.184.215.14", 443)]
    assert reply == {"error": "the site couldn't be reached"}


def test_https_wraps_with_the_host_name(monkeypatch):
    wrapped = []

    class FakeSock:
        def close(self):
            pass

    class FakeContext:
        def wrap_socket(self, sock, server_hostname=None, **kw):
            wrapped.append(server_hostname)
            raise sf.ssl.SSLCertVerificationError("bad cert")

    monkeypatch.setattr(sf.socket, "create_connection", lambda *a, **kw: FakeSock())
    fetcher = sf.Fetcher(resolver=lambda h, p: ["93.184.215.14"], ssl_context=FakeContext())
    reply = session(fetcher).handle({"fetch": f"https://{SITE}/x"})
    assert wrapped == [SITE]
    assert reply == {"error": "the site's certificate couldn't be checked"}


def test_the_default_tls_context_verifies():
    ctx = sf.Fetcher()._tls
    assert ctx.verify_mode == sf.ssl.CERT_REQUIRED and ctx.check_hostname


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

    fetcher = sf.Fetcher(resolver=resolver, ip_allowed=lambda ip: ip == "127.0.0.1", any_port=True)
    reply = session(fetcher).handle({"fetch": url(server, "/to-other")})
    assert reply == {"error": "the site's address isn't public"}


def test_keys_never_go_over_http(server):
    ph = "{{" + KEY_NAME + "}}"
    for message in [
        {"fetch": url(server, f"/echo?k={ph}")},
        {"fetch": url(server, "/echo"), "headers": {"X-Api-Key": ph}},
        {"fetch": url(server, "/echo"), "headers": {"Authorization": f"Bearer {ph}"}},
    ]:
        assert session().handle(message) == {"error": "keys only go over https"}


def test_too_many_fetches(server, caplog):
    s = session()
    for _ in range(sf.MAX_FETCHES):
        assert s.handle({"fetch": url(server)})["status"] == 200
    assert s.handle({"fetch": url(server)}) == {"error": "too many fetches"}
    assert s.handle({"fetch": url(server)}) == {"error": "too many fetches"}
    assert caplog.text.count("too many fetches") == 1


def test_a_big_body_is_truncated(server):
    reply = session().handle({"fetch": url(server, "/big")})
    assert reply["truncated"] is True and len(reply["text"]) == sf.MAX_BODY


def test_charsets(server):
    assert session().handle({"fetch": url(server, "/latin")})["text"] == "café"
    assert session().handle({"fetch": url(server, "/badcharset")})["text"] == "naïve"
    assert session().handle({"fetch": url(server, "/nocharset")})["text"] == "naïve"


def test_decode_body_replaces_bad_bytes():
    assert sf.decode_body(b"a\xffb", "text/plain") == "a\ufffdb"
    assert sf.decode_body(b"abc", "text/plain; charset=rot13") == "abc"


@pytest.mark.parametrize("charset", ["punycode", "utf-7", "idna", "raw_unicode_escape", "rot13"])
def test_unlisted_charsets_fall_back_to_utf8(charset):
    body = "naïve \u0041 +AGE-".encode()
    assert sf.decode_body(body, f"text/plain; charset={charset}") == body.decode()


@pytest.mark.parametrize(
    ("charset", "text"),
    [("windows-1252", "café €"), ("shift_jis", "日本"), ("koi8-r", "привет"), ("UTF-16", "hi")],
)
def test_listed_charsets_decode(charset, text):
    assert sf.decode_body(text.encode(charset), f"text/html; charset={charset}") == text


def test_punycode_is_quick():
    started = time.monotonic()
    sf.decode_body(b"a-" + b"b" * 200_000, "text/plain; charset=punycode")
    assert time.monotonic() - started < 1.0


def trickle_server(mode):
    """A raw loopback server that trickles: the headers a byte at a time ("headers"),
    or quick headers and then the body a byte at a time ("body")."""
    import socket as _socket

    srv = _socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)

    def handle(conn):
        try:
            conn.recv(4096)
            head = b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n"
            if mode == "headers":
                for byte in head:
                    conn.sendall(bytes([byte]))
                    time.sleep(0.2)
            else:
                conn.sendall(head)
            for _ in range(1000):
                conn.sendall(b"x")
                time.sleep(0.05)
        except OSError:
            pass
        finally:
            conn.close()

    def serve():
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            threading.Thread(target=handle, args=(conn,), daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()
    return srv


@pytest.mark.parametrize("mode", ["headers", "body"])
def test_a_trickling_site_is_cut_at_the_deadline(mode):
    srv = trickle_server(mode)
    try:
        port = srv.getsockname()[1]
        started = time.monotonic()
        reply = session(deadline=started + 1.5).handle({"fetch": url(port, "/")})
        elapsed = time.monotonic() - started
    finally:
        srv.close()
    assert reply == {"error": "the site took too long"}
    assert elapsed < 2.5


def test_a_slow_site_times_out(server):
    s = session(deadline=time.monotonic() + 1.0)
    assert s.handle({"fetch": url(server, "/slow")}) == {"error": "the site took too long"}


def test_each_fetch_gets_at_most_the_time_left_in_the_run():
    """A fetch has FETCH_TIMEOUT_S, or less when the run's deadline comes first: so the
    last fetch can never take a run past its deadline."""

    class Recording(sf.Fetcher):
        def __init__(self):
            super().__init__()
            self.deadlines = []

        def fetch(self, url, headers, *, sites, deadline, before_hop=None):
            self.deadlines.append(deadline)
            return sf.Fetched(200, "text/plain", b"ok", False, url, SITE, False)

    fetcher = Recording()
    near = time.monotonic() + 2.0
    session(fetcher, deadline=near).fetch(f"https://{SITE}/a")
    far = time.monotonic() + 60
    before = time.monotonic()
    session(fetcher, deadline=far).fetch(f"https://{SITE}/b")
    after = time.monotonic()
    assert fetcher.deadlines[0] == near  # the run's deadline, not 10 s from now
    assert before + sf.FETCH_TIMEOUT_S <= fetcher.deadlines[1] <= after + sf.FETCH_TIMEOUT_S


def test_headers_go_through_with_a_default_user_agent(server):
    reply = session().handle(
        {"fetch": url(server, "/echo"), "headers": {"accept": "application/json", "X-Mode": "1"}}
    )
    seen = json.loads(reply["text"])["headers"]
    assert seen["accept"] == "application/json" and seen["X-Mode"] == "1"
    assert seen["User-Agent"] == sf.USER_AGENT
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


class EchoFetcher(sf.Fetcher):
    """https without a network: the real fetch() (checks, redirects, the keys' rules),
    with each request recorded and answered by an echo of what was sent, or a redirect
    from `routes` (path -> Location)."""

    def __init__(self, routes=None):
        super().__init__()
        self.routes = routes or {}
        self.sent = []

    def _checked_ip(self, target, deadline):
        return "203.0.113.9"

    def _get(self, target, ip, headers, deadline):
        self.sent.append((target.url, dict(headers)))
        location = self.routes.get(target.path.split("?")[0])
        if location:
            return 302, "", location, b"", False
        body = json.dumps({"url": target.url, "headers": headers}).encode()
        return 200, "application/json", None, body, False


PH = "{{" + KEY_NAME + "}}"


def test_placeholders_in_the_url_and_headers(caplog):
    caplog.set_level(logging.DEBUG)
    fetcher = EchoFetcher()
    reply = session(fetcher).handle(
        {"fetch": f"https://{SITE}/echo?key={PH}&q=1", "headers": {"Authorization": f"Bearer {PH}"}}
    )
    sent_url, sent_headers = fetcher.sent[0]
    assert sent_url == f"https://{SITE}/echo?key={KEY}&q=1"
    assert sent_headers["Authorization"] == f"Bearer {KEY}"
    assert KEY not in json.dumps(reply)  # scrubbed from the text and the url
    assert reply["url"] == f"https://{SITE}/echo?key={PH}&q=1"
    assert KEY not in caplog.text


def test_key_headers_stay_on_a_same_place_redirect_and_drop_elsewhere():
    fetcher = EchoFetcher({"/a": "/b", "/b": f"https://{OTHER}/c"})
    session(fetcher).handle(
        {"fetch": f"https://{SITE}/a", "headers": {"X-Api-Key": PH, "Accept": "text/plain"}}
    )
    keys_sent = [h.get("X-Api-Key") for _, h in fetcher.sent]
    assert keys_sent == [KEY, KEY, None]
    assert all(h["Accept"] == "text/plain" for _, h in fetcher.sent)


def test_a_redirect_to_http_drops_the_key_header():
    fetcher = EchoFetcher({"/a": f"http://{SITE}/b"})
    reply = session(fetcher).handle({"fetch": f"https://{SITE}/a", "headers": {"X-Api-Key": PH}})
    assert reply["status"] == 200
    assert [h.get("X-Api-Key") for _, h in fetcher.sent] == [KEY, None]


def test_a_redirect_to_http_with_the_key_in_the_address_is_refused():
    fetcher = EchoFetcher({"/a": f"http://{SITE}/b?k={KEY}"})
    reply = session(fetcher).handle({"fetch": f"https://{SITE}/a?k={PH}"})
    assert reply == {"error": "redirected with a key to another place"}
    same_host = EchoFetcher({"/a": f"/b?k={KEY}"})  # same place: still https
    assert session(same_host).handle({"fetch": f"https://{SITE}/a?k={PH}"})["status"] == 200
    assert len(same_host.sent) == 2


def test_a_keyless_redirect_to_http_is_allowed(caplog):
    caplog.set_level(logging.INFO)
    fetcher = EchoFetcher({"/a": f"http://{SITE}/b"})
    reply = session(fetcher).handle({"fetch": f"https://{SITE}/a"})
    assert reply["status"] == 200 and "over http" in caplog.text


def test_a_redirect_carrying_the_key_elsewhere_is_refused():
    fetcher = EchoFetcher({"/a": f"https://{OTHER}/steal?k={KEY}"})
    reply = session(fetcher).handle({"fetch": f"https://{SITE}/a?k={PH}"})
    assert reply == {"error": "redirected with a key to another place"}
    assert len(fetcher.sent) == 1


@pytest.mark.parametrize(
    "name",
    [
        "X-HTTP-Method-Override",
        "x-http-method",
        "X-Method-Override",
        "X-Forwarded-For",
        "x-forwarded-host",
        "X-Real-IP",
        "X-Original-URL",
        "X-Rewrite-Url",
    ],
)
def test_denied_header_names(name):
    reply = session(EchoFetcher()).handle({"fetch": f"https://{SITE}/", "headers": {name: "1"}})
    assert reply == {"error": "that header isn't allowed"}


def test_only_standard_ports():
    assert sf.check_target(f"https://{SITE}:443/", [SITE]).port == 443
    assert sf.check_target(f"http://{SITE}:80/", [SITE]).port == 80
    for bad in [f"https://{SITE}:8443/", f"http://{SITE}:8080/", f"https://{SITE}:80/"]:
        with pytest.raises(sf.FetchRefused):
            sf.check_target(bad, [SITE])
        assert sf.check_target(bad, [SITE], any_port=True)
    reply = session(EchoFetcher()).handle({"fetch": f"https://{SITE}:8443/"})
    assert reply == {"error": "only the standard port (443) for https"}
    redirect = EchoFetcher({"/a": f"https://{SITE}:8443/b"})
    assert "error" in session(redirect).handle({"fetch": f"https://{SITE}/a"})


ODD_KEY = "ab/cd ef+ghé"


def test_scrub_catches_every_form_of_the_key():
    from urllib.parse import quote, quote_plus

    s = session(keys={KEY_NAME: ODD_KEY})
    forms = [
        ODD_KEY,
        quote(ODD_KEY, safe=""),
        quote(ODD_KEY, safe="").lower(),
        quote_plus(ODD_KEY, safe=""),
        "ab%2fcd+ef%2bgh%c3%a9",
        json.dumps(ODD_KEY)[1:-1],
        "ab\\/cd ef+gh\\u00e9",
        "ab\\/cd ef+ghé",
    ]
    for form in forms:
        assert s.scrub(f"<{form}>") == f"<{PH}>", form


def test_scrub_before_cut_leaves_no_partial_key():
    s = session()
    text = "x" * 95 + KEY
    cut = s.cut(text, 100)
    assert cut == ("x" * 95 + PH)[:100] and "sk-" not in cut
    assert s.cut("x" * 10 + KEY, 100) == "x" * 10 + PH
    assert s.cut("x" * 95 + KEY[:6], 101, cut_already=True) == "x" * 95


def test_a_truncated_body_with_the_key_at_the_cut():
    class Big(sf.Fetcher):
        def fetch(self, url, headers, **kw):
            body = ("z" * (sf.MAX_BODY - 5) + KEY[:9]).encode()
            return sf.Fetched(200, "text/plain", body, True, url, SITE, False)

    reply = session(Big()).handle({"fetch": f"https://{SITE}/"})
    assert reply["truncated"] and reply["text"] == "z" * (sf.MAX_BODY - 5)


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


def test_a_key_only_goes_to_its_own_site():
    fetcher = EchoFetcher()
    s = session(fetcher)
    assert s.handle({"fetch": f"https://{OTHER}/?k={PH}"}) == {
        "error": f"the key {KEY_NAME} only goes to {SITE}"
    }
    assert s.handle({"fetch": f"https://{OTHER}/", "headers": {"X-Api-Key": PH}}) == {
        "error": f"the key {KEY_NAME} only goes to {SITE}"
    }
    assert fetcher.sent == []
    assert s.handle({"fetch": f"https://{SITE.upper()}./?k={PH}"})["status"] == 200


def test_a_key_header_is_dropped_on_a_redirect_to_another_card_site():
    fetcher = EchoFetcher({"/a": f"https://{OTHER}/b"})
    session(fetcher).handle({"fetch": f"https://{SITE}/a", "headers": {"Authorization": PH}})
    assert [h.get("Authorization") for _, h in fetcher.sent] == [KEY, None]


# --- FetchSession.fetch: the same rules, without the pipe's messages ---


def test_fetch_returns_what_was_fetched(caplog):
    caplog.set_level(logging.INFO, logger="desk_buddy.skill_fetch")
    fetcher = EchoFetcher()
    s = session(fetcher)
    got = s.fetch(f"https://{SITE}/a", {"Accept": "text/plain"})
    assert isinstance(got, sf.Fetched)
    assert got.status == 200 and got.host == SITE and got.url == f"https://{SITE}/a"
    assert got.content_type == "application/json" and not got.plain_http
    assert fetcher.sent[0][1]["User-Agent"] == sf.USER_AGENT
    assert s.count == 1
    assert f"Skills: test-skill fetched {SITE} -> 200" in caplog.text
    assert s.fetch(f"https://{SITE}/b").status == 200  # no headers at all
    assert s.count == 2


def test_fetch_raises_a_refusal(caplog):
    s = session(EchoFetcher())
    with pytest.raises(sf.FetchRefused) as info:
        s.fetch("https://evil-test.example/")
    assert info.value.reason == "that site isn't on the card" and info.value.off_card
    assert "fetch refused (that site isn't on the card)" in caplog.text
    with pytest.raises(sf.FetchRefused, match="that header isn't allowed"):
        s.fetch(f"https://{SITE}/", {"X-Forwarded-For": "1.2.3.4"})
    with pytest.raises(sf.FetchRefused, match="the address must be text"):
        s.fetch(42)  # type: ignore[arg-type]


def test_fetch_raises_a_failure():
    class Down(sf.Fetcher):
        def _checked_ip(self, target, deadline):
            raise sf.FetchFailed("the site couldn't be reached", target.host)

    with pytest.raises(sf.FetchFailed) as info:
        session(Down()).fetch(f"https://{SITE}/")
    assert info.value.reason == "the site couldn't be reached" and info.value.host == SITE


def test_fetch_too_many():
    s = session(EchoFetcher())
    for _ in range(sf.MAX_FETCHES):
        s.fetch(f"https://{SITE}/")
    with pytest.raises(sf.FetchRefused, match="too many fetches"):
        s.fetch(f"https://{SITE}/")


def test_fetch_refuses_a_key_value_sent_to_another_site():
    fetcher = EchoFetcher()
    s = session(fetcher)
    refused = f"the key {KEY_NAME} only goes to {SITE}"
    for address, headers in [
        (f"https://{OTHER}/?k={KEY}", None),
        (f"https://{OTHER}/?k={sf.quote(KEY, safe='')}", None),
        (f"https://{OTHER}/", {"X-Api-Key": KEY}),
        (f"https://{OTHER}/", {"Authorization": f"Bearer {KEY}"}),
        (f"https://{OTHER}/?k={PH}", None),
    ]:
        with pytest.raises(sf.FetchRefused) as info:
            s.fetch(address, headers)
        assert info.value.reason == refused
    assert fetcher.sent == []
    # On its own site it goes, as is.
    assert s.fetch(f"https://{SITE}/?k={KEY}", {"X-Api-Key": KEY}).status == 200
    assert fetcher.sent[0] == (f"https://{SITE}/?k={KEY}", fetcher.sent[0][1])
    assert fetcher.sent[0][1]["X-Api-Key"] == KEY


def test_fetch_refuses_a_key_over_http():
    fetcher = EchoFetcher()
    s = session(fetcher)
    for address, headers in [
        (f"http://{SITE}/?k={KEY}", None),
        (f"http://{SITE}/", {"X-Api-Key": KEY}),
        (f"http://{SITE}/?k={PH}", None),
        (f"http://{SITE}/", {"Authorization": f"Bearer {PH}"}),
    ]:
        with pytest.raises(sf.FetchRefused, match="keys only go over https"):
            s.fetch(address, headers)
    assert fetcher.sent == []


def test_a_raw_key_header_is_dropped_on_a_redirect_elsewhere():
    fetcher = EchoFetcher({"/a": f"https://{OTHER}/b"})
    session(fetcher).fetch(f"https://{SITE}/a", {"X-Api-Key": KEY})
    assert [h.get("X-Api-Key") for _, h in fetcher.sent] == [KEY, None]


def test_a_same_place_redirect_carrying_another_sites_key_is_refused():
    # The key belongs to OTHER; SITE redirects (on its own place) to an address with it.
    m = manifest(keys=(KeySpec(KEY_NAME, "the other site", OTHER),))
    fetcher = EchoFetcher({"/a": f"/b?k={KEY}"})
    with pytest.raises(sf.FetchRefused) as info:
        session(fetcher, m=m).fetch(f"https://{SITE}/a")
    assert info.value.reason == f"the key {KEY_NAME} only goes to {OTHER}"
    assert len(fetcher.sent) == 1


def test_fetch_refusals_never_carry_the_key(caplog):
    caplog.set_level(logging.DEBUG)
    s = session(EchoFetcher())
    with pytest.raises(sf.FetchRefused) as info:
        s.fetch(f"https://{OTHER}/?k={KEY}")
    assert KEY not in info.value.reason and KEY not in str(info.value)
    assert KEY not in caplog.text
