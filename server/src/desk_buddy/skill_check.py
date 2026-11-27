"""The code check for built skills: advice for the builder model, not a lock.

A built skill is Python written by the smart model for someone who can't read it. It
runs in a Windows AppContainer (`sandbox.py`) and reaches the web only through `fetch()`
from the `carl` helper module, which CARL's fetch broker (`skill_broker.py`) serves on
its own side. The sandbox and the broker are the lock; this check only steers the model
away from code that can't work there, early and in words it can act on: a short list of
standard modules plus `carl`, no network or process modules (they fail in the sandbox),
no `zoneinfo` (the sandbox has no time-zone database), and no call to `input` or
`breakpoint` (the inputs come from `carl`). Every problem names its line.

`check_files` checks the folder itself: a built skill is only `skill.json`, `main.py`,
an optional `config.json` and an optional `.env`, all regular files, with no folders and
no links.
"""

from __future__ import annotations

import ast
import os
from pathlib import Path

from desk_buddy.skills_store import ENTRY, MANIFEST, SECRETS_FILE, is_link

MAX_SOURCE_BYTES = 64 * 1024
MAX_PROBLEMS = 20
CONFIG_FILE = "config.json"
REQUIRED_FILES = (MANIFEST, ENTRY)
ALLOWED_FILES = frozenset({MANIFEST, ENTRY, CONFIG_FILE, SECRETS_FILE})

# The module and its submodules.
ALLOWED_MODULES = frozenset(
    {
        "__future__",
        "json",
        "sys",
        "os",
        "pathlib",
        "urllib.parse",
        "datetime",
        "time",
        "calendar",
        "re",
        "math",
        "statistics",
        "random",
        "decimal",
        "fractions",
        "string",
        "textwrap",
        "unicodedata",
        "collections",
        "itertools",
        "functools",
        "operator",
        "dataclasses",
        "typing",
        "enum",
        "html",
        "html.parser",
        "xml.etree.ElementTree",
        "email.utils",
        "csv",
        "io",
        "base64",
        "hashlib",
        "gzip",
        "zlib",
        "heapq",
        "bisect",
        "copy",
        "uuid",
        "struct",
        "binascii",
        "secrets",
        "difflib",
        "pprint",
        "contextlib",
        "abc",
        "numbers",
    }
)
# Bare `http` is fine (http.HTTPStatus); its network submodules are below.
HTTP_PACKAGE = "http"
# CARL's helper module: exactly this name.
CARL_MODULE = "carl"

# The module and its submodules; bare `urllib` too (its `parse` is allowed).
NETWORK_MODULES = frozenset(
    {
        "urllib.request",
        "urllib.error",
        "http.client",
        "http.server",
        "http.cookiejar",
        "ssl",
        "socket",
        "socketserver",
        "requests",
        "httpx",
        "aiohttp",
        "urllib3",
        "ftplib",
        "smtplib",
        "poplib",
        "imaplib",
        "xmlrpc",
    }
)
PROCESS_MODULES = frozenset({"subprocess", "ctypes", "multiprocessing", "shutil", "importlib"})
TIME_ZONE_MODULES = frozenset({"zoneinfo", "tzdata"})

USE_FETCH = "use fetch() from carl instead"
NO_TIME_ZONES = (
    "has no time zones in the sandbox; use now from carl (local time, tz name and UTC offset)"
)
REFUSED_BUILTINS = {
    "input": "input won't work in the sandbox; read the inputs with from carl import inputs",
    "breakpoint": "breakpoint won't work in the sandbox; remove it",
}


def check_code(source: str) -> list[str]:
    """The problems with a built skill's `main.py`, each starting "line N: "; an empty
    list means it passed. At most MAX_PROBLEMS are listed, in line order."""
    if len(source.encode("utf-8", errors="surrogatepass")) > MAX_SOURCE_BYTES:
        return [f"main.py is over {MAX_SOURCE_BYTES // 1024} KB; keep a built skill short"]
    try:
        tree = ast.parse(source, filename="main.py")
    except SyntaxError as exc:
        return [f"line {exc.lineno or 1}: syntax error: {exc.msg}"]
    except (ValueError, RecursionError, MemoryError):
        return ["line 1: main.py can't be read as Python (null bytes or too deeply nested)"]
    problems: list[tuple[int, int, str]] = []

    def add(node: ast.AST, message: str) -> None:
        line = getattr(node, "lineno", 1)
        problems.append((line, getattr(node, "col_offset", 0), f"line {line}: {message}"))

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                problem = _module_problem(alias.name)
                if problem:
                    add(node, problem)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                add(node, "relative imports won't work; a built skill is one file, main.py")
                continue
            module = node.module or ""
            module_problem = _module_problem(module)
            if module_problem is None:
                # The package is fine, but a name may be a refused submodule
                # (from http import client).
                for alias in node.names:
                    full = f"{module}.{alias.name}"
                    if _refused(full):
                        add(node, _module_problem(full) or full)
                continue
            # A submodule may be allowed (from xml.etree import ElementTree).
            full_problems = [_module_problem(f"{module}.{alias.name}") for alias in node.names]
            if module == "urllib":  # name the submodule: from urllib import parse is fine
                for problem in full_problems:
                    if problem:
                        add(node, problem)
            elif any(full_problems):
                add(node, module_problem)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in REFUSED_BUILTINS
        ):  # only a call: `input` as a variable name is fine
            add(node, REFUSED_BUILTINS[node.func.id])
    return _tidy(problems)


def _within(name: str, modules: frozenset[str]) -> bool:
    return any(name == m or name.startswith(m + ".") for m in modules)


def _module_problem(name: str) -> str | None:
    """Why importing a module won't work in a built skill, or None if it's fine."""
    if name in (CARL_MODULE, HTTP_PACKAGE) or _within(name, ALLOWED_MODULES):
        return None
    if name == "urllib" or _within(name, NETWORK_MODULES):
        return f"importing {name} won't work in the sandbox; {USE_FETCH}"
    if _within(name, PROCESS_MODULES):
        return (
            f"importing {name} won't work in the sandbox; a built skill can't start "
            "programs or change files, only fetch with carl, compute and give a result"
        )
    if _within(name, TIME_ZONE_MODULES):
        return f"{name} {NO_TIME_ZONES}"
    return (
        f"importing {name} isn't on the list for built skills; use carl and the standard "
        "modules listed in the builder's rules"
    )


def _refused(name: str) -> bool:
    """A module refused outright (network, processes, time zones), not just unlisted."""
    return any(
        _within(name, modules) for modules in (NETWORK_MODULES, PROCESS_MODULES, TIME_ZONE_MODULES)
    )


def _tidy(problems: list[tuple[int, int, str]]) -> list[str]:
    """Sorted by line, without repeats, capped at MAX_PROBLEMS."""
    seen: set[str] = set()
    out: list[str] = []
    for _, _, message in sorted(problems):
        if message not in seen:
            seen.add(message)
            out.append(message)
    if len(out) > MAX_PROBLEMS:
        extra = len(out) - MAX_PROBLEMS
        out = [*out[:MAX_PROBLEMS], f"...and {extra} more problems"]
    return out


def check_files(folder: Path) -> list[str]:
    """The problems with a built skill's folder: only skill.json, main.py, an optional
    config.json and an optional .env, all regular files; no folders, no links, nothing
    else. Links are never followed."""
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
                        f"the folder {entry.name} isn't allowed; a built skill has no folders"
                    )
                elif not entry.is_file(follow_symlinks=False):
                    problems.append(f"{entry.name} isn't a regular file")
                elif entry.name not in ALLOWED_FILES:
                    problems.append(
                        f"the file {entry.name} isn't allowed; a built skill is only "
                        "skill.json, main.py, config.json and .env"
                    )
                else:
                    names.add(entry.name)
    except OSError as exc:
        return [f"the skill folder can't be read ({type(exc).__name__})"]
    problems.extend(f"{name} is missing" for name in REQUIRED_FILES if name not in names)
    return problems
