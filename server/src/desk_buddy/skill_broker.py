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

Everything the skill writes is untrusted. CARL fetches only what the rules in
`skill_fetch.py` allow (`FetchSession.handle`, over `FetchSession.fetch`); `{{NAME}}`
placeholders are filled there after the skill wrote them, so keys never enter the
sandbox, and they are scrubbed from every reply. The fetch names are re-exported here
for the broker's callers.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from desk_buddy.sandbox import DISK_STOP, SandboxBusy, SandboxError, SandboxProtocolError
from desk_buddy.skill_check import CONFIG_FILE
from desk_buddy.skill_fetch import (  # noqa: F401 (re-exported for the broker's callers)
    ALLOWED_CHARSETS,
    DEFAULT_PORTS,
    DENIED_HEADER,
    FETCH_TIMEOUT_S,
    HEADER_NAME,
    MAX_BODY,
    MAX_CONTENT_TYPE,
    MAX_FETCH_URL,
    MAX_FETCHES,
    MAX_HEADER_VALUE,
    MAX_HEADERS,
    MAX_REDIRECTS,
    MIN_SCRUBBED_KEY,
    PLACEHOLDER,
    REDIRECTS,
    USER_AGENT,
    Fetched,
    Fetcher,
    FetchFailed,
    FetchRefused,
    FetchSession,
    Target,
    _host_of,
    check_target,
    decode_body,
    is_public_ip,
    key_forms,
    resolve,
)
from desk_buddy.skills_store import ENTRY, MAX_MANIFEST_BYTES, Manifest
from desk_buddy.tools.skills import (
    PAGES_READ_LIMIT,
    STDOUT_READ_LIMIT,
    BadOutput,
    check_pages,
    check_pages_value,
)
from desk_buddy.tools.urls import GAP, Page

log = logging.getLogger(__name__)

MAX_CONFIG_BYTES = MAX_MANIFEST_BYTES
MAX_LOGGED_LINE = 200  # characters of an ignored stdout line logged (once a run)
EXIT_WAIT_S = 2.0  # after a result or the end of output, how long the process may take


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
