"""Recipe skills: a recipe is data (recipe.json) that CARL's own interpreter runs, so no
model-written code ever runs.

This module checks a recipe: the template scanner (`parse_template`), the schema
(`check_recipe`) and the folder (`check_folder`); and runs one (`run_recipe`): the
fetches in order, each reply parsed as JSON or as an RSS/Atom feed, then `say` (and
`list`) filled in. Templates are parsed by the small scanner below into literal,
placeholder and key parts, never by Python's own string formatting or templates and
never evaluated, so filling them is one pass and a filled-in value is never scanned
again. The limits are module constants so the builder's prompt can quote them.
"""

from __future__ import annotations

import html
import json
import math
import os
import re
import time
import unicodedata
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote, urlsplit

from desk_buddy.skill_fetch import (
    DEFAULT_PORTS,
    DENIED_HEADER,
    HEADER_NAME,
    MAX_FETCH_URL,
    MAX_HEADER_VALUE,
    MAX_HEADERS,
    PLACEHOLDER,
    Fetched,
    FetchFailed,
    FetchRefused,
    decode_body,
)
from desk_buddy.skills_store import MANIFEST, RECIPE_ENTRY, SECRETS_FILE, Manifest, is_link
from desk_buddy.tools.urls import check_url, plain_line

RECIPE_FILE = RECIPE_ENTRY  # "recipe.json"
ALLOWED_FILES = frozenset({MANIFEST, RECIPE_FILE, SECRETS_FILE})
REQUIRED_FILES = (MANIFEST, RECIPE_FILE)

# --- limits ---
MAX_RECIPE_BYTES = 32 * 1024  # recipe.json, UTF-8
MAX_FETCHES = 3
MAX_URL = MAX_FETCH_URL  # 2000
MAX_SAY = 500
MAX_VALUES = 20
MAX_VALUE_TEXT = 200
MAX_MAPS = 10
MAX_MAP_ENTRIES = 100
MAX_MAP_KEY = 100
MAX_MAP_VALUE = 100
MAX_LIST_FIRST = 10
MAX_LIST_SAY = 200
MAX_LIST_PAGE = 500
MAX_LIST_JOIN = 10
DEFAULT_LIST_JOIN = ". "
MAX_PATH_SEGMENTS = 8
MAX_ROUND = 3
MAX_FIRST_CHARS = 500
MAX_DEFAULT_TEXT = 50

NAME = re.compile(r"[a-z][a-z0-9_]{0,29}", re.ASCII)  # fetches, values and maps
RESERVED_NAMES = frozenset({"input", "value", "now", "item"})
NOW_FIELDS = frozenset({"date", "time", "weekday"})
DATE_DIRECTIVES = frozenset("aAbBdmyYHIMp")
DATE_LITERALS = frozenset(" ,:-/.")
FILTERS = frozenset({"round", "upper", "lower", "first", "date", "map", "default"})

_SEGMENT = re.compile(r"[A-Za-z0-9_-]+", re.ASCII)
_FILTER_NAME = re.compile(r"[a-z]+", re.ASCII)
_KEY_NAME = re.compile(r"[A-Za-z0-9_]{1,64}", re.ASCII)

TOP_KEYS = frozenset({"values", "fetch", "say", "maps", "list"})
FETCH_KEYS = frozenset({"name", "url", "headers"})
LIST_KEYS = frozenset({"from", "first", "say", "join", "page"})


class RecipeError(ValueError):
    """A template that doesn't scan: the message is a plain sentence."""


# --- the template scanner ---


@dataclass(frozen=True)
class Literal:
    """Text copied as it is."""

    text: str


@dataclass(frozen=True)
class Filter:
    """`name` or `name:arg` (the arg is everything after the first colon, as written)."""

    name: str
    arg: str | None = None


@dataclass(frozen=True)
class Placeholder:
    """`{a.b.0|filter|filter:arg}`: a dotted path and its filters, applied in order."""

    path: tuple[str, ...]
    filters: tuple[Filter, ...] = ()

    @property
    def dotted(self) -> str:
        return ".".join(self.path)


@dataclass(frozen=True)
class Key:
    """`{{NAME}}`: a key from the skill's .env, filled in only in a fetch."""

    name: str


Part = Literal | Placeholder | Key


def parse_path(text: str) -> tuple[str, ...]:
    """A dotted path: 1 to MAX_PATH_SEGMENTS segments of letters, digits, `_` and `-`."""
    segments = tuple(text.split("."))
    if not text or not all(_SEGMENT.fullmatch(s) for s in segments):
        raise RecipeError(f"{{{text}}} isn't a path like a.b.0")
    if len(segments) > MAX_PATH_SEGMENTS:
        raise RecipeError(f"{{{text}}} has more than {MAX_PATH_SEGMENTS} parts")
    return segments


def _placeholder(body: str) -> Placeholder:
    if not body:
        raise RecipeError("{} is empty; write a path inside it, like {input.text}")
    path_text, *filter_texts = body.split("|")
    path = parse_path(path_text)
    filters = []
    for text in filter_texts:
        name, colon, arg = text.partition(":")
        if not _FILTER_NAME.fullmatch(name):
            raise RecipeError(f"{{{body}}} has a filter that isn't a lowercase name")
        filters.append(Filter(name, arg if colon else None))
    return Placeholder(path, tuple(filters))


def parse_template(text: str) -> list[Part]:
    """Scan a template into parts. `{{NAME}}` is a key and `{…}` a placeholder; a stray
    `}`, an unclosed `{`, `{}` or a bad path or filter raises RecipeError. Adjacent
    literal text is one part."""
    parts: list[Part] = []
    literal: list[str] = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == "}":
            raise RecipeError("there's a } without a { before it")
        if c != "{":
            literal.append(c)
            i += 1
            continue
        if literal:
            parts.append(Literal("".join(literal)))
            literal = []
        if text.startswith("{{", i):
            end = text.find("}}", i + 2)
            if end < 0:
                raise RecipeError("there's a {{ without }} after it")
            name = text[i + 2 : end]
            if not _KEY_NAME.fullmatch(name):
                raise RecipeError("a key is written {{NAME}}, with letters, digits and _")
            parts.append(Key(name))
            i = end + 2
            continue
        end = text.find("}", i + 1)
        if end < 0:
            raise RecipeError("there's a { without } after it")
        body = text[i + 1 : end]
        if "{" in body:
            raise RecipeError("there's a { inside a placeholder")
        parts.append(_placeholder(body))
        i = end + 1
    if literal:
        parts.append(Literal("".join(literal)))
    return parts


# --- the recipe check ---


class _Checker:
    def __init__(self, manifest: Manifest) -> None:
        self.manifest = manifest
        self.problems: list[str] = []
        self.values: set[str] = set()
        self.maps: set[str] = set()
        self.fetch_names: list[str] = []  # the fetches checked so far, valid names only
        self.all_fetch_names: set[str] = set()  # every fetch's name, to word "runs later"
        self.keys = {k.name: k for k in manifest.keys}
        self.sites = {s.lower() for s in manifest.sites}

    def add(self, where: str, problem: str) -> None:
        self.problems.append(f"{where}: {problem}")

    # -- the parts --

    def check(self, raw: Any) -> list[str]:
        if not isinstance(raw, dict):
            return ["recipe: it must be a JSON object"]
        self._unknown("recipe", raw, TOP_KEYS)
        try:
            size = len(json.dumps(raw, ensure_ascii=False).encode("utf-8"))
        except (TypeError, ValueError, RecursionError):
            self.add("recipe", "it must be plain JSON")
        else:
            if size > MAX_RECIPE_BYTES:
                self.add("recipe", f"it is over {MAX_RECIPE_BYTES // 1024} KB")
        self._values(raw.get("values", {}))
        self._maps(raw.get("maps", {}))
        fetches = raw.get("fetch")
        if isinstance(fetches, list):
            self.all_fetch_names = {
                f["name"] for f in fetches if isinstance(f, dict) and isinstance(f.get("name"), str)
            }
        self._fetches(fetches)
        say = raw.get("say")
        if "say" not in raw:
            self.add("say", "it is required")
        else:
            self._text("say", say, MAX_SAY, required=True)
        if "list" in raw:
            self._list(raw["list"])
        return self.problems

    def _unknown(self, where: str, raw: dict, allowed: frozenset[str]) -> None:
        for key in raw:
            if key not in allowed:
                known = ", ".join(sorted(allowed))
                self.add(where, f"{_short(key)} isn't a known field (the fields are {known})")

    def _values(self, raw: Any) -> None:
        if not isinstance(raw, dict):
            self.add("values", "it must be an object of names and values")
            return
        if len(raw) > MAX_VALUES:
            self.add("values", f"there can be at most {MAX_VALUES}")
        for name, value in raw.items():
            if not isinstance(name, str) or not NAME.fullmatch(name):
                self.add(
                    "values", f"the name {_short(name)} must be lowercase letters, digits and _"
                )
                continue
            self.values.add(name)
            where = f"values {name}"
            if isinstance(value, bool) or not isinstance(value, (str, int, float)):
                self.add(where, "it must be text or a number")
            elif isinstance(value, float) and not math.isfinite(value):
                self.add(where, "it must be a real number")
            elif isinstance(value, str):
                if len(value) > MAX_VALUE_TEXT:
                    self.add(where, f"it is over {MAX_VALUE_TEXT} characters")
                elif "{" in value or "}" in value:
                    self.add(where, "a value is plain text, with no { or } (and no keys)")

    def _maps(self, raw: Any) -> None:
        if not isinstance(raw, dict):
            self.add("maps", "it must be an object of named maps")
            return
        if len(raw) > MAX_MAPS:
            self.add("maps", f"there can be at most {MAX_MAPS}")
        for name, entries in raw.items():
            if not isinstance(name, str) or not NAME.fullmatch(name):
                self.add("maps", f"the name {_short(name)} must be lowercase letters, digits and _")
                continue
            self.maps.add(name)
            where = f"map {name}"
            if not isinstance(entries, dict):
                self.add(where, "it must be an object of text to text")
                continue
            if len(entries) > MAX_MAP_ENTRIES:
                self.add(where, f"it can have at most {MAX_MAP_ENTRIES} entries")
            for key, value in entries.items():
                if not isinstance(key, str) or len(key) > MAX_MAP_KEY:
                    self.add(where, f"an entry's name is over {MAX_MAP_KEY} characters")
                if not isinstance(value, str):
                    self.add(where, f"the entry {_short(key)} must be text")
                elif len(value) > MAX_MAP_VALUE:
                    self.add(where, f"the entry {_short(key)} is over {MAX_MAP_VALUE} characters")

    def _fetches(self, raw: Any) -> None:
        if raw is None:
            self.add("fetch", "it is required")
            return
        if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_FETCHES:
            self.add("fetch", f"it must be a list of 1 to {MAX_FETCHES} fetches")
            if not isinstance(raw, list):
                return
        for index, fetch in enumerate(raw[:MAX_FETCHES], start=1):
            self._fetch(index, fetch)

    def _fetch(self, index: int, raw: Any) -> None:
        where = f"fetch {index}"
        if not isinstance(raw, dict):
            self.add(where, "it must be an object with a name and a url")
            return
        self._unknown(where, raw, FETCH_KEYS)
        name = raw.get("name")
        if not isinstance(name, str) or not NAME.fullmatch(name):
            self.add(f"{where} name", "it must be lowercase letters, digits and _ (at most 30)")
            name = None
        elif name in RESERVED_NAMES:
            self.add(f"{where} name", f"{name} is reserved; choose another name")
            name = None
        elif name in self.fetch_names:
            self.add(f"{where} name", f"{name} is used by an earlier fetch")
            name = None
        host, https = self._url(where, raw.get("url"), name)
        headers = raw.get("headers", {})
        if not isinstance(headers, dict):
            self.add(f"{where} headers", "it must be an object of header names and values")
        else:
            self._headers(where, headers, name, host, https)
        if name is not None:
            self.fetch_names.append(name)

    def _url(self, where: str, url: Any, own: str | None) -> tuple[str | None, bool]:
        """Check one address; returns its host (None if unreadable) and whether it is
        https."""
        where = f"{where} url"
        if not isinstance(url, str) or not url:
            self.add(where, "it is required, as text")
            return None, False
        if len(url) > MAX_URL:
            self.add(where, f"it is over {MAX_URL} characters")
            return None, False
        scheme = next((s for s in ("https", "http") if url.startswith(s + "://")), None)
        if scheme is None:
            self.add(where, "it must start with https:// or http://, written out")
            return None, False
        rest = url[len(scheme) + 3 :]
        authority = re.split(r"[/?#]", rest, maxsplit=1)[0]
        if "{" in authority or "}" in authority:
            self.add(where, "the host must be written out, with no placeholder or key in it")
            return None, False
        if "@" in authority:
            self.add(where, "it can't contain a user name or password")
            return None, False
        try:
            parts = parse_template(url)
        except RecipeError as exc:
            self.add(where, str(exc))
            return None, False
        filled = "".join(p.text if isinstance(p, Literal) else "x" for p in parts)
        try:
            check_url(filled, max_length=MAX_URL)
            split = urlsplit(filled)
            port = split.port
            host = (split.hostname or "").lower()
        except ValueError as exc:
            message = str(exc).rstrip(".")
            self.add(where, message[:1].lower() + message[1:])
            return None, False
        if port is not None and port != DEFAULT_PORTS[scheme]:
            self.add(where, f"only the standard port ({DEFAULT_PORTS[scheme]}) for {scheme}")
        if host not in self.sites:
            self.add(where, f"{host} isn't one of the card's sites")
        https = scheme == "https"
        in_fragment = False
        for part in parts:
            if isinstance(part, Literal) and "#" in part.text:
                in_fragment = True
            elif isinstance(part, Key) and in_fragment:
                self.add(where, f"{{{{{part.name}}}}}: a key can't go after the # in an address")
        self._parts(where, parts, own=own, keys_to=(host, https))
        return host, https

    def _headers(
        self, where: str, raw: dict, own: str | None, host: str | None, https: bool
    ) -> None:
        if len(raw) > MAX_HEADERS:
            self.add(f"{where} headers", f"there can be at most {MAX_HEADERS}")
        seen: set[str] = set()
        for name, value in raw.items():
            if not isinstance(name, str) or not HEADER_NAME.fullmatch(name):
                self.add(f"{where} headers", f"{_short(name)} isn't on the allowed list of headers")
                continue
            if DENIED_HEADER.fullmatch(name):
                self.add(f"{where} headers", f"{_short(name)} isn't allowed")
                continue
            if name.lower() in seen:
                self.add(f"{where} headers", f"{name} is given twice")
                continue
            seen.add(name.lower())
            at = f"{where} header {name}"
            if not isinstance(value, str):
                self.add(at, "the value must be text")
                continue
            if len(value) > MAX_HEADER_VALUE:
                self.add(at, f"the value is over {MAX_HEADER_VALUE} characters")
                continue
            try:
                parts = parse_template(value)
            except RecipeError as exc:
                self.add(at, str(exc))
                continue
            literal = "".join(p.text for p in parts if isinstance(p, Literal))
            if any(unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") for c in literal):
                self.add(at, "the value must be one line of plain text")
            self._parts(at, parts, own=own, keys_to=(host, https))

    def _list(self, raw: Any) -> None:
        if not isinstance(raw, dict):
            self.add("list", "it must be an object with from, first and say")
            return
        self._unknown("list", raw, LIST_KEYS)
        source = raw.get("from")
        if not isinstance(source, str):
            self.add("list from", "it is required: a path to a list, like news.items")
        else:
            self._list_from(source)
        first = raw.get("first")
        if isinstance(first, bool) or not isinstance(first, int):
            self.add("list first", f"it is required: a whole number from 1 to {MAX_LIST_FIRST}")
        elif not 1 <= first <= MAX_LIST_FIRST:
            self.add("list first", f"it must be from 1 to {MAX_LIST_FIRST}")
        if "say" not in raw:
            self.add("list say", "it is required")
        else:
            self._text("list say", raw["say"], MAX_LIST_SAY, required=True, item=True)
        if "join" in raw:
            join = raw["join"]
            if not isinstance(join, str):
                self.add("list join", "it must be text")
            elif len(join) > MAX_LIST_JOIN:
                self.add("list join", f"it is over {MAX_LIST_JOIN} characters")
        if "page" in raw:
            if not self.manifest.pages:
                self.add("list page", 'it needs "pages": true in skill.json')
            self._text("list page", raw["page"], MAX_LIST_PAGE, required=True, item=True)

    def _list_from(self, source: str) -> None:
        if "|" in source:
            self.add("list from", "it is a plain path, with no filters")
            return
        try:
            path = parse_path(source)
        except RecipeError as exc:
            self.add("list from", str(exc))
            return
        if path[0] not in self.fetch_names:
            self.add("list from", "it must start with the name of a fetch")

    def _text(
        self, where: str, text: Any, limit: int, *, required: bool, item: bool = False
    ) -> None:
        if not isinstance(text, str):
            self.add(where, "it must be text")
            return
        if required and not text.strip():
            self.add(where, "it can't be empty")
            return
        if len(text) > limit:
            self.add(where, f"it is over {limit} characters")
            return
        try:
            parts = parse_template(text)
        except RecipeError as exc:
            self.add(where, str(exc))
            return
        self._parts(where, parts, item=item)

    # -- placeholders, filters and keys --

    def _parts(
        self,
        where: str,
        parts: list[Part],
        *,
        own: str | None = None,
        item: bool = False,
        keys_to: tuple[str | None, bool] | None = None,
    ) -> None:
        for part in parts:
            if isinstance(part, Key):
                self._key(where, part.name, keys_to)
            elif isinstance(part, Placeholder):
                self._path(where, part, own=own, item=item)
                for flt in part.filters:
                    self._filter(where, part, flt)

    def _key(self, where: str, name: str, keys_to: tuple[str | None, bool] | None) -> None:
        spec = self.keys.get(name)
        if spec is None:
            self.add(where, f"{{{{{name}}}}} isn't one of the card's keys")
        elif keys_to is None:
            self.add(where, f"{{{{{name}}}}}: keys may only be used in a fetch's url or headers")
        elif not keys_to[1]:
            self.add(where, f"{{{{{name}}}}}: keys are only sent over https")
        elif keys_to[0] is not None and keys_to[0] != spec.site.lower():
            self.add(where, f"{{{{{name}}}}} may only be sent to {spec.site}")

    def _path(self, where: str, part: Placeholder, *, own: str | None, item: bool) -> None:
        path = part.path
        head, rest = path[0], path[1:]
        shown = "{" + part.dotted + "}"
        if head == "input":
            if len(rest) != 1:
                self.add(where, f"{shown}: write input.text or input.<choice>")
            elif rest[0] == "text":
                if self.manifest.text is None:
                    self.add(where, f"{shown}: input.text needs a text input in skill.json")
            elif rest[0] not in {c.name for c in self.manifest.choices}:
                self.add(where, f"{shown}: input.{rest[0]} isn't one of the skill's choices")
        elif head == "value":
            if len(rest) != 1 or rest[0] not in self.values:
                self.add(where, f"{shown}: value.{'.'.join(rest)} isn't in values")
        elif head == "now":
            if len(rest) != 1 or rest[0] not in NOW_FIELDS:
                self.add(
                    where, f"{shown}: now.{'.'.join(rest)} isn't known (use date, time or weekday)"
                )
        elif head == "item":
            if not item:
                self.add(where, f"{shown}: item is only for list say and list page")
        elif head == own:
            self.add(where, f"{shown}: a fetch can't use its own reply ({head})")
        elif head in self.fetch_names:
            pass
        elif own is not None and head in self.all_fetch_names:
            self.add(where, f"{shown}: the fetch {head} runs later, so its reply isn't there yet")
        else:
            self.add(where, f"{shown}: {head} isn't input, value, now or a fetch's name")

    def _filter(self, where: str, part: Placeholder, flt: Filter) -> None:
        name, arg = flt.name, flt.arg
        shown = "{" + part.dotted + "}"
        bad = f"{shown}: the filter {name}"
        if name not in FILTERS:
            known = ", ".join(sorted(FILTERS))
            self.add(where, f"{bad} isn't known (the filters are {known})")
        elif name in ("upper", "lower"):
            if arg is not None:
                self.add(where, f"{bad} takes no argument")
        elif name == "round":
            if arg is not None and not (arg.isascii() and arg.isdigit() and int(arg) <= MAX_ROUND):
                self.add(where, f"{bad} takes 0 to {MAX_ROUND} decimal places, like round:1")
        elif name == "first":
            if not (
                arg is not None
                and arg.isascii()
                and arg.isdigit()
                and 1 <= int(arg) <= MAX_FIRST_CHARS
            ):
                self.add(where, f"{bad} takes 1 to {MAX_FIRST_CHARS} characters, like first:80")
        elif name == "date":
            if not arg or not _date_format_ok(arg):
                self.add(
                    where,
                    f"{bad} takes a format using only %a %A %b %B %d %m %y %Y %H %I %M %p, "
                    "spaces and , : - / .",
                )
        elif name == "map":
            if arg not in self.maps:
                self.add(where, f"{bad}: there's no map named {arg or '(none)'}")
        elif name == "default":
            if arg is None:
                self.add(where, f"{bad} takes text, like default:unknown")
            elif len(arg) > MAX_DEFAULT_TEXT:
                self.add(where, f"{bad} text is over {MAX_DEFAULT_TEXT} characters")


def _short(name: Any) -> str:
    """A recipe-supplied name as shown in a problem: at most 40 characters."""
    return str(name)[:40]


def _date_format_ok(fmt: str) -> bool:
    i = 0
    while i < len(fmt):
        c = fmt[i]
        if c == "%":
            if i + 1 >= len(fmt) or fmt[i + 1] not in DATE_DIRECTIVES:
                return False
            i += 2
        elif c in DATE_LITERALS:
            i += 1
        else:
            return False
    return True


def check_recipe(raw: Any, manifest: Manifest) -> list[str]:
    """The problems with a recipe (the parsed recipe.json) for this manifest, one plain
    sentence each, starting with where it is ("fetch 2 url: ..."). Empty if it's fine.
    Uses only the manifest's choices, text, pages, sites and keys."""
    return _Checker(manifest).check(raw)


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise RecipeError(f"{RECIPE_FILE}: the key {_short(key)} is there twice")
        out[key] = value
    return out


def load_recipe(data: bytes) -> Any:
    """recipe.json's bytes parsed, as check_recipe takes them: at most MAX_RECIPE_BYTES,
    UTF-8 (a BOM is fine), JSON with no key repeated in any object (as for skill.json, so
    what's checked is never one copy of a key and what's read another). Raises
    RecipeError with a plain reason."""
    if len(data) > MAX_RECIPE_BYTES:
        raise RecipeError(f"{RECIPE_FILE} is over {MAX_RECIPE_BYTES // 1024} KB")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise RecipeError(f"{RECIPE_FILE} isn't UTF-8 text") from None
    try:
        return json.loads(text, object_pairs_hook=_no_duplicate_keys, parse_constant=_no_constant)
    except RecipeError:
        raise
    except RecursionError:
        raise RecipeError(f"{RECIPE_FILE} isn't valid JSON (nested too deeply)") from None
    except ValueError:
        raise RecipeError(f"{RECIPE_FILE} isn't valid JSON") from None


# --- the folder ---


def check_folder(folder: Path) -> list[str]:
    """The problems with a recipe skill's folder: only skill.json, recipe.json (at most
    MAX_RECIPE_BYTES) and an optional .env, all regular files; no folders, no links,
    nothing else. Links are never followed, and the folder itself mustn't be one."""
    names: set[str] = set()
    problems: list[str] = []
    try:
        if is_link(folder):
            return ["the skill folder is a link; links aren't allowed"]
    except OSError:
        pass  # missing or unreadable: scandir below says so
    try:
        with os.scandir(folder) as entries:
            for entry in sorted(entries, key=lambda e: e.name):
                try:
                    link = is_link(entry)
                except OSError:
                    link = True  # can't tell, so don't trust it
                if link:
                    problems.append(f"{entry.name} is a link; links aren't allowed")
                elif entry.is_dir(follow_symlinks=False):
                    problems.append(
                        f"the folder {entry.name} isn't allowed; a recipe skill has no folders"
                    )
                elif not entry.is_file(follow_symlinks=False):
                    problems.append(f"{entry.name} isn't a regular file")
                elif entry.name not in ALLOWED_FILES:
                    problems.append(
                        f"the file {entry.name} isn't allowed; a recipe skill is only "
                        "skill.json, recipe.json and .env"
                    )
                else:
                    names.add(entry.name)
                    if (
                        entry.name == RECIPE_FILE
                        and entry.stat(follow_symlinks=False).st_size > MAX_RECIPE_BYTES
                    ):
                        problems.append(f"{RECIPE_FILE} is over {MAX_RECIPE_BYTES // 1024} KB")
    except OSError as exc:
        return [f"the skill folder can't be read ({type(exc).__name__})"]
    problems.extend(f"{name} is missing" for name in REQUIRED_FILES if name not in names)
    return problems


# --- running a recipe ---

RUN_DEADLINE_S = 30  # all the fetches together (or the manifest's timeout_seconds if lower)
MAX_FEED_ITEMS = 50
MAX_SUMMARY = 300
OUTLINE_DEPTH = 3
OUTLINE_CHARS = 1500
OUTLINE_SCALAR = 40

# RecipeResult.reason, the wording Claude gets (and the runner maps)
NOT_ALLOWED = "failed: not allowed"
UNEXPECTED = "failed (unexpected reply)"
BAD_VALUE = "failed (bad value)"
NO_KEY = "failed (no key saved)"
TIMED_OUT = "failed: timed out"


def couldnt_reach(site: str) -> str:
    """The reason for a fetch that was refused, failed or got an error status."""
    return f"failed (couldn't reach {site})"


@dataclass(frozen=True)
class RecipeResult:
    """One run. `text` is the spoken text (one line, scrubbed, not yet cut or wrapped);
    `pages` (only with a `list.page`) is [{"title", "url"}], in the list's order, only on
    the card's sites: a dropped page keeps its slot as {"title": "", "url": ""} (trailing
    ones left off), the shape `tools/skills.check_pages_value` and `check_pages` take.
    `reason` is the failed (...) wording for Claude ("" when ok); `detail` is for the
    log and the builder only (where it failed, missing paths, host and status); `outline`
    is for the builder only, wrapped as untrusted: the reply that lacked a path. All of
    them are scrubbed of the skill's keys."""

    ok: bool
    text: str = ""
    pages: list[dict] | None = None
    reason: str = ""
    detail: str = ""
    outline: str = ""


class Session(Protocol):
    """What run_recipe fetches with (a skill_fetch.FetchSession; a fake in tests). A
    `scrub(text) -> text` method, if it has one, is used on everything that goes back."""

    def fetch(self, url: str, headers: Mapping[str, str] | None = None) -> Fetched: ...


class FeedError(ValueError):
    """A reply that looks like XML but isn't a feed CARL reads; the message says why."""


class _Missing:
    """A path that isn't there, or holds null, an object or an array."""

    def __repr__(self) -> str:
        return "MISSING"


MISSING: Any = _Missing()
_NO_ITEM: Any = _Missing()


class _Stop(Exception):
    def __init__(self, reason: str, detail: str = "", outline: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail
        self.outline = outline


def _local_now() -> datetime:
    return datetime.now().astimezone()


def run_limit(manifest: Manifest) -> int:
    """Seconds a run has in all: RUN_DEADLINE_S, or the manifest's timeout if lower. The
    runner gives its FetchSession the same deadline (from the same start), so no fetch
    can run past it."""
    return min(RUN_DEADLINE_S, manifest.timeout_seconds)


def run_recipe(
    recipe: Any,
    manifest: Manifest,
    inputs: Mapping[str, Any],
    keys: Mapping[str, str],
    session: Session,
    *,
    clock: Callable[[], datetime] = _local_now,
    timer: Callable[[], float] = time.monotonic,
    started: float | None = None,
) -> RecipeResult:
    """Run a recipe (the parsed recipe.json) for `manifest` with the checked `inputs`
    (each choice, plus "text" when given) and the skill's `keys` (name -> value, from its
    .env). `session.fetch` does every request (and checks it all again); `clock` gives
    local now (its time zone is the one dates are shown in) and `timer` the monotonic
    time for the deadline (tests pass fakes); `started` (a `timer()` reading, default
    now) is when the run's run_limit counts from, so the caller can give its session the
    same deadline. The recipe is checked again first: a
    problem gives `failed: not allowed`. Never raises: anything unforeseen gives
    `failed (unexpected reply)` with only the exception's type in `detail`. Every text
    that goes back is scrubbed of keys and has no lone surrogates."""
    session_scrub = getattr(session, "scrub", None)
    key_scrub = session_scrub if callable(session_scrub) else _same

    def scrub(text: str) -> str:
        # Surrogates first: one dropped later could join the two halves of a key that it
        # split, after the scrub had looked for it.
        return key_scrub(_drop_surrogates(text))

    try:
        problems = check_recipe(recipe, manifest)
        if problems:
            return RecipeResult(False, reason=NOT_ALLOWED, detail=scrub(problems[0]))
        run = _Run(
            recipe,
            manifest,
            inputs,
            keys,
            session,
            clock=clock,
            timer=timer,
            scrub=scrub,
            started=timer() if started is None else started,
        )
        try:
            text, pages = run.run()
        except _Stop as stop:
            return RecipeResult(
                False, reason=stop.reason, detail=scrub(stop.detail), outline=scrub(stop.outline)
            )
        if pages is not None:
            pages = [_page_out(page, scrub) for page in pages]
            while pages and not pages[-1]["url"]:
                pages.pop()
        return RecipeResult(True, text=scrub(text), pages=pages)
    except Exception as exc:  # a backstop: never raise into the runner
        return RecipeResult(
            False, reason=UNEXPECTED, detail=f"the run stopped on a {type(exc).__name__}"
        )


def _same(text: str) -> str:
    return text


def _drop_surrogates(text: str) -> str:
    """Text without lone surrogates (JSON can carry them; they can't be encoded)."""
    if not any("\ud800" <= c <= "\udfff" for c in text):
        return text
    return "".join(c for c in text if not "\ud800" <= c <= "\udfff")


def _gap() -> dict[str, str]:
    return {"title": "", "url": ""}


def _page_out(page: dict[str, str], scrub: Callable[[str], str]) -> dict[str, str]:
    """A page as it goes back: a key's value in the address drops it (a gap; scrubbing
    would only make it a different address), and the title is scrubbed."""
    if not page["url"] or scrub(page["url"]) != page["url"]:
        return _gap()
    return {"title": scrub(page["title"]), "url": page["url"]}


class _Run:
    def __init__(
        self,
        recipe: dict,
        manifest: Manifest,
        inputs: Mapping[str, Any],
        keys: Mapping[str, str],
        session: Session,
        *,
        clock: Callable[[], datetime],
        timer: Callable[[], float],
        scrub: Callable[[str], str],
        started: float,
    ) -> None:
        self.recipe = recipe
        self.manifest = manifest
        self.keys = keys
        self.session = session
        self.timer = timer
        self.scrub = scrub
        self.limit = run_limit(manifest)
        self.deadline = started + self.limit
        self.sites = {s.lower() for s in manifest.sites}
        self.maps: dict[str, dict[str, str]] = recipe.get("maps", {})
        now = clock()
        self.tz: tzinfo | None = now.tzinfo
        self.ctx: dict[str, Any] = {
            "input": dict(inputs),
            "value": dict(recipe.get("values", {})),
            "now": {
                "date": f"{now.year:04d}-{now.month:02d}-{now.day:02d}",
                "time": f"{now.hour:02d}:{now.minute:02d}",
                "weekday": _DAYS[now.weekday()],
            },
        }
        self.replies: set[str] = set()  # the fetches' names, once they have a reply
        self.list_source: Any = MISSING

    # -- the steps --

    def run(self) -> tuple[str, list[dict[str, str]] | None]:
        for index, spec in enumerate(self.recipe["fetch"], start=1):
            self._fetch(index, spec)
        say_parts = parse_template(self.recipe["say"])
        said, blank, total = self._fill_text(say_parts)
        if blank and blank * 2 > total:
            missing = [p.dotted for p in self._blank_parts(say_parts)]
            raise _Stop(
                UNEXPECTED,
                f"say: {blank} of its {total} placeholders were blank (missing: "
                f"{', '.join(missing)})",
                self._outline_for(missing),
            )
        text = plain_line(said)
        pages = None
        if "list" in self.recipe:
            joined, pages = self._list(self.recipe["list"])
            if joined:
                text = plain_line(f"{text} {joined}")
        return text, pages

    def _fetch(self, index: int, spec: dict) -> None:
        name = spec["name"]
        where = f"fetch {index} ({name})"
        url = self._fill_url(where, parse_template(spec["url"]))
        host = _host_of(url)
        headers = {
            header: self._fill_header(where, header, parse_template(value))
            for header, value in spec.get("headers", {}).items()
        }
        self._check_time(where)
        try:
            got = self.session.fetch(url, headers)
        except (FetchRefused, FetchFailed) as exc:
            self._check_time(where)
            raise _Stop(couldnt_reach(host), f"{where}: {host}: {exc.reason}") from None
        self._check_time(where)
        if not 200 <= got.status < 300:
            raise _Stop(couldnt_reach(host), f"{where}: {host} -> {got.status}")
        self.ctx[name] = self._parse(where, host, got)
        self._check_time(where)  # parsing a big reply takes time too
        self.replies.add(name)

    def _check_time(self, where: str) -> None:
        if self.timer() >= self.deadline:
            raise _Stop(TIMED_OUT, f"{where}: the run's {self.limit} s ran out")

    def _parse(self, where: str, host: str, got: Fetched) -> Any:
        text = decode_body(got.body, got.content_type)
        start = text.lstrip(_BLANK)
        cut = " (the reply was cut at 1 MB)" if got.truncated else ""
        if "json" in got.content_type.lower() or start[:1] in ("{", "["):
            try:
                return json.loads(start, parse_constant=_no_constant)
            except (ValueError, RecursionError):
                raise _Stop(
                    UNEXPECTED, f"{where}: {host} sent JSON that couldn't be read{cut}"
                ) from None
        if start.startswith("<"):
            try:
                return parse_feed(start)
            except FeedError as exc:
                raise _Stop(UNEXPECTED, f"{where}: the feed from {host} {exc}{cut}") from None
        raise _Stop(UNEXPECTED, f"{where}: {host} sent neither JSON nor a feed")

    def _list(self, spec: dict) -> tuple[str, list[dict[str, str]] | None]:
        path = parse_path(spec["from"])
        source = self._walk(path, _NO_ITEM)
        if not isinstance(source, list):
            raise _Stop(
                UNEXPECTED,
                f"list from: {spec['from']} isn't a list in the reply",
                self._outline_for([spec["from"]]),
            )
        self.list_source = source
        say_parts = parse_template(spec["say"])
        page_parts = (
            parse_template(spec["page"]) if "page" in spec and self.manifest.pages else None
        )
        lines: list[str] = []
        pages: list[dict[str, str]] | None = [] if page_parts is not None else None
        for item in source[: spec["first"]]:
            said = plain_line(self._fill_text(say_parts, item)[0])
            if not said:
                continue
            lines.append(said)
            if pages is not None and page_parts is not None:
                pages.append(self._page(page_parts, item, said))
        return spec.get("join", DEFAULT_LIST_JOIN).join(lines), pages

    def _page(self, parts: list[Part], item: Any, title: str) -> dict[str, str]:
        """One item's page: its filled `page` (no encoding) titled by its `say`; a gap
        if a path is missing, a value it reads holds a key's value (checked before any
        filter, which could cut or change the key past recognising), or the address
        fails check_url or isn't on one of the card's sites."""
        out: list[str] = []
        for part in parts:
            if isinstance(part, Literal):
                out.append(part.text)
            elif isinstance(part, Placeholder):
                raw = _leaf(self._walk(part.path, item))
                if isinstance(raw, str) and self.scrub(raw) != _drop_surrogates(raw):
                    return _gap()
                value = self._value(part, item, scrub=False)
                if value is MISSING:
                    return _gap()
                out.append(value)
            else:
                return _gap()  # not reached: the check refuses keys here
        url = "".join(out).strip()
        try:
            check_url(url)
        except ValueError:
            return _gap()
        if _host_of(url) not in self.sites:
            return _gap()
        return {"title": title, "url": url}

    # -- filling templates --

    def _fill_text(self, parts: list[Part], item: Any = _NO_ITEM) -> tuple[str, int, int]:
        """Text with every placeholder filled in (a missing one blank): (text, how many
        were blank, how many placeholders there were)."""
        out: list[str] = []
        blank = total = 0
        for part in parts:
            if isinstance(part, Literal):
                out.append(part.text)
            elif isinstance(part, Placeholder):
                total += 1
                value = self._value(part, item)
                if value is MISSING or not value.strip():
                    blank += 1
                else:
                    out.append(value)
        return "".join(out), blank, total

    def _blank_parts(self, parts: list[Part]) -> list[Placeholder]:
        found = []
        for part in parts:
            if isinstance(part, Placeholder):
                value = self._value(part, _NO_ITEM)
                if value is MISSING or not value.strip():
                    found.append(part)
        return found

    def _fill_url(self, where: str, parts: list[Part]) -> str:
        """The address: every placeholder value and key percent-encoded (nothing left
        unencoded, so no value can add a path, query or fragment); the scheme and host
        are literal (the check sees to that). A missing path stops the run, and so
        does a value of exactly . or .. (it would move up the site's paths)."""
        out: list[str] = []
        for part in parts:
            if isinstance(part, Literal):
                out.append(part.text)
            elif isinstance(part, Key):
                out.append(_encode(self._key(where, part.name), f"{where} url"))
            else:
                value = self._value(part, _NO_ITEM)
                if value is MISSING:
                    raise _Stop(
                        UNEXPECTED,
                        f"{where} url: {{{part.dotted}}} is missing",
                        self._outline_for([part.dotted]),
                    )
                encoded = _encode(value, f"{where} url: {{{part.dotted}}}")
                if encoded in (".", ".."):
                    raise _Stop(
                        BAD_VALUE, f"{where} url: {{{part.dotted}}} was . or .., not allowed"
                    )
                out.append(encoded)
        filled = "".join(out)
        _no_new_key(filled, f"{where} url")
        return filled

    def _fill_header(self, where: str, header: str, parts: list[Part]) -> str:
        """A header value: placeholders and keys as they are (a missing path blank or
        its default); it must stay one line of plain text, and no value may make a
        {{NAME}} (the fetch session would refuse it as an unfilled key)."""
        out: list[str] = []
        for part in parts:
            if isinstance(part, Literal):
                out.append(part.text)
            elif isinstance(part, Key):
                out.append(self._key(where, part.name))
            else:
                value = self._value(part, _NO_ITEM)
                out.append("" if value is MISSING else value)
        filled = "".join(out)
        if not _plain_header(filled):
            raise _Stop(
                BAD_VALUE, f"{where} header {header}: the value isn't one line of plain text"
            )
        _no_new_key(filled, f"{where} header {header}")
        return filled

    def _key(self, where: str, name: str) -> str:
        value = self.keys.get(name)
        if not isinstance(value, str) or not value:
            raise _Stop(NO_KEY, f"{where}: no key saved for {name}")
        return value

    # -- paths and values --

    def _walk(self, path: tuple[str, ...], item: Any) -> Any:
        """The value at a path, as parsed (MISSING if it isn't there)."""
        head, rest = path[0], path[1:]
        if head == "item":
            node = item
        else:
            node = self.ctx.get(head, MISSING)
        for segment in rest:
            if node is MISSING:
                break
            if isinstance(node, dict):
                node = node.get(segment, MISSING)
            elif isinstance(node, list) and segment.isdigit():
                at = int(segment)
                node = node[at] if at < len(node) else MISSING
            else:
                node = MISSING
        return node

    def _value(self, part: Placeholder, item: Any, *, scrub: bool = True) -> Any:
        """A placeholder's text, its filters applied in order, or MISSING. Text is
        scrubbed of keys before the filters, so a cut (first:N) can't leave part of a
        key behind."""
        value = _leaf(self._walk(part.path, item))
        if scrub and isinstance(value, str):
            value = self.scrub(value)
        for flt in part.filters:
            value = self._filter(value, flt)
        return _text(value)

    def _filter(self, value: Any, flt: Filter) -> Any:
        name, arg = flt.name, flt.arg
        if name == "default":
            if value is MISSING or (isinstance(value, str) and not value.strip()):
                return arg or ""
            return value
        if value is MISSING:
            return MISSING
        if name == "round":
            number = _number(value)
            return MISSING if number is None else _round(number, int(arg) if arg else 0)
        if name in ("upper", "lower"):
            text = _text(value)
            return text.upper() if name == "upper" else text.lower()
        if name == "first":
            return _text(value)[: int(arg or MAX_FIRST_CHARS)]
        if name == "date":
            moment = _to_datetime(value, self.tz)
            return MISSING if moment is None else _format_date(moment, arg or "")
        if name == "map":
            table = self.maps.get(arg or "", {})
            return table.get(_text(value), table.get("*", MISSING))
        return MISSING  # not reached: the check refuses unknown filters

    def _outline_for(self, dotted_paths: list[str]) -> str:
        """An outline of the reply the first of these paths reads from (a fetch's, or
        the list's for item), for the builder."""
        for dotted in dotted_paths:
            head = dotted.split(".", 1)[0]
            if head == "item" and self.list_source is not MISSING:
                label, reply = "item (each of the list's items)", self.list_source
            elif head in self.replies:
                label, reply = head, self.ctx[head]
            else:
                continue
            body = outline(reply, max_chars=OUTLINE_CHARS - len(label) - 2, scrub=self.scrub)
            return f"{label}:\n{body}"
        return ""


# --- values, numbers and dates ---

_DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
_NUMBER_TEXT = re.compile(r"\s*[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?\s*", re.ASCII)


def _no_constant(name: str) -> Any:
    raise ValueError(f"{name} isn't JSON")


def _leaf(node: Any) -> Any:
    """Text, a number or a boolean as it is; anything else (null, an object, an array,
    a number that isn't finite) is MISSING."""
    if isinstance(node, (str, bool, int)):
        return node
    if isinstance(node, float):
        return node if math.isfinite(node) else MISSING
    return MISSING


def _text(value: Any) -> Any:
    """A value as text: numbers in plain form (no exponent, 1.0 as 1), booleans as yes
    and no; MISSING stays MISSING."""
    if value is MISSING or isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return _plain_decimal(Decimal(repr(value))) if math.isfinite(value) else MISSING
    if isinstance(value, Decimal):
        return _plain_decimal(value)
    return MISSING


def _plain_decimal(number: Decimal) -> str:
    if number == 0:
        return "0"
    text = format(number, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _number(value: Any) -> Decimal | None:
    """A number, or text that is one (like "21.46"); None otherwise."""
    if isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value
    if not isinstance(value, (int, float)) and not (
        isinstance(value, str) and len(value) <= 100 and _NUMBER_TEXT.fullmatch(value)
    ):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):  # OverflowError: an int too big for a float
        return None
    if not math.isfinite(number):
        return None
    return Decimal(repr(number))


def _round(number: Decimal, places: int) -> Decimal:
    """Rounded half away from zero, as people round (2.5 is 3)."""
    try:
        return number.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
    except InvalidOperation:  # too many digits to quantize: already a whole number
        return number


def _to_datetime(value: Any, tz: tzinfo | None) -> datetime | None:
    """A moment from ISO 8601 text, RFC 822 text (feeds) or epoch seconds, in `tz` if it
    has a zone (a time without one is taken as it is)."""
    if isinstance(value, bool):
        return None
    moment: datetime | None = None
    if isinstance(value, str):
        text = value.strip()
        moment = _date_from_text(text)
        if moment is None and not _NUMBER_TEXT.fullmatch(text):
            return None
    if moment is None:
        number = _number(value)
        if number is None:
            return None
        try:
            moment = datetime.fromtimestamp(float(number), UTC)
        except (OverflowError, OSError, ValueError):
            return None
    if moment.tzinfo is None:
        return moment
    try:
        return moment.astimezone(tz) if tz is not None else moment.astimezone()
    except (OverflowError, OSError, ValueError):
        return None


def _date_from_text(text: str) -> datetime | None:
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        pass
    try:
        return parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None


def _format_date(moment: datetime, fmt: str) -> str:
    """strftime for the checked directives only, in English whatever the PC's locale."""
    hour12 = moment.hour % 12 or 12
    fields = {
        "a": _DAYS[moment.weekday()][:3],
        "A": _DAYS[moment.weekday()],
        "b": _MONTHS[moment.month - 1][:3],
        "B": _MONTHS[moment.month - 1],
        "d": f"{moment.day:02d}",
        "m": f"{moment.month:02d}",
        "y": f"{moment.year % 100:02d}",
        "Y": str(moment.year),
        "H": f"{moment.hour:02d}",
        "I": f"{hour12:02d}",
        "M": f"{moment.minute:02d}",
        "p": "AM" if moment.hour < 12 else "PM",
    }
    out: list[str] = []
    i = 0
    while i < len(fmt):
        if fmt[i] == "%" and i + 1 < len(fmt):
            out.append(fields.get(fmt[i + 1], ""))
            i += 2
        else:
            out.append(fmt[i])
            i += 1
    return "".join(out)


def _encode(value: str, where: str) -> str:
    """Percent-encoded with nothing safe; a value that can't be encoded (a lone
    surrogate) is refused."""
    try:
        return quote(value, safe="")
    except UnicodeEncodeError:
        raise _Stop(BAD_VALUE, f"{where}: the value can't be put in an address") from None


def _no_new_key(filled: str, where: str) -> None:
    """The recipe's own keys are filled in already, so a {{NAME}} left in a filled
    address or header came from a value: refused here, with a plain reason, before the
    fetch session refuses it as a key's placeholder that wasn't filled in."""
    if PLACEHOLDER.search(filled):
        raise _Stop(BAD_VALUE, f"{where}: a value made a {{{{NAME}}}}, which isn't allowed")


def _plain_header(value: str) -> bool:
    if len(value) > MAX_HEADER_VALUE:
        return False
    if any(unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") for c in value):
        return False
    try:
        value.encode("latin-1")
    except UnicodeEncodeError:
        return False
    return True


def _host_of(url: str) -> str:
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""
    return host.removesuffix(".")


# --- feeds ---

_BLANK = " \t\r\n" + chr(0xFEFF)  # stripped before a reply's first character (a BOM too)
_FORBIDDEN_XML = re.compile(r"<!DOCTYPE|<!ENTITY", re.IGNORECASE)
_XML_DECLARATION = re.compile(r"\A<\?xml[^>]*\?>")
_TAG = re.compile(r"<[^<>]*>")  # no < inside, so it's linear on a run of <<<<
MAX_FEED_TEXT = 2000  # characters of a title, link or date's text read (then plain)
MAX_SUMMARY_TEXT = 2 * MAX_SUMMARY  # characters of a summary's raw text read


def parse_feed(text: str) -> dict[str, Any]:
    """An RSS 2.0 (or 1.0) or Atom feed as {"title", "items": [{"title", "link", "date",
    "summary"}]}, at most MAX_FEED_ITEMS items; all plain text (a summary's tags
    stripped, at most MAX_SUMMARY characters). A DOCTYPE or ENTITY is refused (no entity
    tricks), and so is anything that isn't a feed: FeedError, saying why."""
    if _FORBIDDEN_XML.search(text):
        raise FeedError("has a DOCTYPE or ENTITY, which isn't allowed")
    text = _XML_DECLARATION.sub("", text.lstrip(_BLANK), count=1)
    try:
        root = ET.fromstring(text)
        kind = _local(root.tag)
        if kind == "feed":
            return _atom(root)
        if kind in ("rss", "RDF"):
            return _rss(root)
    except (ET.ParseError, ValueError, RecursionError):
        raise FeedError("couldn't be read as XML") from None
    raise FeedError("is XML, but not an RSS or Atom feed")


def _local(tag: Any) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _child(element: ET.Element | None, *names: str) -> ET.Element | None:
    if element is None:
        return None
    for name in names:
        for child in element:
            if _local(child.tag) == name:
                return child
    return None


def _raw_text(element: ET.Element | None, limit: int = MAX_FEED_TEXT) -> str:
    """An element's text, the first `limit` characters of it."""
    if element is None:
        return ""
    out: list[str] = []
    size = 0
    for piece in element.itertext():
        out.append(piece[: limit - size])
        size += len(out[-1])
        if size >= limit:
            break
    return "".join(out)


def _plain(element: ET.Element | None, limit: int = MAX_FEED_TEXT) -> str:
    """An element's text (cut first, so stripping stays quick) as one plain line:
    markup (escaped HTML too) stripped."""
    return plain_line(html.unescape(_TAG.sub(" ", _raw_text(element, limit))))


def _summary(element: ET.Element | None) -> str:
    return _plain(element, MAX_SUMMARY_TEXT)[:MAX_SUMMARY].rstrip()


def _rss_link(item: ET.Element) -> str:
    """An RSS item's link: its own <link> element's text (not an atom:link rel=self,
    which shares the local name), else the href of an Atom alternate link."""
    links = [c for c in item if _local(c.tag) == "link"]
    for link in links:
        if link.tag == "link" or not link.get("href"):
            text = plain_line(_raw_text(link))
            if text:
                return text
    for link in links:
        if link.get("rel", "alternate") == "alternate" and link.get("href"):
            return plain_line(link.get("href", "")[:MAX_FEED_TEXT])
    return ""


def _rss(root: ET.Element) -> dict[str, Any]:
    channel = _child(root, "channel")
    items = []
    for element in root.iter():
        if _local(element.tag) != "item":
            continue
        items.append(
            {
                "title": _plain(_child(element, "title")),
                "link": _rss_link(element),
                "date": plain_line(_raw_text(_child(element, "pubDate", "date"))),
                "summary": _summary(_child(element, "description", "encoded")),
            }
        )
        if len(items) >= MAX_FEED_ITEMS:
            break
    return {"title": _plain(_child(channel, "title")), "items": items}


def _atom(root: ET.Element) -> dict[str, Any]:
    items = []
    for entry in root:
        if _local(entry.tag) != "entry":
            continue
        links = [c for c in entry if _local(c.tag) == "link"]
        chosen = next((c for c in links if c.get("rel", "alternate") == "alternate"), None)
        if chosen is None and links:
            chosen = links[0]
        items.append(
            {
                "title": _plain(_child(entry, "title")),
                "link": (
                    plain_line(chosen.get("href", "")[:MAX_FEED_TEXT]) if chosen is not None else ""
                ),
                "date": plain_line(_raw_text(_child(entry, "published", "updated"))),
                "summary": _summary(_child(entry, "summary", "content")),
            }
        )
        if len(items) >= MAX_FEED_ITEMS:
            break
    return {"title": _plain(_child(root, "title")), "items": items}


# --- the outline ---


def outline(
    value: Any,
    depth: int = OUTLINE_DEPTH,
    max_chars: int = OUTLINE_CHARS,
    *,
    scrub: Callable[[str], str] = _same,
) -> str:
    """A short outline of a parsed reply, for the builder (never Claude or the log: a
    reply may echo a key): an object's keys, a list's first item with [...N items],
    text and numbers cut to OUTLINE_SCALAR characters; `depth` levels of objects and
    lists, at most `max_chars` characters in all. `scrub` is applied to every key and
    text before it is cut, so a cut can't leave part of a key's value behind."""
    lines = _Lines(max_chars, scrub)
    _outline_into(lines, value, depth, 0, None)
    text = "\n".join(lines.lines)
    if len(text) <= max_chars and not lines.dropped:
        return text
    cut = text[: max_chars - 1]
    newline = cut.rfind("\n")
    return (cut[:newline] + "\n…") if newline > 0 else cut + "…"


class _Lines:
    def __init__(self, max_chars: int, scrub: Callable[[str], str]) -> None:
        self.lines: list[str] = []
        self.size = 0
        self.max_chars = max_chars
        self.scrub = scrub
        self.dropped = False  # something was left out once it was full

    @property
    def full(self) -> bool:
        if self.size > self.max_chars:
            self.dropped = True  # asked while full: the caller is about to leave it out
            return True
        return False

    def add(self, line: str) -> None:
        if not self.full:
            self.lines.append(line)
            self.size += len(line) + 1


def _outline_into(lines: _Lines, value: Any, depth: int, indent: int, label: str | None) -> None:
    if lines.full:
        return
    pad = "  " * indent
    prefix = f"{pad}{label}: " if label is not None else pad
    if isinstance(value, dict):
        if not value:
            lines.add(prefix + "{}")
        elif depth <= 0:
            lines.add(prefix + f"{{…{len(value)} keys}}")
        else:
            inner = indent
            if label is not None:
                lines.add(f"{pad}{label}:")
                inner += 1
            for key, child in value.items():
                if lines.full:
                    return
                label_text = _cut_scalar(lines.scrub(plain_line(str(key))))
                _outline_into(lines, child, depth - 1, inner, label_text)
    elif isinstance(value, list):
        if not value:
            lines.add(prefix + "[]")
        elif depth <= 0:
            lines.add(prefix + f"[…{len(value)} items]")
        else:
            lines.add(prefix + f"[…{len(value)} items], the first:")
            _outline_into(lines, value[0], depth - 1, indent + 1, None)
    else:
        lines.add(prefix + _outline_scalar(value, lines.scrub))


def _cut_scalar(text: str) -> str:
    return text if len(text) <= OUTLINE_SCALAR else text[:OUTLINE_SCALAR] + "…"


def _outline_scalar(value: Any, scrub: Callable[[str], str]) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return json.dumps(_cut_scalar(scrub(value)), ensure_ascii=False)
    text = _text(_leaf(value))
    return _cut_scalar(text if isinstance(text, str) else repr(value))
