"""The recipe interpreter (recipe.run_recipe): paths and values, every filter, chained
fetches, injection, feeds, lists and pages, and every way a run fails. The fetches go to
a fake session; nothing here reaches the network."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta, timezone
from urllib.parse import quote

import pytest

from desk_buddy import recipe
from desk_buddy import skill_fetch as sf
from desk_buddy.recipe import (
    BAD_VALUE,
    NO_KEY,
    NOT_ALLOWED,
    TIMED_OUT,
    UNEXPECTED,
    RecipeResult,
    outline,
    parse_feed,
    run_recipe,
)
from desk_buddy.skill_fetch import Fetched, FetchFailed, FetchRefused
from desk_buddy.skills_store import Choice, KeySpec, Manifest, TextInput
from desk_buddy.tools.skills import check_pages, check_pages_value
from desk_buddy.tools.urls import GAP

API = "api.example.com"
FEEDS = "feeds.example.org"
OTHER = "news.example.net"
KEY = "sk-PLANTED-0123456789abcdef"
NOW = datetime(2026, 11, 27, 14, 5, tzinfo=UTC)  # a Friday
BOM, ZERO_WIDTH, LINE_SEP = chr(0xFEFF), chr(0x200B), chr(0x2028)


def manifest(**overrides) -> Manifest:
    fields = dict(
        name="Look-up",
        spoken_names=("look-up",),
        description="Looks things up.",
        choices=(Choice("units", ("celsius", "fahrenheit"), default="celsius"),),
        text=TextInput("What to look up."),
        pages=True,
        recipe=True,
        sites=(API, FEEDS, OTHER),
        keys=(KeySpec("API_KEY", "From example.com's account page.", API),),
    )
    fields.update(overrides)
    return Manifest(**fields)


def reply(body, ctype="application/json", status=200, *, url=f"https://{API}/", truncated=False):
    if not isinstance(body, (bytes, str)):
        body = json.dumps(body)
    if isinstance(body, str):
        body = body.encode("utf-8")
    return Fetched(status, ctype, body, truncated, url, url.split("/")[2], False)


class FakeSession:
    """Answers each address by the first route whose prefix it starts with (a Fetched,
    an exception to raise, or a callable); records every call; scrubs the planted key."""

    def __init__(self, routes, *, timer=None, step=0.0):
        self.routes = routes
        self.calls: list[tuple[str, dict]] = []
        self.timer = timer
        self.step = step

    def fetch(self, url, headers=None):
        self.calls.append((url, dict(headers or {})))
        if self.timer is not None:
            self.timer.now += self.step
        for prefix, answer in self.routes.items():
            if url.startswith(prefix):
                if isinstance(answer, Exception):
                    raise answer
                return answer(url) if callable(answer) else answer
        raise AssertionError(f"no route for {url}")

    def scrub(self, text):
        return text.replace(KEY, "{{API_KEY}}")


class FakeTimer:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def run(raw, routes, *, inputs=None, keys=None, m=None, session=None, **kw) -> RecipeResult:
    session = session or FakeSession(routes)
    return run_recipe(
        raw,
        m or manifest(),
        {"units": "celsius"} if inputs is None else inputs,
        {"API_KEY": KEY} if keys is None else keys,
        session,
        clock=kw.pop("clock", lambda: NOW),
        **kw,
    )


def one(say, data, **kw) -> RecipeResult:
    """A one-fetch recipe ("wx", from API) answering `data`."""
    raw = {"fetch": [{"name": "wx", "url": f"https://{API}/v1"}], "say": say}
    raw.update(kw.pop("extra", {}))
    routes = {f"https://{API}/": data if isinstance(data, Fetched) else reply(data)}
    return run(raw, routes, **kw)


def said(say, data, **kw) -> str:
    result = one(say, data, **kw)
    assert result.ok, result
    return result.text


# --- paths and values ---


DATA = {
    "current": {"temp": 21.0, "code": 3, "tiny": 1e-7, "big": 1.5e20, "rain": False},
    "hourly": [{"t": 18.5}, {"t": 19}],
    "name": "Leeds",
    "nothing": None,
    "flag": True,
    "neg": -0.0,
}


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("wx.name", "Leeds"),
        ("wx.current.temp", "21"),
        ("wx.current.code", "3"),
        ("wx.current.tiny", "0.0000001"),
        ("wx.current.big", "150000000000000000000"),
        ("wx.current.rain", "no"),
        ("wx.flag", "yes"),
        ("wx.neg", "0"),
        ("wx.hourly.0.t", "18.5"),
        ("wx.hourly.1.t", "19"),
        ("wx.hourly.2.t", "none"),  # past the end
        ("wx.hourly.x", "none"),  # not an index
        ("wx.current.missing", "none"),
        ("wx.nothing", "none"),  # null
        ("wx.current", "none"),  # an object
        ("wx.hourly", "none"),  # an array
        ("wx.name.deeper", "none"),
    ],
)
def test_paths_and_values(path, expected):
    assert said(f"[{{{path}|default:none}}]", DATA) == f"[{expected}]"


def test_input_value_and_now():
    raw = {
        "values": {"place": "Leeds", "lat": 53.80, "n": 2.0},
        "fetch": [{"name": "wx", "url": f"https://{API}/v1"}],
        "say": "{value.place} {value.lat} {value.n} {input.units} {input.text|default:-} "
        "{now.date} {now.time} {now.weekday}",
    }
    result = run(raw, {f"https://{API}/": reply({})})
    assert result.ok
    assert result.text == "Leeds 53.8 2 celsius - 2026-11-27 14:05 Friday"


def test_a_missing_placeholder_is_blank():
    assert said("It is {wx.current.temp} and {wx.nope}.", DATA) == "It is 21 and ."


def test_say_is_one_line():
    data = {"a": "line one\nline two" + LINE_SEP + "three", "b": "x" + ZERO_WIDTH + "y"}
    assert said("{wx.a}  {wx.b}", data) == "line one line two three xy"


# --- filters ---


@pytest.mark.parametrize(
    ("template", "data", "expected"),
    [
        ("{wx.v|round}", {"v": 21.46}, "21"),
        ("{wx.v|round:1}", {"v": 21.46}, "21.5"),
        ("{wx.v|round}", {"v": 2.5}, "3"),  # half away from zero
        ("{wx.v|round}", {"v": -2.5}, "-3"),
        ("{wx.v|round:2}", {"v": "21.456"}, "21.46"),  # a numeric string
        ("{wx.v|round:1}", {"v": " 7 "}, "7"),
        ("{wx.v|round|default:n/a}", {"v": "warm"}, "n/a"),  # text: its default
        ("{wx.v|round|default:n/a}", {"v": True}, "n/a"),
        ("{wx.v|round|default:n/a}", {"v": "1_000"}, "n/a"),
        ("{wx.v|round|default:n/a}", {"v": "nan"}, "n/a"),
        ("{wx.v|upper}", {"v": "Leeds"}, "LEEDS"),
        ("{wx.v|lower}", {"v": "LeEdS"}, "leeds"),
        ("{wx.v|first:3}", {"v": "abcdef"}, "abc"),
        ("{wx.v|first:3}", {"v": 12345}, "123"),
        ("{wx.v|map:sky}", {"v": 0}, "clear"),
        ("{wx.v|map:sky}", {"v": "61"}, "light rain"),
        ("{wx.v|map:sky}", {"v": 99}, "changeable"),  # the * entry
        ("{wx.v|map:plain|default:?}", {"v": 99}, "?"),  # no *: missing
        ("{wx.v|round|map:sky}", {"v": 60.7}, "light rain"),
        ("{wx.v|default:none}", {"v": ""}, "none"),
        ("{wx.v|default:none}", {"v": "x"}, "x"),
        ("{wx.v|upper|default:none}", {}, "none"),
    ],
)
def test_filters(template, data, expected):
    maps = {"sky": {"0": "clear", "61": "light rain", "*": "changeable"}, "plain": {"0": "a"}}
    assert said(f"[{template}]", data, extra={"maps": maps}) == f"[{expected}]"


def test_round_on_text_with_no_default_is_blank():
    assert said("[{wx.v|round}] {wx.w}", {"v": "warm", "w": "ok"}) == "[] ok"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-11-27T14:05:00Z", "Friday 27 November 2026 14:05 02 PM"),
        ("2026-11-27T16:05:00+02:00", "Friday 27 November 2026 14:05 02 PM"),  # to local
        ("2026-11-27T09:30", "Friday 27 November 2026 09:30 09 AM"),  # no zone: as is
        ("2026-11-27", "Friday 27 November 2026 00:00 12 AM"),
        ("Fri, 27 Nov 2026 14:05:00 +0000", "Friday 27 November 2026 14:05 02 PM"),  # RFC 822
        ("Fri, 27 Nov 2026 09:05:00 EST", "Friday 27 November 2026 14:05 02 PM"),
        (int(NOW.timestamp()), "Friday 27 November 2026 14:05 02 PM"),  # epoch seconds
        (NOW.timestamp() + 0.5, "Friday 27 November 2026 14:05 02 PM"),
        (str(int(NOW.timestamp())), "Friday 27 November 2026 14:05 02 PM"),
    ],
)
def test_date(value, expected):
    assert said("{wx.v|date:%A %d %B %Y %H:%M %I %p}", {"v": value}) == expected


def test_date_short_forms_and_local_zone():
    plus_one = timezone(timedelta(hours=1))
    text = said(
        "{wx.v|date:%a %b %d/%m/%y}",
        {"v": "2026-11-27T23:30:00Z"},
        clock=lambda: datetime(2026, 11, 27, 12, tzinfo=plus_one),
    )
    assert text == "Sat Nov 28/11/26"  # shown in the clock's zone


@pytest.mark.parametrize("value", ["soon", "", True, 1e300, "2026-13-45"])
def test_a_bad_date_takes_its_default(value):
    assert said("{wx.v|date:%Y|default:some day}", {"v": value}) == "some day"


# --- chained fetches ---


def test_chained_fetches():
    raw = {
        "fetch": [
            {"name": "geo", "url": f"https://{API}/geo?name={{input.text}}"},
            {
                "name": "wx",
                "url": f"https://{API}/wx?lat={{geo.results.0.lat}}&lon={{geo.results.0.lon}}",
            },
        ],
        "say": "{geo.results.0.name}: {wx.temp|round} degrees.",
    }
    routes = {
        f"https://{API}/geo": reply({"results": [{"name": "Leeds", "lat": 53.8, "lon": -1.55}]}),
        f"https://{API}/wx": reply({"temp": 7.6}),
    }
    session = FakeSession(routes)
    result = run(raw, routes, inputs={"units": "celsius", "text": "Leeds"}, session=session)
    assert result.ok and result.text == "Leeds: 8 degrees."
    assert [c[0] for c in session.calls] == [
        f"https://{API}/geo?name=Leeds",
        f"https://{API}/wx?lat=53.8&lon=-1.55",
    ]


# --- injection ---


def test_text_input_is_one_encoded_segment():
    text = "a/b?c#d@e%2Fx\n.."
    raw = {"fetch": [{"name": "s", "url": f"https://{API}/search/{{input.text}}?x=1"}], "say": "ok"}
    session = FakeSession({f"https://{API}/": reply({})})
    result = run(raw, None, inputs={"units": "celsius", "text": text}, session=session)
    assert result.ok
    url = session.calls[0][0]
    assert url == f"https://{API}/search/{quote(text, safe='')}?x=1"
    assert url.startswith(f"https://{API}/search/a%2Fb%3Fc%23d%40e%252Fx%0A..?x=1")


@pytest.mark.parametrize("value", [".", ".."])
def test_a_dot_value_in_an_address_fails(value):
    raw = {"fetch": [{"name": "s", "url": f"https://{API}/a/{{input.text}}/b"}], "say": "ok"}
    session = FakeSession({f"https://{API}/": reply({})})
    result = run(raw, None, inputs={"units": "celsius", "text": value}, session=session)
    assert not result.ok and result.reason == BAD_VALUE
    assert session.calls == []


def test_values_in_a_query_are_encoded_too():
    raw = {
        "fetch": [
            {"name": "a", "url": f"https://{API}/a"},
            {"name": "b", "url": f"https://{API}/b?q={{a.v}}"},
        ],
        "say": "ok",
    }
    routes = {f"https://{API}/a": reply({"v": "x&admin=1 #y"}), f"https://{API}/b": reply({})}
    session = FakeSession(routes)
    assert run(raw, routes, session=session).ok
    assert session.calls[1][0] == f"https://{API}/b?q=x%26admin%3D1%20%23y"


def test_fetched_placeholders_stay_literal():
    data = {"a": "{{API_KEY}}", "b": "{input.text}", "c": "{wx.a}"}
    text = said("{wx.a} {wx.b} {wx.c}", data, inputs={"units": "celsius", "text": "secret"})
    assert text == "{{API_KEY}} {input.text} {wx.a}"
    assert KEY not in text


def test_keys_are_filled_encoded_in_addresses_and_raw_in_headers():
    key = "k/y?&=1"
    raw = {
        "fetch": [
            {
                "name": "a",
                "url": f"https://{API}/v1?key={{{{API_KEY}}}}",
                "headers": {"Authorization": "Bearer {{API_KEY}}", "Accept": "{input.units}"},
            }
        ],
        "say": "ok",
    }
    session = FakeSession({f"https://{API}/": reply({})})
    assert run(raw, None, keys={"API_KEY": key}, session=session).ok
    url, headers = session.calls[0]
    assert url == f"https://{API}/v1?key={quote(key, safe='')}"
    assert headers == {"Authorization": f"Bearer {key}", "Accept": "celsius"}


def test_a_missing_key_fails():
    raw = {"fetch": [{"name": "a", "url": f"https://{API}/v1?key={{{{API_KEY}}}}"}], "say": "ok"}
    session = FakeSession({f"https://{API}/": reply({})})
    result = run(raw, None, keys={}, session=session)
    assert not result.ok and result.reason == NO_KEY and "API_KEY" in result.detail
    assert session.calls == []


@pytest.mark.parametrize(
    "text", ["a\nX-Evil: 1", "a\rb", "tab\there", "zero" + ZERO_WIDTH + "width", "é😀"]
)
def test_a_header_value_that_isnt_one_plain_line_fails(text):
    raw = {
        "fetch": [
            {"name": "a", "url": f"https://{API}/v1", "headers": {"X-Query": "{input.text}"}}
        ],
        "say": "ok",
    }
    session = FakeSession({f"https://{API}/": reply({})})
    result = run(raw, None, inputs={"units": "celsius", "text": text}, session=session)
    assert not result.ok and result.reason == BAD_VALUE
    assert "X-Query" in result.detail and session.calls == []


def test_a_key_echoed_by_the_site_never_escapes():
    data = {
        "echo": f"your key is {KEY}",
        "items": [{"t": f"k={KEY}", "u": f"https://{API}/?k={KEY}"}],
    }
    raw = {
        "fetch": [{"name": "wx", "url": f"https://{API}/v1?key={{{{API_KEY}}}}"}],
        "say": "{wx.echo}",
        "list": {"from": "wx.items", "first": 1, "say": "{item.t}", "page": "{item.u}"},
    }
    result = run(raw, {f"https://{API}/": reply(data)})
    assert result.ok
    assert KEY not in result.text and "{{API_KEY}}" in result.text
    assert KEY not in json.dumps(result.pages) and result.pages == []  # the page went
    # ... and when it fails: the detail and the outline are scrubbed too.
    failing = dict(raw, say="{wx.nope} {wx.nada} {wx.echo}")
    result = run(failing, {f"https://{API}/": reply(data)})
    assert not result.ok and result.outline
    assert KEY not in result.outline and KEY not in result.detail


def test_a_cut_never_leaves_part_of_a_key():
    long = "x" * 30 + KEY  # an outline cuts text at 40 characters, first:35 here
    data = {"a": long, "b": "ok"}
    text = said("{wx.a|first:35} {wx.b}", data)
    assert KEY[:5] not in text
    result = one("{wx.nope} {wx.nada} {wx.b}", data)
    assert not result.ok and KEY[:5] not in result.outline
    assert outline({"k": long}, scrub=lambda t: t.replace(KEY, "{{API_KEY}}")) == (
        'k: "' + "x" * 30 + '{{API_KEY}…"'
    )


# --- replies: JSON and feeds ---


RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/"><channel>
<title>World news</title>
<item><title>First &amp; foremost</title><link>https://feeds.example.org/1</link>
<pubDate>Fri, 27 Nov 2026 09:00:00 GMT</pubDate>
<description>&lt;p&gt;Some &lt;b&gt;bold&lt;/b&gt; text.&lt;/p&gt;</description></item>
<item><title>Second</title><link> https://feeds.example.org/2 </link>
<dc:date>2026-11-26T08:00:00Z</dc:date><description><![CDATA[<p>Two</p>]]></description></item>
<item><title>Third</title><link>https://feeds.example.org/3</link></item>
</channel></rss>"""

ATOM = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title type="text">Robots</title>
<entry><title>Alpha</title>
<link rel="self" href="https://feeds.example.org/self/a"/>
<link rel="alternate" href="https://feeds.example.org/a"/>
<published>2026-11-27T10:00:00Z</published><summary type="html">&lt;i&gt;A&lt;/i&gt; sum</summary>
</entry>
<entry><title>Beta</title><link rel="related" href="https://feeds.example.org/b"/>
<updated>2026-11-26T10:00:00Z</updated><content>Body</content></entry>
<entry><title>Gamma</title><link href="https://feeds.example.org/c"/></entry>
</feed>"""


def test_parse_rss():
    feed = parse_feed(RSS)
    assert feed["title"] == "World news"
    first, second, third = feed["items"]
    assert first == {
        "title": "First & foremost",
        "link": "https://feeds.example.org/1",
        "date": "Fri, 27 Nov 2026 09:00:00 GMT",
        "summary": "Some bold text.",
    }
    assert second["link"] == "https://feeds.example.org/2"
    assert second["date"] == "2026-11-26T08:00:00Z" and second["summary"] == "Two"
    assert third["date"] == "" and third["summary"] == ""


def test_parse_atom():
    feed = parse_feed(ATOM)
    assert feed["title"] == "Robots"
    alpha, beta, gamma = feed["items"]
    assert alpha["link"] == "https://feeds.example.org/a"  # rel=alternate
    assert alpha["summary"] == "A sum" and alpha["date"] == "2026-11-27T10:00:00Z"
    assert beta["link"] == "https://feeds.example.org/b"  # the first link
    assert beta["date"] == "2026-11-26T10:00:00Z" and beta["summary"] == "Body"
    assert gamma["link"] == "https://feeds.example.org/c"  # no rel: alternate


def test_feed_limits():
    items = "".join(
        f"<item><title>T{i}</title><description>{'word ' * 200}</description></item>"
        for i in range(80)
    )
    feed = parse_feed(f"<rss><channel><title>x</title>{items}</channel></rss>")
    assert len(feed["items"]) == recipe.MAX_FEED_ITEMS
    assert all(len(i["summary"]) <= recipe.MAX_SUMMARY for i in feed["items"])


@pytest.mark.parametrize(
    ("body", "ctype"),
    [
        ('{"v": "json"}', "application/json"),
        ('{"v": "json"}', "text/plain"),  # by its first character
        (BOM + '  \n{"v": "json"}', "text/html"),  # after a BOM and whitespace
        ('[{"v": "json"}]', "text/plain"),
    ],
)
def test_json_detection(body, ctype):
    path = "wx.0.v" if body.strip(BOM + " \n").startswith("[") else "wx.v"
    assert said(f"{{{path}}}", reply(body, ctype)) == "json"


@pytest.mark.parametrize("ctype", ["application/rss+xml", "text/xml", "text/html", ""])
def test_feed_detection(ctype):
    assert (
        said("{wx.title}: {wx.items.0.title}", reply(RSS, ctype)) == "World news: First & foremost"
    )
    assert said("{wx.items.0.link}", reply(ATOM, ctype)) == "https://feeds.example.org/a"


@pytest.mark.parametrize(
    "body",
    [
        '<!DOCTYPE rss [<!ENTITY a "aaaa">]><rss><channel><title>&a;</title></channel></rss>',
        "<rss><!doctype x><channel><title>x</title></channel></rss>",
        '<rss><channel><title>x</title></channel></rss><!entity y "z">',
    ],
)
def test_a_feed_with_a_doctype_or_entity_is_refused(body):
    result = one("{wx.title}", reply(body, "application/rss+xml"))
    assert not result.ok and result.reason == UNEXPECTED
    assert "DOCTYPE" in result.detail and API in result.detail


@pytest.mark.parametrize(
    ("body", "ctype", "words"),
    [
        ("hello there", "text/plain", "neither JSON nor a feed"),
        ("", "text/plain", "neither JSON nor a feed"),
        ("{not json", "application/json", "JSON"),
        ('{"v": NaN}', "application/json", "JSON"),
        ("<html><body>hi</body></html>", "text/html", "not an RSS or Atom feed"),
        ("<rss><channel>", "application/rss+xml", "couldn't be read"),
        ("[" * 100_000 + "]" * 100_000, "application/json", "JSON"),
    ],
)
def test_a_reply_that_is_neither_json_nor_a_feed(body, ctype, words):
    result = one("{wx.v}", reply(body, ctype))
    assert not result.ok and result.reason == UNEXPECTED and words in result.detail


def test_a_truncated_reply_says_so():
    result = one("{wx.v}", reply('{"v": "abc', truncated=True))
    assert not result.ok and "cut at 1 MB" in result.detail


@pytest.mark.parametrize(
    ("head", "ctype", "say"),
    [
        (RSS.split("</channel>")[0] + "<item><title>", "application/rss+xml", "{wx.title}"),
        ('{"v": "ok", "echo": "', "application/json", "{wx.v}"),
    ],
)
def test_a_reply_cut_inside_a_key_never_shows_part_of_it(head, ctype, say):
    # The 1 MB cut falls five characters into an echoed key, where no scrub can know
    # it: the reply doesn't parse, so none of it reaches the text, detail or outline.
    body = (head + "x" * (sf.MAX_BODY - len(head) - 5) + KEY).encode("utf-8")[: sf.MAX_BODY]
    assert body.endswith(KEY[:5].encode())
    result = one(say, reply(body, ctype, truncated=True))
    assert not result.ok and result.reason == UNEXPECTED and "cut at 1 MB" in result.detail
    for text in (result.text, result.detail, result.outline):
        assert KEY[:5] not in text


# --- list and pages ---


def feed_recipe(**list_spec) -> dict:
    spec = {"from": "news.items", "first": 2, "say": "{item.title}"}
    spec.update(list_spec)
    return {
        "fetch": [{"name": "news", "url": f"https://{FEEDS}/world.xml"}],
        "say": "Headlines from {news.title}:",
        "list": spec,
    }


FEED_ROUTES = {f"https://{FEEDS}/": reply(RSS, "application/rss+xml", url=f"https://{FEEDS}/")}


def test_list_with_first_and_join():
    result = run(feed_recipe(join="; "), FEED_ROUTES)
    assert result.ok and result.pages is None
    assert result.text == "Headlines from World news: First & foremost; Second"
    result = run(feed_recipe(first=10), FEED_ROUTES)
    assert result.text == "Headlines from World news: First & foremost. Second. Third"


def test_list_of_plain_values_and_skipped_blanks():
    data = {"words": ["one", "", None, "two", {"x": 1}, "three"]}
    raw = {
        "fetch": [{"name": "wx", "url": f"https://{API}/v1"}],
        "say": "Words:",
        "list": {"from": "wx.words", "first": 6, "say": "{item}", "join": ", "},
    }
    assert run(raw, {f"https://{API}/": reply(data)}).text == "Words: one, two, three"


def test_list_pages():
    result = run(feed_recipe(first=3, page="{item.link}"), FEED_ROUTES)
    assert result.ok
    assert result.pages == [
        {"title": "First & foremost", "url": "https://feeds.example.org/1"},
        {"title": "Second", "url": "https://feeds.example.org/2"},
        {"title": "Third", "url": "https://feeds.example.org/3"},
    ]


def test_pages_need_pages_in_the_manifest():
    result = run(feed_recipe(), FEED_ROUTES, m=manifest(pages=False))
    assert result.ok and result.pages is None
    result = run(feed_recipe(page="{item.link}"), FEED_ROUTES, m=manifest(pages=False))
    assert result.reason == NOT_ALLOWED


def page_data(links):
    return {"items": [{"t": f"Story {i}", "u": u} for i, u in enumerate(links, start=1)]}


def page_recipe(page="{item.u}", first=5):
    return {
        "fetch": [{"name": "wx", "url": f"https://{API}/v1"}],
        "say": "Stories:",
        "list": {"from": "wx.items", "first": first, "say": "{item.t}", "page": page},
    }


def test_a_reply_link_off_the_card_is_dropped_but_keeps_its_slot():
    links = [
        "https://feeds.example.org/1",
        "https://evil.example/2",  # off the card
        "https://news.example.net/3",
        "https://api.example.com.evil.example/4",  # off the card
        "https://feeds.example.org/5",
    ]
    result = run(page_recipe(), {f"https://{API}/": reply(page_data(links))})
    assert result.ok
    gap = {"title": "", "url": ""}
    assert result.pages == [
        {"title": "Story 1", "url": links[0]},
        gap,
        {"title": "Story 3", "url": links[2]},
        gap,
        {"title": "Story 5", "url": links[4]},
    ]
    # The shape the runner checks pages with, numbered the same way.
    text, raw_pages = check_pages_value({"text": result.text, "pages": result.pages})
    pages, dropped = check_pages(raw_pages)
    assert [p[2] for p in pages] == [links[0], "", links[2], "", links[4]]
    assert pages[1] == GAP and dropped == 2


def test_trailing_dropped_pages_are_left_off():
    links = ["https://feeds.example.org/1", "https://evil.example/2", "not a link"]
    result = run(page_recipe(), {f"https://{API}/": reply(page_data(links))})
    assert result.pages == [{"title": "Story 1", "url": links[0]}]


def test_a_page_template_off_the_card_is_dropped():
    links = ["https://feeds.example.org/1", "https://feeds.example.org/2"]
    raw = page_recipe(page="https://evil.example/go?to={item.u}")
    result = run(raw, {f"https://{API}/": reply(page_data(links))})
    assert result.ok and result.text == "Stories: Story 1. Story 2" and result.pages == []


def test_a_page_with_a_missing_path_is_a_gap():
    data = {"items": [{"t": "A"}, {"t": "B", "u": "https://feeds.example.org/b"}]}
    result = run(page_recipe(), {f"https://{API}/": reply(data)})
    assert result.pages == [{"title": "", "url": ""}, {"title": "B", "url": data["items"][1]["u"]}]


def test_list_from_that_isnt_a_list():
    raw = feed_recipe()
    raw["list"]["from"] = "news.title"
    result = run(raw, FEED_ROUTES)
    assert not result.ok and result.reason == UNEXPECTED
    assert "news.title" in result.detail and result.outline.startswith("news:")


# --- failures ---


def test_more_than_half_of_say_blank_fails_with_an_outline():
    result = one("It's {wx.cur.temp} and {wx.cur.code} in {wx.name}.", DATA)
    assert not result.ok and result.reason == UNEXPECTED
    assert "wx.cur.temp" in result.detail and "wx.cur.code" in result.detail
    assert result.outline.startswith("wx:\n")
    assert "current:" in result.outline and "temp: 21" in result.outline
    assert result.text == "" and result.pages is None


def test_half_blank_is_still_fine():
    assert said("{wx.nope} and {wx.name}", DATA) == "and Leeds"


def test_a_missing_path_in_an_address_fails():
    raw = {
        "fetch": [
            {"name": "geo", "url": f"https://{API}/geo"},
            {"name": "wx", "url": f"https://{API}/wx?lat={{geo.results.0.lat}}"},
        ],
        "say": "ok",
    }
    session = FakeSession({f"https://{API}/geo": reply({"results": []})})
    result = run(raw, None, session=session)
    assert not result.ok and result.reason == UNEXPECTED
    assert "fetch 2" in result.detail and "geo.results.0.lat" in result.detail
    assert result.outline == "geo:\nresults: []"
    assert len(session.calls) == 1


def test_a_default_fills_a_missing_path_in_an_address():
    raw = {
        "fetch": [{"name": "a", "url": f"https://{API}/a?q={{input.text|default:all}}"}],
        "say": "ok",
    }
    session = FakeSession({f"https://{API}/": reply({})})
    assert run(raw, None, session=session).ok
    assert session.calls[0][0] == f"https://{API}/a?q=all"


def test_the_deadline():
    timer = FakeTimer()
    raw = {
        "fetch": [
            {"name": "a", "url": f"https://{API}/a"},
            {"name": "b", "url": f"https://{API}/b"},
        ],
        "say": "ok",
    }
    session = FakeSession({f"https://{API}/": reply({})}, timer=timer, step=20)
    result = run(raw, None, session=session, timer=timer)
    assert not result.ok and result.reason == TIMED_OUT
    assert len(session.calls) == 2  # 20 s, then 40 s: past 30
    # The manifest's own timeout, if lower.
    timer = FakeTimer()
    session = FakeSession({f"https://{API}/": reply({})}, timer=timer, step=6)
    result = run(raw, None, session=session, timer=timer, m=manifest(timeout_seconds=5))
    assert result.reason == TIMED_OUT and "5 s" in result.detail
    assert len(session.calls) == 1


def test_a_slow_fetch_that_fails_past_the_deadline_is_timed_out():
    timer = FakeTimer()

    def slow(url):
        timer.now += 31
        raise FetchFailed("the site took too long", API)

    raw = {"fetch": [{"name": "a", "url": f"https://{API}/a"}], "say": "ok"}
    result = run(raw, None, session=FakeSession({f"https://{API}/": slow}), timer=timer)
    assert result.reason == TIMED_OUT


@pytest.mark.parametrize(
    "error",
    [FetchRefused("that site isn't on the card", off_card=True), FetchFailed("no answer", API)],
)
def test_a_refused_or_failed_fetch(error):
    result = one("{wx.v}", None, session=FakeSession({f"https://{API}/": error}))
    assert not result.ok and result.reason == f"failed (couldn't reach {API})"
    assert error.reason in result.detail


@pytest.mark.parametrize("status", [301, 401, 404, 500])
def test_an_error_status(status):
    result = one("{wx.v}", reply({"v": 1}, status=status))
    assert result.reason == f"failed (couldn't reach {API})"
    assert f"{API} -> {status}" in result.detail


def test_a_recipe_that_fails_the_check_isnt_run():
    raw = {"fetch": [{"name": "a", "url": "https://evil.example/"}], "say": "ok"}
    session = FakeSession({})
    result = run(raw, None, session=session)
    assert not result.ok and result.reason == NOT_ALLOWED and "evil.example" in result.detail
    assert session.calls == []


def test_a_session_without_scrub_works():
    class Plain:
        def fetch(self, url, headers=None):
            return reply({"v": "hi"})

    raw = {"fetch": [{"name": "a", "url": f"https://{API}/a"}], "say": "{a.v}"}
    assert run(raw, None, session=Plain()).text == "hi"


# --- the outline ---


def test_outline_shape():
    value = {
        "current": {"temp": 21.0, "name": "x" * 100, "ok": True, "none": None},
        "hourly": [{"t": 1}, {"t": 2}, {"t": 3}],
        "deep": {"a": {"b": {"c": 1}}},
        "empty": [],
    }
    text = outline(value)
    lines = text.splitlines()
    assert "current:" in lines and "  temp: 21" in lines
    assert f'  name: "{"x" * 40}…"' in lines
    assert "  ok: true" in lines and "  none: null" in lines
    assert "hourly: […3 items], the first:" in lines and "  t: 1" in lines
    assert "  a:" in lines and "    b: {…1 keys}" in lines  # three levels deep
    assert "empty: []" in lines
    assert outline([1, 2]) == "[…2 items], the first:\n  1"


def test_outline_limits():
    big = {f"key{i}": {"x": "y" * 100, "list": list(range(50))} for i in range(500)}
    text = outline(big)
    assert len(text) <= recipe.OUTLINE_CHARS and text.endswith("…")
    assert len(outline(big, max_chars=100)) <= 100
    assert "key0" in outline(big, depth=1) and "{…2 keys}" in outline(big, depth=1)
    assert len(outline("z" * 5000)) <= recipe.OUTLINE_SCALAR + 3
    long_key = {"k" * 100: 1}
    assert outline(long_key) == "k" * 40 + "…: 1"


# --- after review: a real FetchSession, never raising, surrogates, slow tags, pages ---


class RecordingFetcher(sf.Fetcher):
    """The real Fetcher's checks with no network: each request is recorded and answered
    with {"v": "ok"}."""

    def __init__(self):
        super().__init__()
        self.sent = []

    def _checked_ip(self, target, deadline):
        return "203.0.113.9"

    def _get(self, target, ip, headers, deadline):
        self.sent.append((target.url, dict(headers)))
        return 200, "application/json", None, b'{"v": "ok", "ph": "{{API_KEY}}"}', False


def real_session(fetcher, m=None):
    return sf.FetchSession(
        "test-skill", m or manifest(), {"API_KEY": KEY}, fetcher, deadline=time.monotonic() + 30
    )


def header_recipe(value):
    return {
        "fetch": [{"name": "a", "url": f"https://{API}/v1", "headers": {"X-Query": value}}],
        "say": "{a.v}",
    }


def test_input_text_cant_become_a_key_in_a_header():
    fetcher = RecordingFetcher()
    raw = header_recipe("{input.text}")
    inputs = {"units": "celsius", "text": "{{API_KEY}}"}
    result = run(raw, None, inputs=inputs, session=real_session(fetcher))
    assert not result.ok and result.reason == BAD_VALUE
    assert fetcher.sent == []


def test_a_fetched_value_cant_become_a_key_in_a_header():
    fetcher = RecordingFetcher()
    raw = {
        "fetch": [
            {"name": "a", "url": f"https://{API}/a"},
            {"name": "b", "url": f"https://{API}/b", "headers": {"X-Query": "{a.ph}"}},
        ],
        "say": "{a.v}",
    }
    # the key is scrubbed from the reply as "{{API_KEY}}" too: either way, refused
    result = run(raw, None, session=real_session(fetcher))
    assert not result.ok and result.reason == BAD_VALUE
    assert len(fetcher.sent) == 1 and all(KEY not in json.dumps(h) for _, h in fetcher.sent)


def test_two_values_cant_make_a_key_together():
    fetcher = RecordingFetcher()
    raw = header_recipe("{input.text}{input.units}")
    inputs = {"units": "API_KEY}}", "text": "{{"}
    result = run(raw, None, inputs=inputs, session=real_session(fetcher))
    assert result.reason == BAD_VALUE and fetcher.sent == []


def test_the_recipes_own_key_works_with_a_real_session():
    fetcher = RecordingFetcher()
    raw = header_recipe("Bearer {{API_KEY}}")
    raw["fetch"][0]["url"] = f"https://{API}/v1?k={{{{API_KEY}}}}&q={{input.text}}"
    inputs = {"units": "celsius", "text": "{{API_KEY}}"}  # encoded in the address: harmless
    result = run(raw, None, inputs=inputs, session=real_session(fetcher))
    assert result.ok and result.text == "ok"
    url, headers = fetcher.sent[0]
    assert headers["X-Query"] == f"Bearer {KEY}"
    assert url == f"https://{API}/v1?k={KEY}&q=%7B%7BAPI_KEY%7D%7D"


def test_a_huge_integer_doesnt_raise():
    big = int("9" * 400)
    assert said("{wx.v|round|default:big}", {"v": big}) == "big"
    assert said("{wx.v|date:%Y|default:never}", {"v": big}) == "never"
    assert said("{wx.v}", {"v": big}) == "9" * 400


def test_a_lone_surrogate_never_reaches_an_address():
    raw = {
        "fetch": [
            {"name": "a", "url": f"https://{API}/a"},
            {"name": "b", "url": f"https://{API}/b?q={{a.v}}"},
        ],
        "say": "ok",
    }
    routes = {f"https://{API}/a": reply('{"v": "x\\ud800y"}'), f"https://{API}/b": reply({})}
    session = FakeSession(routes)
    result = run(raw, routes, session=session)
    # Values lose lone surrogates as they're read, so the address never carries one ...
    assert result.ok and session.calls[1][0] == f"https://{API}/b?q=xy"
    # ... and encoding one anyway is refused, never raised.
    with pytest.raises(recipe._Stop) as info:
        recipe._encode("x\ud800y", "fetch 2 (b) url")
    assert info.value.reason == BAD_VALUE


def test_lone_surrogates_never_come_back():
    data = {
        "v": "a\ud800b",
        "items": [{"t": "T\udfffx", "u": "https://feeds.example.org/1"}],
    }
    raw = {
        "fetch": [{"name": "wx", "url": f"https://{API}/v1"}],
        "say": "{wx.v}",
        "list": {"from": "wx.items", "first": 1, "say": "{item.t}", "page": "{item.u}"},
    }
    body = json.dumps(data)  # \ud800 escapes, as a site would send them
    result = run(raw, {f"https://{API}/": reply(body)})
    assert result.ok and result.text == "ab Tx"
    assert result.pages == [{"title": "Tx", "url": "https://feeds.example.org/1"}]
    failing = dict(raw, say="{wx.a} {wx.b} {wx.v}")
    result = run(failing, {f"https://{API}/": reply(body)})
    assert not result.ok
    for text in (result.outline, result.detail):
        text.encode("utf-8")  # no lone surrogates left


@pytest.mark.parametrize(
    ("say", "expected"),
    [
        ("{wx.v|first:15}", "{{API_KEY}}"),  # whole: the cut comes after the scrub
        ("{wx.v|upper}", "{{API_KEY}}"),
        ("{wx.v|first:5}", "{{API"),
    ],
)
def test_a_surrogate_splitting_a_key_never_lets_it_past_the_scrub(say, expected):
    """A lone surrogate inside a key's value is dropped before the scrub looks for the
    key, so the two halves can't join up again after it (and then be cut or uppercased
    into a form the scrub no longer knows)."""
    split = KEY[:8] + "\\ud800" + KEY[8:]
    body = '{"v": "' + split + '"}'
    text = said(say, reply(body))
    assert text == expected
    assert KEY[:8] not in text and KEY.upper()[:8] not in text


def test_started_sets_when_the_deadline_counts_from():
    timer = FakeTimer()
    raw = {"fetch": [{"name": "a", "url": f"https://{API}/a"}], "say": "ok"}
    # Started 29 s ago: a fetch that takes 2 s ends past the 30 s.
    session = FakeSession({f"https://{API}/": reply({})}, timer=timer, step=2)
    result = run(raw, None, session=session, timer=timer, started=timer.now - 29)
    assert result.reason == TIMED_OUT
    # Without it, the run starts now and has its 30 s.
    timer = FakeTimer()
    session = FakeSession({f"https://{API}/": reply({})}, timer=timer, step=2)
    assert run(raw, None, session=session, timer=timer).ok
    assert recipe.run_limit(manifest()) == recipe.RUN_DEADLINE_S
    assert recipe.run_limit(manifest(timeout_seconds=5)) == 5


def test_load_recipe():
    assert recipe.load_recipe(b'\xef\xbb\xbf{"say": "hi"}') == {"say": "hi"}
    for data, words in (
        (b'{"say": "a", "say": "b"}', "twice"),
        (b'{"fetch": [{"name": "a", "name": "b"}]}', "twice"),
        (b"{nope", "valid JSON"),
        (b'{"v": NaN}', "valid JSON"),
        (b"\xff{}", "UTF-8"),
        (b" " * (recipe.MAX_RECIPE_BYTES + 1), "KB"),
        (b"[" * 10_000 + b"]" * 10_000, "nested"),
    ):
        with pytest.raises(recipe.RecipeError, match=words):
            recipe.load_recipe(data)


def test_nothing_raises_out_of_a_run():
    class Broken:
        def fetch(self, url, headers=None):
            raise RuntimeError(f"boom with {KEY}")

    raw = {"fetch": [{"name": "a", "url": f"https://{API}/a"}], "say": "ok"}
    result = run(raw, None, session=Broken())
    assert not result.ok and result.reason == UNEXPECTED
    assert "RuntimeError" in result.detail and KEY not in result.detail


def test_a_deeply_nested_recipe_is_refused_not_raised():
    deep: dict = {}
    node = deep
    for _ in range(5000):
        node["x"] = {}
        node = node["x"]
    raw = {"fetch": [{"name": "a", "url": f"https://{API}/a"}], "say": "ok", "maps": deep}
    problems = recipe.check_recipe(raw, manifest())
    assert problems
    assert run(raw, None, session=FakeSession({})).reason == NOT_ALLOWED


def test_a_pathological_title_is_quick():
    bad = "&lt;" * 200_000
    feed = (
        f"<rss><channel><title>{bad}</title><item><title>{bad}</title>"
        f"<description>{bad}</description><link>{bad}</link></item></channel></rss>"
    )
    start = time.perf_counter()
    parsed = parse_feed(feed)
    assert time.perf_counter() - start < 1.0
    assert len(parsed["items"][0]["summary"]) <= recipe.MAX_SUMMARY
    assert len(parsed["title"]) <= recipe.MAX_FEED_TEXT


def test_tags_are_stripped_linearly():
    assert recipe._TAG.sub(" ", "a <b> c < d <e>") == "a   c < d  "


def test_the_deadline_is_checked_after_parsing(monkeypatch):
    timer = FakeTimer()
    original = recipe.parse_feed

    def slow_feed(text):
        timer.now += 31  # parsing took past the deadline
        return original(text)

    monkeypatch.setattr(recipe, "parse_feed", slow_feed)
    raw = {"fetch": [{"name": "a", "url": f"https://{API}/a"}], "say": "ok"}
    session = FakeSession({f"https://{API}/": reply(RSS, "application/rss+xml")})
    assert run(raw, None, session=session, timer=timer).reason == TIMED_OUT


@pytest.mark.parametrize("flt", ["|first:40", "|upper", "|lower"])
def test_a_filter_cant_hide_a_key_from_the_page_drop(flt):
    link = f"https://feeds.example.org/?k={KEY}"
    data = {"items": [{"t": "Story", "u": link}, {"t": "Two", "u": "https://feeds.example.org/2"}]}
    result = run(page_recipe(page="{item.u" + flt + "}"), {f"https://{API}/": reply(data)})
    assert result.ok
    assert result.pages[0] == {"title": "", "url": ""}
    assert len(result.pages) == 2 and KEY[:8].lower() not in json.dumps(result.pages).lower()


def test_a_page_address_that_fails_check_url_is_a_gap():
    links = ["https://feeds.example.org/a b", "https://feeds.example.org/ok"]
    result = run(page_recipe(), {f"https://{API}/": reply(page_data(links))})
    assert result.pages == [{"title": "", "url": ""}, {"title": "Story 2", "url": links[1]}]


def test_rss_prefers_the_plain_link_to_atom_self():
    feed = (
        '<rss xmlns:atom="http://www.w3.org/2005/Atom"><channel><title>x</title><item>'
        '<title>A</title><atom:link rel="self" href="https://feeds.example.org/self"/>'
        "<link>https://feeds.example.org/1</link></item></channel></rss>"
    )
    assert parse_feed(feed)["items"][0]["link"] == "https://feeds.example.org/1"
