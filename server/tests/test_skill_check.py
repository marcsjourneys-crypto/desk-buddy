"""The look-up-only code check for built skills: the allowed modules, every refused rule,
the known bypass shapes, the size cap and the file-list rule."""

import os
import textwrap
from pathlib import Path

import pytest

from desk_buddy.skill_check import (
    ALLOWED_MODULES,
    MAX_PROBLEMS,
    MAX_SOURCE_BYTES,
    check_code,
    check_files,
)

EXAMPLES = Path(__file__).resolve().parents[2] / "examples" / "skills"


def problems(source: str) -> list[str]:
    return check_code(textwrap.dedent(source))


def refused(source: str, *words: str) -> list[str]:
    found = problems(source)
    assert found, f"expected a problem for: {source!r}"
    for word in words:
        assert any(word in p for p in found), (word, found)
    return found


# --- allowed ---


@pytest.mark.parametrize("module", sorted(ALLOWED_MODULES))
def test_every_allowed_module_imports_cleanly(module):
    assert problems(f"import {module}\n") == []


@pytest.mark.parametrize(
    "source",
    [
        "import os.path\n",
        "import os.path as p\nprint(p.join('a', 'b'))\n",
        "import collections.abc\n",
        "import html.entities\n",
        "from xml.etree import ElementTree\n",
        "from xml.etree.ElementTree import fromstring\n",
        "from urllib import request, parse\n",
        "from http import client\n",
        "from email import utils\n",
        "from os import environ, getenv, path\n",
        "from os.path import join, dirname\n",
        "from sys import stdin, stdout, stderr, exit, argv, version_info, maxsize\n",
        "from json import loads as parse_json\n",
    ],
)
def test_allowed_import_shapes(source):
    assert problems(source) == []


def test_os_environ_getenv_and_path_are_allowed():
    assert (
        problems(
            """
            import os
            key = os.environ.get("SPORTS_API_KEY", "")
            other = os.getenv("X")
            os.environ["Y"] = "z"
            here = os.path.join(os.path.dirname("a/b"), "c")
            """
        )
        == []
    )


def test_sys_allowed_attributes():
    assert (
        problems(
            """
            import sys
            data = sys.stdin.read()
            sys.stdout.write(data)
            print("x", file=sys.stderr)
            if sys.version_info >= (3, 12) and len(sys.argv) < sys.maxsize:
                sys.exit(0)
            """
        )
        == []
    )


def test_main_guard_and_ordinary_code_are_allowed():
    assert (
        problems(
            """
            import json
            from dataclasses import dataclass


            @dataclass
            class Item:
                title: str
                url: str


            class Counter:
                def __init__(self):
                    self.count = 0

                def __str__(self):
                    return str(self.count)


            async def nothing():
                return None


            def main():
                total = 0

                def bump():
                    nonlocal total
                    total += 1

                bump()
                squares = [n * n for n in range(3)]
                key = lambda item: item.title
                with open("config.json", encoding="utf-8") as f:
                    config = json.load(f)
                with open("config.json", "rb") as f:
                    raw = f.read()
                with open("config.json", mode="r") as f:
                    f.read()
                match config:
                    case {"place": str(place)}:
                        pass
                    case _:
                        pass
                return total, squares, key, raw


            if __name__ == "__main__":
                main()
            """
        )
        == []
    )


def test_hello_time_example_passes():
    assert check_code((EXAMPLES / "hello-time" / "main.py").read_text(encoding="utf-8")) == []


def test_morning_brief_example_is_refused_only_for_its_known_extras():
    """The hand-written morning brief goes beyond the built-skill rules in a few known
    ways; a built version (below) does without them."""
    found = check_code((EXAMPLES / "morning-brief" / "main.py").read_text(encoding="utf-8"))
    text = "\n".join(found)
    for expected in (
        "importing ipaddress",
        "importing concurrent.futures",
        "__name__ isn't allowed",  # type(exc).__name__ (an attribute)
        "__file__ isn't allowed",
        "os._exit isn't allowed",
        ".open isn't allowed",  # _OPENER.open(...)
    ):
        assert expected in text, (expected, found)
    allowed_kinds = (
        "importing ipaddress",
        "importing concurrent.futures",
        "__name__ isn't allowed",
        "__file__ isn't allowed",
        "os._exit isn't allowed",
        ".open isn't allowed",
    )
    for problem in found:
        assert any(kind in problem for kind in allowed_kinds), problem


BUILT_BRIEF = '''
"""Today's weather and a few headlines, built the way the skill builder will."""

import html
import json
import math
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from xml.etree import ElementTree

USER_AGENT = "desk-buddy-built-skill"
TIMEOUT_S = 8
MAX_BYTES = 2_000_000
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"


class SourceFailed(Exception):
    """A source couldn't be fetched or read."""


class SafeRedirects(urllib.request.HTTPRedirectHandler):
    max_redirections = 3

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme.lower() != "https":
            raise SourceFailed("redirect refused")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


urllib.request.install_opener(urllib.request.build_opener(SafeRedirects()))


class TitleParser(HTMLParser):
    def reset(self):
        super().reset()
        self.titles = []
        self.inside = False

    def handle_starttag(self, tag, attrs):
        self.inside = tag == "h2"

    def handle_data(self, data):
        if self.inside:
            self.titles.append(data.strip())


def clean(text, limit=110):
    text = html.unescape(re.sub(r"<[^>]*>", " ", text or ""))
    text = "".join(" " if unicodedata.category(c)[0] in "CZ" else c for c in text)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def fetch(url):
    deadline = time.monotonic() + TIMEOUT_S
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
            chunks, size = [], 0
            while True:
                if time.monotonic() > deadline:
                    raise SourceFailed("too slow")
                chunk = response.read1(65536)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_BYTES:
                    raise SourceFailed("too big")
                chunks.append(chunk)
    except SourceFailed:
        raise
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise SourceFailed(str(exc)) from None
    return b"".join(chunks)


def weather(place):
    query = urllib.parse.urlencode(
        {
            "latitude": f"{place['latitude']:.4f}",
            "longitude": f"{place['longitude']:.4f}",
            "daily": "temperature_2m_max,temperature_2m_min",
            "timezone": "auto",
            "forecast_days": 1,
        }
    )
    data = json.loads(fetch(f"{FORECAST_URL}?{query}"))
    daily = data.get("daily") or {}
    high = daily.get("temperature_2m_max", [None])[0]
    low = daily.get("temperature_2m_min", [None])[0]
    if not all(isinstance(v, int | float) and math.isfinite(v) for v in (high, low)):
        raise SourceFailed("no high or low")
    return f"Weather in {clean(place['name'], 60)}: high {round(high)}, low {round(low)}."


def headlines(url, count):
    root = ElementTree.fromstring(fetch(url))
    items = []
    for el in root.iter():
        if el.tag.rsplit("}", 1)[-1] in ("item", "entry"):
            title = el.findtext("title") or ""
            link = el.findtext("link") or ""
            if title and link.startswith("https://"):
                items.append({"title": clean(title), "url": link})
    return items[:count]


def main():
    try:
        inputs = json.load(sys.stdin)
    except ValueError:
        inputs = {}
    section = inputs.get("section", "all") if isinstance(inputs, dict) else "all"
    try:
        config = json.loads(Path("config.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        print(f"config.json: {exc}", file=sys.stderr)
        return 2
    parts, pages = [], []
    try:
        if section in ("all", "weather"):
            parts.append(weather(config["place"]))
        if section in ("all", "world"):
            for n, item in enumerate(headlines(config["feeds"]["world"], 3), start=1):
                parts.append(f"{n}. {item['title']}")
                pages.append(item)
    except SourceFailed as exc:
        print(f"source: {exc}", file=sys.stderr)
        return 1
    sys.stdout.write(json.dumps({"text": " ".join(parts), "pages": pages}) + "\\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''


def test_a_realistic_built_skill_passes():
    assert check_code(BUILT_BRIEF) == []


# --- imports refused ---


@pytest.mark.parametrize(
    ("source", "word"),
    [
        ("import subprocess\n", "importing subprocess"),
        ("import socket\n", "importing socket"),
        ("import ctypes\n", "importing ctypes"),
        ("import shutil\n", "importing shutil"),
        ("import importlib\n", "importing importlib"),
        ("import importlib.util\n", "importing importlib.util"),
        ("from importlib import import_module\n", "importing importlib"),
        ("import multiprocessing\n", "importing multiprocessing"),
        ("import http.server\n", "importing http.server"),
        ("from http import server\n", "importing http"),
        ("import socketserver\n", "importing socketserver"),
        ("import urllib\n", "importing urllib"),
        ("import urllib.robotparser\n", "importing urllib.robotparser"),
        ("import xml.sax\n", "importing xml.sax"),
        ("import email\n", "importing email"),
        ("import builtins\n", "importing builtins"),
        ("import os.sys\n", "importing os.sys"),
        ("import ipaddress\n", "importing ipaddress"),
        ("from __future__ import annotations\n", "importing __future__"),
        ("from . import helper\n", "relative imports"),
        ("from .helper import x\n", "relative imports"),
        ("from json import *\n", "import *"),
        ("from os.path import *\n", "import *"),
        ("import json, subprocess\n", "importing subprocess"),
    ],
)
def test_refused_imports(source, word):
    found = refused(source, word)
    assert found[0].startswith("line 1: ")


def test_import_message_is_actionable():
    found = problems("import json\n\n\nimport subprocess\n")
    assert found == [
        "line 4: importing subprocess isn't allowed; built skills can only look things up"
    ]


# --- names refused ---


@pytest.mark.parametrize(
    "name",
    [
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
        "help",
    ],
)
def test_refused_names(name):
    refused(f"x = {name}\n", name)
    refused(f"{name}('1')\n", name)


@pytest.mark.parametrize(
    "attr",
    [
        "system",
        "popen",
        "spawnv",
        "spawnl",
        "execv",
        "execvp",
        "startfile",
        "unlink",
        "rmdir",
        "rename",
        "mkdir",
        "makedirs",
        "touch",
        "chmod",
        "symlink_to",
        "hardlink_to",
        "write_text",
        "write_bytes",
        "modules",
        "_getframe",
        "addaudithook",
        "open",
        "urlretrieve",
        "attrgetter",
        "methodcaller",
        "get_field",
        "get_type_hints",
        "singledispatch",
        "socket",
        "os",
        "sys",
        "builtins",
        "types",
        "inspect",
        "tempfile",
        "_os",
        "gi_frame",
        "f_globals",
        "f_builtins",
        "co_code",
        "tb_frame",
    ],
)
def test_refused_attributes_on_any_object(attr):
    refused(f"thing = object()\nthing.{attr}\n", f".{attr} isn't allowed")


@pytest.mark.parametrize(
    "source",
    [
        "from urllib.request import urlretrieve\n",
        "from urllib.request import socket\n",
        "from operator import attrgetter\n",
        "from typing import get_type_hints\n",
        "from functools import singledispatch\n",
        "from collections import _sys\n",
        "from random import _os\n",
        "from json import __builtins__\n",
    ],
)
def test_refused_names_imported_from_allowed_modules(source):
    refused(source, "line 1: importing")


def test_str_replace_and_list_remove_are_allowed():
    assert problems("s = 'a'.replace('a', 'b')\nitems = [1]\nitems.remove(1)\n") == []


# --- request bodies (built skills only fetch) ---

SENDING = "sending data isn't allowed; built skills only fetch (GET)"


@pytest.mark.parametrize(
    "source",
    [
        "import urllib.request\nurllib.request.urlopen(url, data=b'x')\n",
        "import urllib.request\nurllib.request.urlopen(url, b'x')\n",
        "import urllib.request\nurllib.request.urlopen(url, None, 5)\n",
        "import urllib.request\nurllib.request.urlopen(url, **options)\n",
        "import urllib.request\nurllib.request.urlopen(url, method='POST')\n",
        "from urllib.request import urlopen\nurlopen(url, data=b'x')\n",
        "from urllib.request import urlopen as fetch_it\nfetch_it(url, b'x')\n",
        "import urllib.request\nurllib.request.Request(url, data=b'x')\n",
        "import urllib.request\nurllib.request.Request(url, b'x')\n",
        "import urllib.request\nurllib.request.Request(url, method='POST')\n",
        "import urllib.request\nurllib.request.Request(url, **options)\n",
        "from urllib.request import Request\nRequest(url, b'x', {})\n",
        "from urllib import request as r\nr.Request(url, method='PUT')\n",
    ],
)
def test_request_bodies_are_refused(source):
    found = problems(source)
    assert f"line 2: {SENDING}" in found, found


@pytest.mark.parametrize(
    "source",
    [
        "import urllib.request\nurllib.request.urlopen(url)\n",
        "import urllib.request\nurllib.request.urlopen(url, timeout=8)\n",
        "import urllib.request\nurllib.request.Request(url, headers={'User-Agent': 'x'})\n",
        "from urllib.request import Request, urlopen\nurlopen(Request(url), timeout=8)\n",
    ],
)
def test_plain_fetches_are_allowed(source):
    assert problems(source) == []


# --- dunders ---


@pytest.mark.parametrize(
    "source",
    [
        "().__class__.__bases__\n",
        "x = __builtins__\n",
        "x = {}\nx.__dict__\n",
        "x = __file__\n",
        "x = __spec__\n",
        "__name__ = 'y'\n",
        "type(x).__name__\n",
        "(lambda: 0).__globals__\n",
        "for __builtins__ in []: pass\n",
        "match x:\n    case object(__class__=c): pass\n",
        "match x:\n    case __builtins__: pass\n",
    ],
)
def test_dunder_shapes_are_refused(source):
    refused(source, "isn't allowed")


def test_file_hint_points_at_config_json():
    assert "Path('config.json')" in problems("x = __file__\n")[0]


def test_main_guard_is_allowed():
    assert problems("def main():\n    pass\n\nif __name__ == '__main__':\n    main()\n") == []


# --- the known bypass shapes ---


@pytest.mark.parametrize(
    ("source", "word"),
    [
        ('import os\ngetattr(os, "sys" + "tem")("calc")\n', "getattr"),
        ('import sys\nsys.modules["socket"]\n', "sys.modules"),
        ("import urllib.request\nurllib.request.socket\n", ".socket"),
        ("import urllib.request\nurllib.request.os.system('x')\n", ".os"),
        ('open("x", "w")\n', "can't write files"),
        ('open("x", "wb")\n', "can't write files"),
        ('open("x", "r+")\n', "can't write files"),
        ('open("x", "x")\n', "can't write files"),
        ('open("x", mode="a")\n', "can't write files"),
        ('m = "w"\nopen("x", m)\n', "constant"),
        ('open("x", mode=m)\n', "constant"),
        ('open("x", *["w"])\n', "*args"),
        ('open("x", **{"mode": "w"})\n', "*args"),
        ('o = open\no("x", "w")\n', "open can only be called directly"),
        ('from pathlib import Path\nPath("x").write_text("y")\n', ".write_text"),
        ('from pathlib import Path\nPath("x").open("w")\n', ".open"),
        ('import io\nio.open("x", "w")\n', ".open"),
        ('import io\nio.FileIO("x", "w")\n', ".FileIO"),
        ('import gzip\ngzip.open("x", "wb")\n', ".open"),
        ('import os\nos.system("x")\n', "os.system"),
        ("import os\nos.kill(1, 9)\n", "os.kill"),
        ("import os\nos._exit(0)\n", "os._exit"),
        ('from os import system\nsystem("x")\n', "from os import system"),
        ("from os import kill\n", "from os import kill"),
        ('import os as o\no.system("x")\n', "o.system"),
        ("import os as o\no.kill(1, 9)\n", "o.kill"),
        ("import os.path\nos.kill(1, 9)\n", "os.kill"),
        ("import os\nx = os\n", "can only be used as os.environ"),
        ("import os\nprint(os)\n", "can only be used as os.environ"),
        ("import sys\nsys.settrace(None)\n", "sys.settrace"),
        ("import sys\nsys.path.append('x')\n", "sys.path"),
        ("import sys as s\ns.modules\n", "s.modules"),
        ("import sys\nx = sys\n", "can only be used"),
        ("from sys import modules\n", "from sys import modules"),
        ("from urllib import request as r\nr.socket\n", ".socket"),
        ("import random\nrandom._os.kill(1, 9)\n", "._os"),
        ("import collections\ncollections._sys.modules\n", "._sys"),
        ("import gzip\ngzip.builtins.eval('1')\n", ".builtins"),
        ("import typing\ntyping.types.CodeType\n", ".types"),
        ("import operator\noperator.attrgetter('system')\n", ".attrgetter"),
        ("import string\nstring.Formatter().get_field('0.x', [1], {})\n", ".get_field"),
        ("def g():\n    yield\ng().gi_frame.f_builtins\n", ".gi_frame"),
        (
            "import urllib.request\nurllib.request.urlretrieve('https://a.b/c', 'x')\n",
            "urlretrieve",
        ),
        ("import urllib.request\nurllib.request.URLopener()\n", "URLopener"),
        (
            "import urllib.request\nmatch urllib.request:\n    case object(socket=s): pass\n",
            "matching on .socket",
        ),
    ],
)
def test_known_bypass_shapes(source, word):
    refused(source, word)


def test_open_without_a_mode_is_allowed():
    assert problems('open("config.json")\nopen("config.json", "rt", encoding="utf-8")\n') == []


# --- syntax, size and limits ---


def test_a_syntax_error_reports_its_line():
    found = problems("import json\n\ndef main(:\n    pass\n")
    assert len(found) == 1
    assert found[0].startswith("line 3: syntax error")


def test_null_bytes_are_a_problem():
    assert check_code("x = 1\0\n")


def test_deep_nesting_is_a_problem_not_a_crash():
    assert check_code("x = " + "(" * 5000 + "1" + ")" * 5000 + "\n")


def test_the_64_kb_cap_counts_utf8_bytes():
    comment = "# " + "a" * 100 + "\n"
    fits = comment * (MAX_SOURCE_BYTES // len(comment))
    assert len(fits.encode()) <= MAX_SOURCE_BYTES
    assert check_code(fits) == []
    # Under 64 K characters, but over 64 KB in UTF-8.
    wide = "# " + "é" * (MAX_SOURCE_BYTES // 2) + "\n"
    assert len(wide) < MAX_SOURCE_BYTES
    found = check_code(wide)
    assert len(found) == 1
    assert "64 KB" in found[0]


def test_problems_are_in_line_order_and_capped():
    source = "".join(f"x{n} = eval\n" for n in range(MAX_PROBLEMS + 5))
    found = check_code("import subprocess\n" + source)
    assert found[0].startswith("line 1: importing subprocess")
    assert len(found) == MAX_PROBLEMS + 1
    assert found[-1] == "...and 6 more problems"


# --- check_files ---


def make_skill(folder: Path, *names: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        (folder / name).write_text("x", encoding="utf-8")
    return folder


def test_files_ok(tmp_path):
    assert check_files(make_skill(tmp_path / "s", "skill.json", "main.py")) == []
    assert (
        check_files(make_skill(tmp_path / "t", "skill.json", "main.py", "config.json", ".env"))
        == []
    )


def test_files_extra_file_refused(tmp_path):
    folder = make_skill(tmp_path / "s", "skill.json", "main.py", "helper.py")
    assert check_files(folder) == [
        "the file helper.py isn't allowed; a built skill is only skill.json, main.py, "
        "config.json and .env"
    ]


def test_files_subfolders_refused(tmp_path):
    folder = make_skill(tmp_path / "s", "skill.json", "main.py")
    (folder / "__pycache__").mkdir()
    (folder / "data").mkdir()
    found = check_files(folder)
    assert len(found) == 2
    assert all("folder" in p for p in found)


@pytest.mark.parametrize("missing", ["main.py", "skill.json"])
def test_files_missing_required(tmp_path, missing):
    present = [n for n in ("skill.json", "main.py") if n != missing]
    assert check_files(make_skill(tmp_path / "s", *present)) == [f"{missing} is missing"]


def test_files_wrong_case_is_not_main_py(tmp_path):
    found = check_files(make_skill(tmp_path / "s", "skill.json", "Main.py"))
    assert "main.py is missing" in found


def test_files_missing_folder(tmp_path):
    found = check_files(tmp_path / "nope")
    assert len(found) == 1
    assert "can't be read" in found[0]


def test_files_symlink_refused(tmp_path):
    folder = make_skill(tmp_path / "s", "skill.json")
    target = tmp_path / "elsewhere.py"
    target.write_text("x", encoding="utf-8")
    try:
        os.symlink(target, folder / "main.py")
    except OSError:
        pytest.skip("creating a symlink needs privileges here")
    found = check_files(folder)
    assert "main.py is a link; links aren't allowed" in found
    assert "main.py is missing" in found
