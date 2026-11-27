"""The look-up-only code check for built skills (the skill builder's first lock).

A built skill is Python written by the smart model for someone who can't read it, so
before it is tried, installed or run, the server checks its `main.py` against a short,
strict allowlist: a few standard modules for fetching, parsing and computing, and none
of the names, attributes or shapes that reach files, processes, other modules or
Python's internals. Anything not clearly allowed is refused, and every problem names its
line in words the builder model can act on.

This is a guardrail, not the lock. Python is too dynamic for a static check to be
complete; the runtime guard (`skill_guard.py`, audit hooks in the skill's own process)
is what actually stops a built skill from writing, starting programs or reaching a host
that isn't in its manifest. The check makes the obvious ways fail early and clearly.

`check_files` checks the folder itself: a built skill is only `skill.json`, `main.py`,
an optional `config.json` and an optional `.env`, all regular files, with no folders and
no links.

Built skills only fetch: a call to anything named `...urlopen` or `...Request` (or a
name imported as one) with a `data=` or `method=` keyword, a second positional argument
(the body), or `**kwargs` is refused. The runtime guard will check request methods too
if it can (Task 3 of the skill builder plan decides).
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

LOOK_UPS = "built skills can only look things up"

# Whole names (the module and its submodules) or the listed submodules. `os` is special:
# only `os` and `os.path`, and only os.environ, os.getenv and os.path from it.
ALLOWED_MODULES = frozenset(
    {
        "json",
        "sys",
        "os",
        "pathlib",
        "urllib.request",
        "urllib.parse",
        "urllib.error",
        "http.client",
        "datetime",
        "zoneinfo",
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
    }
)
OS_MODULES = frozenset({"os", "os.path"})
OS_ATTRIBUTES = frozenset({"environ", "getenv", "path"})
SYS_ATTRIBUTES = frozenset({"stdin", "stdout", "stderr", "exit", "argv", "version_info", "maxsize"})

REFUSED_NAMES = frozenset(
    {
        "eval",
        "exec",
        "compile",
        "__import__",
        "getattr",
        "setattr",
        "delattr",
        "globals",
        "locals",
        "vars",
        "breakpoint",
        "input",
        "memoryview",
        "help",  # pydoc can start a pager program
    }
)
ALLOWED_DUNDER_NAME = "__name__"

# Attributes refused on any object, with a hint where a look-up has a safe way round.
REFUSED_ATTRIBUTES: dict[str, str] = {
    # processes
    "system": "",
    "popen": "",
    "startfile": "",
    # files: writing, deleting, moving (not remove or replace: str.replace and
    # list.remove are too common, os is limited to three attributes, and the runtime
    # guard stops Path.replace)
    "unlink": "",
    "rmdir": "",
    "rename": "",
    "mkdir": "",
    "makedirs": "",
    "touch": "",
    "chmod": "",
    "lchmod": "",
    "symlink_to": "",
    "hardlink_to": "",
    "write_text": "",
    "write_bytes": "",
    "open": "read files with open(path) and fetch pages with urllib.request.urlopen; "
    "for a custom opener use urllib.request.install_opener and then urlopen",
    "FileIO": "",
    "GzipFile": "use gzip.decompress",
    "urlretrieve": "use urllib.request.urlopen and read the response",
    "URLopener": "use urllib.request.urlopen",
    "FancyURLopener": "use urllib.request.urlopen",
    # Python's internals and ways round the getattr rule
    "modules": "",
    "_getframe": "",
    "addaudithook": "",
    "attrgetter": "use the attribute directly",
    "methodcaller": "call the method directly",
    "get_field": "",
    "get_type_hints": "",
    "ForwardRef": "",
    "evaluate_forward_ref": "",
    "singledispatch": "",
    "singledispatchmethod": "",
    # modules reachable from allowed ones (urllib.request.socket, typing.types, ...)
    "os": "",
    "sys": "",
    "socket": "",
    "subprocess": "",
    "ctypes": "",
    "shutil": "",
    "builtins": "",
    "bltns": "",
    "importlib": "",
    "inspect": "",
    "types": "",
    "tempfile": "",
    "copyreg": "",
    "ntpath": "",
    "posixpath": "",
    "genericpath": "",
    "nt": "",
    "posix": "",
    "gc": "",
}
REFUSED_ATTRIBUTE_PREFIXES = (
    "spawn",
    "exec",
    # frames, code and tracebacks lead to globals and builtins
    "gi_",
    "cr_",
    "ag_",
    "f_",
    "tb_",
    "co_",
)
WRITE_MODE_LETTERS = frozenset("wax+")

# Calls that could send a request body: urlopen(url, data) and Request(url, data).
SENDER_SUFFIXES = ("urlopen", "Request")
SENDER_KEYWORDS = frozenset({"data", "method"})
SENDING = "sending data isn't allowed; built skills only fetch (GET)"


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
    return _Checker(tree).run()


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


def _module_allowed(name: str) -> bool:
    if name in OS_MODULES:
        return True
    if name == "os" or name.startswith("os."):
        return False
    return any(name == m or name.startswith(m + ".") for m in ALLOWED_MODULES)


def _is_dunder(name: str) -> bool:
    return len(name) > 4 and name.startswith("__") and name.endswith("__")


def _attribute_problem(attr: str) -> str | None:
    """Why an attribute (or a name imported with `from`) is refused, or None."""
    if _is_dunder(attr):
        return f"{attr} isn't allowed (Python's internals)"
    if attr in REFUSED_ATTRIBUTES:
        hint = REFUSED_ATTRIBUTES[attr]
        return f".{attr} isn't allowed; {hint or LOOK_UPS}"
    if attr.startswith("_"):  # private internals lead to other modules (random._os)
        return (
            f".{attr} isn't allowed; names after a dot can't start with _ "
            "(use self.cache, not self._cache)"
        )
    for prefix in REFUSED_ATTRIBUTE_PREFIXES:
        if attr.startswith(prefix):
            return f".{attr} isn't allowed; {LOOK_UPS}"
    return None


class _Checker:
    def __init__(self, tree: ast.Module) -> None:
        self.tree = tree
        self.problems: list[tuple[int, int, str]] = []
        self.os_names: set[str] = set()  # names bound to the os module
        self.sys_names: set[str] = set()  # names bound to the sys module
        self.attribute_bases: set[int] = set()  # ids of nodes that are X in X.attr
        self.callees: set[int] = set()  # ids of nodes that are f in f(...)
        self.sender_names: set[str] = set()  # urlopen or Request imported under a name

    def add(self, node: ast.AST, message: str) -> None:
        line = getattr(node, "lineno", 1)
        col = getattr(node, "col_offset", 0)
        self.problems.append((line, col, f"line {line}: {message}"))

    def run(self) -> list[str]:
        nodes = list(ast.walk(self.tree))
        for node in nodes:
            if isinstance(node, ast.Attribute):
                self.attribute_bases.add(id(node.value))
            elif isinstance(node, ast.Call):
                self.callees.add(id(node.func))
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name.endswith(SENDER_SUFFIXES):
                        self.sender_names.add(alias.asname or alias.name)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.asname is None:
                        top = alias.name.split(".")[0]
                        if top == "os":
                            self.os_names.add("os")
                        elif top == "sys":
                            self.sys_names.add("sys")
                    elif alias.name == "os":
                        self.os_names.add(alias.asname)
                    elif alias.name == "sys":
                        self.sys_names.add(alias.asname)
        for node in nodes:
            self.visit(node)
        seen: set[str] = set()
        out: list[str] = []
        for _, _, message in sorted(self.problems):
            if message not in seen:
                seen.add(message)
                out.append(message)
        if len(out) > MAX_PROBLEMS:
            extra = len(out) - MAX_PROBLEMS
            out = [*out[:MAX_PROBLEMS], f"...and {extra} more problems"]
        return out

    def visit(self, node: ast.AST) -> None:
        if isinstance(node, ast.Import):
            self.check_import(node)
        elif isinstance(node, ast.ImportFrom):
            self.check_import_from(node)
        elif isinstance(node, ast.Name):
            self.check_name(node)
        elif isinstance(node, ast.Attribute):
            self.check_attribute(node)
        elif isinstance(node, ast.Call):
            self.check_call(node)
        elif isinstance(node, ast.MatchClass):
            for attr in node.kwd_attrs:
                problem = _attribute_problem(attr)
                if problem:
                    self.add(node, f"matching on {problem}")
        elif isinstance(node, ast.MatchAs | ast.MatchStar) and node.name:
            self.check_bound_name(node, node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            self.check_bound_name(node, node.rest)

    def check_import(self, node: ast.Import) -> None:
        for alias in node.names:
            if not _module_allowed(alias.name):
                self.add(node, f"importing {alias.name} isn't allowed; {LOOK_UPS}")

    def check_import_from(self, node: ast.ImportFrom) -> None:
        if node.level:
            self.add(node, f"relative imports aren't allowed; {LOOK_UPS}")
            return
        module = node.module or ""
        for alias in node.names:
            if alias.name == "*":
                self.add(node, f"from {module} import * isn't allowed; import the names you use")
                continue
            full = f"{module}.{alias.name}"
            if module == "os":
                if alias.name not in OS_ATTRIBUTES:
                    self.add(
                        node,
                        f"from os import {alias.name} isn't allowed; only os.environ, "
                        "os.getenv and os.path",
                    )
                continue
            if module == "sys" and alias.name not in SYS_ATTRIBUTES:
                self.add(node, f"from sys import {alias.name} isn't allowed; {LOOK_UPS}")
                continue
            if not (_module_allowed(module) or _module_allowed(full)):
                self.add(node, f"importing {module} isn't allowed; {LOOK_UPS}")
                continue
            problem = _attribute_problem(alias.name)
            if problem:
                self.add(node, f"importing {problem}")

    def check_bound_name(self, node: ast.AST, name: str) -> None:
        if _is_dunder(name):
            self.add(node, f"{name} isn't allowed (Python's internals)")
        elif name in REFUSED_NAMES:
            self.add(node, f"{name} isn't allowed; {LOOK_UPS}")

    def check_name(self, node: ast.Name) -> None:
        name = node.id
        if name in REFUSED_NAMES:
            self.add(node, f"{name} isn't allowed; {LOOK_UPS}")
        elif _is_dunder(name):
            if name != ALLOWED_DUNDER_NAME or not isinstance(node.ctx, ast.Load):
                hint = " (read config.json as Path('config.json'))" if name == "__file__" else ""
                self.add(node, f"{name} isn't allowed (Python's internals){hint}")
        elif name == "open" and id(node) not in self.callees:
            self.add(node, "open can only be called directly, as open(path)")
        elif name in self.os_names and id(node) not in self.attribute_bases:
            self.add(node, f"{name} can only be used as os.environ, os.getenv or os.path")
        elif name in self.sys_names and id(node) not in self.attribute_bases:
            self.add(node, f"{name} can only be used for {', '.join(sorted(SYS_ATTRIBUTES))}")

    def check_attribute(self, node: ast.Attribute) -> None:
        attr = node.attr
        base = node.value
        if isinstance(base, ast.Name) and base.id in self.os_names:
            if attr not in OS_ATTRIBUTES:
                self.add(
                    node,
                    f"{base.id}.{attr} isn't allowed; only os.environ, os.getenv and os.path",
                )
            return
        if isinstance(base, ast.Name) and base.id in self.sys_names:
            if attr not in SYS_ATTRIBUTES:
                self.add(node, f"{base.id}.{attr} isn't allowed; {LOOK_UPS}")
            return
        problem = _attribute_problem(attr)
        if problem:
            self.add(node, problem)

    def is_sender(self, func: ast.expr) -> bool:
        if isinstance(func, ast.Attribute):
            return func.attr.endswith(SENDER_SUFFIXES)
        if isinstance(func, ast.Name):
            return func.id.endswith(SENDER_SUFFIXES) or func.id in self.sender_names
        return False

    def check_call(self, node: ast.Call) -> None:
        if self.is_sender(node.func):
            if len(node.args) > 1 or any(
                kw.arg is None or kw.arg in SENDER_KEYWORDS for kw in node.keywords
            ):
                self.add(node, SENDING)
            return
        if not (isinstance(node.func, ast.Name) and node.func.id == "open"):
            return
        if any(isinstance(arg, ast.Starred) for arg in node.args) or any(
            kw.arg is None for kw in node.keywords
        ):
            self.add(node, "open can't take *args or **kwargs; give the mode as a constant")
            return
        modes = [node.args[1]] if len(node.args) > 1 else []
        modes += [kw.value for kw in node.keywords if kw.arg == "mode"]
        for mode in modes:
            if not (isinstance(mode, ast.Constant) and isinstance(mode.value, str)):
                self.add(node, "open's mode must be a constant such as 'r' or 'rb'")
            elif WRITE_MODE_LETTERS & set(mode.value):
                self.add(
                    node, f"open(..., {mode.value!r}) isn't allowed; built skills can't write files"
                )
