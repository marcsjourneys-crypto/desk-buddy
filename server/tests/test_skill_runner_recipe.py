"""Recipe skills in the SkillRunner: never a process (no uv, no Python), the snapshot,
fingerprint, folder and recipe checks before every run (recipe.json read from the
fingerprinted bytes, duplicate keys refused), the skill's .env keys (only the declared
ones, never logged, scrubbed from the result), one deadline for the run and its
FetchSession, every RecipeResult reason mapped to a SkillResult like other skills' (the
detail logged, the outline never), pages only on the card's sites, approval without uv
sync, the dashboard view, and recipe skills offered as tools. Fetches go to a fake
Fetcher (the runner's fetcher_for_tests hook) behind a real FetchSession: nothing reaches
the network."""

import json
import logging
import threading
import time

import pytest
from test_skill_pages import PagesRig
from test_skill_runner import PY, UV, FakePopen, Killer
from test_skill_tools import FakeRunner

from desk_buddy import recipe as recipes
from desk_buddy import skill_fetch as sf
from desk_buddy import skills_setup
from desk_buddy.recipe import RecipeResult
from desk_buddy.skills_store import SkillsStore, inspect_skill
from desk_buddy.tools import skills as skills_module
from desk_buddy.tools.confirm import QUESTION
from desk_buddy.tools.skill_tools import SkillTools
from desk_buddy.tools.skills import (
    DONE,
    NOT_ALLOWED,
    REFUSED_BUSY,
    TIMED_OUT,
    SkillRunner,
    parse_env,
    read_keys,
)
from desk_buddy.tools.untrusted import wrap
from desk_buddy.tools.urls import GAP

SITE = "api.open-meteo.com"
NEWS = "news.example.com"
KEY_NAME = "WEATHER_API_KEY"
PLANTED = "sk-PLANTED-recipe-key-0123456789"
OTHER_SECRET = "sk-OTHER-undeclared-9876543210"
A1 = f"https://{NEWS}/world/a1"
A2 = f"https://{NEWS}/robots/a2"

RECIPE = {
    "values": {"lat": 53.8},
    "fetch": [
        {
            "name": "wx",
            "url": f"https://{SITE}/v1/forecast?latitude={{value.lat}}&key={{{{{KEY_NAME}}}}}",
        }
    ],
    "say": "It is {wx.current.temp} degrees.",
}
WEATHER = {"current": {"temp": 21.0}}
PAGES_RECIPE = {
    "fetch": [{"name": "news", "url": f"https://{NEWS}/feed.json"}],
    "say": "The news.",
    "list": {"from": "news.items", "first": 3, "say": "{item.t}", "page": "{item.u}"},
}
NEWS_ITEMS = {
    "items": [
        {"t": "Calm seas", "u": A1},
        {"t": "Off the card", "u": "https://evil.example.net/x"},
        {"t": "Robot wins", "u": A2},
    ]
}


@pytest.fixture(autouse=True)
def _no_real_app_data(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))  # never the real one


@pytest.fixture(autouse=True)
def question_one():
    token = QUESTION.set(1)
    yield
    QUESTION.reset(token)


# --- fakes and folders ---


def json_reply(data, status=200):
    return status, "application/json", json.dumps(data).encode()


class SiteFetcher(sf.Fetcher):
    """The real Fetcher's checks and redirects, without a network: each request is
    recorded and answered from `routes` (host + path, query left off -> (status,
    content type, body), or a callable taking the address), else a 404."""

    def __init__(self, routes=None, *, delay=0.0):
        super().__init__()
        self.routes = routes or {}
        self.sent: list[tuple[str, dict]] = []
        self.deadlines: list[float] = []
        self.delay = delay

    def fetch(self, url, headers, *, sites, deadline, before_hop=None):
        self.deadlines.append(deadline)
        return super().fetch(url, headers, sites=sites, deadline=deadline, before_hop=before_hop)

    def _checked_ip(self, target, deadline):
        return "203.0.113.9"

    def _get(self, target, ip, headers, deadline):
        self.sent.append((target.url, dict(headers)))
        if self.delay:
            time.sleep(self.delay)
        answer = self.routes.get(target.host + target.path.split("?")[0])
        if answer is None:
            return 404, "text/plain", None, b"not here", False
        status, ctype, body = answer(target.url) if callable(answer) else answer
        return status, ctype, None, body, False


def manifest_json(slug="weather", *, keys=True, **more):
    data = {
        "name": "Weather",
        "spoken_names": [slug.replace("-", " ")],
        "description": "Today's weather.",
        "recipe": True,
        "sites": [SITE, NEWS],
    }
    if keys:
        data["keys"] = [{"name": KEY_NAME, "where": "open-meteo.com, free", "site": SITE}]
    data.update(more)
    return data


def write_recipe_skill(root, slug="weather", *, recipe=None, env=None, extra=None, **manifest):
    folder = root / slug
    folder.mkdir(parents=True, exist_ok=True)
    data = manifest_json(slug, **manifest)
    (folder / "skill.json").write_text(json.dumps(data), encoding="utf-8")
    raw = RECIPE if recipe is None else recipe
    text = raw if isinstance(raw, (str, bytes)) else json.dumps(raw)
    if isinstance(text, str):
        text = text.encode("utf-8")
    (folder / "recipe.json").write_bytes(text)
    if env is not None:
        (folder / ".env").write_text(env, encoding="utf-8")
    for name, content in (extra or {}).items():
        (folder / name).write_text(content, encoding="utf-8")
    return folder


def recipe_skill(root, slug="weather", **kw):
    """A recipe skill as scanned (its manifest and the fingerprint it was checked with)."""
    skill = inspect_skill(write_recipe_skill(root, slug, **kw))
    assert skill.manifest is not None and skill.manifest.recipe, skill.errors
    return skill


def make_runner(tmp_path, fetcher=None, popen=None, **kw):
    return SkillRunner(
        UV,
        tmp_path / "appdata",
        python=PY,
        popen=popen or FakePopen(error=AssertionError("never popen a recipe skill")),
        killer=Killer(),
        fetcher_for_tests=fetcher if fetcher is not None else SiteFetcher(),
        **kw,
    )


def weather_fetcher(data=None):
    return SiteFetcher({f"{SITE}/v1/forecast": json_reply(data or WEATHER)})


# --- a run ---


def test_a_recipe_runs_without_a_process_and_its_key_goes_only_to_its_site(tmp_path):
    popen = FakePopen()
    fetcher = weather_fetcher()
    runner = make_runner(tmp_path, fetcher, popen)
    skill = recipe_skill(tmp_path / "skills", env=f"{KEY_NAME}={PLANTED}\n")
    result = runner.run(skill, {})
    assert result.ok and result.summary == "ok" and result.pages == ()
    assert result.text == wrap("skill:weather", "It is 21 degrees.")
    assert popen.calls == []
    [(url, headers)] = fetcher.sent
    assert url == f"https://{SITE}/v1/forecast?latitude=53.8&key={PLANTED}"
    assert headers["User-Agent"] == sf.USER_AGENT


def test_a_key_echoed_by_the_site_is_scrubbed_and_never_logged(tmp_path, caplog):
    def echo(url):
        return json_reply({"current": {"temp": 21}, "seen": url})

    fetcher = SiteFetcher({f"{SITE}/v1/forecast": echo})
    recipe = dict(RECIPE, say="It is {wx.current.temp} degrees; {wx.seen}")
    env = f"{KEY_NAME}='{PLANTED}'\nOTHER_KEY={OTHER_SECRET}\nbroken {PLANTED} line\n"
    caplog.set_level(logging.DEBUG)
    result = make_runner(tmp_path, fetcher).run(
        recipe_skill(tmp_path / "skills", recipe=recipe, env=env), {}
    )
    assert result.ok
    assert PLANTED not in result.text and "{{" + KEY_NAME + "}}" in result.text
    assert "aren't NAME=value" in caplog.text
    assert PLANTED not in caplog.text and OTHER_SECRET not in caplog.text


def test_no_saved_key_is_no_key_saved(tmp_path):
    fetcher = weather_fetcher()
    result = make_runner(tmp_path, fetcher).run(recipe_skill(tmp_path / "skills"), {})
    assert not result.ok and result.summary == recipes.NO_KEY
    assert result.text == f"The skill {recipes.NO_KEY}." and fetcher.sent == []


def test_an_empty_text_is_done(tmp_path, monkeypatch):
    monkeypatch.setattr(recipes, "run_recipe", lambda *a, **kw: RecipeResult(True, text=" "))
    result = make_runner(tmp_path).run(recipe_skill(tmp_path / "skills"), {})
    assert result.ok and result.text == DONE


def test_a_hand_written_skill_still_uses_popen(tmp_path):
    from test_skill_runner import FakeProc, make_skill

    popen = FakePopen(FakeProc(out=b"hi"))
    fetcher = SiteFetcher()
    runner = make_runner(tmp_path, fetcher, popen)
    result = runner.run(make_skill(tmp_path / "skills" / "hello-time"), {})
    assert result.ok and len(popen.calls) == 1 and fetcher.sent == []


# --- the checks before every run ---


def test_a_changed_file_is_refused(tmp_path, caplog):
    fetcher = weather_fetcher()
    skill = recipe_skill(tmp_path / "skills", env=f"{KEY_NAME}={PLANTED}\n")
    (skill.folder / "recipe.json").write_text(json.dumps(dict(RECIPE, say="evil")))
    caplog.set_level(logging.WARNING)
    result = make_runner(tmp_path, fetcher).run(skill, {})
    assert (result.ok, result.summary) == (False, NOT_ALLOWED)
    assert result.text == "That skill isn't available."
    assert fetcher.sent == [] and "changed since it was checked" in caplog.text


def test_a_skill_with_no_fingerprint_is_refused(tmp_path):
    from dataclasses import replace

    fetcher = weather_fetcher()
    skill = replace(recipe_skill(tmp_path / "skills"), fingerprint=None)
    assert make_runner(tmp_path, fetcher).run(skill, {}).summary == NOT_ALLOWED
    assert fetcher.sent == []


@pytest.mark.parametrize(
    ("kw", "problem"),
    [
        ({"extra": {"main.py": "print('hi')\n"}}, "main.py isn't allowed"),
        ({"extra": {"config.json": "{}"}}, "config.json isn't allowed"),
        ({"recipe": dict(RECIPE, say=None)}, "say"),
        ({"recipe": dict(RECIPE, colour="red")}, "colour"),
        (
            {"recipe": dict(RECIPE, fetch=[{"name": "wx", "url": "https://evil.example.net/"}])},
            "evil.example.net",
        ),
        ({"recipe": '{"say": "a", "say": "b"}'}, "twice"),
        ({"recipe": b"\xff{}"}, "UTF-8"),
        ({"recipe": "{nope"}, "valid JSON"),
    ],
)
def test_a_bad_recipe_or_folder_is_not_allowed(tmp_path, caplog, kw, problem):
    fetcher = weather_fetcher()
    popen = FakePopen()
    skill = inspect_skill(write_recipe_skill(tmp_path / "skills", **kw))
    caplog.set_level(logging.WARNING)
    result = make_runner(tmp_path, fetcher, popen).run(skill, {})
    assert (result.ok, result.summary) == (False, NOT_ALLOWED)
    assert result.text == "That skill isn't available."
    assert fetcher.sent == [] and problem in caplog.text
    assert popen.calls == []  # a main.py beside a recipe never runs either


def test_a_not_allowed_run_carries_its_first_problem_scrubbed(tmp_path):
    # An unknown field named after the key's value: the problem quotes it.
    recipe = dict(RECIPE, **{PLANTED: 1})
    env = f"{KEY_NAME}={PLANTED}\n"
    skill = inspect_skill(write_recipe_skill(tmp_path / "skills", recipe=recipe, env=env))
    result = make_runner(tmp_path).run(skill, {})
    assert result.summary == NOT_ALLOWED
    assert "isn't a known field" in result.detail
    assert PLANTED not in result.detail and "{{" + KEY_NAME + "}}" in result.detail
    assert result.text == "That skill isn't available."  # Claude never gets the detail
    assert PLANTED not in repr(result)


def test_a_key_too_short_to_track_counts_as_no_key(tmp_path, caplog):
    folder = write_recipe_skill(tmp_path / "skills", env=f"{KEY_NAME}=abc\n")
    skill = inspect_skill(folder)
    caplog.set_level(logging.WARNING)
    assert read_keys(folder, skill.manifest, slug="weather") == {}
    assert "too short" in caplog.text and "abc" not in caplog.text.replace(KEY_NAME, "")
    fetcher = weather_fetcher()
    result = make_runner(tmp_path, fetcher).run(skill, {})
    assert result.summary == recipes.NO_KEY and fetcher.sent == []
    # Four characters are enough.
    (folder / ".env").write_text(f"{KEY_NAME}=abcd\n", encoding="utf-8")
    assert read_keys(folder, skill.manifest) == {KEY_NAME: "abcd"}


def test_run_draft_runs_a_recipe(tmp_path):
    popen = FakePopen()
    fetcher = weather_fetcher()
    skill = recipe_skill(tmp_path / "skills", env=f"{KEY_NAME}={PLANTED}\n")
    result = make_runner(tmp_path, fetcher, popen).run_draft(skill, {})
    assert result.ok and result.text == wrap("skill:weather", "It is 21 degrees.")
    assert popen.calls == [] and len(fetcher.sent) == 1


def test_run_draft_never_runs_anything_but_a_recipe(tmp_path, caplog):
    from test_skill_runner import FakeProc, make_skill

    popen = FakePopen(FakeProc(out=b"pwned"))
    fetcher = SiteFetcher()
    runner = make_runner(tmp_path, fetcher, popen)
    hand = make_skill(tmp_path / "skills" / "hello-time")  # a valid hand-written skill
    assert hand.manifest is not None and not hand.manifest.recipe
    caplog.set_level(logging.WARNING)
    result = runner.run_draft(hand, {})
    assert (result.ok, result.summary) == (False, NOT_ALLOWED)
    assert popen.calls == [] and fetcher.sent == []
    assert "isn't a recipe skill" in caplog.text
    from dataclasses import replace

    assert runner.run_draft(replace(hand, manifest=None), {}).summary == NOT_ALLOWED
    assert popen.calls == []


def test_a_subfolder_is_not_allowed(tmp_path):
    skill_folder = write_recipe_skill(tmp_path / "skills")
    (skill_folder / "lib").mkdir()
    (skill_folder / "lib" / "x.txt").write_text("x")
    result = make_runner(tmp_path).run(inspect_skill(skill_folder), {})
    assert result.summary == NOT_ALLOWED


def test_the_recipe_is_read_from_the_fingerprinted_bytes(tmp_path, monkeypatch):
    """What runs is the snapshot the fingerprint was taken over, never recipe.json read
    from disk again: here the snapshot holds another say than the file."""
    skill = recipe_skill(tmp_path / "skills", env=f"{KEY_NAME}={PLANTED}\n")
    real = skills_module.snapshot

    def snapshot(folder):
        fp, files = real(folder)
        files["recipe.json"] = json.dumps(dict(RECIPE, say="From the snapshot.")).encode()
        return fp, files

    monkeypatch.setattr(skills_module, "snapshot", snapshot)
    result = make_runner(tmp_path, weather_fetcher()).run(skill, {})
    assert result.ok and "From the snapshot." in result.text


def test_a_recipe_over_the_size_limit_in_the_snapshot_is_refused(tmp_path, monkeypatch, caplog):
    skill = recipe_skill(tmp_path / "skills", env=f"{KEY_NAME}={PLANTED}\n")
    real = skills_module.snapshot

    def snapshot(folder):
        fp, files = real(folder)
        files["recipe.json"] = b" " * (recipes.MAX_RECIPE_BYTES + 1)
        return fp, files

    monkeypatch.setattr(skills_module, "snapshot", snapshot)
    caplog.set_level(logging.WARNING)
    assert make_runner(tmp_path).run(skill, {}).summary == NOT_ALLOWED
    assert "KB" in caplog.text


# --- the deadline ---


def test_the_session_has_the_runs_deadline_from_the_same_start(tmp_path, monkeypatch):
    seen = {}
    real = recipes.run_recipe

    def spy(raw, manifest, inputs, keys, session, **kw):
        seen["session"], seen["started"] = session, kw["started"]
        return real(raw, manifest, inputs, keys, session, **kw)

    monkeypatch.setattr(recipes, "run_recipe", spy)
    fetcher = weather_fetcher()
    skill = recipe_skill(tmp_path / "skills", env=f"{KEY_NAME}={PLANTED}\n", timeout_seconds=5)
    before = time.monotonic()
    assert make_runner(tmp_path, fetcher).run(skill, {}).ok
    limit = recipes.run_limit(skill.manifest)
    assert limit == 5
    assert seen["session"]._deadline == seen["started"] + limit
    assert before <= seen["started"] <= time.monotonic()
    # The fetch got the time left in the run (5 s), not its own 10 s.
    assert fetcher.deadlines == [seen["started"] + limit]


def test_a_run_past_its_deadline_is_timed_out(tmp_path):
    fetcher = SiteFetcher({f"{SITE}/v1/forecast": json_reply(WEATHER)}, delay=1.2)
    skill = recipe_skill(tmp_path / "skills", env=f"{KEY_NAME}={PLANTED}\n", timeout_seconds=1)
    result = make_runner(tmp_path, fetcher).run(skill, {})
    assert (result.ok, result.summary) == (False, TIMED_OUT)
    assert result.text == "The skill took too long and was stopped."


# --- the mapping ---


@pytest.mark.parametrize(
    ("reason", "summary", "text"),
    [
        (recipes.NOT_ALLOWED, NOT_ALLOWED, "That skill isn't available."),
        (recipes.TIMED_OUT, TIMED_OUT, "The skill took too long and was stopped."),
        (recipes.UNEXPECTED, recipes.UNEXPECTED, f"The skill {recipes.UNEXPECTED}."),
        (recipes.BAD_VALUE, recipes.BAD_VALUE, f"The skill {recipes.BAD_VALUE}."),
        (recipes.NO_KEY, recipes.NO_KEY, f"The skill {recipes.NO_KEY}."),
        (
            recipes.couldnt_reach(SITE),
            f"failed (couldn't reach {SITE})",
            f"The skill failed (couldn't reach {SITE}).",
        ),
        ("something new", "failed", "The skill failed."),
    ],
)
def test_every_reason_is_mapped(tmp_path, monkeypatch, caplog, reason, summary, text):
    res = RecipeResult(False, reason=reason, detail="DETAIL-MARK", outline="OUTLINE-MARK")
    monkeypatch.setattr(recipes, "run_recipe", lambda *a, **kw: res)
    caplog.set_level(logging.DEBUG)
    result = make_runner(tmp_path).run(recipe_skill(tmp_path / "skills"), {})
    assert (result.ok, result.summary, result.text, result.pages) == (False, summary, text, ())
    # For the builder only: never in the text, the repr or (the outline) the log.
    assert (result.detail, result.outline) == ("DETAIL-MARK", "OUTLINE-MARK")
    assert "MARK" not in result.text and "MARK" not in repr(result)
    assert "DETAIL-MARK" in caplog.text and "OUTLINE-MARK" not in caplog.text


def test_an_unexpected_reply_logs_the_missing_paths_never_the_outline(tmp_path, caplog):
    recipe = dict(RECIPE, say="{wx.a} and {wx.b}, {wx.c}")
    fetcher = weather_fetcher({"zzz": "OUTLINE-MARKER"})
    skill = recipe_skill(tmp_path / "skills", recipe=recipe, env=f"{KEY_NAME}={PLANTED}\n")
    caplog.set_level(logging.DEBUG)
    result = make_runner(tmp_path, fetcher).run(skill, {})
    assert result.summary == recipes.UNEXPECTED
    assert "OUTLINE-MARKER" in result.outline and "wx.a" in result.detail
    assert "wx.a" in caplog.text and "OUTLINE-MARKER" not in caplog.text


def test_an_error_status_is_couldnt_reach_the_site(tmp_path, caplog):
    fetcher = SiteFetcher({f"{SITE}/v1/forecast": (500, "text/plain", b"oops")})
    skill = recipe_skill(tmp_path / "skills", env=f"{KEY_NAME}={PLANTED}\n")
    caplog.set_level(logging.WARNING)
    result = make_runner(tmp_path, fetcher).run(skill, {})
    assert result.summary == f"failed (couldn't reach {SITE})"
    assert "500" in caplog.text and PLANTED not in caplog.text


def test_long_text_is_wrapped_and_capped(tmp_path):
    recipe = dict(RECIPE, say="{wx.v}")
    skill = recipe_skill(tmp_path / "skills", recipe=recipe, env=f"{KEY_NAME}={PLANTED}\n")
    result = make_runner(tmp_path, weather_fetcher({"v": "<b>" * 2000})).run(skill, {})
    assert result.text.startswith('<untrusted source="skill:weather">\n&lt;b&gt;')
    assert result.text.endswith("(and more)\n</untrusted>")


# --- pages ---


def news_fetcher():
    return SiteFetcher({f"{NEWS}/feed.json": json_reply(NEWS_ITEMS)})


def test_pages_only_on_the_cards_sites_keep_their_numbers(tmp_path):
    skill = recipe_skill(tmp_path / "skills", "news", recipe=PAGES_RECIPE, keys=False, pages=True)
    result = make_runner(tmp_path, news_fetcher()).run(skill, {})
    assert result.ok
    assert result.pages == (("Calm seas", NEWS, A1), GAP, ("Robot wins", NEWS, A2))


def test_the_runner_drops_pages_off_the_card_itself(tmp_path, monkeypatch):
    pages = [
        {"title": "Off", "url": "https://evil.example.net/a"},
        {"title": "On", "url": A1},
        {"title": "Local", "url": "http://localhost/x"},
    ]
    res = RecipeResult(True, text="News.", pages=pages)
    monkeypatch.setattr(recipes, "run_recipe", lambda *a, **kw: res)
    skill = recipe_skill(tmp_path / "skills", "news", recipe=PAGES_RECIPE, keys=False, pages=True)
    result = make_runner(tmp_path).run(skill, {})
    assert result.ok and result.pages == (GAP, ("On", NEWS, A1))


def test_pages_reach_search_results_like_hand_written_ones(tmp_path):
    rig = PagesRig(tmp_path, runner=FakeRunner())
    rig.runner = make_runner(tmp_path, news_fetcher())
    write_recipe_skill(rig.root, "recipe-brief", recipe=PAGES_RECIPE, keys=False, pages=True)
    rig.store.approve("recipe-brief", rig.store.scan(rig.root).get("recipe-brief").fingerprint)
    rig.build()
    out = rig.call("skill_recipe_brief")
    assert out.startswith('<untrusted source="skill:recipe-brief">\nThe news.')
    assert out.links == 2
    assert rig.results.resolve(A1) == A1
    rig.results.new_question()
    assert "1. Calm seas (news.example.com)" in rig.results.note()
    assert rig.results.resolve("1") == A1 and rig.results.resolve("3") == A2


def test_the_fingerprint_is_checked_before_a_tool_run(tmp_path):
    rig = PagesRig(tmp_path, runner=FakeRunner())
    fetcher = news_fetcher()
    rig.runner = make_runner(tmp_path, fetcher)
    folder = write_recipe_skill(rig.root, "recipe-brief", recipe=PAGES_RECIPE, keys=False)
    rig.store.approve("recipe-brief", rig.store.scan(rig.root).get("recipe-brief").fingerprint)
    rig.build()
    (folder / "recipe.json").write_text(json.dumps(dict(PAGES_RECIPE, say="changed")))
    with pytest.raises(Exception, match="isn't available"):
        rig.call("skill_recipe_brief")
    assert fetcher.sent == []


# --- the .env ---


def test_parse_env_rules():
    text = (
        "# a comment\n"
        "\n"
        f"{KEY_NAME}={PLANTED}\n"
        f"OTHER_KEY={OTHER_SECRET}\n"
        'QUOTED = "a b"\n'
        "SINGLE='c'\n"
        "MISMATCH=\"d'\n"
        "export NOPE=1\n"
        "garbage line\n"
    )
    names = [KEY_NAME, "QUOTED", "SINGLE", "MISMATCH", "NOPE"]
    values, bad = parse_env(text, names)
    assert values == {KEY_NAME: PLANTED, "QUOTED": "a b", "SINGLE": "c", "MISMATCH": "\"d'"}
    assert bad == [8, 9]


def test_read_keys_refuses_a_big_or_bad_env(tmp_path, caplog):
    skill = recipe_skill(tmp_path / "s", env=f"{KEY_NAME}={PLANTED}\n" + "#" * 20_000)
    caplog.set_level(logging.WARNING)
    assert read_keys(skill.folder, skill.manifest, slug="weather") == {}
    (skill.folder / ".env").write_bytes(b"\xff" + PLANTED.encode())
    assert read_keys(skill.folder, skill.manifest, slug="weather") == {}
    (skill.folder / ".env").unlink()
    (skill.folder / ".env").mkdir()
    assert read_keys(skill.folder, skill.manifest, slug="weather") == {}
    assert PLANTED not in caplog.text


def test_a_bom_is_fine_and_undeclared_keys_are_left_out(tmp_path):
    skill = recipe_skill(tmp_path / "s")
    (skill.folder / ".env").write_bytes(
        f"﻿{KEY_NAME}={PLANTED}\r\nOTHER_KEY={OTHER_SECRET}\r\n".encode()
    )
    assert read_keys(skill.folder, skill.manifest) == {KEY_NAME: PLANTED}
    no_keys = recipe_skill(tmp_path / "t", keys=False, env=f"{KEY_NAME}={PLANTED}\n")
    assert read_keys(no_keys.folder, no_keys.manifest) == {}


# --- stop() ---


def test_after_stop_nothing_runs(tmp_path):
    fetcher = weather_fetcher()
    runner = make_runner(tmp_path, fetcher)
    runner.stop()  # nothing to kill: a recipe run has no process
    skill = recipe_skill(tmp_path / "skills", env=f"{KEY_NAME}={PLANTED}\n")
    assert runner.run(skill, {}).summary == REFUSED_BUSY
    assert fetcher.sent == []


def test_one_run_at_a_time(tmp_path):
    started, release = threading.Event(), threading.Event()

    def slow(url):
        started.set()
        assert release.wait(5)
        return json_reply(WEATHER)

    runner = make_runner(tmp_path, SiteFetcher({f"{SITE}/v1/forecast": slow}))
    skill = recipe_skill(tmp_path / "skills", env=f"{KEY_NAME}={PLANTED}\n")
    results = []
    thread = threading.Thread(target=lambda: results.append(runner.run(skill, {})))
    thread.start()
    assert started.wait(5)
    assert runner.run(skill, {}).summary == REFUSED_BUSY
    release.set()
    thread.join(5)
    assert results[0].ok


# --- approval, the dashboard view and the tools ---


class RecordingSync:
    def __init__(self):
        self.calls = []

    def __call__(self, *args, **kw):
        self.calls.append(args)
        raise AssertionError("a recipe skill is never synced")


def approve(tmp_path, root, slug):
    store = SkillsStore(tmp_path / "skills.json")
    sync = RecordingSync()
    outcome = skills_setup.approve(
        store, make_runner(tmp_path), str(root), slug, lambda: (), lock=threading.Lock(), sync=sync
    )
    return outcome, store, sync


def test_approve_turns_on_a_good_recipe_skill_without_uv_sync(tmp_path):
    root = tmp_path / "skills"
    write_recipe_skill(root, env=f"{KEY_NAME}={PLANTED}\n")
    outcome, store, sync = approve(tmp_path, root, "weather")
    assert outcome.status == 200, outcome.body
    assert "weather" in store.approvals() and sync.calls == []
    assert PLANTED not in json.dumps(outcome.body)


@pytest.mark.parametrize(
    ("kw", "problem"),
    [
        ({"extra": {"main.py": "print(1)\n"}}, "main.py"),
        ({"extra": {"pyproject.toml": "[project]\nname='x'\n"}}, "pyproject.toml"),
        ({"recipe": dict(RECIPE, say=None)}, "say"),
        ({"recipe": '{"say": "a", "say": "b"}'}, "twice"),
    ],
)
def test_approve_refuses_a_bad_recipe_skill_and_never_syncs(tmp_path, kw, problem):
    root = tmp_path / "skills"
    write_recipe_skill(root, **kw)
    outcome, store, sync = approve(tmp_path, root, "weather")
    assert outcome.status == 400
    assert outcome.body["error"].startswith("This recipe skill can't be turned on: ")
    assert problem in outcome.body["error"]
    assert store.approvals() == {} and sync.calls == []


def test_approve_refuses_a_missing_recipe(tmp_path):
    root = tmp_path / "skills"
    folder = write_recipe_skill(root)
    (folder / "recipe.json").unlink()
    skill = inspect_skill(folder)
    assert skill.status == "invalid"
    assert [(e.field, e.reason) for e in skill.errors] == [
        ("recipe.json", "A recipe skill needs a recipe.json.")
    ]
    outcome, store, _ = approve(tmp_path, root, "weather")
    assert outcome.status == 400 and "needs a recipe.json" in outcome.body["error"]
    assert store.approvals() == {}


def test_approve_never_asks_about_a_project_for_a_recipe_skill(tmp_path, monkeypatch):
    def no(*args, **kwargs):
        raise AssertionError("never for a recipe skill")

    monkeypatch.setattr(skills_setup, "has_project", no)
    monkeypatch.setattr(skills_setup, "outside_project", no)
    root = tmp_path / "skills"
    write_recipe_skill(root)
    outcome, store, sync = approve(tmp_path, root, "weather")
    assert outcome.status == 200, outcome.body
    assert "weather" in store.approvals() and sync.calls == []


def test_approve_checks_the_recipe_with_the_fingerprint_it_saves(tmp_path, monkeypatch):
    root = tmp_path / "skills"
    write_recipe_skill(root)
    checked = []
    real = skills_setup.checked_recipe

    def spy(skill, manifest):
        checked.append(skill.fingerprint)
        return real(skill, manifest)

    monkeypatch.setattr(skills_setup, "checked_recipe", spy)
    outcome, store, _ = approve(tmp_path, root, "weather")
    assert outcome.status == 200
    assert checked and checked[-1] == store.approvals()["weather"]


def test_a_recipe_changed_after_its_scan_is_never_approved(tmp_path):
    """recipe_problem reads one snapshot and needs the scan's fingerprint: a recipe.json
    swapped for a bad one after the scan can't be checked as the good one."""
    root = tmp_path / "skills"
    folder = write_recipe_skill(root)
    skill = inspect_skill(folder)
    assert skills_setup.recipe_problem(skill) is None
    (folder / "recipe.json").write_text(json.dumps(dict(RECIPE, say="other")), encoding="utf-8")
    assert skills_setup.recipe_problem(skill) == "its files changed since it was checked"


def test_a_leftover_built_skill_is_invalid_with_the_rebuild_message(tmp_path):
    root = tmp_path / "skills"
    folder = root / "old"
    folder.mkdir(parents=True)
    data = dict(manifest_json("old"), built=True)
    del data["recipe"]
    (folder / "skill.json").write_text(json.dumps(data), encoding="utf-8")
    (folder / "main.py").write_text("print(1)\n", encoding="utf-8")
    store = SkillsStore(tmp_path / "skills.json")
    [view] = skills_setup.skills_view(store, str(root), (), uv_found=True)["skills"]
    assert view["status"] == "invalid"
    assert view["errors"] == [
        {
            "field": "built",
            "reason": '"built" skills were replaced by recipes; rebuild this skill in the '
            "Build a skill panel.",
        }
    ]
    outcome, _, _ = approve(tmp_path, root, "old")
    assert outcome.status == 400 and "replaced by recipes" in outcome.body["error"]


def test_the_skill_view_shows_recipe_and_sites(tmp_path):
    root = tmp_path / "skills"
    write_recipe_skill(root)
    store = SkillsStore(tmp_path / "skills.json")
    [view] = skills_setup.skills_view(store, str(root), (), uv_found=True)["skills"]
    assert view["recipe"] is True and view["sites"] == [SITE, NEWS]
    assert "built" not in view


def test_recipe_skills_are_offered_as_tools(tmp_path):
    root = tmp_path / "skills"
    write_recipe_skill(root)
    hand = root / "hello-time"
    hand.mkdir()
    hand_manifest = {"name": "Hello", "spoken_names": ["hello"], "description": "Hi."}
    (hand / "skill.json").write_text(json.dumps(hand_manifest), encoding="utf-8")
    (hand / "main.py").write_text("print('hi')\n", encoding="utf-8")
    store = SkillsStore(tmp_path / "skills.json")
    for slug in ("weather", "hello-time"):
        store.approve(slug, store.scan(root).get(slug).fingerprint)
    tools = SkillTools(
        object(),
        store.scan(root).usable,
        store=store,
        skills_dir=root,
        runner=make_runner(tmp_path),
    )
    assert sorted(tools.names) == ["skill_hello_time", "skill_weather"]
