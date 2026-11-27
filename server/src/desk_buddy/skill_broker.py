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
names its card declares) after the skill wrote them, and never allowed to change the
scheme, host or port. Keys never enter the sandbox, and are scrubbed from every reply.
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
from urllib.parse import quote, urljoin, urlsplit

from desk_buddy.sandbox import SandboxBusy, SandboxError, SandboxProtocolError
from desk_buddy.skill_check import CONFIG_FILE
from desk_buddy.skills_store import ENTRY, MAX_MANIFEST_BYTES, Manifest
from desk_buddy.tools.skills import (
    PAGES_READ_LIMIT,
    STDOUT_READ_LIMIT,
    BadOutput,
    check_pages,
    check_pages_value,
)
from desk_buddy.tools.urls import Page, check_url, is_public_host, plain_line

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
PLACEHOLDER = re.compile(r"\{\{([A-Za-z0-9_]{1,64})\}\}", re.ASCII)

# What a run ended as (BuiltResult.summary).
OK = "ok"
TIMED_OUT = "timed out"
BAD_OUTPUT = "bad output"
NO_RESULT = "no result"
UNAVAILABLE = "sandbox unavailable"
BUSY = "busy"
INVALID = "not a valid skill"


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
    BAD_OUTPUT, NO_RESULT, UNAVAILABLE, BUSY, INVALID, or "failed (exit N)"). `text` is
    the result as the skill gave it (cut to STDOUT_READ_LIMIT characters; not yet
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
    try:
        code = (folder / ENTRY).read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("main.py isn't UTF-8") from None
    config: Any = {}
    path = folder / CONFIG_FILE
    if path.is_file():
        data = path.read_bytes()
        if len(data) > MAX_CONFIG_BYTES:
            raise ValueError("config.json is too big")
        try:
            config = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise ValueError("config.json isn't valid JSON") from None
        if not isinstance(config, dict):
            raise ValueError("config.json isn't a JSON object")
    return SkillSource(slug or folder.name, code, config)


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


def check_target(url: Any, sites: Iterable[str]) -> Target:
    """An address the broker may fetch: at most MAX_FETCH_URL characters, check_url
    passes (http or https, a host, no user name or password, nothing invisible), and
    the host is one of `sites`. Raises FetchRefused."""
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
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    default = 443 if scheme == "https" else 80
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
        self.sock = socket.create_connection((self._ip, self.port), self.timeout)


class _PinnedHTTPS(_Held, http.client.HTTPSConnection):
    """The checked address, with TLS for the host name (SNI and certificate checks)."""

    def __init__(
        self, host: str, port: int, ip: str, timeout: float, context: ssl.SSLContext
    ) -> None:
        http.client.HTTPSConnection.__init__(self, host, port, timeout=timeout, context=context)
        self._ip = ip
        self._tls = context

    def connect(self) -> None:
        sock = socket.create_connection((self._ip, self.port), self.timeout)
        try:
            self.sock = self._tls.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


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

    `resolver` and `ip_allowed` exist for tests only (a loopback test server under a
    made-up public name); production uses the defaults: the system resolver and
    `is_public_ip`. Never pass a weaker `ip_allowed` outside tests."""

    def __init__(
        self,
        *,
        resolver: Callable[[str, int], list[str]] = resolve,
        ip_allowed: Callable[[str], bool] = is_public_ip,
        ssl_context: ssl.SSLContext | None = None,
        max_body: int = MAX_BODY,
    ) -> None:
        self._resolver = resolver
        self._ip_allowed = ip_allowed
        self._tls = ssl_context or ssl.create_default_context()
        self._max_body = max_body

    def fetch(
        self,
        url: str,
        headers: Mapping[str, str],
        *,
        sites: Iterable[str],
        deadline: float,
        secret_headers: Iterable[str] = (),
    ) -> Fetched:
        """GET `url` (already checked by the caller; checked again here) with `headers`.
        Headers named in `secret_headers` (they carry a key) are dropped when a redirect
        leaves the scheme, host and port they were written for. Raises FetchRefused or
        FetchFailed."""
        sites = tuple(sites)
        secret = {name.lower() for name in secret_headers}
        send = dict(headers)
        target = check_target(url, sites)
        plain_http = target.scheme == "http"
        for hop in range(MAX_REDIRECTS + 1):
            ip = self._checked_ip(target, deadline)
            status, content_type, location, body, truncated = self._get(target, ip, send, deadline)
            if status in REDIRECTS and location is not None:
                if hop == MAX_REDIRECTS:
                    raise FetchRefused("too many redirects")
                try:
                    following = check_target(urljoin(target.url, location), sites)
                except FetchRefused as exc:
                    if exc.off_card:
                        raise FetchRefused("redirected to a site that isn't on the card") from None
                    raise FetchRefused(
                        f"redirected to an address that isn't allowed ({exc})"
                    ) from None
                if following.place != target.place:
                    send = {k: v for k, v in send.items() if k.lower() not in secret}
                plain_http = plain_http or following.scheme == "http"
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
            raise FetchFailed("the secure connection failed", target.host) from None
        except TimeoutError:
            raise FetchFailed("the site took too long", target.host) from None
        except (OSError, http.client.HTTPException, UnicodeError, ValueError):
            raise FetchFailed("the site couldn't be reached", target.host) from None
        finally:
            conn.release()

    def _read(self, response: Any, sock: Any, deadline: float) -> tuple[bytes, bool]:
        chunks: list[bytes] = []
        total = 0
        while total <= self._max_body:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            if sock is not None:
                sock.settimeout(remaining)
            chunk = response.read(min(65536, self._max_body + 1 - total))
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
            codecs.lookup(charset)
            return body.decode(charset, errors="replace")
        except (LookupError, ValueError, TypeError):
            pass
    return body.decode("utf-8", errors="replace")


# --- one run's fetches ---


class FetchSession:
    """The fetches of one run: the count, the request checks, the keys and the log."""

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
        scrub: dict[str, str] = {}
        for name, value in self._keys.items():
            if len(value) >= MIN_SCRUBBED_KEY:
                scrub[value] = "{{" + name + "}}"
                scrub[quote(value, safe="")] = "{{" + name + "}}"
        # Longest first, so a value inside another's quoted form is replaced whole.
        self._scrub = sorted(scrub.items(), key=lambda kv: -len(kv[0]))
        self._too_many_logged = False

    def scrub(self, text: str) -> str:
        """Any key value (as is or URL-quoted) put back as its placeholder."""
        for value, placeholder in self._scrub:
            if value in text:
                text = text.replace(value, placeholder)
        return text

    def handle(self, message: Mapping[str, Any]) -> dict[str, Any]:
        """One fetch request from the skill: the reply to send back."""
        self.count += 1
        if self.count > MAX_FETCHES:
            if not self._too_many_logged:
                self._too_many_logged = True
                self._log.warning("Skills: %s fetch refused (too many fetches)", self.slug)
            return {"error": "too many fetches"}
        try:
            url, headers, secret_headers = self._request(message)
            deadline = min(self._deadline, time.monotonic() + FETCH_TIMEOUT_S)
            got = self._fetcher.fetch(
                url,
                headers,
                sites=self.sites,
                deadline=deadline,
                secret_headers=secret_headers,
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
        reply: dict[str, Any] = {
            "status": got.status,
            "text": self.scrub(decode_body(got.body, got.content_type)),
            "content_type": self.scrub(content_type),
            "url": self.scrub(got.url),
        }
        if got.truncated:
            reply["truncated"] = True
        return reply

    def _request(self, message: Mapping[str, Any]) -> tuple[str, dict[str, str], list[str]]:
        """The request with keys filled in: (url, headers, names of headers with a key).
        Raises FetchRefused."""
        template = message.get("fetch")
        raw_headers = message.get("headers")
        if not isinstance(template, str) or not template:
            raise FetchRefused("the address must be text")
        if raw_headers is None:
            raw_headers = {}
        if not isinstance(raw_headers, dict):
            raise FetchRefused("headers must be a dict of text names and text values")
        headers, secret_headers = self._headers(raw_headers)
        return self._url(template), headers, secret_headers

    def _url(self, template: str) -> str:
        if len(template) > MAX_FETCH_URL:
            raise FetchRefused(f"the address is over {MAX_FETCH_URL} characters")
        before = _place(template)
        url = PLACEHOLDER.sub(lambda m: quote(self._key(m[1]), safe=""), template)
        if _place(url) != before:
            raise FetchRefused("a key can't change the address's site")
        check_target(url, self.sites)  # raises FetchRefused (again in the fetcher)
        return url

    def _headers(self, raw: Mapping[Any, Any]) -> tuple[dict[str, str], list[str]]:
        if len(raw) > MAX_HEADERS:
            raise FetchRefused(f"at most {MAX_HEADERS} headers")
        headers: dict[str, str] = {}
        seen: set[str] = set()
        secret: list[str] = []
        for name, value in raw.items():
            if not isinstance(name, str) or not HEADER_NAME.fullmatch(name):
                raise FetchRefused("a header isn't on the allowed list")
            if name.lower() in seen:
                raise FetchRefused("a header is given twice")
            seen.add(name.lower())
            if not isinstance(value, str):
                raise FetchRefused("a header value must be text")
            _check_header_value(value)
            filled = PLACEHOLDER.sub(lambda m: self._key(m[1]), value)
            if filled != value:
                secret.append(name)
                _check_header_value(filled)
            headers[name] = filled
        if "user-agent" not in seen:
            headers["User-Agent"] = USER_AGENT
        return headers, secret

    def _key(self, name: str) -> str:
        value = self._keys.get(name)
        if not value:
            raise FetchRefused(f"no key saved for {name}")
        return value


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
            False, summary, exit_code=code, stderr=proc.stderr_tail(), fetches=session.count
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
            False, BAD_OUTPUT, exit_code=code, stderr=proc.stderr_tail(), fetches=session.count
        )

    if manifest.pages:
        if len(json.dumps(value, ensure_ascii=False).encode("utf-8")) > PAGES_READ_LIMIT:
            return bad(f"over {PAGES_READ_LIMIT} bytes")
        try:
            text, raw_pages = check_pages_value(value)
        except BadOutput as exc:
            return bad(str(exc))
        pages, dropped = check_pages(raw_pages)
        if dropped:
            logger.warning("Skills: %s dropped %d pages", slug, dropped)
        return BuiltResult(
            True, OK, _text(text, session), pages, exit_code=code, fetches=session.count
        )
    if not isinstance(value, str):
        return bad("the result isn't text")
    return BuiltResult(True, OK, _text(value, session), exit_code=code, fetches=session.count)


def _text(text: str, session: FetchSession) -> str:
    return session.scrub(text[:STDOUT_READ_LIMIT])
