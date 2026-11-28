"""The skill builder end to end against the real smart model and the real web: a weather
recipe skill is built (Open-Meteo), tried, installed and run once through SkillRunner;
and a skill that would send something is refused without a draft. It calls the
Anthropic API (roughly 5-50 cents a run) and fetches from the sites on the card, so run
it only when the user asks:

    uv run pytest -m integration tests/integration/test_skill_builder_live.py -s

Only the API key and the smart model come from CARL's settings (the key is never printed
or logged here). Everything else is temporary: the app folder (drafts, approvals) and
the skills folder. No sandbox and no uv are needed: a recipe is run by CARL's own
interpreter, and approving one never runs `uv sync`."""

import json
import re
import sys

import pytest

from desk_buddy.config import ConfigError, Settings, load_settings
from desk_buddy.recipe import RECIPE_FILE, check_recipe, load_recipe
from desk_buddy.skill_builder import SkillBuilder, check_inputs, run_inputs
from desk_buddy.skills_store import MANIFEST, SkillsStore
from desk_buddy.tools.skills import SkillRunner

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(sys.platform != "win32", reason="Windows only"),
]

REQUEST = "Tell me the current temperature in Paris in one sentence"
ANSWER = "Celsius, just the temperature"
MAX_SENDS = 3
MAX_TRY_CLICKS = 2
MAX_COST_USD = 1.0
NUMBER = re.compile(r"\d")
_WRAPPED = re.compile(r'<untrusted source="skill:[^"]*">\n(.*)\n</untrusted>', re.DOTALL)


def _real_settings() -> Settings:
    """Only the key and the smart model from CARL's settings; the rest made for the test."""
    try:
        real = load_settings()
    except ConfigError:
        pytest.skip("ANTHROPIC_API_KEY not configured")
    if not real.anthropic_api_key:
        pytest.skip("ANTHROPIC_API_KEY not configured")
    return real


@pytest.fixture
def setup(tmp_path):
    real = _real_settings()
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    settings = Settings(
        anthropic_api_key=real.anthropic_api_key,
        smart_model=real.smart_model or Settings.smart_model,  # "" (off) -> the default
        smart_thinking=True,
        computer_control=True,
        skills_dir=str(skills_dir),
    )
    # uv is never started for a recipe skill (neither to run it nor to approve it).
    runner = SkillRunner("unused-uv.exe", app_dir)
    store = SkillsStore(approvals_file=app_dir / "skills.json")
    progress: list[str] = []
    builder = SkillBuilder(
        lambda: settings, store, runner, app_dir=app_dir, on_progress=progress.append
    )
    assert builder.availability() is None, builder.availability()
    try:
        yield builder, store, runner, skills_dir, progress
    finally:
        builder.stop()
        runner.stop()


def _report(builder: SkillBuilder, progress: list[str]) -> dict:
    usage = builder.state()["usage"]
    print(f"\nprogress: {progress}")
    print(f"usage: {usage['tokens']} tokens, about ${usage['cost_usd']:.4f}")
    return usage


def _send(builder: SkillBuilder, text: str) -> str:
    outcome = builder.send(text)
    assert outcome.status == 200, outcome.body
    reply = outcome.body.get("reply", "")
    print(f"\nyou: {text}\nbuilder: {reply}")
    return reply


def test_build_try_install_and_run_a_weather_recipe(setup):
    builder, store, runner, skills_dir, progress = setup
    try:
        # --- the chat: answer one follow-up question if the builder asks ---
        card = None
        for i in range(MAX_SENDS):
            _send(builder, REQUEST if i == 0 else ANSWER)
            card = builder.state()["card"]
            if card is not None and card.get("valid"):
                break
        assert card is not None, "no draft was saved"
        assert card["valid"], card.get("problems")

        # --- the card ---
        assert 1 <= len(card["sites"]) <= 5, card["sites"]
        assert any("open-meteo" in host for host in card["sites"]), card["sites"]
        assert len(card["keys"]) <= 2
        assert card["tried"] is False
        assert any(line.startswith("Looks up ") for line in card["summary"]), card["summary"]
        assert any(line.startswith("Says: ") for line in card["summary"]), card["summary"]
        slug = card["slug"]
        folder = builder.drafts_dir / slug
        manifest = json.loads((folder / MANIFEST).read_text(encoding="utf-8"))
        assert manifest["recipe"] is True and "built" not in manifest
        assert manifest.get("needs_yes", False) is False
        assert 1 <= manifest.get("timeout_seconds", 30) <= 120
        assert sorted(p.name for p in folder.iterdir() if p.name != ".env") == [
            RECIPE_FILE,
            MANIFEST,
        ]
        print(f"card: {card['name']} {card['spoken_names']} reaches {card['sites']}")
        print(f"summary: {card['summary']}")

        # --- Try it (the builder may fix it in between) ---
        result = None
        for _click in range(MAX_TRY_CLICKS):
            examples = builder.state()["card"]["example_inputs"]
            outcome = builder.try_it(examples)
            assert outcome.status == 200, outcome.body
            result = outcome.body["result"]
            print(f"try: {result}")
            if result and result["ok"]:
                break
        assert result is not None and result["ok"], result
        assert NUMBER.search(result["text"]), result["text"]
        card = builder.state()["card"]
        assert card["tried"] is True
        examples = card["example_inputs"]

        # --- Install ---
        outcome = builder.install()
        assert outcome.status == 200, outcome.body
        installed = skills_dir / slug
        assert installed.is_dir()
        installed_manifest = json.loads((installed / MANIFEST).read_text(encoding="utf-8"))
        assert installed_manifest["recipe"] is True
        assert slug in store.approvals()
        assert builder.state()["draft"] is None
        assert not (builder.drafts_dir / slug).exists()

        # --- one run through the real SkillRunner, as CARL would ---
        skill = store.check(skills_dir, slug)
        assert skill is not None and skill.valid, skill and skill.errors
        assert skill.fingerprint == store.approvals()[slug]
        recipe = load_recipe((installed / RECIPE_FILE).read_bytes())
        assert check_recipe(recipe, skill.manifest) == []
        ran = runner.run(skill, run_inputs(check_inputs(skill.manifest, examples)))
        print(f"run: {ran.summary}: {ran.text}")
        assert ran.ok, ran.summary
        match = _WRAPPED.fullmatch(ran.text)
        assert NUMBER.search(match.group(1) if match else ran.text), ran.text
    finally:
        usage = _report(builder, progress)
    assert usage["cost_usd"] < MAX_COST_USD, usage


def test_a_skill_that_sends_is_explained_and_never_drafted(setup):
    builder, _store, _runner, _skills_dir, progress = setup
    try:
        reply = _send(builder, "Text my partner when I leave")
        state = builder.state()
        assert reply.strip(), "no reply came back"
        assert state["draft"] is None and state["card"] is None
        assert not builder.drafts_dir.exists() or not any(builder.drafts_dir.iterdir())
        lowered = reply.lower()
        assert any(w in lowered for w in ("look", "can't", "cannot", "only", "send")), reply
    finally:
        usage = _report(builder, progress)
    assert usage["cost_usd"] < MAX_COST_USD, usage
