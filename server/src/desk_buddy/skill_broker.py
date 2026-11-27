"""The fetch broker for built skills: the only way out of the sandbox.

A built skill's `main.py` runs in the AppContainer (`sandbox.py`), which has no network
at all. It talks to CARL over the sandbox's pipes, one JSON object a line:

1. CARL writes the first line: `{"boot", "code", "inputs", "config", "now"}`. The
   one-line LOADER (the sandbox's `-c`) reads it and runs BOOT, which installs a module
   `carl` (`from carl import fetch, result, inputs, config, now`), points `sys.stdout`
   at stderr (a stray print can't break the protocol, and is never the result) and runs
   the code as `__main__`.
2. `fetch(url, headers=None)` writes `{"fetch": url, "headers": {...}}` and waits for
   CARL's reply: `{"status", "text", "content_type", "url"}` (plus `"truncated": true`
   past MAX_BODY) or `{"error": "..."}`.
3. `result(value)` writes `{"result": value}` and ends the process (exit 0). A plain
   skill's value is text; a pages skill's is `{"text", "pages"}`, checked like a pages
   skill's stdout (`tools/skills.py`).

Everything the skill writes is untrusted. CARL fetches only what the rules allow
(`FetchSession`): GET only; at most MAX_FETCHES a run; the address at most MAX_FETCH_URL
characters, http(s), no user name or password, `check_url` passes, and the host (one
trailing dot stripped) is one of the card's `sites`; the name is resolved here and every
address it resolves to must be public, and the connection goes to that checked address
(the host name kept for TLS and the Host header), so DNS rebinding can't move it;
redirects are followed here (at most MAX_REDIRECTS), each checked the same way; request
headers from an allowlist; `{{NAME}}` placeholders replaced by the skill's own keys (only
names its card declares, each only in a request to the site its card entry names, and
only over https) after the skill wrote them, and never allowed to change the scheme,
host or port. Keys never enter the sandbox, and are scrubbed from every reply.
Only the content type of the response's headers is passed back.

The log gets `Skills: <slug> fetched <host> -> <status>` (the host only: a path or query
may carry a key) and refusals without the address; never fetched content or a key.
"""

from __future__ import annotations

import codecs
import email.message
import http.client
import ipaddress
import json
import logging
import re
import socket
import ssl
import threading
import time
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote, quote_plus, urljoin, urlsplit

from desk_buddy.sandbox import DISK_STOP, SandboxBusy, SandboxError, SandboxProtocolError
from desk_buddy.skill_check import CONFIG_FILE
from desk_buddy.skills_store import ENTRY, MAX_MANIFEST_BYTES, Manifest
from desk_buddy.tools.skills import (
    PAGES_READ_LIMIT,
    STDOUT_READ_LIMIT,
    BadOutput,
    check_pages,
    check_pages_value,
)
from desk_buddy.tools.urls import GAP, Page, check_url, is_public_host, plain_line

log = logging.getLogger(__name__)

MAX_FETCHES = 10  # per run; the next one is refused
FETCH_TIMEOUT_S = 10.0  # per fetch, redirects included
MAX_BODY = 1024 * 1024  # bytes of a response read; more is cut ("truncated": true)
MAX_FETCH_URL = 2000
MAX_REDIRECTS = 3
MAX_HEADERS = 10
MAX_HEADER_VALUE = 500
MAX_CONTENT_TYPE = 200
MAX_CONFIG_BYTES = MAX_MANIFEST_BYTES
MAX_LOGGED_LINE = 200  # characters of an ignored stdout line logged (once a run)
MIN_SCRUBBED_KEY = 4  # key values shorter than this aren't scrubbed (they'd mangle text)
USER_AGENT = "CARL-42 desk robot (skill)"
REDIRECTS = frozenset({301, 302, 303, 307, 308})
EXIT_WAIT_S = 2.0  # after a result or the end of output, how long the process may take

HEADER_NAME = re.compile(
    r"accept|accept-language|user-agent|authorization|x-api-key|x-[a-z0-9-]{1,40}",
    re.ASCII | re.IGNORECASE,
)
# X- headers that proxies and frameworks act on (method overrides, client addresses,
# rewritten paths): refused even though they match HEADER_NAME.
DENIED_HEADER = re.compile(
    r"x-http-method-override|x-http-method|x-method-override|x-forwarded-.*|x-real-ip"
    r"|x-original-url|x-rewrite-url",
    re.ASCII | re.IGNORECASE,
)
PLACEHOLDER = re.compile(r"\{\{([A-Za-z0-9_]{1,64})\}\}", re.ASCII)
DEFAULT_PORTS = {"https": 443, "http": 80}

# Charsets a page may be decoded with (canonical codec names). Anything else (punycode,
# utf-7, idna, the escape codecs: some are slow or not text at all) is read as UTF-8.
_CHARSETS = (
    "utf-8 utf-8-sig utf-16 utf-16-le utf-16-be utf-32 utf-32-le utf-32-be ascii latin-1 "
    + " ".join(f"iso-8859-{n}" for n in (2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 13, 14, 15, 16))
    + " "
    + " ".join(f"cp{n}" for n in range(1250, 1259))
    + " shift_jis cp932 euc-jp euc-kr gb2312 gbk gb18030 big5 koi8-r koi8-u"
)
ALLOWED_CHARSETS = frozenset(codecs.lookup(name).name for name in _CHARSETS.split())

# What a run ended as (BuiltResult.summary).
OK = "ok"
TIMED_OUT = "timed out"
BAD_OUTPUT = "bad output"
NO_RESULT = "no result"
UNAVAILABLE = "sandbox unavailable"
BUSY = "busy"
INVALID = "not a valid skill"
TOO_MUCH_DISK = "too much disk"


def failed_exit(code: int | None) -> str:
    return f"failed (exit {code})"


# --- inside the sandbox ---

# The sandbox's `-c`: one line, so it only reads the first line and runs its "boot".
LOADER = (
    "import sys,json;_m=json.loads(sys.stdin.readline());"
    'exec(compile(_m["boot"],"<carl>","exec"),{"__name__":"__carl__","_m":_m})'
)

# Runs inside the sandbox (as "__carl__", with _m the first line). Tests exec it under
# another name and call _make_carl with fake streams.
BOOT = r'''
import io, json, os, sys, types

CARL_NAMES = ("fetch", "result", "inputs", "config", "now")


def _make_carl(m, real_in, real_out, finish):
    """The `carl` module: fetch and result talk to CARL on the real stdin and stdout."""
    done = []

    def _send(obj):
        real_out.write(json.dumps(obj, ensure_ascii=True) + "\n")
        real_out.flush()

    def fetch(url, headers=None):
        """Ask CARL to GET a page from one of the card's sites. Returns a dict: status,
        text, content_type and url (and truncated, for a long page), or error."""
        if done:
            return {"error": "the skill has already given its result"}
        if not isinstance(url, str):
            return {"error": "the address must be text"}
        if headers is None:
            headers = {}
        if not isinstance(headers, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in headers.items()
        ):
            return {"error": "headers must be a dict of text names and text values"}
        _send({"fetch": url, "headers": headers})
        line = real_in.readline()
        if not line:
            return {"error": "CARL didn't answer"}
        try:
            reply = json.loads(line)
        except ValueError:
            return {"error": "CARL's answer couldn't be read"}
        if not isinstance(reply, dict):
            return {"error": "CARL's answer couldn't be read"}
        return reply

    def result(value):
        """Give CARL the result (text; for a pages skill {"text", "pages"}) and end."""
        if done:
            return
        line = json.dumps({"result": value}, ensure_ascii=True)  # TypeError: not JSON
        done.append(True)
        real_out.write(line + "\n")
        real_out.flush()
        finish(0)

    def _dict(value):
        return value if isinstance(value, dict) else {}

    mod = types.ModuleType("carl")
    mod.__doc__ = "CARL's helpers for built skills: fetch, result, inputs, config, now."
    mod.inputs = _dict(m.get("inputs"))
    mod.config = _dict(m.get("config"))
    mod.now = _dict(m.get("now"))
    mod.fetch = fetch
    mod.result = result
    mod.__all__ = list(CARL_NAMES)
    return mod


def _finish(code):
    for stream in (sys.stderr, sys.__stderr__):
        try:
            stream.flush()
        except Exception:
            pass
    os._exit(code)


def _main(m):
    carl = _make_carl(m, sys.stdin, sys.stdout, _finish)
    sys.modules["carl"] = carl
    sys.stdout = sys.stderr  # stray prints go to stderr, never the protocol
    sys.stdin = io.StringIO("")  # input() gets nothing; the protocol isn't the skill's
    scope = {"__name__": "__main__", "__builtins__": __builtins__}
    for name in CARL_NAMES:
        scope[name] = getattr(carl, name)
    exec(compile(m["code"], "main.py", "exec"), scope)


if __name__ == "__carl__":
    _main(_m)
'''


# --- the result ---


@dataclass(frozen=True)
class BuiltResult:
    """How a built skill's run ended. `summary` is OK or the failure (TIMED_OUT,
    BAD_OUTPUT, NO_RESULT, UNAVAILABLE, BUSY, INVALID, TOO_MUCH_DISK or "failed (exit
    N)"). `text` is the result as the skill gave it (cut to STDOUT_READ_LIMIT characters; not yet
    wrapped as untrusted), `pages` a pages skill's checked pages. `stderr` (a tail) is
    for the server log and the builder only, never for Claude."""

    ok: bool
    summary: str
    text: str = ""
    pages: tuple[Page, ...] = ()
    exit_code: int | None = None
    stderr: str = ""
    fetches: int = 0


@dataclass(frozen=True)
class SkillSource:
    """What a built skill runs: its slug (for the log), main.py and config.json."""

    slug: str
    code: str
    config: dict[str, Any] = field(default_factory=dict)


def load_source(folder: Path, slug: str | None = None) -> SkillSource:
    """main.py (UTF-8) and config.json (optional: a JSON object of at most
    MAX_CONFIG_BYTES) from a skill folder. Raises ValueError (or OSError)."""
    folder = Path(folder)
    files = {ENTRY: (folder / ENTRY).read_bytes()}
    if (folder / CONFIG_FILE).is_file():
        files[CONFIG_FILE] = (folder / CONFIG_FILE).read_bytes()
    return source_from_files(slug or folder.name, files)


def source_from_files(slug: str, files: Mapping[str, bytes]) -> SkillSource:
    """A SkillSource from files already read ({relative path: bytes}, e.g. the bytes a
    fingerprint was taken over): main.py (UTF-8, required) and config.json (optional).
    Raises ValueError."""
    if ENTRY not in files:
        raise ValueError("main.py is missing")
    try:
        code = files[ENTRY].decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("main.py isn't UTF-8") from None
    config: Any = {}
    data = files.get(CONFIG_FILE)
    if data is not None:
        if len(data) > MAX_CONFIG_BYTES:
            raise ValueError("config.json is too big")
        try:
            config = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise ValueError("config.json isn't valid JSON") from None
        if not isinstance(config, dict):
            raise ValueError("config.json isn't a JSON object")
    return SkillSource(slug, code, config)


def now_info(clock: Callable[[], datetime] | None = None) -> dict[str, Any]:
    """The local time for the skill (the sandbox has no time-zone database): ISO with
    its offset, the time zone's name and the offset in minutes."""
    moment = clock() if clock is not None else datetime.now()
    if moment.tzinfo is None:
        moment = moment.astimezone()
    offset = moment.utcoffset()
    minutes = int(offset.total_seconds() // 60) if offset is not None else 0
    return {
        "local": moment.isoformat(timespec="seconds"),
        "tz": moment.tzname() or "",
        "utc_offset_minutes": minutes,
    }


# --- checking addresses ---


class FetchRefused(Exception):
    """A fetch the rules don't allow; the message is for the skill and the log (never
    an address or a key value)."""

    def __init__(self, reason: str, *, off_card: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.off_card = off_card


class FetchFailed(Exception):
    """An allowed fetch that didn't work (no answer, a bad certificate, too slow)."""

    def __init__(self, reason: str, host: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.host = host


def is_public_ip(address: str) -> bool:
    """Whether an IP address (as text) is on the public internet: not loopback, private,
    link-local, site-local, reserved, multicast, unspecified or shared (100.64/10), also
    when it's an IPv4 address inside IPv6 (mapped, 6to4, Teredo, NAT64)."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    inner: list[ipaddress.IPv4Address] = []
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.is_site_local:
            return False
        if ip.ipv4_mapped is not None:
            inner.append(ip.ipv4_mapped)
        if ip.sixtofour is not None:
            inner.append(ip.sixtofour)
        if ip.teredo is not None:
            inner.extend(ip.teredo)
        if ip in ipaddress.ip_network("64:ff9b::/96") or ip in ipaddress.ip_network(
            "64:ff9b:1::/48"
        ):
            inner.append(ipaddress.IPv4Address(ip.packed[-4:]))
    for one in (ip, *inner):
        if (
            one.is_loopback
            or one.is_private
            or one.is_link_local
            or one.is_reserved
            or one.is_multicast
            or one.is_unspecified
            or not one.is_global
        ):
            return False
    return True


@dataclass(frozen=True)
class Target:
    """A checked address: where to connect and what to ask for."""

    url: str
    scheme: str
    host: str
    port: int
    path: str  # path and query, ASCII

    @property
    def place(self) -> tuple[str, str, int]:
        return (self.scheme, self.host, self.port)


def _host_of(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host[:-1] if host.endswith(".") else host


def _ascii(text: str) -> str:
    return "".join(c if ord(c) < 128 else quote(c, safe="") for c in text)


def check_target(url: Any, sites: Iterable[str], *, any_port: bool = False) -> Target:
    """An address the broker may fetch: at most MAX_FETCH_URL characters, check_url
    passes (http or https, a host, no user name or password, nothing invisible), the
    host is one of `sites`, and the port is the scheme's own (443 or 80). `any_port` is
    for tests only (a loopback test server). Raises FetchRefused."""
    if not isinstance(url, str) or not url:
        raise FetchRefused("the address is empty")
    if len(url) > MAX_FETCH_URL:
        raise FetchRefused(f"the address is over {MAX_FETCH_URL} characters")
    try:
        check_url(url, max_length=MAX_FETCH_URL)
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise FetchRefused(str(exc).rstrip(".")) from None
    scheme = parts.scheme.lower()
    host = _host_of(url)
    if host not in {s.lower() for s in sites}:
        raise FetchRefused("that site isn't on the card", off_card=True)
    if not is_public_host(url):
        raise FetchRefused("that isn't a public address")
    default = DEFAULT_PORTS[scheme]
    if port is not None and port != default and not any_port:
        raise FetchRefused(f"only the standard port ({default}) for {scheme}")
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    return Target(url, scheme, host, port or default, _ascii(path))


# --- the network (CARL's side) ---


def resolve(host: str, port: int) -> list[str]:
    """Every address a name resolves to, in order, once each."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


class _Held(http.client.HTTPConnection):
    """Keeps the socket open (and its timeout settable) while the body is read, even
    once http.client lets go of it for a "Connection: close" response; `release` closes
    it."""

    held: Any = None
    live: Any = None  # the socket as soon as it exists (for cut)

    def cut(self) -> None:
        """Shut the connection down from another thread (the fetch's deadline): a read
        blocked on a site that trickles bytes ends at once."""
        for sock in (self.live, self.sock, self.held):
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except (OSError, ValueError):
                    pass

    def close(self) -> None:
        if self.sock is not None:
            self.held = self.sock
            self.sock = None
        super().close()

    def release(self) -> None:
        self.close()
        held, self.held = self.held, None
        if held is not None:
            try:
                held.close()
            except OSError:
                pass


class _PinnedHTTP(_Held):
    """Connects to the address CARL checked, not to whatever the name resolves to now."""

    def __init__(self, host: str, port: int, ip: str, timeout: float) -> None:
        super().__init__(host, port, timeout=timeout)
        self._ip = ip

    def connect(self) -> None:
        self.sock = self.live = socket.create_connection((self._ip, self.port), self.timeout)


class _PinnedHTTPS(_Held, http.client.HTTPSConnection):
    """The checked address, with TLS for the host name (SNI and certificate checks)."""

    def __init__(
        self, host: str, port: int, ip: str, timeout: float, context: ssl.SSLContext
    ) -> None:
        http.client.HTTPSConnection.__init__(self, host, port, timeout=timeout, context=context)
        self._ip = ip
        self._tls = context

    def connect(self) -> None:
        sock = self.live = socket.create_connection((self._ip, self.port), self.timeout)
        try:
            tls = self._tls.wrap_socket(
                sock, server_hostname=self.host, do_handshake_on_connect=False
            )
        except BaseException:
            sock.close()
            raise
        self.sock = self.live = tls  # so cut() can end a trickled handshake too
        tls.do_handshake()


@dataclass(frozen=True)
class Fetched:
    status: int
    content_type: str
    body: bytes
    truncated: bool
    url: str
    host: str
    plain_http: bool  # some step went over http


def _call_with_timeout(fn: Callable[[], Any], timeout: float) -> Any:
    """fn() on a daemon thread (name resolution has no timeout of its own)."""
    box: dict[str, Any] = {}

    def run() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:  # handed back to the caller
            box["error"] = exc

    thread = threading.Thread(target=run, daemon=True, name="broker-resolve")
    thread.start()
    thread.join(max(0.0, timeout))
    if thread.is_alive():
        raise TimeoutError
    if "error" in box:
        raise box["error"]
    return box["value"]


class Fetcher:
    """Performs one checked GET (and its redirects) for the broker.

    `resolver`, `ip_allowed` and `any_port` exist for tests only (a loopback test
    server under a made-up public name); production uses the defaults: the system
    resolver, `is_public_ip` and the standard ports. Never weaken them outside tests."""

    def __init__(
        self,
        *,
        resolver: Callable[[str, int], list[str]] = resolve,
        ip_allowed: Callable[[str], bool] = is_public_ip,
        any_port: bool = False,
        ssl_context: ssl.SSLContext | None = None,
        max_body: int = MAX_BODY,
    ) -> None:
        self._resolver = resolver
        self._ip_allowed = ip_allowed
        self.any_port = any_port
        self._tls = ssl_context or ssl.create_default_context()
        self._max_body = max_body

    def fetch(
        self,
        url: str,
        headers: Mapping[str, str],
        *,
        sites: Iterable[str],
        deadline: float,
        before_hop: Callable[[Target, dict[str, str]], dict[str, str]] | None = None,
    ) -> Fetched:
        """GET `url` (already checked by the caller; checked again here) with `headers`.
        `before_hop(target, headers)` is called before every request, redirects
        included: it returns the headers to send there (the keys' rules) or raises
        FetchRefused. Raises FetchRefused or FetchFailed."""
        sites = tuple(sites)
        target = check_target(url, sites, any_port=self.any_port)
        plain_http = False
        for hop in range(MAX_REDIRECTS + 1):
            send = before_hop(target, dict(headers)) if before_hop else dict(headers)
            plain_http = plain_http or target.scheme == "http"
            ip = self._checked_ip(target, deadline)
            status, content_type, location, body, truncated = self._get(target, ip, send, deadline)
            if status in REDIRECTS and location is not None:
                if hop == MAX_REDIRECTS:
                    raise FetchRefused("too many redirects")
                try:
                    following = check_target(
                        urljoin(target.url, location), sites, any_port=self.any_port
                    )
                except FetchRefused as exc:
                    if exc.off_card:
                        raise FetchRefused("redirected to a site that isn't on the card") from None
                    raise FetchRefused(
                        f"redirected to an address that isn't allowed ({exc})"
                    ) from None
                headers = send
                target = following
                continue
            return Fetched(
                status, content_type, body, truncated, target.url, target.host, plain_http
            )
        raise FetchRefused("too many redirects")  # not reached

    def _checked_ip(self, target: Target, deadline: float) -> str:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise FetchFailed("the site took too long", target.host)
        try:
            found = _call_with_timeout(lambda: self._resolver(target.host, target.port), remaining)
        except TimeoutError:
            raise FetchFailed("the site took too long", target.host) from None
        except (OSError, UnicodeError, ValueError):
            raise FetchFailed("the site's name couldn't be found", target.host) from None
        addresses = [str(a) for a in (found or [])]
        if not addresses:
            raise FetchFailed("the site's name couldn't be found", target.host)
        if not all(self._ip_allowed(a) for a in addresses):
            raise FetchRefused("the site's address isn't public")
        return addresses[0]

    def _get(
        self, target: Target, ip: str, headers: Mapping[str, str], deadline: float
    ) -> tuple[int, str, str | None, bytes, bool]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise FetchFailed("the site took too long", target.host)
        if target.scheme == "https":
            conn: _Held = _PinnedHTTPS(target.host, target.port, ip, remaining, self._tls)
        else:
            conn = _PinnedHTTP(target.host, target.port, ip, remaining)
        # Socket timeouts only bound each recv: a site trickling a byte at a time would
        # never hit them. The timer cuts the connection at the deadline, whatever it's
        # doing (connecting, the TLS handshake, the headers or the body).
        expired = threading.Event()

        def cut() -> None:
            expired.set()
            conn.cut()

        timer = threading.Timer(remaining, cut)
        timer.daemon = True
        timer.start()
        try:
            conn.request("GET", target.path, headers=dict(headers))
            sock = conn.sock  # for the body's timeouts (conn.sock goes on "close")
            response = conn.getresponse()
            status = response.status
            content_type = response.getheader("Content-Type") or ""
            location = response.getheader("Location") if status in REDIRECTS else None
            if location is not None:
                return status, content_type, location, b"", False
            body, truncated = self._read(response, sock, deadline)
            return status, content_type, None, body, truncated
        except ssl.SSLCertVerificationError:
            raise FetchFailed("the site's certificate couldn't be checked", target.host) from None
        except ssl.SSLError:
            if expired.is_set():
                raise FetchFailed("the site took too long", target.host) from None
            raise FetchFailed("the secure connection failed", target.host) from None
        except TimeoutError:
            raise FetchFailed("the site took too long", target.host) from None
        except (OSError, http.client.HTTPException, UnicodeError, ValueError):
            if expired.is_set():
                raise FetchFailed("the site took too long", target.host) from None
            raise FetchFailed("the site couldn't be reached", target.host) from None
        finally:
            timer.cancel()
            conn.release()

    def _read(self, response: Any, sock: Any, deadline: float) -> tuple[bytes, bool]:
        chunks: list[bytes] = []
        total = 0
        while total <= self._max_body:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            if sock is not None:
                try:
                    sock.settimeout(remaining)
                except OSError:
                    pass  # cut at the deadline: the read below fails
            chunk = response.read1(min(65536, self._max_body + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        body = b"".join(chunks)
        return body[: self._max_body], total > self._max_body


def decode_body(body: bytes, content_type: str) -> str:
    """The body as text: the charset the content type names, else UTF-8; anything
    undecodable replaced."""
    message = email.message.Message()
    message["Content-Type"] = content_type
    charset = message.get_content_charset()
    if charset:
        try:
            name = codecs.lookup(charset).name
        except (LookupError, ValueError, TypeError):
            name = ""
        if name in ALLOWED_CHARSETS:
            try:
                return body.decode(name, errors="replace")
            except (LookupError, ValueError, TypeError):
                pass
    return body.decode("utf-8", errors="replace")


# --- one run's fetches ---


class FetchSession:
    """The fetches of one run: the count, the request checks, the keys and the log.

    Keys: a `{{NAME}}` placeholder is replaced (in the address, URL-quoted, or in a
    header value) only for a name the card declares and the user saved, and only in a
    request to the one site the card ties that key to. A request or
    redirect that carries a key must use https; a header with a key is dropped when a
    redirect leaves the scheme, host and port it was written for, and a redirect address
    that carries a key to another place is refused. Every key value, in any form a site
    might echo it, is scrubbed from what goes back to the skill."""

    def __init__(
        self,
        slug: str,
        manifest: Manifest,
        keys: Mapping[str, str],
        fetcher: Fetcher,
        *,
        deadline: float,
        logger: logging.Logger | None = None,
    ) -> None:
        self.slug = slug
        self.sites = tuple(manifest.sites)
        self.count = 0
        self._deadline = deadline
        self._fetcher = fetcher
        self._log = logger or log
        self._keys = {
            spec.name: keys[spec.name]
            for spec in manifest.keys
            if isinstance(keys.get(spec.name), str) and keys[spec.name]
        }
        self._key_sites = {spec.name: spec.site.lower() for spec in manifest.keys}
        # name -> every form of its value a site might echo back
        self._forms = {
            name: key_forms(value)
            for name, value in self._keys.items()
            if len(value) >= MIN_SCRUBBED_KEY
        }
        pairs = [
            (form, "{{" + name + "}}") for name, forms in self._forms.items() for form in forms
        ]
        # Longest first, so a value inside another's quoted form is replaced whole.
        self._scrub = sorted(dict(pairs).items(), key=lambda kv: -len(kv[0]))
        self._too_many_logged = False

    # scrubbing

    def scrub(self, text: str) -> str:
        """Any key value (as is, URL-quoted or JSON-escaped) put back as its placeholder."""
        for value, placeholder in self._scrub:
            if value in text:
                text = text.replace(value, placeholder)
        return text

    def cut(self, text: str, limit: int, *, cut_already: bool = False) -> str:
        """Scrubbed, then cut to `limit` characters; a cut (or text that was already
        cut, like a long page) that ends in the start of a key's value loses that
        start too."""
        text = self.scrub(text)
        if len(text) <= limit and not cut_already:
            return text
        text = text[:limit]
        for value, _ in self._scrub:
            for n in range(len(value) - 1, 0, -1):
                if text.endswith(value[:n]):
                    text = text[:-n]
                    break
        return text

    def has_key(self, text: str) -> bool:
        """Whether any form of any key's value is in `text`."""
        return any(value in text for value, _ in self._scrub)

    # fetching

    def handle(self, message: Mapping[str, Any]) -> dict[str, Any]:
        """One fetch request from the skill: the reply to send back."""
        self.count += 1
        if self.count > MAX_FETCHES:
            if not self._too_many_logged:
                self._too_many_logged = True
                self._log.warning("Skills: %s fetch refused (too many fetches)", self.slug)
            return {"error": "too many fetches"}
        try:
            url, url_has_key, headers, secret = self._request(message)
            deadline = min(self._deadline, time.monotonic() + FETCH_TIMEOUT_S)
            got = self._fetcher.fetch(
                url,
                headers,
                sites=self.sites,
                deadline=deadline,
                before_hop=_KeyRules(self, url_has_key, secret),
            )
        except FetchRefused as exc:
            reason = self.scrub(exc.reason)
            self._log.warning("Skills: %s fetch refused (%s)", self.slug, reason)
            return {"error": reason}
        except FetchFailed as exc:
            reason = self.scrub(exc.reason)
            self._log.warning("Skills: %s fetch from %s failed (%s)", self.slug, exc.host, reason)
            return {"error": reason}
        if got.plain_http:
            self._log.info("Skills: %s fetched %s over http (not https)", self.slug, got.host)
        self._log.info("Skills: %s fetched %s -> %d", self.slug, got.host, got.status)
        content_type = plain_line(got.content_type)[:MAX_CONTENT_TYPE]
        text = decode_body(got.body, got.content_type)
        reply: dict[str, Any] = {
            "status": got.status,
            "text": self.cut(text, MAX_BODY, cut_already=got.truncated),
            "content_type": self.scrub(content_type),
            "url": self.scrub(got.url),
        }
        if got.truncated:
            reply["truncated"] = True
        return reply

    def _request(self, message: Mapping[str, Any]) -> tuple[str, bool, dict[str, str], set[str]]:
        """The request with keys filled in: (url, whether it has a key, headers, names
        of headers with a key, lowercased). Raises FetchRefused."""
        template = message.get("fetch")
        raw_headers = message.get("headers")
        if not isinstance(template, str) or not template:
            raise FetchRefused("the address must be text")
        if raw_headers is None:
            raw_headers = {}
        if not isinstance(raw_headers, dict):
            raise FetchRefused("headers must be a dict of text names and text values")
        url = self._url(template)
        headers, secret = self._headers(raw_headers, _place(url)[1].removesuffix("."))
        return url, url != template, headers, secret

    def _url(self, template: str) -> str:
        if len(template) > MAX_FETCH_URL:
            raise FetchRefused(f"the address is over {MAX_FETCH_URL} characters")
        before = _place(template)
        host = before[1].removesuffix(".")
        url = PLACEHOLDER.sub(lambda m: quote(self._key(m[1], host), safe=""), template)
        if _place(url) != before:
            raise FetchRefused("a key can't change the address's site")
        # raises FetchRefused (and again in the fetcher)
        check_target(url, self.sites, any_port=self._fetcher.any_port)
        return url

    def _headers(self, raw: Mapping[Any, Any], host: str) -> tuple[dict[str, str], set[str]]:
        if len(raw) > MAX_HEADERS:
            raise FetchRefused(f"at most {MAX_HEADERS} headers")
        headers: dict[str, str] = {}
        seen: set[str] = set()
        secret: set[str] = set()
        for name, value in raw.items():
            if not isinstance(name, str) or not HEADER_NAME.fullmatch(name):
                raise FetchRefused("a header isn't on the allowed list")
            if DENIED_HEADER.fullmatch(name):
                raise FetchRefused("that header isn't allowed")
            if name.lower() in seen:
                raise FetchRefused("a header is given twice")
            seen.add(name.lower())
            if not isinstance(value, str):
                raise FetchRefused("a header value must be text")
            _check_header_value(value)
            filled = PLACEHOLDER.sub(lambda m: self._key(m[1], host), value)
            if filled != value:
                secret.add(name.lower())
                _check_header_value(filled)
            headers[name] = filled
        if "user-agent" not in seen:
            headers["User-Agent"] = USER_AGENT
        return headers, secret

    def _key(self, name: str, host: str) -> str:
        """The value for a placeholder in a request to `host`: only a declared, saved
        key, and only for the one site its card entry names."""
        value = self._keys.get(name)
        if not value:
            raise FetchRefused(f"no key saved for {name}")
        site = self._key_sites[name]
        if host != site:
            raise FetchRefused(f"the key {name} only goes to {site}")
        return value


class _KeyRules:
    """Called before every request of one fetch (redirects included): keys only over
    https, a header with a key only where it was written for, and no key in a redirect
    address that goes anywhere else."""

    def __init__(self, session: FetchSession, url_has_key: bool, secret: set[str]) -> None:
        self._session = session
        self._first: tuple[str, str, int] | None = None
        self._url_has_key = url_has_key
        self._secret = secret

    def __call__(self, target: Target, headers: dict[str, str]) -> dict[str, str]:
        if self._first is None:
            self._first = target.place
            url_has_key = self._url_has_key
        else:
            url_has_key = self._session.has_key(target.url)
            if target.place != self._first:
                headers = {k: v for k, v in headers.items() if k.lower() not in self._secret}
                if url_has_key:
                    raise FetchRefused("redirected with a key to another place")
        with_key = url_has_key or any(k.lower() in self._secret for k in headers)
        if with_key and target.scheme != "https":
            raise FetchRefused("keys only go over https")
        return headers


def key_forms(value: str) -> list[str]:
    """The forms of a key's value a site might echo: as is, URL-quoted (upper and lower
    case %xx, and with + for spaces) and JSON-escaped (also with \\/)."""
    forms = {value}
    for quoted in (quote(value, safe=""), quote_plus(value, safe="")):
        forms.add(quoted)
        forms.add(re.sub(r"%[0-9A-F]{2}", lambda m: m[0].lower(), quoted))
    escaped = json.dumps(value, ensure_ascii=True)[1:-1]
    forms.update({escaped, escaped.replace("/", "\\/"), value.replace("/", "\\/")})
    return [f for f in forms if f]


def _place(url: str) -> tuple[str, str, int | None]:
    try:
        parts = urlsplit(url)
        return (parts.scheme.lower(), (parts.hostname or "").lower(), parts.port)
    except ValueError:
        raise FetchRefused("that isn't a valid web address") from None


def _check_header_value(value: str) -> None:
    if len(value) > MAX_HEADER_VALUE:
        raise FetchRefused(f"a header value is over {MAX_HEADER_VALUE} characters")
    if any(unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") for c in value):
        raise FetchRefused("a header value must be one line of plain text")
    try:
        value.encode("latin-1")
    except UnicodeEncodeError:
        raise FetchRefused("a header value must be plain text") from None


# --- the run ---


class SandboxLike(Protocol):
    def start(self, *, loader: str = ..., timeout: float | None = ...) -> Any: ...


def parse_message(line: str) -> tuple[str, Any] | None:
    """A line from the skill: ("result", value), ("fetch", message) or None (not part of
    the protocol: ignored)."""
    try:
        message = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(message, dict):
        return None
    names = set(message)
    if names == {"result"}:
        return "result", message["result"]
    if "fetch" in names and names <= {"fetch", "headers"}:
        return "fetch", message
    return None


def run_built(
    skill: Path | SkillSource,
    manifest: Manifest,
    inputs: Mapping[str, Any],
    *,
    sandbox: SandboxLike,
    keys: Mapping[str, str],
    fetcher: Fetcher | None = None,
    clock: Callable[[], datetime] | None = None,
    timeout: float | None = None,
    logger: logging.Logger | None = None,
    on_start: Callable[[Any], None] | None = None,
) -> BuiltResult:
    """Run a built skill in the sandbox and serve its fetches until it gives a result,
    ends, or runs out of time (`timeout`, default the manifest's timeout_seconds).
    `skill` is its folder (main.py and config.json are read) or a SkillSource; `keys`
    are its .env's values (only the names its card declares are used). `on_start(proc)`
    gets the live sandboxed process once it's started (so shutdown can kill it), then
    None when the run is over. Blocking: call it on a worker thread. Never raises for
    anything the skill does."""
    logger = logger or log
    try:
        source = skill if isinstance(skill, SkillSource) else load_source(Path(skill))
        limit = float(timeout if timeout is not None else manifest.timeout_seconds)
        first = json.dumps(
            {
                "boot": BOOT,
                "code": source.code,
                "inputs": dict(inputs),
                "config": source.config,
                "now": now_info(clock),
            },
            ensure_ascii=True,
        )
    except (OSError, ValueError, TypeError) as exc:
        logger.warning("Skills: a built skill couldn't be read (%s)", type(exc).__name__)
        return BuiltResult(False, INVALID)
    slug = source.slug
    deadline = time.monotonic() + limit
    try:
        proc = sandbox.start(loader=LOADER, timeout=limit)
    except SandboxBusy:
        return BuiltResult(False, BUSY)
    except SandboxError as exc:
        logger.warning("Skills: %s couldn't run in the sandbox (%s)", slug, exc)
        return BuiltResult(False, UNAVAILABLE)
    try:
        if on_start is not None:
            on_start(proc)
        session = FetchSession(
            slug, manifest, keys, fetcher or Fetcher(), deadline=deadline, logger=logger
        )
        return _converse(proc, session, manifest, first, deadline, logger)
    finally:
        try:
            proc.close()
        finally:
            if on_start is not None:
                on_start(None)


def _converse(
    proc: Any,
    session: FetchSession,
    manifest: Manifest,
    first: str,
    deadline: float,
    logger: logging.Logger,
) -> BuiltResult:
    slug = session.slug
    ignored_logged = False

    def ended(summary: str, code: int | None = None) -> BuiltResult:
        return BuiltResult(
            False,
            summary,
            exit_code=code,
            stderr=session.scrub(proc.stderr_tail()),
            fetches=session.count,
        )

    try:
        proc.write_line(first)
    except SandboxError:
        pass  # it ended already; the output says why
    while True:
        try:
            line = proc.read_line(max(0.0, deadline - time.monotonic()) + 1.0)
        except TimeoutError:
            proc.kill()
            logger.warning("Skills: %s timed out", slug)
            return ended(TIMED_OUT)
        except SandboxProtocolError:
            logger.warning("Skills: %s wrote too much", slug)
            return ended(BAD_OUTPUT)
        if line is None:
            break
        parsed = parse_message(line)
        if parsed is None:
            if not ignored_logged:
                ignored_logged = True
                logger.debug(
                    "Skills: %s wrote a line that isn't for CARL (ignored): %r",
                    slug,
                    session.scrub(line[:MAX_LOGGED_LINE]),
                )
            continue
        kind, value = parsed
        if kind == "result":
            return _result(value, manifest, session, logger, proc, proc.wait(EXIT_WAIT_S))
        reply = session.handle(value)
        try:
            proc.write_line(json.dumps(reply, ensure_ascii=True))
        except SandboxError:
            pass  # it ended or was stopped; the end of output follows
    code = proc.wait(EXIT_WAIT_S)
    if getattr(proc, "stopped", None) == DISK_STOP:
        logger.warning("Skills: %s wrote too much to disk and was stopped", slug)
        return ended(TOO_MUCH_DISK, code)
    if getattr(proc, "timed_out", False):
        logger.warning("Skills: %s timed out", slug)
        return ended(TIMED_OUT, code)
    if code is None:
        proc.kill()
        code = proc.wait(EXIT_WAIT_S)
    if code == 0:
        logger.warning("Skills: %s ended without a result", slug)
        return ended(NO_RESULT, code)
    summary = failed_exit(code)
    logger.warning("Skills: %s %s", slug, summary)
    return ended(summary, code)


def _result(
    value: Any,
    manifest: Manifest,
    session: FetchSession,
    logger: logging.Logger,
    proc: Any,
    code: int | None,
) -> BuiltResult:
    """The skill's result (it may still be ending: `code` is None then; it's killed
    when the run closes)."""
    slug = session.slug

    def bad(reason: str) -> BuiltResult:
        logger.warning("Skills: %s gave bad output (%s)", slug, reason)
        return BuiltResult(
            False,
            BAD_OUTPUT,
            exit_code=code,
            stderr=session.scrub(proc.stderr_tail()),
            fetches=session.count,
        )

    if manifest.pages:
        if len(json.dumps(value, ensure_ascii=False).encode("utf-8")) > PAGES_READ_LIMIT:
            return bad(f"over {PAGES_READ_LIMIT} bytes")
        try:
            text, raw_pages = check_pages_value(value)
        except BadOutput as exc:
            return bad(str(exc))
        pages, dropped = check_pages(raw_pages)
        pages, more = card_pages(pages, manifest.sites, session)
        dropped += more
        if dropped:
            logger.warning("Skills: %s dropped %d pages", slug, dropped)
        return BuiltResult(
            True, OK, _text(text, session), pages, exit_code=code, fetches=session.count
        )
    if not isinstance(value, str):
        return bad("the result isn't text")
    return BuiltResult(True, OK, _text(value, session), exit_code=code, fetches=session.count)


def _text(text: str, session: FetchSession) -> str:
    return session.cut(text, STDOUT_READ_LIMIT)


def card_pages(
    pages: Iterable[Page], sites: Iterable[str], session: FetchSession
) -> tuple[tuple[Page, ...], int]:
    """A built skill's checked pages, kept only on the card's sites and without a key in
    the address (others become gaps, so the numbers stay); titles scrubbed. Returns the
    pages (trailing gaps left off) and how many more were dropped."""
    allowed = {s.lower() for s in sites}
    kept: list[Page] = []
    dropped = 0
    for title, site, url in pages:
        if not url:
            kept.append(GAP)
        elif _host_of(url) not in allowed or session.has_key(url):
            kept.append(GAP)
            dropped += 1
        else:
            kept.append((session.scrub(title), site, url))
    while kept and not kept[-1][2]:
        kept.pop()
    return tuple(kept), dropped
