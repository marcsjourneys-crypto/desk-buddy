"""The fetch rules: what a skill may GET from the web, and how CARL fetches it.

Everything here runs on CARL's side. `FetchSession` holds one run's fetches: GET only; at
most MAX_FETCHES a run; the address at most MAX_FETCH_URL characters, http(s), no user
name or password, `check_url` passes, and the host (one trailing dot stripped) is one of
the card's `sites`; the name is resolved here and every address it resolves to must be
public, and the connection goes to that checked address (the host name kept for TLS and
the Host header), so DNS rebinding can't move it; redirects are followed here (at most
MAX_REDIRECTS), each checked the same way; request headers from an allowlist; `{{NAME}}`
placeholders replaced by the skill's own keys (only names its card declares, each only in
a request to the site its card entry names, and only over https), never allowed to change
the scheme, host or port. Key values are scrubbed from what goes back. Only the content
type of the response's headers is passed back.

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
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, quote_plus, urljoin, urlsplit

from desk_buddy.skills_store import Manifest
from desk_buddy.tools.urls import check_url, is_public_host, plain_line

log = logging.getLogger(__name__)

MAX_FETCHES = 10  # per run; the next one is refused
FETCH_TIMEOUT_S = 10.0  # per fetch, redirects included
MAX_BODY = 1024 * 1024  # bytes of a response read; more is cut ("truncated": true)
MAX_FETCH_URL = 2000
MAX_REDIRECTS = 3
MAX_HEADERS = 10
MAX_HEADER_VALUE = 500
MAX_CONTENT_TYPE = 200
MIN_SCRUBBED_KEY = 4  # key values shorter than this aren't scrubbed (they'd mangle text)
USER_AGENT = "CARL-42 desk robot (skill)"
REDIRECTS = frozenset({301, 302, 303, 307, 308})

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
    request to the one site the card ties that key to. A key's value the caller already
    filled in (in any form `key_forms` gives) is held to the same rules: refused in a
    request to any other site, and counted as a key below. A request or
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

    def fetch(self, url: str, headers: Mapping[str, str] | None = None) -> Fetched:
        """One checked GET (and its redirects). Counted, even when refused. Raises
        FetchRefused or FetchFailed, with the reason scrubbed and logged. What comes
        back is as the site sent it: the caller scrubs anything it passes on."""
        self.count += 1
        if self.count > MAX_FETCHES:
            if not self._too_many_logged:
                self._too_many_logged = True
                self._log.warning("Skills: %s fetch refused (too many fetches)", self.slug)
            raise FetchRefused("too many fetches")
        try:
            target, url_has_key, send, secret = self._request(url, headers)
            deadline = min(self._deadline, time.monotonic() + FETCH_TIMEOUT_S)
            got = self._fetcher.fetch(
                target,
                send,
                sites=self.sites,
                deadline=deadline,
                before_hop=_KeyRules(self, url_has_key, secret),
            )
        except FetchRefused as exc:
            reason = self.scrub(exc.reason)
            self._log.warning("Skills: %s fetch refused (%s)", self.slug, reason)
            raise FetchRefused(reason, off_card=exc.off_card) from None
        except FetchFailed as exc:
            reason = self.scrub(exc.reason)
            self._log.warning("Skills: %s fetch from %s failed (%s)", self.slug, exc.host, reason)
            raise FetchFailed(reason, exc.host) from None
        if got.plain_http:
            self._log.info("Skills: %s fetched %s over http (not https)", self.slug, got.host)
        self._log.info("Skills: %s fetched %s -> %d", self.slug, got.host, got.status)
        return got

    def handle(self, message: Mapping[str, Any]) -> dict[str, Any]:
        """One fetch request from a sandboxed skill (the broker's pipe message): the
        reply to send back, scrubbed."""
        try:
            got = self.fetch(message.get("fetch"), message.get("headers"))
        except (FetchRefused, FetchFailed) as exc:
            return {"error": exc.reason}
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

    def _request(
        self, template: Any, raw_headers: Any
    ) -> tuple[str, bool, dict[str, str], set[str]]:
        """The request with keys filled in: (url, whether it has a key, headers, names
        of headers with a key, lowercased). A key's value already in the address or a
        header (filled in by the caller) counts as a key too. Raises FetchRefused."""
        if not isinstance(template, str) or not template:
            raise FetchRefused("the address must be text")
        if raw_headers is None:
            raw_headers = {}
        if not isinstance(raw_headers, Mapping):
            raise FetchRefused("headers must be a dict of text names and text values")
        url = self._url(template)
        headers, secret = self._headers(raw_headers, _place(url)[1].removesuffix("."))
        return url, url != template or self.has_key(url), headers, secret

    def _only_to_its_site(self, text: str, host: str) -> None:
        """A key's value (in any form) only in a request to the site its card names."""
        for name, forms in self._forms.items():
            site = self._key_sites[name]
            if host != site and any(form in text for form in forms):
                raise FetchRefused(f"the key {name} only goes to {site}")

    def _url(self, template: str) -> str:
        if len(template) > MAX_FETCH_URL:
            raise FetchRefused(f"the address is over {MAX_FETCH_URL} characters")
        before = _place(template)
        host = before[1].removesuffix(".")
        self._only_to_its_site(template, host)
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
            self._only_to_its_site(value, host)
            filled = PLACEHOLDER.sub(lambda m: self._key(m[1], host), value)
            if filled != value or self.has_key(value):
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
            # Even on the same place: a key's value goes only to that key's own site.
            self._session._only_to_its_site(target.url, target.host)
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
