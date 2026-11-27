"""The code check for built skills (advice for the builder model; the sandbox is the
lock): the allowed modules and carl, the sandbox messages, input and breakpoint, the
size cap, syntax errors and the file-list rule."""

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
USE_FETCH = "won't work in the sandbox; use fetch() from carl instead"


def problems(source: str) -> list[str]:
    return check_code(textwrap.dedent(source))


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
        "from urllib import parse\n",
        "from urllib.parse import urlencode, quote\n",
        "from email import utils\n",
        "from os import environ, getenv, path, system\n",
        "from sys import stdin, stdout, modules\n",
        "from json import loads as parse_json\n",
        "from json import *\n",
        "from __future__ import annotations\n",
        "import carl\n",
        "from carl import fetch, inputs, config, now\n",
        "from carl import fetch, now, result\n",
    ],
)
def test_allowed_import_shapes(source):
    assert problems(source) == []


@pytest.mark.parametrize(
    "source",
    [
        "class A(B):\n    def __init__(self):\n        super().__init__()\n",
        "try:\n    pass\nexcept Exception as e:\n    name = type(e).__name__\n",
        "class Lazy:\n    def __getattr__(self, name):\n        return name\n",
        "x = {}.__class__.__name__\n",
        "def main():\n    pass\n\nif __name__ == '__main__':\n    main()\n",
        "import os\nos.system('x')\nos._exit(0)\n",
        "import sys\nsys.modules\nx = sys\n",
        "getattr(object(), 'x', None)\nsetattr\neval\nexec\n",
        'open("x", "w")\n',
        'from pathlib import Path\nPath("x").write_text("y")\n',
        "s = 'a'.replace('a', 'b')\nitems = [1]\nitems.remove(1)\n",
        "import random\nrandom._inst\n",
    ],
)
def test_ordinary_code_the_old_rules_refused_now_passes(source):
    """The sandbox makes these harmless (or makes them fail at run time)."""
    assert problems(source) == []


def test_an_html_parser_subclass_passes():
    assert (
        problems(
            """
            from __future__ import annotations

            from html.parser import HTMLParser


            class TitleParser(HTMLParser):
                def __init__(self) -> None:
                    super().__init__()
                    self.titles: list[str] = []
                    self._inside = False

                def handle_starttag(self, tag, attrs):
                    self._inside = tag == "h2"

                def handle_data(self, data):
                    if self._inside:
                        self.titles.append(data.strip())

                def __repr__(self) -> str:
                    return f"{type(self).__name__}({len(self.titles)})"
            """
        )
        == []
    )


def test_hello_time_example_passes():
    assert check_code((EXAMPLES / "hello-time" / "main.py").read_text(encoding="utf-8")) == []


def test_morning_brief_example_is_refused_only_for_its_imports():
    """The hand-written morning brief fetches with urllib.request and uses threads; a
    built version (below) fetches through carl."""
    found = check_code((EXAMPLES / "morning-brief" / "main.py").read_text(encoding="utf-8"))
    assert len(found) == 3, found
    assert found[0].endswith(f"importing ipaddress {NOT_LISTED}")
    assert found[1].endswith(f"importing urllib.request {USE_FETCH}")
    assert found[2].endswith(f"importing concurrent.futures {NOT_LISTED}")


NOT_LISTED = (
    "isn't on the list for built skills; use carl and the standard modules listed in the "
    "builder's rules"
)


BUILT_BRIEF = '''
"""Today's weather and a few headlines, built the way the skill builder will."""

from __future__ import annotations

import html
import json
import math
import re
import unicodedata
import urllib.parse
from html.parser import HTMLParser
from xml.etree import ElementTree

from carl import config, fetch, inputs, now, result

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"


class SourceFailed(Exception):
    """A source couldn't be fetched or read."""


class TitleParser(HTMLParser):
    def __init__(self):
        super().__init__()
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


def get(url, headers=None):
    reply = fetch(url, headers=headers)
    if "error" in reply:
        raise SourceFailed(reply["error"])
    if reply["status"] != 200:
        raise SourceFailed(f"status {reply['status']}")
    return reply["text"]


def weather(place):
    query = urllib.parse.urlencode(
        {
            "latitude": f"{place['latitude']:.4f}",
            "longitude": f"{place['longitude']:.4f}",
            "daily": "temperature_2m_max,temperature_2m_min",
            "timezone": now["tz"],
            "forecast_days": 1,
        }
    )
    data = json.loads(get(f"{FORECAST_URL}?{query}&apikey={{{{WEATHER_KEY}}}}"))
    daily = data.get("daily") or {}
    high = daily.get("temperature_2m_max", [None])[0]
    low = daily.get("temperature_2m_min", [None])[0]
    if not all(isinstance(v, int | float) and math.isfinite(v) for v in (high, low)):
        raise SourceFailed("no high or low")
    return f"Weather in {clean(place['name'], 60)}: high {round(high)}, low {round(low)}."


def headlines(url, count):
    root = ElementTree.fromstring(get(url, {"Accept": "application/rss+xml"}))
    items = []
    for el in root.iter():
        if el.tag.rsplit("}", 1)[-1] in ("item", "entry"):
            title = el.findtext("title") or ""
            link = el.findtext("link") or ""
            if title and link.startswith("https://"):
                items.append({"title": clean(title), "url": link})
    return items[:count]


def main():
    section = inputs.get("section", "all")
    parts, pages = [f"Good morning; it's {now['local'][11:16]}."], []
    try:
        if section in ("all", "weather"):
            parts.append(weather(config["place"]))
        if section in ("all", "world"):
            for n, item in enumerate(headlines(config["feeds"]["world"], 3), start=1):
                parts.append(f"{n}. {item['title']}")
                pages.append(item)
    except (SourceFailed, KeyError, ValueError) as exc:
        result(f"I couldn't get the brief ({type(exc).__name__}).")
        return
    result({"text": " ".join(parts), "pages": pages})


main()
'''


def test_a_realistic_built_skill_passes():
    assert check_code(BUILT_BRIEF) == []


# --- imports that won't work in the sandbox ---


@pytest.mark.parametrize(
    ("source", "module"),
    [
        ("import urllib.request\n", "urllib.request"),
        ("import urllib\n", "urllib"),
        ("import urllib.error\n", "urllib.error"),
        ("from urllib import request\n", "urllib.request"),
        ("from urllib.request import urlopen\n", "urllib.request"),
        ("import http.client\n", "http.client"),
        ("import http.server\n", "http.server"),
        ("from http import client\n", "http.client"),
        ("from http import cookiejar\n", "http.cookiejar"),
        ("import ssl\n", "ssl"),
        ("import socket\n", "socket"),
        ("import requests\n", "requests"),
        ("import httpx\n", "httpx"),
        ("import aiohttp\n", "aiohttp"),
        ("from requests import get\n", "requests"),
    ],
)
def test_network_modules_point_at_fetch(source, module):
    assert problems(source) == [f"line 1: importing {module} {USE_FETCH}"]


def test_from_urllib_names_each_refused_submodule():
    assert problems("from urllib import parse, request, error\n") == [
        f"line 1: importing urllib.error {USE_FETCH}",
        f"line 1: importing urllib.request {USE_FETCH}",
    ]


@pytest.mark.parametrize(
    ("source", "module"),
    [
        ("import subprocess\n", "subprocess"),
        ("import ctypes\n", "ctypes"),
        ("import multiprocessing\n", "multiprocessing"),
        ("import shutil\n", "shutil"),
        ("import importlib\n", "importlib"),
        ("import importlib.util\n", "importlib.util"),
        ("from subprocess import run\n", "subprocess"),
    ],
)
def test_process_modules_wont_work_in_the_sandbox(source, module):
    found = problems(source)
    assert len(found) == 1
    assert found[0].startswith(f"line 1: importing {module} won't work in the sandbox; ")
    assert "fetch with carl" in found[0]


@pytest.mark.parametrize(
    ("source", "module"),
    [
        ("import zoneinfo\n", "zoneinfo"),
        ("from zoneinfo import ZoneInfo\n", "zoneinfo"),
        ("import tzdata\n", "tzdata"),
    ],
)
def test_zoneinfo_points_at_now(source, module):
    assert problems(source) == [
        f"line 1: {module} has no time zones in the sandbox; use now from carl "
        "(local time, tz name and UTC offset)"
    ]


@pytest.mark.parametrize(
    ("source", "word"),
    [
        ("import ipaddress\n", "importing ipaddress"),
        ("import builtins\n", "importing builtins"),
        ("import xml.sax\n", "importing xml.sax"),
        ("import email\n", "importing email"),
        ("import urllib.robotparser\n", "importing urllib.robotparser"),
        ("import carl.extra\n", "importing carl.extra"),
        ("import carlton\n", "importing carlton"),
        ("from xml.etree import ElementTree, ElementPath\n", "importing xml.etree"),
        ("import json, subprocess\n", "importing subprocess"),
    ],
)
def test_other_modules_are_refused(source, word):
    found = problems(source)
    assert len(found) == 1
    assert found[0].startswith(f"line 1: {word} ")
    assert "won't work" in found[0] or found[0].endswith(NOT_LISTED)


def test_an_unlisted_module_points_at_the_builders_rules():
    assert problems("import ipaddress\n") == [f"line 1: importing ipaddress {NOT_LISTED}"]


@pytest.mark.parametrize(
    "module",
    [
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
    ],
)
def test_harmless_modules_are_allowed(module):
    assert problems(f"import {module}\n") == []


@pytest.mark.parametrize(
    "source", ["import http\n", "from http import HTTPStatus\n", "import http as h\n"]
)
def test_bare_http_is_allowed(source):
    assert problems(source) == []


def test_other_http_submodules_are_not_listed():
    assert problems("import http.cookies\n") == [f"line 1: importing http.cookies {NOT_LISTED}"]


@pytest.mark.parametrize("source", ["from . import helper\n", "from .helper import x\n"])
def test_relative_imports_are_refused(source):
    assert problems(source) == [
        "line 1: relative imports won't work; a built skill is one file, main.py"
    ]


def test_import_message_names_its_line():
    found = problems("import json\n\n\nimport socket\n")
    assert found == [f"line 4: importing socket {USE_FETCH}"]


# --- input and breakpoint ---


def test_input_points_at_carl_inputs():
    assert problems("x = input('name? ')\n") == [
        "line 1: input won't work in the sandbox; read the inputs with from carl import inputs"
    ]


def test_breakpoint_is_refused():
    assert problems("def f():\n    breakpoint()\n") == [
        "line 2: breakpoint won't work in the sandbox; remove it"
    ]


@pytest.mark.parametrize(
    "source",
    [
        "input = 3\nprint(input)\n",
        "def f(input):\n    return input\n",
        "x = {'input': 1}['input']\n",
        "breakpoint = None\n",
        "f = input\n",
    ],
)
def test_input_and_breakpoint_as_names_are_fine(source):
    assert problems(source) == []


def test_print_is_tolerated():
    assert problems("print('debug')\n") == []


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


def test_problems_are_in_line_order_deduplicated_and_capped():
    source = "".join(f"x{n} = input()\n" for n in range(MAX_PROBLEMS + 5))
    found = check_code("import subprocess\nimport ssl; import ssl\n" + source)
    assert found[0].startswith("line 1: importing subprocess")
    assert found[1] == f"line 2: importing ssl {USE_FETCH}"
    assert found[2].startswith("line 3: input")
    assert len(found) == MAX_PROBLEMS + 1
    assert found[-1] == "...and 7 more problems"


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
