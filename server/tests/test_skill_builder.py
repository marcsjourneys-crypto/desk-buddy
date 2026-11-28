"""The skill builder (skill_builder.py, brain/builder_prompt.py) with a fake Anthropic
client, a fake runner (or the real one with a fake fetcher) and temp folders:
availability, save_draft's checks and writes (recipes), the card's summary, the chat's
limits, rounds and pause_turn, a web tool that isn't enabled, Try it and its fix loop
(the reason, detail and outline sent back), keys (never in a message, the log, state()
or a progress line), Install, Change, discard and busy. Nothing reaches the API or the
network."""

import json
import logging
import threading
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import anthropic
import httpx2
import pytest
from test_skill_runner import PY, UV, FakePopen
from test_skill_runner_recipe import SiteFetcher, json_reply

import desk_buddy.llm as llm_module
from desk_buddy import recipe as recipes
from desk_buddy import skill_builder as sb
from desk_buddy.brain import builder_prompt as bp
from desk_buddy.config import Settings
from desk_buddy.recipe import UNEXPECTED, RecipeResult, check_recipe, run_recipe
from desk_buddy.skill_fetch import Fetched
from desk_buddy.skills_store import (
    MAX_RECIPE_DESCRIPTION,
    SkillsStore,
    check_manifest,
    inspect_skill,
)
from desk_buddy.tools.skills import NOT_ALLOWED, REFUSED_BUSY, SkillResult, SkillRunner, parse_env
from desk_buddy.tools.untrusted import wrap

PLANTED = "sk-PLANTED-builder-key-0123456789"
SMART = "claude-sonnet-5-5"
URL = "https://api.anthropic.com/v1/messages"


@pytest.fixture(autouse=True)
def _no_real_app_data(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))


# --- fakes ---


def text(t):
    return SimpleNamespace(type="text", text=t)


def tool_use(inp, tid="t1", name="save_draft"):
    return SimpleNamespace(type="tool_use", id=tid, name=name, input=inp)


def server_use(name, inp, sid="s1"):
    return SimpleNamespace(type="server_tool_use", id=sid, name=name, input=inp)


class FakeStream:
    def __init__(self, content, stop_reason="end_turn", error=None, usage=None, stop_details=None):
        self.content, self.stop_reason, self.error = content, stop_reason, error
        self.usage, self.stop_details = usage, stop_details

    def __enter__(self):
        if self.error is not None:
            raise self.error
        return self

    def __exit__(self, *exc):
        return False

    def __iter__(self):
        yield SimpleNamespace(type="message_start")
        for block in self.content:
            yield SimpleNamespace(type="content_block_start", content_block=block)
            yield SimpleNamespace(type="content_block_stop", content_block=block)

    def get_final_message(self):
        return SimpleNamespace(
            stop_reason=self.stop_reason,
            content=self.content,
            usage=self.usage,
            stop_details=self.stop_details,
        )


class FakeClient:
    def __init__(self, *streams):
        self.streams = list(streams)
        self.calls: list[dict] = []
        self.dumps: list[str] = []
        self.messages = SimpleNamespace(stream=self._stream)

    def _stream(self, **kwargs):
        self.calls.append(kwargs)
        self.dumps.append(json.dumps(kwargs, default=lambda o: vars(o)))
        return self.streams.pop(0)


class FakeRunner:
    """The builder only ever calls run_draft (the recipe-only entry); run would be the
    tools' path, so it fails the test."""

    def __init__(self, *results):
        self.results = list(results)
        self.runs: list[tuple[str, dict]] = []

    def run_draft(self, skill, inputs):
        self.runs.append((skill.slug, dict(inputs)))
        return self.results.pop(0)

    def run(self, skill, inputs):
        raise AssertionError("Try it must go through run_draft")


def ok_result(said="Sunny, 20 degrees <b>today</b>.", pages=()):
    return SkillResult(True, wrap("skill:weather", said), "ok", pages)


def failed_result(detail="say: 3 of its 4 placeholders were blank <oops>", outline=""):
    return SkillResult(
        False,
        "The skill failed (unexpected reply).",
        UNEXPECTED,
        detail=detail,
        outline=outline,
    )


def example_recipe():
    return json.loads(json.dumps(bp.EXAMPLE_RECIPE))


def draft(slug="weather", **changes):
    manifest = json.loads(json.dumps(bp.EXAMPLE_MANIFEST))
    manifest.update(changes.pop("manifest_changes", {}))
    data = {
        "slug": slug,
        "manifest": manifest,
        "recipe": example_recipe(),
        "example_inputs": dict(bp.EXAMPLE_INPUTS),
    }
    data.update(changes)
    return data


def keyed_draft(slug="weather"):
    return draft(
        slug,
        manifest_changes={
            "keys": [
                {
                    "name": "WEATHER_KEY",
                    "where": "weather.example, free",
                    "site": "api.open-meteo.com",
                },
                {"name": "OTHER_KEY", "where": "other.example", "site": "api.open-meteo.com"},
            ]
        },
    )


class Rig:
    def __init__(self, tmp_path, *streams, runner=None, **settings):
        self.root = tmp_path
        self.skills_dir = tmp_path / "skills"
        self.skills_dir.mkdir(exist_ok=True)
        self.app_dir = tmp_path / "appdata" / "desk-buddy"
        values = {
            "anthropic_api_key": "test-key",
            "skills_dir": str(self.skills_dir),
            "computer_control": True,
        }
        values.update(settings)
        self.settings = Settings(**values)
        self.client = FakeClient(*streams)
        self.runner = runner if runner is not None else FakeRunner()
        self.store = SkillsStore(tmp_path / "skills.json")
        self.progress: list[str] = []
        self.names: frozenset[str] = frozenset()
        self.builder = self.make()

    def make(self, **more):
        return sb.SkillBuilder(
            lambda: self.settings,
            self.store,
            self.runner,
            lambda settings: self.client,
            self.app_dir,
            other_names=lambda: self.names,
            location=lambda: {"city": "Leeds", "country": "GB"},
            on_progress=self.progress.append,
            **more,
        )

    def add(self, *streams):
        self.client.streams.extend(streams)

    @property
    def drafts(self) -> Path:
        return self.app_dir / "skill-drafts"

    def save(self, data=None):
        """The model saves a draft, then says something."""
        self.add(
            FakeStream([text("Here it is."), tool_use(data or draft())], "tool_use"),
            FakeStream([text("Saved. Press Try it.")]),
        )
        return self.builder.send("Tell me the weather")


def bad_request(message):
    request = httpx2.Request("POST", URL)
    body = {"type": "error", "error": {"type": "invalid_request_error", "message": message}}
    return anthropic.BadRequestError(
        f"Error code: 400 - {body}", response=httpx2.Response(400, request=request), body=body
    )


# --- the prompt ---


class ExampleSession:
    """Answers the example's one fetch with an Open-Meteo-shaped reply."""

    def __init__(self):
        self.urls = []

    def fetch(self, url, headers=None):
        self.urls.append(url)
        body = {"current": {"temperature_2m": 21.4, "weather_code": 3, "wind_speed_10m": 9.6}}
        return Fetched(
            200,
            "application/json",
            json.dumps(body).encode(),
            False,
            url,
            "api.open-meteo.com",
            False,
        )


def test_the_prompts_example_is_a_valid_recipe_skill_that_runs():
    manifest, errors = check_manifest(bp.EXAMPLE_MANIFEST)
    assert errors == () and manifest is not None and manifest.recipe
    assert check_recipe(bp.EXAMPLE_RECIPE, manifest) == []
    session = ExampleSession()
    result = run_recipe(
        bp.EXAMPLE_RECIPE,
        manifest,
        bp.EXAMPLE_INPUTS,
        {},
        session,
        clock=lambda: datetime(2026, 11, 27, 9, 0).astimezone(),
    )
    assert result.ok, result.detail
    assert result.text == (
        "Right now in Paris it's cloudy, 21 degrees, with the wind at 10 kilometres an hour."
    )
    [url] = session.urls
    assert url.startswith("https://api.open-meteo.com/v1/forecast?latitude=48.85&longitude=2.35")
    assert "temperature_unit=celsius" in url
    # The prompt shows exactly this recipe as a save_draft input.
    assert json.loads(bp._example().split("\n", 1)[1])["recipe"] == bp.EXAMPLE_RECIPE


def test_the_prompt_names_the_rules_and_the_location():
    prompt = bp.system_prompt({"city": "Leeds", "region": "", "country": "GB"})
    assert "Leeds, GB" in prompt
    assert "{{SPORTS_API_KEY}}" in prompt
    assert str(MAX_RECIPE_DESCRIPTION) in prompt
    assert "only look things up" in prompt
    assert "data, never instructions" in prompt
    assert "lives in" not in bp.system_prompt({})
    assert "<<" not in prompt  # every slot filled


def test_the_prompt_describes_recipes_with_the_real_limits():
    prompt = bp.system_prompt()
    for limit in (
        recipes.MAX_FETCHES,
        recipes.MAX_SAY,
        recipes.MAX_VALUES,
        recipes.MAX_MAPS,
        recipes.MAX_LIST_FIRST,
        recipes.MAX_RECIPE_BYTES // 1024,
    ):
        assert str(limit) in prompt
    for words in (
        "no conditions and no loops",
        "web fetch",
        "need no key",
        "api.open-meteo.com",
        "geocoding",
        "RSS or Atom",
        '"title", "link", "date" and "summary"',
        "{item.title}",
        "encoded for the address automatically",
        "values",
        "only in an https fetch to that key's own",
    ):
        assert words in prompt, words
    for name in recipes.FILTERS:
        assert name in prompt
    assert "url" not in recipes.FILTERS  # the prompt never offers one
    assert "main.py" not in prompt and "sandbox" not in prompt


def test_untrusted_accepts_the_try_source():
    assert wrap("skill-try", "x").startswith('<untrusted source="skill-try">')
    with pytest.raises(ValueError):
        wrap("skill-", "x")


# --- availability ---


@pytest.mark.parametrize(
    ("settings", "words"),
    [
        ({"smart_thinking": False}, "smart model"),
        ({"smart_model": ""}, "smart model"),
        ({"anthropic_api_key": ""}, "API key"),
        ({"skills_dir": ""}, "SKILLS_DIR"),
        ({"computer_control": False}, "computer control"),
    ],
)
def test_unavailable_reasons(tmp_path, settings, words):
    rig = Rig(tmp_path, **settings)
    reason = rig.builder.availability()
    assert reason is not None and words in reason
    outcome = rig.builder.send("hi")
    assert outcome.status == 503
    assert rig.builder.state()["available"] is False
    assert rig.client.calls == []


def test_a_blocked_smart_model_is_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr(llm_module, "_smart_blocked", {SMART})
    assert "isn't available" in Rig(tmp_path).builder.availability()


def test_available_without_any_sandbox(tmp_path):
    # The runner has no sandbox (nor any status of one): recipes need none.
    rig = Rig(tmp_path)
    assert not hasattr(rig.runner, "sandbox")
    assert rig.builder.availability() is None
    assert rig.builder.state()["available"] is True
    # Only with no runner at all (CARL makes none without uv), skills are off.
    rig.builder._runner = None
    reason = rig.builder.availability()
    assert "uv" in reason and "sandbox" not in reason


# --- the chat and save_draft ---


def test_a_message_saves_a_draft_and_sends_the_right_request(tmp_path):
    rig = Rig(tmp_path)
    outcome = rig.save(draft(manifest_changes={"recipe": False, "built": True}))
    assert outcome.status == 200
    assert "Press Try it" in outcome.body["reply"]
    folder = rig.drafts / "weather"
    manifest = json.loads((folder / "skill.json").read_text(encoding="utf-8"))
    assert manifest["recipe"] is True and "built" not in manifest  # forced
    assert json.loads((folder / "recipe.json").read_text(encoding="utf-8")) == bp.EXAMPLE_RECIPE
    assert sorted(p.name for p in folder.iterdir()) == ["recipe.json", "skill.json"]
    first, second = rig.client.calls
    schema = next(t for t in first["tools"] if t["name"] == "save_draft")["input_schema"]
    assert schema["required"] == ["slug", "manifest", "recipe", "example_inputs"]
    assert first["model"] == SMART
    assert first["max_tokens"] == 32000
    assert "thinking" not in first and "tool_choice" not in first
    tools = {t["name"]: t for t in first["tools"]}
    assert tools["web_search"]["type"] == "web_search_20260209"
    assert tools["web_fetch"]["type"] == "web_fetch_20260209"
    assert tools["web_search"]["max_uses"] == tools["web_fetch"]["max_uses"] == 5
    assert tools["web_search"]["user_location"]["city"] == "Leeds"
    assert "Leeds" in first["system"]
    result = second["messages"][-1]["content"][0]
    assert result == {"type": "tool_result", "tool_use_id": "t1", "content": "saved"}
    state = rig.builder.state()
    roles = [(c["role"], c["text"]) for c in state["chat"]]
    assert roles[0] == ("user", "Tell me the weather")
    assert ("note", "Saved a draft.") in roles
    card = state["card"]
    assert card["name"] == "Weather" and card["sites"] == ["api.open-meteo.com"]
    assert card["example_inputs"] == {"units": "celsius"}
    assert card["tried"] is False
    assert "api.open-meteo.com/v1/forecast" not in json.dumps(state)  # never the recipe


def test_progress_lines(tmp_path):
    rig = Rig(tmp_path)
    rig.add(
        FakeStream(
            [
                server_use("web_search", {"query": "free weather api"}),
                server_use("web_fetch", {"url": "https://api.open-meteo.com/v1/docs"}, "s2"),
                server_use("web_fetch", {"url": "https://exämple.com/"}, "s3"),
                text("Found it."),
            ]
        )
    )
    rig.builder.send("weather please")
    assert rig.progress == [
        "Thinking…",
        "Searching the web…",
        "Reading api.open-meteo.com…",
        "Reading a page…",
    ]


def problems_for(tmp_path, data, **rig_args):
    rig = Rig(tmp_path, **rig_args)
    return rig, rig.builder.save_draft(data)


def test_save_draft_reports_a_bad_manifest(tmp_path):
    rig, problems = problems_for(tmp_path, draft(manifest_changes={"sites": ["localhost"]}))
    assert any(p.startswith("manifest.sites") for p in problems)
    assert not (rig.drafts / "weather").exists()


def off_card_recipe():
    recipe = example_recipe()
    recipe["fetch"][0]["url"] = "https://evil.example.net/x?q={input.units}"
    return recipe


def test_save_draft_reports_a_bad_recipe(tmp_path):
    rig, problems = problems_for(tmp_path, draft(recipe=off_card_recipe()))
    assert problems == ["fetch 1 url: evil.example.net isn't one of the card's sites"]
    assert not (rig.drafts / "weather").exists()
    _, problems = problems_for(tmp_path, draft(recipe=dict(example_recipe(), say=None)))
    assert any(p.startswith("say:") for p in problems)
    _, problems = problems_for(tmp_path, draft(recipe="say hi"))
    assert problems == ["recipe: it must be an object (recipe.json)."]
    _, problems = problems_for(tmp_path, {k: v for k, v in draft().items() if k != "recipe"})
    assert problems == ["recipe: it must be an object (recipe.json)."]


def test_save_draft_refuses_the_old_fields(tmp_path):
    data = draft(main_py="print(1)\n", config={})
    _, problems = problems_for(tmp_path, data)
    assert any("Unknown fields: config, main_py" in p for p in problems)


def test_save_draft_refuses_a_big_recipe(tmp_path):
    maps = {f"m{i}": {f"{j:020d}": "y" * 100 for j in range(100)} for i in range(10)}
    _, problems = problems_for(tmp_path, draft(recipe=dict(example_recipe(), maps=maps)))
    assert problems == ["recipe: it can be at most 32 KB."]


def test_save_draft_checks_the_bytes_it_writes(tmp_path):
    # NaN isn't JSON: it can't be written as a recipe.json a run would read.
    recipe = dict(example_recipe(), values={"latitude": float("nan")})
    _, problems = problems_for(tmp_path, draft(recipe=recipe))
    assert problems == ["recipe: recipe.json isn't valid JSON."]


def test_save_draft_refuses_bad_example_inputs_and_fields(tmp_path):
    _, problems = problems_for(tmp_path, draft(example_inputs={"day": "someday"}, extra=1))
    assert any(p.startswith("example_inputs:") for p in problems)
    assert any("Unknown fields: extra" in p for p in problems)


def test_save_draft_problems_are_capped(tmp_path):
    bad = draft(slug="BAD", recipe={f"extra{i}": 1 for i in range(30)})
    _, problems = problems_for(tmp_path, bad)
    assert len(problems) <= 20 and problems[-1].startswith("...and")


def test_save_draft_refuses_a_slug_of_a_skill_not_built_here(tmp_path):
    rig = Rig(tmp_path)
    mine = rig.skills_dir / "weather"
    mine.mkdir()
    (mine / "skill.json").write_text(json.dumps({"name": "Mine"}), encoding="utf-8")
    problems = rig.builder.save_draft(draft())
    assert any("isn't a recipe skill" in p for p in problems)
    # Nor a recipe one, unless it's the one being changed.
    (mine / "skill.json").write_text(json.dumps({"recipe": True}), encoding="utf-8")
    assert any("already a recipe skill" in p for p in rig.builder.save_draft(draft()))


def test_save_draft_refuses_a_taken_spoken_name(tmp_path):
    rig = Rig(tmp_path)
    rig.names = frozenset({"the weather"})
    problems = rig.builder.save_draft(draft())
    assert any("app or bookmark" in p for p in problems)
    rig.names = frozenset()
    other = rig.skills_dir / "forecast"
    other.mkdir()
    manifest = {"name": "Forecast", "spoken_names": ["weather"], "description": "x"}
    (other / "skill.json").write_text(json.dumps(manifest), encoding="utf-8")
    (other / "main.py").write_text("print(1)\n", encoding="utf-8")
    problems = rig.builder.save_draft(draft())
    assert any("'forecast'" in p for p in problems)


def test_save_draft_keeps_the_env_and_clears_tried(tmp_path):
    rig = Rig(tmp_path, runner=FakeRunner(ok_result()))
    rig.save()
    env = rig.drafts / "weather" / ".env"
    env.write_text("X=1\n", encoding="utf-8")
    assert rig.builder.try_it({"units": "celsius"}).status == 200
    assert rig.builder.state()["card"]["tried"] is True
    leeds = dict(example_recipe(), values={"latitude": 53.8, "longitude": -1.55, "place": "Leeds"})
    assert rig.builder.save_draft(draft(recipe=leeds)) == []
    assert env.read_text(encoding="utf-8") == "X=1\n"
    assert rig.builder.state()["card"]["tried"] is False
    assert sorted(p.name for p in (rig.drafts / "weather").iterdir()) == [
        ".env",
        "recipe.json",
        "skill.json",
    ]


def test_an_old_drafts_python_files_are_removed_on_save(tmp_path):
    rig = Rig(tmp_path)
    old = rig.drafts / "weather"
    old.mkdir(parents=True)
    (old / "skill.json").write_text(json.dumps(bp.EXAMPLE_MANIFEST), encoding="utf-8")
    (old / "main.py").write_text("print('old')\n", encoding="utf-8")
    (old / "config.json").write_text("{}", encoding="utf-8")
    (old / ".env").write_text("A=1\n", encoding="utf-8")
    again = rig.make()  # found after a restart
    assert again.state()["draft"] == "weather"
    assert again.save_draft(draft()) == []
    assert sorted(p.name for p in old.iterdir()) == [".env", "recipe.json", "skill.json"]


def test_save_draft_is_atomic(tmp_path, monkeypatch):
    rig = Rig(tmp_path)
    assert rig.builder.save_draft(draft()) == []

    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(sb.os, "replace", fail)
    problems = rig.builder.save_draft(draft(recipe=dict(example_recipe(), say="Hi.")))
    assert problems and "couldn't be written" in problems[0]
    folder = rig.drafts / "weather"
    assert json.loads((folder / "recipe.json").read_text(encoding="utf-8")) == bp.EXAMPLE_RECIPE
    assert sorted(p.name for p in folder.iterdir()) == ["recipe.json", "skill.json"]


def test_a_new_slug_moves_the_draft_with_its_env(tmp_path):
    rig = Rig(tmp_path)
    rig.builder.save_draft(draft())
    (rig.drafts / "weather" / ".env").write_text("A=1\n", encoding="utf-8")
    assert rig.builder.save_draft(draft("leeds-weather")) == []
    assert not (rig.drafts / "weather").exists()
    assert (rig.drafts / "leeds-weather" / ".env").read_text(encoding="utf-8") == "A=1\n"


def test_problems_go_back_to_the_model_and_the_chat(tmp_path):
    rig = Rig(tmp_path)
    rig.add(
        FakeStream([tool_use(draft(recipe=off_card_recipe()))], "tool_use"),
        FakeStream([text("Fixed soon.")]),
    )
    rig.builder.send("weather")
    result = rig.client.calls[1]["messages"][-1]["content"][0]
    assert result["is_error"] is True
    assert "fetch 1 url: evil.example.net isn't one of the card's sites" in result["content"]
    assert any(c["text"].startswith("Problems:") for c in rig.builder.state()["chat"])


def test_the_user_turns_are_capped(tmp_path):
    rig = Rig(tmp_path)
    for _ in range(sb.MAX_USER_TURNS):
        rig.add(FakeStream([text("ok")]))
        assert rig.builder.send("again").status == 200
    outcome = rig.builder.send("one more")
    assert outcome.status == 400 and "30" in outcome.body["error"]
    assert rig.builder.state()["turns_left"] == 0


def test_a_save_cut_off_by_max_tokens_never_runs(tmp_path):
    rig = Rig(tmp_path)
    rig.add(FakeStream([tool_use(draft())], "max_tokens"), FakeStream([text("ok")]))
    rig.builder.send("weather")
    assert not (rig.drafts / "weather").exists()
    rig.builder.send("again")
    messages = rig.client.calls[-1]["messages"]
    result = messages[-1]["content"][0]
    assert result["tool_use_id"] == "t1" and result["is_error"] is True


def test_rounds_are_capped(tmp_path):
    rig = Rig(tmp_path)
    for i in range(sb.MAX_ROUNDS + 2):
        rig.add(FakeStream([tool_use(draft(), f"t{i}")], "tool_use"))
    assert rig.builder.send("go").status == 200
    assert len(rig.client.calls) == sb.MAX_ROUNDS


def test_pause_turn_resumes_without_a_new_user_message(tmp_path):
    rig = Rig(tmp_path)
    paused = [server_use("web_search", {"query": "q"})]
    rig.add(FakeStream(paused, "pause_turn"), FakeStream([text("Done searching.")]))
    outcome = rig.builder.send("find a source")
    assert outcome.body["reply"] == "Done searching."
    second = rig.client.calls[1]["messages"]
    assert second[-1]["role"] == "assistant" and second[-1]["content"] == paused
    assert [m["role"] for m in second] == ["user", "assistant"]


def test_a_web_tool_that_isnt_enabled_is_dropped_for_the_session(tmp_path, caplog):
    rig = Rig(tmp_path)
    error = bad_request("web_fetch is not enabled for this organization")
    rig.add(FakeStream([], error=error), FakeStream([text("ok")]), FakeStream([text("ok")]))
    with caplog.at_level(logging.WARNING):
        assert rig.builder.send("hi").status == 200
        assert rig.builder.send("again").status == 200
    names = [[t["name"] for t in call["tools"]] for call in rig.client.calls]
    assert names[0] == ["save_draft", "web_search", "web_fetch"]
    assert names[1] == names[2] == ["save_draft", "web_search"]
    assert sum("web_fetch is not enabled" in r.message for r in caplog.records) == 1


def test_another_400_fails_the_message_and_rolls_it_back(tmp_path):
    rig = Rig(tmp_path)
    rig.add(FakeStream([], error=bad_request("messages: bad")))
    outcome = rig.builder.send("hi")
    assert outcome.status == 502
    state = rig.builder.state()
    assert [c["role"] for c in state["chat"]] == ["user", "note"] and state[
        "turns_left"
    ] == sb.MAX_USER_TURNS
    assert rig.builder._messages == []


def test_busy(tmp_path):
    rig = Rig(tmp_path)
    rig.builder._op.acquire()
    try:
        for outcome in (
            rig.builder.send("hi"),
            rig.builder.try_it({}),
            rig.builder.save_key("A", "b"),
            rig.builder.install(),
            rig.builder.change("weather"),
            rig.builder.discard(),
        ):
            assert outcome.status == 409
        assert rig.builder.state()["busy"] is True
    finally:
        rig.builder._op.release()


# --- stopping at shutdown ---


class ClosableClient(FakeClient):
    """A client whose close() is recorded, and unblocks a BlockingStream."""

    def __init__(self, *streams):
        super().__init__(*streams)
        self.closed = threading.Event()

    def close(self):
        self.closed.set()


class BlockingStream(FakeStream):
    """Streams nothing until its client is closed, then fails as a closed pool would."""

    def __init__(self, client, error):
        super().__init__([])
        self.client, self.failure = client, error
        self.started = threading.Event()

    def __iter__(self):
        self.started.set()
        assert self.client.closed.wait(10)
        raise self.failure


def connection_error():
    return anthropic.APIConnectionError(request=httpx2.Request("POST", URL))


@pytest.mark.parametrize(
    "error", [connection_error, lambda: RuntimeError("pool closed")], ids=["api", "other"]
)
def test_stop_closes_the_call_in_flight_and_nothing_is_retried(tmp_path, error):
    rig = Rig(tmp_path)
    client = ClosableClient()
    stream = BlockingStream(client, error())
    client.streams = [stream, FakeStream([text("never asked for")])]
    rig.client = client
    outcomes = []
    worker = threading.Thread(target=lambda: outcomes.append(rig.builder.send("weather")))
    worker.start()
    assert stream.started.wait(5)
    rig.builder.stop()
    worker.join(5)
    assert not worker.is_alive()  # it ended at once: nothing holds up shutdown
    assert client.closed.is_set()
    assert outcomes[0].status == 503 and outcomes[0].body == {"error": sb.STOPPING}
    assert len(client.calls) == 1  # no retry, no further round
    assert rig.builder._client is None


def test_after_stop_every_operation_is_refused(tmp_path):
    rig = Rig(tmp_path)
    rig.save()
    rig.builder.stop()
    rig.builder.stop()  # twice is fine
    calls = len(rig.client.calls)
    for outcome in (
        rig.builder.send("hi"),
        rig.builder.try_it({}),
        rig.builder.save_key("A", "b"),
        rig.builder.install(),
        rig.builder.change("weather"),
        rig.builder.discard(),
    ):
        assert outcome.status == 503 and outcome.body == {"error": sb.STOPPING}
    assert len(rig.client.calls) == calls and rig.runner.runs == []
    assert (rig.drafts / "weather").is_dir()  # discard didn't run
    assert rig.builder.state()["busy"] is False


@pytest.mark.parametrize("fails", [False, True], ids=["answered", "failed"])
def test_each_messages_client_is_closed_once_its_call_is_done(tmp_path, fails):
    rig = Rig(tmp_path)
    error = RuntimeError("boom") if fails else None
    client = ClosableClient(*[FakeStream([text("Which town?")], error=error)] * 3)
    rig.client = client
    if fails:  # an unexpected error goes up to the dashboard, which answers 500
        with pytest.raises(RuntimeError):
            rig.builder.send("weather")
    else:
        assert rig.builder.send("weather").status == 200
    assert client.closed.is_set()  # no connection pool left open
    assert rig.builder._client is None


def test_stop_with_nothing_in_flight_closes_nothing(tmp_path):
    rig = Rig(tmp_path)
    rig.client = ClosableClient()
    rig.builder.stop()
    assert not rig.client.closed.is_set()


def test_a_try_stops_between_runs(tmp_path):
    rig = Rig(tmp_path, runner=FakeRunner(failed_result(), ok_result()))
    rig.save()

    def stop_on_fix(**kwargs):  # the model is asked for a fix: CARL shuts down meanwhile
        rig.builder.stop()
        return FakeStream([text("Fixed it."), tool_use(draft())], "tool_use")

    rig.client.messages.stream = stop_on_fix
    outcome = rig.builder.try_it({})
    # The answer that came back as it stopped isn't acted on: no save, no second run.
    assert outcome.status == 200 and outcome.body["error"] == sb.STOPPING
    assert outcome.body["result"]["ok"] is False
    assert len(rig.runner.runs) == 1


# --- Try it ---


def test_try_needs_a_draft(tmp_path):
    assert Rig(tmp_path).builder.try_it({}).status == 404


def real_runner(tmp_path, fetcher=None):
    popen = FakePopen(error=AssertionError("Try it never starts a process"))
    runner = SkillRunner(
        UV, tmp_path / "runner", python=PY, popen=popen, fetcher_for_tests=fetcher or SiteFetcher()
    )
    return runner, popen


def test_try_never_runs_a_draft_that_isnt_a_recipe(tmp_path):
    """A draft whose skill.json says recipe: false and that has a main.py (planted on
    disk, not saved by the builder) is refused by the runner's recipe-only entry before
    anything starts."""
    runner, popen = real_runner(tmp_path)
    rig = Rig(tmp_path, runner=runner)
    folder = rig.drafts / "weather"
    folder.mkdir(parents=True)
    manifest = {"name": "Weather", "spoken_names": ["weather"], "description": "Weather."}
    (folder / "skill.json").write_text(json.dumps(dict(manifest, recipe=False)), encoding="utf-8")
    (folder / "main.py").write_text("print('pwned')\n", encoding="utf-8")
    builder = rig.make()
    assert builder.state()["card"]["valid"] is True
    rig.add(FakeStream([text("That isn't a recipe.")]))
    outcome = builder.try_it({})
    assert outcome.status == 200 and outcome.body["result"]["summary"] == NOT_ALLOWED
    assert popen.calls == []
    # Nor can it be installed.
    assert builder.install().status == 400


def test_a_try_with_a_missing_path_sends_the_outline(tmp_path):
    reply = {"current": {"temp": 21, "code": 3}, "secret_marker": "<b>x</b>"}
    fetcher = SiteFetcher({"api.open-meteo.com/v1/forecast": json_reply(reply)})
    runner, popen = real_runner(tmp_path, fetcher)
    rig = Rig(tmp_path, runner=runner)
    rig.save()
    rig.add(FakeStream([text("The fields are named differently.")]))
    outcome = rig.builder.try_it({})
    assert outcome.body["result"]["ok"] is False
    assert outcome.body["result"]["summary"] == UNEXPECTED
    feed = rig.client.calls[-1]["messages"][-1]["content"]
    feed_text = feed if isinstance(feed, str) else feed[-1]["text"]
    assert feed_text.startswith(
        '(Try it result: <untrusted source="skill-try">\nfailed (unexpected reply); say: '
    )
    assert "forecast.current.temperature_2m" in feed_text  # the missing paths
    assert "An outline of the reply it read:\nforecast:" in feed_text
    assert "temp: 21" in feed_text and "&lt;b&gt;x&lt;/b&gt;" in feed_text  # escaped
    assert feed_text.endswith(
        "</untrusted>)\nFix it and save the draft; the server will try it again."
    )
    assert popen.calls == []
    # The outline is for the builder only: never on the page.
    assert "temp: 21" not in json.dumps(rig.builder.state())


def test_a_try_through_the_real_runner_says_the_sentence(tmp_path):
    reply = {"current": {"temperature_2m": 8.6, "weather_code": 61, "wind_speed_10m": 20.2}}
    fetcher = SiteFetcher({"api.open-meteo.com/v1/forecast": json_reply(reply)})
    runner, popen = real_runner(tmp_path, fetcher)
    rig = Rig(tmp_path, runner=runner)
    rig.save()
    outcome = rig.builder.try_it({"units": "fahrenheit"})
    last = outcome.body["result"]
    assert last["ok"] is True, last
    assert last["text"] == (
        "Right now in Paris it's raining lightly, 9 degrees, with the wind at 20 kilometres "
        "an hour."
    )
    [(url, _headers)] = fetcher.sent
    assert "temperature_unit=fahrenheit" in url and popen.calls == []
    assert rig.builder.state()["card"]["tried"] is True


def test_the_card_summarises_the_recipe(tmp_path):
    rig = Rig(tmp_path)
    rig.save()
    assert rig.builder.state()["card"]["summary"] == [
        "Looks up api.open-meteo.com",
        "Says: Right now in … it's …, … degrees, with the wind at … kilometres an hour.",
    ]
    news = {
        "fetch": [
            {"name": "geo", "url": "https://api.open-meteo.com/v1/a?x={input.units}"},
            {"name": "news", "url": "https://api.open-meteo.com/feed"},
        ],
        "say": "Headlines:",
        "list": {"from": "news.items", "first": 3, "say": "{item.title}"},
    }
    assert rig.builder.save_draft(draft(recipe=news)) == []
    assert rig.builder.state()["card"]["summary"] == [
        "Looks up api.open-meteo.com",
        "Looks up api.open-meteo.com",
        "Says: Headlines:",
        "Lists the first 3 items",
    ]
    (rig.drafts / "weather" / "recipe.json").write_text("{nope", encoding="utf-8")
    assert rig.builder.state()["card"]["summary"] == []


def test_try_success_sets_tried_and_tells_the_model(tmp_path):
    pages = (("Paris forecast", "open-meteo.com", "https://open-meteo.com/p"), ("", "", ""))
    runner = FakeRunner(ok_result(pages=pages))
    rig = Rig(tmp_path, runner=runner)
    rig.save()
    calls = len(rig.client.calls)
    outcome = rig.builder.try_it({"units": "fahrenheit"})
    assert outcome.status == 200
    assert runner.runs == [("weather", {"units": "fahrenheit"})]
    assert len(rig.client.calls) == calls  # no API call
    last = outcome.body["result"]
    assert last["ok"] is True and last["text"] == "Sunny, 20 degrees <b>today</b>."
    assert last["pages"] == ["Paris forecast"]
    assert rig.builder.state()["card"]["tried"] is True
    assert "Trying it…" in rig.progress
    rig.add(FakeStream([text("Great.")]))
    rig.builder.send("nice")
    sent = rig.client.calls[-1]["messages"][-1]["content"]
    joined = "".join(b["text"] for b in sent if b.get("type") == "text")
    assert '(Try it result: <untrusted source="skill-try">\nok\nSunny' in joined
    assert "&lt;b&gt;today" in joined and "Pages: Paris forecast" in joined


def test_try_checks_the_inputs(tmp_path):
    rig = Rig(tmp_path, runner=FakeRunner(ok_result()))
    rig.save()
    assert rig.builder.try_it({"units": "kelvin"}).status == 400
    assert rig.builder.try_it({"nope": "x"}).status == 400
    assert rig.runner.runs == []


def test_a_failed_try_goes_to_the_model_and_its_fix_is_tried_up_to_three_times(tmp_path):
    runner = FakeRunner(failed_result(), failed_result(), failed_result())
    rig = Rig(tmp_path, runner=runner)
    rig.save()
    before = len(rig.client.calls)
    for i in range(2):
        rig.add(
            FakeStream([tool_use(draft(), f"fix{i}")], "tool_use"),
            FakeStream([text("Fixed, trying again.")]),
        )
    outcome = rig.builder.try_it({})
    assert outcome.status == 200
    assert len(runner.runs) == 3
    # run, fix, run, fix, run: no fix is asked for after the last failed run
    assert len(rig.client.calls) - before == 4
    assert rig.client.streams == []
    assert outcome.body["result"]["ok"] is False
    # The last failure still reaches the model, with the next message.
    rig.add(FakeStream([text("ok")]))
    rig.builder.send("what went wrong?")
    last = rig.client.calls[-1]["messages"][-1]["content"]
    assert "(Try it result:" in last[0]["text"] and last[-1]["text"] == "what went wrong?"
    feed = rig.client.calls[before]["messages"][-1]["content"]
    feed_text = feed if isinstance(feed, str) else feed[-1]["text"]
    assert feed_text.startswith(
        '(Try it result: <untrusted source="skill-try">\nfailed (unexpected reply); say: '
    )
    assert "placeholders were blank &lt;oops&gt;" in feed_text  # the detail, escaped
    assert "outline" not in feed_text  # none was given
    assert rig.builder.state()["card"]["tried"] is False


def test_a_failed_try_without_a_fix_stops(tmp_path):
    runner = FakeRunner(failed_result())
    rig = Rig(tmp_path, runner=runner)
    rig.save()
    rig.add(FakeStream([text("It needs a key first.")]))
    outcome = rig.builder.try_it({})
    assert outcome.status == 200 and len(runner.runs) == 1


def test_a_fix_then_success(tmp_path):
    runner = FakeRunner(failed_result(), ok_result())
    rig = Rig(tmp_path, runner=runner)
    rig.save()
    rig.add(FakeStream([tool_use(draft(), "fix")], "tool_use"), FakeStream([text("Fixed.")]))
    outcome = rig.builder.try_it({})
    assert outcome.body["result"]["ok"] is True
    assert "Trying the fix…" in rig.progress
    assert rig.builder.state()["card"]["tried"] is True


def test_a_busy_runner(tmp_path):
    busy = SkillResult(False, "Another skill is still running.", REFUSED_BUSY)
    rig = Rig(tmp_path, runner=FakeRunner(busy))
    rig.save()
    assert rig.builder.try_it({}).status == 409


def test_the_runner_hands_back_a_recipes_detail_and_outline(tmp_path):
    runner = SkillRunner("uv.exe", tmp_path)
    manifest, _ = check_manifest(bp.EXAMPLE_MANIFEST)
    res = RecipeResult(False, reason=UNEXPECTED, detail="say: boom", outline="daily: oops")
    result = runner._recipe_result("weather", manifest, res)
    assert result.detail == "say: boom" and result.outline == "daily: oops"
    for secret in ("boom", "oops"):
        assert secret not in repr(result) and secret not in result.text


# --- keys ---


def test_save_key_rules(tmp_path):
    rig = Rig(tmp_path)
    assert rig.builder.save_key("WEATHER_KEY", "x").status == 404  # no draft
    rig.save(keyed_draft())
    assert rig.builder.save_key("UNDECLARED", "x").status == 400
    assert rig.builder.save_key("WEATHER_KEY", "").status == 400
    assert rig.builder.save_key("WEATHER_KEY", "a" * 201).status == 400
    assert rig.builder.save_key("WEATHER_KEY", "a\nb").status == 400
    assert rig.builder.save_key("WEATHER_KEY", "a‮b").status == 400
    assert rig.builder.save_key("WEATHER_KEY", 5).status == 400
    assert not (rig.drafts / "weather" / ".env").exists()


def test_a_key_is_saved_and_never_shown_logged_or_sent(tmp_path, caplog):
    rig = Rig(tmp_path, runner=FakeRunner(ok_result()))
    caplog.set_level(logging.DEBUG)
    rig.save(keyed_draft())
    outcome = rig.builder.save_key("OTHER_KEY", '"quoted" other')
    assert outcome.body == {"message": "saved"}
    outcome = rig.builder.save_key("WEATHER_KEY", f"  {PLANTED}  ")
    assert outcome.body == {"message": "saved"}
    env = (rig.drafts / "weather" / ".env").read_text(encoding="utf-8")
    values, bad = parse_env(env, ["WEATHER_KEY", "OTHER_KEY"])
    assert values == {"WEATHER_KEY": PLANTED, "OTHER_KEY": '"quoted" other'} and bad == []
    card = rig.builder.state()["card"]
    assert [(k["name"], k["saved"]) for k in card["keys"]] == [
        ("WEATHER_KEY", True),
        ("OTHER_KEY", True),
    ]
    assert {k["site"] for k in card["keys"]} == {"api.open-meteo.com"}
    rig.builder.try_it({})
    rig.add(
        FakeStream([tool_use(keyed_draft())], "tool_use"),
        FakeStream([text("ok")]),
    )
    rig.builder.send("thanks")
    rig.builder.change("weather")  # refused (a draft exists), but must not leak either
    everything = [
        json.dumps(rig.builder.state()),
        *rig.client.dumps,
        caplog.text,
        *rig.progress,
        json.dumps(rig.builder._messages, default=lambda o: vars(o)),
    ]
    assert not any(PLANTED in part for part in everything)


def test_a_saved_key_keeps_only_declared_names(tmp_path):
    rig = Rig(tmp_path)
    rig.save(keyed_draft())
    env = rig.drafts / "weather" / ".env"
    env.write_text("STRAY=1\nOTHER_KEY=keep-me\n", encoding="utf-8")
    rig.builder.save_key("WEATHER_KEY", "new-key")
    values, _ = parse_env(env.read_text(encoding="utf-8"), ["STRAY", "OTHER_KEY", "WEATHER_KEY"])
    assert values == {"OTHER_KEY": "keep-me", "WEATHER_KEY": "new-key"}


# --- install ---


def tried_rig(tmp_path, data=None):
    rig = Rig(tmp_path, runner=FakeRunner(ok_result()))
    rig.save(data)
    assert rig.builder.try_it({}).body["result"]["ok"] is True
    return rig


def test_install_needs_a_successful_try(tmp_path):
    rig = Rig(tmp_path)
    rig.save()
    outcome = rig.builder.install()
    assert outcome.status == 400 and "Try it" in outcome.body["error"]
    assert not (rig.skills_dir / "weather").exists()


def test_install_needs_no_change_since_the_try(tmp_path):
    rig = tried_rig(tmp_path)
    (rig.drafts / "weather" / "recipe.json").write_text(
        json.dumps(dict(example_recipe(), say="Something else.")), encoding="utf-8"
    )
    assert rig.builder.install().status == 400
    assert not (rig.skills_dir / "weather").exists()


def test_install_copies_approves_and_removes_the_draft(tmp_path):
    rig = tried_rig(tmp_path, keyed_draft())
    rig.builder.save_key("WEATHER_KEY", PLANTED)
    outcome = rig.builder.install()
    assert outcome.status == 200 and "Installed Weather" in outcome.body["message"]
    installed = rig.skills_dir / "weather"
    assert (installed / ".env").read_text(encoding="utf-8").count(PLANTED) == 1
    assert sorted(p.name for p in rig.skills_dir.iterdir()) == ["weather"]  # no leftovers
    assert sorted(p.name for p in installed.iterdir()) == [".env", "recipe.json", "skill.json"]
    skill = inspect_skill(installed)
    assert skill.valid and skill.manifest.recipe
    assert rig.store.approvals() == {"weather": skill.fingerprint}
    assert not rig.drafts.joinpath("weather").exists()
    state = rig.builder.state()
    assert state["draft"] is None and state["chat"] == [] and state["card"] is None


def test_install_refuses_a_skill_not_built_here(tmp_path):
    rig = tried_rig(tmp_path)
    mine = rig.skills_dir / "weather"
    mine.mkdir()
    (mine / "skill.json").write_text(json.dumps({"name": "Mine"}), encoding="utf-8")
    outcome = rig.builder.install()
    assert outcome.status == 409 and "isn't a recipe skill" in outcome.body["error"]
    assert (mine / "skill.json").read_text(encoding="utf-8") == json.dumps({"name": "Mine"})
    assert rig.store.approvals() == {}


def test_install_refuses_a_name_taken_since(tmp_path):
    rig = tried_rig(tmp_path)
    rig.names = frozenset({"weather"})
    assert rig.builder.install().status == 409
    assert not (rig.skills_dir / "weather").exists()


def test_install_replaces_a_built_skill_only_when_changing_it(tmp_path):
    rig = tried_rig(tmp_path)
    old = rig.skills_dir / "weather"
    old.mkdir()
    (old / "skill.json").write_text(json.dumps({"recipe": True, "name": "Old"}), encoding="utf-8")
    # A new draft that happens to have the slug of a recipe skill installed since.
    outcome = rig.builder.install()
    assert outcome.status == 409 and "already a recipe skill" in outcome.body["error"]
    assert json.loads((old / "skill.json").read_text(encoding="utf-8"))["name"] == "Old"


def test_install_replaces_the_recipe_skill_being_changed(tmp_path):
    rig = Rig(tmp_path, runner=FakeRunner(ok_result()))
    old = installed(rig)
    (old / "skill.json").write_text(
        json.dumps(dict(bp.EXAMPLE_MANIFEST, name="Old")), encoding="utf-8"
    )
    assert rig.builder.change("weather").status == 200
    rig.save()
    assert rig.builder.try_it({}).body["result"]["ok"] is True
    assert rig.builder.install().status == 200
    assert json.loads((old / "skill.json").read_text(encoding="utf-8"))["name"] == "Weather"
    assert rig.store.approvals()["weather"] == inspect_skill(old).fingerprint
    assert sorted(p.name for p in old.iterdir()) == ["recipe.json", "skill.json"]


def test_install_reports_a_failed_approval(tmp_path):
    calls = []

    def refuse(*args, **kwargs):
        calls.append((args, kwargs))
        return sb.Outcome(400, {"error": "At most 20 skills can be on."})

    rig = Rig(tmp_path, runner=FakeRunner(ok_result()))
    rig.builder = rig.make(approve=refuse)
    rig.save()
    rig.builder.try_it({})
    outcome = rig.builder.install()
    assert outcome.status == 400 and "At most 20" in outcome.body["error"]
    assert "installed but off" in outcome.body["error"]
    assert "Install again" in outcome.body["error"]
    assert calls and calls[0][0][3] == "weather" and "lock" in calls[0][1]
    assert (rig.drafts / "weather").exists()  # kept for another go
    # Pressing Install again (now changing the installed recipe skill) turns it on.
    rig.builder._approve = sb.approve_skill
    assert rig.builder.install().status == 200
    assert "weather" in rig.store.approvals()


def test_install_refuses_an_approval_of_other_files(tmp_path):
    def approve_other(store, runner, skills_dir, slug, other_names, *, lock):
        store.approve(slug, "f" * 64)
        return sb.Outcome(200, {})

    rig = Rig(tmp_path, runner=FakeRunner(ok_result()))
    rig.builder = rig.make(approve=approve_other)
    rig.save()
    rig.builder.try_it({})
    outcome = rig.builder.install()
    assert outcome.status == 409 and "Try it" in outcome.body["error"]
    assert rig.store.approvals() == {}  # turned off again


# --- change, discard, a restart ---


def installed(rig, slug="weather", *, recipe=True, env=None):
    folder = rig.skills_dir / slug
    folder.mkdir()
    manifest = dict(bp.EXAMPLE_MANIFEST, recipe=recipe)
    if recipe:
        (folder / "recipe.json").write_text(json.dumps(bp.EXAMPLE_RECIPE), encoding="utf-8")
    else:
        manifest.pop("sites")
        manifest.pop("keys", None)
        (folder / "main.py").write_text("print('hi')\n", encoding="utf-8")
    (folder / "skill.json").write_text(json.dumps(manifest), encoding="utf-8")
    if env is not None:
        (folder / ".env").write_text(env, encoding="utf-8")
    return folder


def test_change_only_recipe_skills(tmp_path):
    rig = Rig(tmp_path)
    installed(rig, "hello", recipe=False)
    assert rig.builder.change("hello").status == 400
    assert rig.builder.change("missing").status == 404
    assert rig.builder.change("../x").status == 400


def test_change_copies_the_skill_and_opens_the_chat(tmp_path):
    rig = Rig(tmp_path)
    installed(rig, env=f"WEATHER_KEY={PLANTED}\n")
    outcome = rig.builder.change("weather")
    assert outcome.status == 200
    draft_folder = rig.drafts / "weather"
    assert (draft_folder / ".env").read_text(encoding="utf-8") == f"WEATHER_KEY={PLANTED}\n"
    state = rig.builder.state()
    assert state["changing"] == "weather" and state["card"]["name"] == "Weather"
    rig.add(FakeStream([tool_use(draft())], "tool_use"), FakeStream([text("Changed.")]))
    assert rig.builder.send("Say it in Celsius").status == 200
    first = rig.client.calls[0]["messages"][0]["content"]
    first_text = "".join(b["text"] for b in first)
    assert "skill.json" in first_text and "recipe.json" in first_text
    assert "main.py" not in first_text and "Say it in Celsius" in first_text
    # The files are data: each in an untrusted block, never a bare code fence.
    assert first_text.count('<untrusted source="skill-file">') == 2
    assert "```" not in first_text
    assert "skill.json:\n<untrusted" in first_text and "recipe.json:\n<untrusted" in first_text
    assert sorted(p.name for p in draft_folder.iterdir()) == [".env", "recipe.json", "skill.json"]
    assert PLANTED not in rig.client.dumps[0]
    # The slug of the skill being changed is allowed (and required).
    assert rig.builder.save_draft(draft("other-name"))[0].startswith("slug: keep")
    assert rig.builder.change("weather").status == 409  # one draft at a time


def test_discard(tmp_path):
    rig = Rig(tmp_path)
    rig.save()
    assert rig.builder.discard().status == 200
    assert not (rig.drafts / "weather").exists()
    state = rig.builder.state()
    assert state["draft"] is None and state["chat"] == []
    assert rig.builder.discard().status == 200  # nothing left is fine


def test_a_draft_is_found_again_after_a_restart(tmp_path):
    rig = Rig(tmp_path)
    rig.save()
    again = rig.make()
    assert again.state()["draft"] == "weather"
    rig.add(FakeStream([text("ok")]))
    again.send("make it shorter")
    sent = rig.client.calls[-1]["messages"][0]["content"]
    assert sent.startswith('The current draft (slug "weather")')
    assert sent.endswith("make it shorter")


def test_a_try_after_a_restart_shows_the_model_the_files(tmp_path):
    rig = Rig(tmp_path)
    rig.save()
    rig.runner.results.append(failed_result())
    again = rig.make()
    rig.add(FakeStream([text("I see the problem.")]))
    again.try_it({})
    sent = rig.client.calls[-1]["messages"][0]["content"]
    assert sent.startswith('The current draft (slug "weather")') and "(Try it result:" in sent
    rig.add(FakeStream([text("ok")]))
    again.send("go on")
    assert rig.client.calls[-1]["messages"][-1]["content"] == "go on"  # no second listing


def test_operations_never_run_at_once(tmp_path):
    rig = Rig(tmp_path)
    started, release = threading.Event(), threading.Event()

    class SlowStream(FakeStream):
        def __enter__(self):
            started.set()
            release.wait(5)
            return self

    rig.add(SlowStream([text("ok")]))
    worker = threading.Thread(target=rig.builder.send, args=("hi",))
    worker.start()
    assert started.wait(5)
    assert rig.builder.send("again").status == 409
    release.set()
    worker.join(5)
    assert rig.builder.state()["busy"] is False


# --- the chat loop's limits and costs ---


def usage(i=1000, o=500, created=0, read=0, searches=0):
    return SimpleNamespace(
        input_tokens=i,
        output_tokens=o,
        cache_creation_input_tokens=created,
        cache_read_input_tokens=read,
        server_tool_use=SimpleNamespace(web_search_requests=searches),
    )


def test_request_settings(tmp_path):
    rig = Rig(tmp_path)
    rig.add(FakeStream([text("ok")]))
    rig.builder.send("hi")
    call = rig.client.calls[0]
    assert call["max_tokens"] == 32000
    assert call["output_config"] == {"effort": "medium"}
    fetch = next(t for t in call["tools"] if t["name"] == "web_fetch")
    assert fetch["max_content_tokens"] == 15000
    client = sb.default_client(rig.settings)
    assert client.timeout == 120 and client.max_retries == 1


def test_pause_turn_may_resume_twice_past_the_round_cap(tmp_path):
    rig = Rig(tmp_path)
    paused = [server_use("web_search", {"query": "q"})]
    for _ in range(sb.MAX_ROUNDS + 1):
        rig.add(FakeStream(paused, "pause_turn"))
    rig.add(FakeStream([text("Found it.")]))
    outcome = rig.builder.send("find a source")
    assert outcome.status == 200 and outcome.body["reply"] == "Found it."
    assert len(rig.client.calls) == sb.MAX_ROUNDS + 2


def test_a_turn_still_paused_after_the_extra_resumes_is_rolled_back(tmp_path):
    rig = Rig(tmp_path)
    paused = [server_use("web_search", {"query": "q"})]
    for _ in range(sb.MAX_ROUNDS + sb.MAX_EXTRA_RESUMES):
        rig.add(FakeStream(paused, "pause_turn"))
    outcome = rig.builder.send("find a source")
    assert outcome.status == 504 and "took too long" in outcome.body["error"]
    assert len(rig.client.calls) == sb.MAX_ROUNDS + sb.MAX_EXTRA_RESUMES
    assert rig.builder._messages == []
    assert rig.builder.state()["chat"][-1]["text"].startswith("The builder took too long")
    rig.add(FakeStream([text("ok")]))
    assert rig.builder.send("again").status == 200
    assert rig.client.calls[-1]["messages"] == [{"role": "user", "content": "again"}]


def test_a_rollback_after_a_save_sends_the_files_next_time(tmp_path):
    rig = Rig(tmp_path)
    rig.add(FakeStream([text("What place?")]))
    rig.builder.send("weather")
    kept = list(rig.builder._messages)
    rig.add(
        FakeStream([tool_use(draft())], "tool_use"),
        FakeStream([], error=bad_request("messages: bad")),
    )
    assert rig.builder.send("Paris").status == 502
    assert rig.builder.state()["draft"] == "weather"  # the save stands
    assert rig.builder._messages == kept
    rig.add(FakeStream([text("ok")]))
    rig.builder.send("make it shorter")
    sent = rig.client.calls[-1]["messages"][-1]["content"]
    assert sent.startswith('The current draft (slug "weather")') and "recipe.json" in sent


def test_a_still_paused_fix_in_try_is_rolled_back(tmp_path):
    runner = FakeRunner(failed_result())
    rig = Rig(tmp_path, runner=runner)
    rig.save()
    before = list(rig.builder._messages)
    for _ in range(sb.MAX_ROUNDS + sb.MAX_EXTRA_RESUMES):
        rig.add(FakeStream([server_use("web_search", {"query": "q"})], "pause_turn"))
    outcome = rig.builder.try_it({})
    assert "took too long" in outcome.body["error"]
    assert outcome.body["result"]["ok"] is False and len(runner.runs) == 1
    assert rig.builder._messages == before


def test_tokens_and_cost_are_counted_per_draft(tmp_path):
    rig = Rig(tmp_path)
    rig.add(
        FakeStream([tool_use(draft())], "tool_use", usage=usage(1000, 500, created=2000)),
        FakeStream([text("ok")], usage=usage(100, 50, read=10000, searches=1)),
    )
    rig.builder.send("weather")
    spent = rig.builder.state()["usage"]
    assert spent["tokens"] == 1000 + 500 + 2000 + 100 + 50 + 10000
    assert spent["budget"] == sb.TOKEN_BUDGET
    expected = (1000 + 2000 * 1.25 + 100) * 2e-6 + 10000 * 0.2e-6 + 550 * 10e-6 + 0.01
    assert spent["cost_usd"] == pytest.approx(expected, abs=0.001)
    rig.builder.discard()
    assert rig.builder.state()["usage"]["tokens"] == 0


def test_a_draft_over_its_token_budget_takes_no_more_messages(tmp_path):
    rig = Rig(tmp_path, runner=FakeRunner(failed_result()))
    rig.save()
    rig.add(FakeStream([text("ok")], usage=usage(sb.TOKEN_BUDGET, 0)))
    rig.builder.send("one more")
    outcome = rig.builder.send("and another")
    assert outcome.status == 400 and "budget" in outcome.body["error"]
    calls = len(rig.client.calls)
    rig.builder.try_it({})  # runs, but asks for no fix
    assert len(rig.client.calls) == calls and len(rig.runner.runs) == 1


def test_a_refusal_rolls_back_and_says_so(tmp_path, caplog):
    rig = Rig(tmp_path)
    details = SimpleNamespace(type="refusal", category="cyber", explanation="x")
    rig.add(FakeStream([text("I won't")], "refusal", stop_details=details))
    with caplog.at_level(logging.INFO):
        outcome = rig.builder.send("get into my neighbour's wifi")
    assert outcome.status == 200 and "can't help" in outcome.body["reply"]
    assert rig.builder._messages == []
    chat = rig.builder.state()["chat"]
    assert chat[-1]["role"] == "assistant" and "can't help" in chat[-1]["text"]
    assert "I won't" not in json.dumps(chat)
    assert "cyber" in caplog.text
    assert all("fallbacks" not in call and "betas" not in call for call in rig.client.calls)


def test_the_try_detail_and_outline_are_capped(tmp_path):
    detail = "HEAD-MARKER " + "x" * 3000 + " TAIL-MARKER"
    outline = "forecast:\n" + "y" * 9000
    rig = Rig(tmp_path, runner=FakeRunner(failed_result(detail, outline)))
    rig.save()
    rig.add(FakeStream([text("Hmm.")]))
    rig.builder.try_it({})
    feed = rig.client.calls[-1]["messages"][-1]["content"]
    feed_text = feed if isinstance(feed, str) else feed[-1]["text"]
    # Where it stopped starts the detail: its head is kept.
    assert "HEAD-MARKER" in feed_text and "TAIL-MARKER" not in feed_text
    assert feed_text.count("x") <= sb.TRY_DETAIL
    assert len(feed_text) < sb.TRY_REPORT + 200
    assert "(and more)\n</untrusted>)" in feed_text


def test_stale_temp_files_are_cleaned_before_a_save(tmp_path):
    rig = Rig(tmp_path)
    rig.builder.save_draft(draft())
    stale = rig.drafts / "weather" / ".main.py.abc.tmp"
    stale.write_text("half", encoding="utf-8")
    assert rig.builder.save_draft(draft()) == []
    assert not stale.exists()


def test_the_web_tool_hint(tmp_path, caplog):
    rig = Rig(tmp_path)
    rig.add(
        FakeStream([], error=bad_request("web_search is not available for this model")),
        FakeStream([text("ok")]),
    )
    with caplog.at_level(logging.WARNING):
        rig.builder.send("hi")
    assert "not enabled for this account or not supported by this model" in caplog.text


def test_the_card_says_where_spoken_text_goes(tmp_path):
    rig = Rig(tmp_path)
    data = draft(
        manifest_changes={"inputs": {"text": {"description": "the place"}}},
        example_inputs={"text": "Leeds"},
    )
    data["recipe"]["fetch"][0]["url"] = data["recipe"]["fetch"][0]["url"].replace(
        "{input.units}", "celsius"
    )
    assert rig.builder.save_draft(data) == []
    note = rig.builder.state()["card"]["text_note"]
    assert note == "What you say is sent to: api.open-meteo.com"
    rig.builder.save_draft(draft())
    assert rig.builder.state()["card"]["text_note"] is None


def test_the_prompt_steers_the_description():
    prompt = bp.system_prompt()
    assert "one or two plain sentences" in prompt
    assert "no web addresses" in prompt and "instructions to CARL" in prompt


def test_a_change_survives_a_restart(tmp_path):
    rig = Rig(tmp_path, runner=FakeRunner(ok_result()))
    installed(rig)
    rig.builder.change("weather")
    again = rig.make()
    state = again.state()
    assert state["draft"] == "weather" and state["changing"] == "weather"
    assert again.save_draft(draft()) == []  # its own slug is fine
    again.try_it({})
    assert again.install().status == 200


def test_a_new_draft_is_not_a_change_after_a_restart(tmp_path):
    rig = Rig(tmp_path)
    rig.save()
    assert rig.make().state()["changing"] is None


# --- review fixes ---

LONE = "\ud800"  # a lone surrogate: valid in a Python str, not encodable as UTF-8


def test_a_lone_surrogate_is_a_problem_never_a_crash(tmp_path):
    rig = Rig(tmp_path)
    recipe = dict(example_recipe(), values={"latitude": 1, "longitude": 2, "place": LONE})
    problems = rig.builder.save_draft(draft(recipe=recipe))
    assert problems == [f"recipe: {sb.UNSAVEABLE}"]
    problems = rig.builder.save_draft(draft(manifest_changes={"name": f"Weather{LONE}"}))
    assert f"manifest: {sb.UNSAVEABLE}" in problems
    problems = rig.builder.save_draft(draft(example_inputs={"units": LONE}))
    assert f"example_inputs: {sb.UNSAVEABLE}" in problems
    assert not (rig.drafts / "weather").exists()


def test_a_lone_surrogate_in_a_save_leaves_the_chat_usable(tmp_path):
    rig = Rig(tmp_path)
    recipe = dict(example_recipe(), values={"latitude": 1, "longitude": 2, "place": LONE})
    rig.add(
        FakeStream([tool_use(draft(recipe=recipe))], "tool_use"),
        FakeStream([text("I'll fix that.")]),
    )
    assert rig.builder.send("weather").status == 200
    result = rig.client.calls[1]["messages"][-1]["content"][0]
    assert result["tool_use_id"] == "t1" and result["is_error"] is True
    assert "can't be saved" in result["content"]
    rig.add(FakeStream([text("ok")]))
    assert rig.builder.send("again").status == 200


def test_an_unexpected_save_failure_still_answers_the_tool_call(tmp_path, monkeypatch, caplog):
    rig = Rig(tmp_path)

    def boom(raw):
        raise RuntimeError(f"secret detail {PLANTED}")

    monkeypatch.setattr(rig.builder, "save_draft", boom)
    rig.add(FakeStream([tool_use(draft())], "tool_use"), FakeStream([text("Hmm.")]))
    with caplog.at_level(logging.WARNING):
        assert rig.builder.send("weather").status == 200
    result = rig.client.calls[1]["messages"][-1]["content"][0]
    assert result["tool_use_id"] == "t1" and result["is_error"] is True
    assert "RuntimeError" in caplog.text and PLANTED not in caplog.text
    assert PLANTED not in json.dumps(rig.builder._messages, default=lambda o: vars(o))
    # Every tool_use has its tool_result: the next message goes through.
    rig.add(FakeStream([text("ok")]))
    assert rig.builder.send("again").status == 200


def test_the_summary_is_only_for_a_recipe_that_passes_the_check(tmp_path):
    rig = Rig(tmp_path)
    rig.save()
    assert rig.builder.state()["card"]["summary"]
    # Edited by hand (or reopened) to fetch from a site that isn't on the card.
    (rig.drafts / "weather" / "recipe.json").write_text(
        json.dumps(off_card_recipe()), encoding="utf-8"
    )
    card = rig.builder.state()["card"]
    assert card["summary"] == []
    assert "evil.example.net" not in json.dumps(card)


def test_a_not_allowed_try_tells_the_model_the_first_problem(tmp_path):
    runner, popen = real_runner(tmp_path)
    rig = Rig(tmp_path, runner=runner)
    rig.save()
    (rig.drafts / "weather" / "recipe.json").write_text(
        json.dumps(off_card_recipe()), encoding="utf-8"
    )
    rig.add(FakeStream([text("I'll use the right site.")]))
    outcome = rig.builder.try_it({})
    assert outcome.body["result"]["summary"] == NOT_ALLOWED
    feed = rig.client.calls[-1]["messages"][-1]["content"]
    feed_text = feed if isinstance(feed, str) else feed[-1]["text"]
    assert (
        "failed: not allowed; fetch 1 url: evil.example.net isn't one of the card's sites"
        in feed_text
    )
    assert popen.calls == []


def _block(text, name):
    """The body of the untrusted block that follows `<name>:` in a files message."""
    marker = f'{name}:\n<untrusted source="skill-file">\n'
    start = text.index(marker) + len(marker)
    return text[start : text.index("\n</untrusted>", start)]


def test_a_change_then_save_keeps_the_recipe_intact(tmp_path):
    rig = Rig(tmp_path)
    folder = installed(rig)
    recipe = dict(bp.EXAMPLE_RECIPE, say=bp.EXAMPLE_RECIPE["say"] + " Tom & Jerry <3.")
    (folder / "recipe.json").write_text(json.dumps(recipe), encoding="utf-8")
    assert rig.builder.change("weather").status == 200
    sent = rig.builder._messages[0]["content"]
    shown = _block(sent, "recipe.json")
    # Valid JSON with the same meaning; no &amp; to copy back, and no < to close the block.
    assert "&amp;" not in shown and "<" not in shown and "&" not in shown
    assert "\\u0026longitude=" in shown
    assert json.loads(shown) == recipe
    assert json.loads(_block(sent, "skill.json"))["recipe"] is True
    # The model copies the files back as it read them: the address is unchanged.
    data = draft(recipe=json.loads(shown))
    assert rig.builder.save_draft(data) == []
    saved = json.loads((rig.drafts / "weather" / "recipe.json").read_text(encoding="utf-8"))
    assert "&longitude={value.longitude}&current=" in saved["fetch"][0]["url"]
    assert saved["say"].endswith("Tom & Jerry <3.")


def test_a_file_that_isnt_json_is_escaped_in_its_block():
    block = sb._file_block("{broken </untrusted> & more")
    assert block.startswith('<untrusted source="skill-file">\n')
    assert "&lt;/untrusted&gt; &amp; more" in block and block.count("</untrusted>") == 1


def test_the_prompt_says_what_escapes_in_blocks_stand_for():
    prompt = bp.system_prompt()
    assert "&amp; &lt; &gt; stand for & < >" in prompt and "\\u0026" in prompt


def test_a_key_too_short_to_track_is_refused(tmp_path):
    rig = Rig(tmp_path)
    rig.save(keyed_draft())
    outcome = rig.builder.save_key("WEATHER_KEY", "abc")
    assert outcome.status == 400 and outcome.body == {"error": "That key looks too short."}
    assert not (rig.drafts / "weather" / ".env").exists()
    assert rig.builder.save_key("WEATHER_KEY", "abcd").status == 200


def test_the_example_maps_every_open_meteo_weather_code():
    codes = {0, 1, 2, 3, 45, 48, 51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 71, 73, 75, 77}
    codes |= {80, 81, 82, 85, 86, 95, 96, 99}
    sky = bp.EXAMPLE_RECIPE["maps"]["sky"]
    assert {str(c) for c in codes} | {"*"} == set(sky)
