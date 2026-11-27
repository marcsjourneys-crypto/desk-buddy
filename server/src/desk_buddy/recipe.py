"""Recipe skills: a recipe is data (recipe.json) that CARL's own interpreter runs, so no
model-written code ever runs.

This part checks a recipe: the template scanner (`parse_template`), the schema
(`check_recipe`) and the folder (`check_folder`). Templates are parsed by the small
scanner below into literal, placeholder and key parts, never by Python's own string
formatting or templates and never evaluated, so filling them is one pass and a filled-in value is
never scanned again. The limits are module constants so the builder's prompt can quote
them.
"""

from __future__ import annotations

import json
import math
import os
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from desk_buddy.skill_fetch import (
    DEFAULT_PORTS,
    DENIED_HEADER,
    HEADER_NAME,
    MAX_FETCH_URL,
    MAX_HEADER_VALUE,
    MAX_HEADERS,
)
from desk_buddy.skills_store import MANIFEST, SECRETS_FILE, Manifest, is_link
from desk_buddy.tools.urls import check_url

RECIPE_FILE = "recipe.json"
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
        except (TypeError, ValueError):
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
                self.add(where, f"{key!s} isn't a known field (the fields are {known})")

    def _values(self, raw: Any) -> None:
        if not isinstance(raw, dict):
            self.add("values", "it must be an object of names and values")
            return
        if len(raw) > MAX_VALUES:
            self.add("values", f"there can be at most {MAX_VALUES}")
        for name, value in raw.items():
            if not isinstance(name, str) or not NAME.fullmatch(name):
                self.add("values", f"the name {name!s} must be lowercase letters, digits and _")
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
                self.add("maps", f"the name {name!s} must be lowercase letters, digits and _")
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
                    self.add(where, f"the entry {key[:40]} must be text")
                elif len(value) > MAX_MAP_VALUE:
                    self.add(where, f"the entry {key[:40]} is over {MAX_MAP_VALUE} characters")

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
                self.add(f"{where} headers", f"{name!s} isn't on the allowed list of headers")
                continue
            if DENIED_HEADER.fullmatch(name):
                self.add(f"{where} headers", f"{name} isn't allowed")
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


# --- the folder ---


def check_folder(folder: Path) -> list[str]:
    """The problems with a recipe skill's folder: only skill.json, recipe.json (at most
    MAX_RECIPE_BYTES) and an optional .env, all regular files; no folders, no links,
    nothing else. Links are never followed."""
    names: set[str] = set()
    problems: list[str] = []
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
