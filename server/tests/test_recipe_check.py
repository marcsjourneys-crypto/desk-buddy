"""The recipe check (recipe.py): the template scanner, every rule of the recipe schema
and the folder check."""

from __future__ import annotations

import copy
import os
from pathlib import Path

import pytest

from desk_buddy import recipe
from desk_buddy.recipe import (
    Filter,
    Key,
    Literal,
    Placeholder,
    RecipeError,
    check_folder,
    check_recipe,
    parse_template,
)
from desk_buddy.skills_store import Choice, KeySpec, Manifest, TextInput

SITES = ("api.open-meteo.com", "feeds.bbci.co.uk", "api.example.com")


def manifest(**overrides) -> Manifest:
    fields = dict(
        name="Morning look-up",
        spoken_names=("morning look-up",),
        description="Says the weather and the headlines.",
        choices=(Choice("units", ("celsius", "fahrenheit"), default="celsius"),),
        text=None,
        pages=True,
        recipe=True,
        sites=SITES,
        keys=(KeySpec("API_KEY", "From example.com's account page.", "api.example.com"),),
    )
    fields.update(overrides)
    return Manifest(**fields)


VALID = {
    "values": {"lat": 53.8, "lon": -1.55, "place": "Leeds"},
    "fetch": [
        {
            "name": "wx",
            "url": "https://api.open-meteo.com/v1/forecast?latitude={value.lat}"
            "&longitude={value.lon}&current=temperature_2m,weather_code"
            "&temperature_unit={input.units}",
        },
        {"name": "news", "url": "https://feeds.bbci.co.uk/news/world/rss.xml"},
    ],
    "say": "It's {wx.current.temperature_2m|round} degrees and "
    "{wx.current.weather_code|map:sky|default:changeable} in {value.place} "
    "this {now.weekday}, {now.date|date:%A %d %B}.",
    "maps": {"sky": {"0": "clear", "61": "light rain", "*": "changeable"}},
    "list": {
        "from": "news.items",
        "first": 3,
        "say": "{item.title|first:120}",
        "join": ". ",
        "page": "{item.link}",
    },
}


def good() -> dict:
    return copy.deepcopy(VALID)


def problems(raw, m: Manifest | None = None) -> list[str]:
    return check_recipe(raw, m or manifest())


def has(found: list[str], *words: str) -> bool:
    return any(all(w in p for w in words) for p in found)


# --- the scanner ---


def test_parse_template_parts():
    parts = parse_template("a {wx.current.0|round:1|default:n/a} b {{API_KEY}}")
    assert parts == [
        Literal("a "),
        Placeholder(("wx", "current", "0"), (Filter("round", "1"), Filter("default", "n/a"))),
        Literal(" b "),
        Key("API_KEY"),
    ]


def test_parse_template_plain_text_and_filter_without_arg():
    assert parse_template("") == []
    assert parse_template("hello") == [Literal("hello")]
    assert parse_template("{item|upper}") == [Placeholder(("item",), (Filter("upper", None),))]


def test_parse_template_date_arg_keeps_colons():
    (part,) = parse_template("{now.date|date:%H:%M}")
    assert part == Placeholder(("now", "date"), (Filter("date", "%H:%M"),))


@pytest.mark.parametrize(
    "text",
    [
        "a {b",
        "a } b",
        "{}",
        "{a}}",
        "{{KEY}",
        "{{}}",
        "{{BAD-NAME}}",
        "{a..b}",
        "{a.b c}",
        "{a|}",
        "{a|Round}",
        "{|round}",
        "{a.b.c.d.e.f.g.h.i}",
        "{a{b}",
    ],
)
def test_parse_template_refuses_bad_syntax(text):
    with pytest.raises(RecipeError):
        parse_template(text)


def test_parse_template_eight_segments_is_fine():
    (part,) = parse_template("{a.b.c.d.e.f.g.h}")
    assert len(part.path) == 8


def test_no_format_or_eval_in_the_module():
    source = Path(recipe.__file__).read_text(encoding="utf-8")
    for banned in (".format(", "string.Template", "eval(", "exec(", "format_map("):
        assert banned not in source


# --- a good recipe ---


def test_valid_weather_and_headlines_recipe_passes():
    assert problems(good()) == []


def test_minimal_recipe_passes():
    raw = {"fetch": [{"name": "wx", "url": "https://api.open-meteo.com/v1/x"}], "say": "Hi."}
    assert problems(raw) == []


def test_recipe_must_be_an_object():
    assert problems([]) and problems("x")


# --- unknown keys at each level ---


def test_unknown_top_level_key():
    raw = good()
    raw["code"] = "x"
    assert has(problems(raw), "code")


def test_unknown_fetch_key():
    raw = good()
    raw["fetch"][0]["method"] = "POST"
    assert has(problems(raw), "fetch 1", "method")


def test_unknown_list_key():
    raw = good()
    raw["list"]["last"] = 2
    assert has(problems(raw), "list", "last")


def test_missing_required_keys():
    assert has(problems({"fetch": good()["fetch"]}), "say")
    assert has(problems({"say": "x"}), "fetch")
    raw = good()
    del raw["fetch"][0]["url"]
    assert has(problems(raw), "fetch 1", "url")
    raw = good()
    del raw["list"]["from"]
    assert has(problems(raw), "list", "from")


# --- fetches ---


def test_no_fetches():
    raw = good()
    raw["fetch"] = []
    raw.pop("list")
    raw["say"] = "Hello."
    assert has(problems(raw), "fetch")


def test_four_fetches():
    raw = good()
    raw["fetch"] = [{"name": f"f{i}", "url": "https://api.open-meteo.com/v1/x"} for i in range(4)]
    assert has(problems(raw), "fetch", "3")


def test_duplicate_fetch_name():
    raw = good()
    raw["fetch"][1]["name"] = "wx"
    assert has(problems(raw), "fetch 2", "name")


@pytest.mark.parametrize("name", ["input", "value", "now", "item"])
def test_reserved_fetch_name(name):
    raw = good()
    raw["fetch"][1]["name"] = name
    raw["list"]["from"] = f"{name}.items"
    assert has(problems(raw), "fetch 2", "name")


@pytest.mark.parametrize("name", ["Wx", "1wx", "w-x", "", "a" * 31, 7])
def test_bad_fetch_name(name):
    raw = good()
    raw["fetch"][0]["name"] = name
    assert has(problems(raw), "fetch 1", "name")


# --- fetch addresses ---


def with_url(url: str) -> dict:
    raw = good()
    raw["fetch"][0]["url"] = url
    return raw


def test_host_not_in_sites():
    assert has(problems(with_url("https://evil.example.net/v1/x")), "fetch 1 url", "site")


def test_host_in_sites_matches_case_insensitively():
    assert problems(with_url("https://API.Open-Meteo.com/v1/x")) == []


@pytest.mark.parametrize(
    "url",
    [
        "https://{value.place}.open-meteo.com/v1/x",
        "https://api.open-meteo.com{value.place}/v1",
        "https://api.open-meteo.com:{value.lat}/v1",
        "{value.place}://api.open-meteo.com/v1",
        "https://{{API_KEY}}@api.example.com/v1",
        "http{value.place}://api.open-meteo.com/v1",
    ],
)
def test_placeholder_in_scheme_host_or_port(url):
    assert has(problems(with_url(url)), "fetch 1 url")


def test_port_8080():
    assert has(problems(with_url("https://api.open-meteo.com:8080/v1")), "fetch 1 url", "port")


def test_standard_port_passes():
    assert problems(with_url("https://api.open-meteo.com:443/v1")) == []
    assert problems(with_url("http://api.open-meteo.com:80/v1")) == []
    assert has(problems(with_url("http://api.open-meteo.com:443/v1")), "port")


def test_user_info():
    assert has(problems(with_url("https://me@api.open-meteo.com/v1")), "fetch 1 url")
    assert has(problems(with_url("https://me:pw@api.open-meteo.com/v1")), "fetch 1 url")


def test_bad_scheme():
    assert has(problems(with_url("ftp://api.open-meteo.com/v1")), "fetch 1 url")
    assert has(problems(with_url("//api.open-meteo.com/v1")), "fetch 1 url")


def test_check_url_runs_with_placeholders_replaced():
    assert has(problems(with_url("https://api.open-meteo.com/v 1")), "fetch 1 url")
    assert has(problems(with_url("https://api.open-meteo.com/a\\b")), "fetch 1 url")


def test_url_too_long():
    url = "https://api.open-meteo.com/" + "a" * recipe.MAX_URL
    assert has(problems(with_url(url)), "fetch 1 url", str(recipe.MAX_URL))


def test_url_bad_template():
    assert has(problems(with_url("https://api.open-meteo.com/{value.lat")), "fetch 1 url")


# --- placeholders ---


def test_path_naming_a_later_fetch():
    raw = good()
    raw["fetch"][0]["url"] = "https://api.open-meteo.com/v1/x?q={news.title}"
    assert has(problems(raw), "fetch 1 url", "news", "later")


def test_path_naming_its_own_fetch():
    raw = good()
    raw["fetch"][0]["url"] = "https://api.open-meteo.com/v1/x?q={wx.a}"
    assert has(problems(raw), "fetch 1 url", "wx")


def test_path_naming_an_earlier_fetch_passes():
    raw = good()
    raw["fetch"][1]["url"] = "https://feeds.bbci.co.uk/x?t={wx.current.time}"
    assert problems(raw) == []


def test_path_naming_an_unknown_thing():
    raw = good()
    raw["say"] = "{weather.temp}"
    assert has(problems(raw), "say", "weather")


def test_input_text_without_a_text_input():
    raw = good()
    raw["say"] = "You said {input.text}."
    assert has(problems(raw), "say", "input.text")
    assert problems(raw, manifest(text=TextInput("A place."))) == []


def test_unknown_choice():
    raw = good()
    raw["say"] = "In {input.colour}."
    assert has(problems(raw), "say", "input.colour")


def test_input_needs_exactly_one_more_segment():
    raw = good()
    raw["say"] = "{input}"
    assert has(problems(raw), "say", "input")
    raw["say"] = "{input.units.x}"
    assert has(problems(raw), "say", "input")


def test_now_fields():
    raw = good()
    raw["say"] = "{now.date} {now.time} {now.weekday}"
    assert problems(raw) == []
    raw["say"] = "{now.year}"
    assert has(problems(raw), "say", "now.year")


def test_unknown_value():
    raw = good()
    raw["say"] = "In {value.town}."
    assert has(problems(raw), "say", "value.town")


def test_item_only_in_list():
    raw = good()
    raw["say"] = "{item.title}"
    assert has(problems(raw), "say", "item")
    raw = good()
    raw["fetch"][1]["url"] = "https://feeds.bbci.co.uk/{item.x}"
    assert has(problems(raw), "fetch 2 url", "item")


def test_list_say_may_use_other_paths():
    raw = good()
    raw["list"]["say"] = "{item.title} ({value.place})"
    assert problems(raw) == []


# --- filters ---


def with_say(say: str) -> dict:
    raw = good()
    raw["say"] = say
    return raw


def test_unknown_map():
    assert has(problems(with_say("{wx.code|map:colours}")), "say", "colours")


def test_unknown_filter():
    assert has(problems(with_say("{wx.code|shout}")), "say", "shout")


def test_url_filter_is_unknown():
    # Addresses are always encoded; there's no url filter in the schema.
    assert has(problems(with_say("{wx.code|url}")), "say", "url")


@pytest.mark.parametrize("fmt", ["%c", "%n", "%A %c", "%Y-%m-%dT%H", "%", "%%", "%z"])
def test_bad_date_format(fmt):
    assert has(problems(with_say("{wx.t|date:" + fmt + "}")), "say", "date")


def test_good_date_formats():
    assert problems(with_say("{wx.t|date:%a %A %b %B %d %m %y %Y %H %I %M %p ,:-/.}")) == []


def test_date_needs_a_format():
    assert has(problems(with_say("{wx.t|date}")), "say", "date")


@pytest.mark.parametrize("arg", ["7", "4", "-1", "x", "1.5", ""])
def test_bad_round(arg):
    assert has(problems(with_say("{wx.t|round:" + arg + "}")), "say", "round")


def test_good_round():
    assert problems(with_say("{wx.t|round} {wx.t|round:0} {wx.t|round:3}")) == []


@pytest.mark.parametrize("arg", [None, "0", "501", "x"])
def test_bad_first(arg):
    flt = "first" if arg is None else f"first:{arg}"
    assert has(problems(with_say("{wx.t|" + flt + "}")), "say", "first")


def test_upper_and_lower_take_no_argument():
    assert problems(with_say("{wx.t|upper} {wx.t|lower}")) == []
    assert has(problems(with_say("{wx.t|upper:x}")), "say", "upper")


def test_default_text_limit():
    assert problems(with_say("{wx.t|default:" + "x" * 50 + "}")) == []
    assert problems(with_say("{wx.t|default:}")) == []
    assert has(problems(with_say("{wx.t|default:" + "x" * 51 + "}")), "say", "default")
    assert has(problems(with_say("{wx.t|default}")), "say", "default")


def test_bad_say_template():
    assert has(problems(with_say("Hot } today")), "say")


# --- keys ---


def with_key_fetch(url: str, headers: dict | None = None) -> dict:
    raw = good()
    fetch = {"name": "api", "url": url}
    if headers is not None:
        fetch["headers"] = headers
    raw["fetch"].append(fetch)
    return raw


def test_key_in_its_own_https_fetch_passes():
    raw = with_key_fetch("https://api.example.com/v1?key={{API_KEY}}", {"X-Api-Key": "{{API_KEY}}"})
    assert problems(raw) == []


def test_key_in_say():
    assert has(problems(with_say("Key {{API_KEY}}")), "say", "API_KEY")


def test_key_in_list():
    raw = good()
    raw["list"]["say"] = "{{API_KEY}}"
    assert has(problems(raw), "list say", "API_KEY")
    raw = good()
    raw["list"]["page"] = "https://api.example.com/?k={{API_KEY}}"
    assert has(problems(raw), "list page", "API_KEY")


def test_key_in_values():
    raw = good()
    raw["values"]["k"] = "{{API_KEY}}"
    assert has(problems(raw), "values", "k")


def test_key_in_an_http_fetch():
    raw = with_key_fetch("http://api.example.com/v1?key={{API_KEY}}")
    assert has(problems(raw), "fetch 3 url", "API_KEY", "https")


def test_key_in_a_fetch_to_another_site():
    raw = with_key_fetch("https://api.open-meteo.com/v1?key={{API_KEY}}")
    assert has(problems(raw), "fetch 3 url", "API_KEY")
    raw = with_key_fetch("https://api.open-meteo.com/v1", {"Authorization": "{{API_KEY}}"})
    assert has(problems(raw), "fetch 3 header Authorization", "API_KEY")


def test_unknown_key():
    raw = with_key_fetch("https://api.example.com/v1?key={{OTHER_KEY}}")
    assert has(problems(raw), "fetch 3 url", "OTHER_KEY")


def test_key_in_the_fragment():
    raw = with_key_fetch("https://api.example.com/v1?q=1#k={{API_KEY}}")
    assert has(problems(raw), "fetch 3 url", "API_KEY", "#")
    raw = with_key_fetch("https://api.example.com/v1#{value.place}")  # a placeholder is fine
    assert problems(raw) == []


def test_long_names_are_cut_in_problems():
    long = "Z" * 300
    raw = good()
    raw[long] = 1
    raw["values"][long] = 1
    raw["maps"][long + "m"] = {"a": "b"}
    raw["fetch"][0]["headers"] = {long + "h": "1"}
    found = problems(raw)
    assert len(found) >= 4
    assert all("Z" * 41 not in p for p in found)


# --- headers ---


def test_header_not_on_the_allowlist():
    raw = with_key_fetch("https://api.example.com/v1", {"Cookie": "a=b"})
    assert has(problems(raw), "fetch 3", "Cookie")


def test_denied_header():
    raw = with_key_fetch("https://api.example.com/v1", {"X-Forwarded-For": "1.2.3.4"})
    assert has(problems(raw), "fetch 3", "X-Forwarded-For")


def test_header_given_twice():
    raw = with_key_fetch("https://api.example.com/v1", {"Accept": "a", "accept": "b"})
    assert has(problems(raw), "fetch 3", "accept")


def test_too_many_headers():
    headers = {f"X-H{i}": "v" for i in range(recipe.MAX_HEADERS + 1)}
    raw = with_key_fetch("https://api.example.com/v1", headers)
    assert has(problems(raw), "fetch 3 headers")


def test_header_value_rules():
    url = "https://api.example.com/v1"
    long = "x" * (recipe.MAX_HEADER_VALUE + 1)
    assert has(problems(with_key_fetch(url, {"Accept": long})), "fetch 3 header Accept")
    assert has(problems(with_key_fetch(url, {"Accept": "a\r\nb"})), "fetch 3 header Accept")
    assert has(problems(with_key_fetch(url, {"Accept": 5})), "fetch 3 header Accept")
    assert has(problems(with_key_fetch(url, {"Accept": "{a"})), "fetch 3 header Accept")
    assert has(problems(with_key_fetch(url, "Accept")), "fetch 3 headers")
    assert problems(with_key_fetch(url, {"Accept": "{value.place}"})) == []


# --- list ---


def test_list_page_without_pages():
    raw = good()
    assert has(problems(raw, manifest(pages=False)), "list page", "pages")
    del raw["list"]["page"]
    assert problems(raw, manifest(pages=False)) == []


def test_list_from_with_a_filter():
    raw = good()
    raw["list"]["from"] = "news.items|first:3"
    assert has(problems(raw), "list from")


def test_list_from_must_start_with_a_fetch():
    for path in ("value.place", "input.units", "item.x", "nothing.items", "{news.items}"):
        raw = good()
        raw["list"]["from"] = path
        assert has(problems(raw), "list from"), path


def test_list_first_bounds():
    for first in (0, 11, "3", True, 2.5):
        raw = good()
        raw["list"]["first"] = first
        assert has(problems(raw), "list first"), first


def test_list_join_limit():
    raw = good()
    raw["list"]["join"] = "x" * (recipe.MAX_LIST_JOIN + 1)
    assert has(problems(raw), "list join")
    raw["list"]["join"] = "; "
    assert problems(raw) == []
    del raw["list"]["join"]
    assert problems(raw) == []


def test_list_must_be_an_object():
    raw = good()
    raw["list"] = ["news.items"]
    assert has(problems(raw), "list")


# --- size limits ---


def test_say_limit():
    assert problems(with_say("x" * recipe.MAX_SAY)) == []
    assert has(problems(with_say("x" * (recipe.MAX_SAY + 1))), "say", str(recipe.MAX_SAY))
    assert has(problems(with_say("")), "say")
    assert has(problems(with_say(5)), "say")


def test_list_say_limit():
    raw = good()
    raw["list"]["say"] = "x" * (recipe.MAX_LIST_SAY + 1)
    assert has(problems(raw), "list say", str(recipe.MAX_LIST_SAY))


def test_values_limits():
    raw = good()
    raw["values"] = {f"v{i}": i for i in range(recipe.MAX_VALUES + 1)}
    assert has(problems(raw), "values", str(recipe.MAX_VALUES))
    for name in ("Lat", "1x", "a" * 31, "a-b"):
        raw = good()
        raw["values"][name] = 1
        assert has(problems(raw), "values"), name
    for bad in (True, None, [1], {"a": 1}, float("inf"), "x" * (recipe.MAX_VALUE_TEXT + 1)):
        raw = good()
        raw["values"]["bad"] = bad
        assert has(problems(raw), "values", "bad"), bad


def test_maps_limits():
    raw = good()
    raw["maps"] = {f"m{i}": {"a": "b"} for i in range(recipe.MAX_MAPS + 1)}
    assert has(problems(raw), "maps", str(recipe.MAX_MAPS))
    raw = good()
    raw["maps"]["sky"] = {str(i): "x" for i in range(recipe.MAX_MAP_ENTRIES + 1)}
    assert has(problems(raw), "map sky", str(recipe.MAX_MAP_ENTRIES))
    raw = good()
    raw["maps"]["sky"]["1"] = "x" * (recipe.MAX_MAP_VALUE + 1)
    assert has(problems(raw), "map sky")
    raw = good()
    raw["maps"]["sky"]["1"] = 3
    assert has(problems(raw), "map sky")
    raw = good()
    raw["maps"]["Sky"] = {"a": "b"}
    assert has(problems(raw), "maps", "Sky")


def test_whole_recipe_size_limit():
    raw = good()
    raw["maps"] = {
        f"m{i}": {f"k{j}": "x" * 99 for j in range(recipe.MAX_MAP_ENTRIES)} for i in range(4)
    }
    assert has(problems(raw), f"{recipe.MAX_RECIPE_BYTES // 1024} KB")


# --- the folder ---


def write_skill(folder: Path, **files: str | bytes) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    base = {"skill.json": "{}", "recipe.json": "{}"}
    base.update(files)
    for name, content in base.items():
        path = folder / name
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
    return folder


def test_folder_good(tmp_path):
    assert check_folder(write_skill(tmp_path / "s")) == []
    assert check_folder(write_skill(tmp_path / "t", **{".env": "API_KEY=x"})) == []


@pytest.mark.parametrize("name", ["main.py", "config.json"])
def test_folder_refuses_code_and_config(tmp_path, name):
    found = check_folder(write_skill(tmp_path / "s", **{name: "{}"}))
    assert has(found, name, "isn't allowed")


def test_folder_that_is_a_link(tmp_path):
    real = write_skill(tmp_path / "real")
    link = tmp_path / "s"
    try:
        import _winapi

        _winapi.CreateJunction(str(real), str(link))  # no admin rights needed
    except (ImportError, OSError):
        try:
            os.symlink(real, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("this system won't make a link")
    assert has(check_folder(link), "folder", "link")


def test_folder_refuses_a_subfolder(tmp_path):
    folder = write_skill(tmp_path / "s")
    (folder / "lib").mkdir()
    assert has(check_folder(folder), "lib")


def test_folder_refuses_a_link(tmp_path):
    folder = write_skill(tmp_path / "s")
    target = tmp_path / "elsewhere.json"
    target.write_text("{}", encoding="utf-8")
    (folder / "recipe.json").unlink()
    try:
        os.symlink(target, folder / "recipe.json")
    except (OSError, NotImplementedError):
        pytest.skip("this system won't make a symlink")
    assert has(check_folder(folder), "recipe.json", "link")


def test_folder_refuses_a_big_recipe(tmp_path):
    folder = write_skill(tmp_path / "s", **{"recipe.json": b" " * (recipe.MAX_RECIPE_BYTES + 1)})
    assert has(check_folder(folder), "recipe.json", str(recipe.MAX_RECIPE_BYTES // 1024))


def test_folder_needs_both_files(tmp_path):
    folder = tmp_path / "s"
    folder.mkdir()
    (folder / "skill.json").write_text("{}", encoding="utf-8")
    assert has(check_folder(folder), "recipe.json", "missing")


def test_folder_missing(tmp_path):
    assert check_folder(tmp_path / "nope")
