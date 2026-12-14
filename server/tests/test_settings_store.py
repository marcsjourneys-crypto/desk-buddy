"""The dashboard's settings file: precedence, validation with config's own rules, a
corrupt file, atomic saves, and live apply."""

import json
import os

import pytest

from desk_buddy.config import DASHBOARD_KEYS, Settings
from desk_buddy.settings_store import EDITABLE, LiveSettings, SettingsStore

SECRET_KEY = "sk-ant-PLANTED-SECRET-0001"
SECRET_TOKEN = "robot-token-PLANTED-0002"
SECRET_SPOTIFY = "spotify-id-PLANTED-0003"
SECRET_CAMERA = "camera-token-PLANTED-0004"


@pytest.fixture
def env(tmp_path):
    path = tmp_path / ".env"
    path.write_text(
        f"ANTHROPIC_API_KEY={SECRET_KEY}\nROBOT_TOKEN={SECRET_TOKEN}\n"
        f"SPOTIFY_CLIENT_ID={SECRET_SPOTIFY}\nMAX_SENTENCES=3\nTTS_ENGINE=sapi\n"
        f"CAMERA_TOKEN={SECRET_CAMERA}\n",
        encoding="utf-8",
    )
    return path


@pytest.fixture
def store(tmp_path, env):
    return SettingsStore(tmp_path / "app" / "settings.json", env_path=env, environ={})


def entry(store, key):
    (found,) = [e for e in store.view() if e["key"] == key]
    return found


def test_the_view_shows_value_source_and_when_it_applies(store):
    assert entry(store, "MAX_SENTENCES") == {
        **entry(store, "MAX_SENTENCES"),
        "value": 3,
        "source": "env",
        "applies": "next question",
    }
    assert entry(store, "HISTORY_TURNS")["source"] == "default"
    assert entry(store, "PTT_KEY")["applies"] == "after restart"
    assert entry(store, "TTS_SPEED")["applies"] == "next sentence"
    assert entry(store, "COMPUTER_CONTROL")["value"] is False
    assert entry(store, "LLM_EFFORT")["choices"] == ["low", "medium", "high", "xhigh", "max"]
    assert [e["key"] for e in store.view()] == [e.key for e in EDITABLE]


def test_web_search_is_its_own_group_and_applies_at_the_next_question(store):
    switch, most = entry(store, "WEB_SEARCH"), entry(store, "WEB_SEARCH_MAX")
    assert (switch["group"], switch["kind"], switch["value"]) == ("Web", "switch", True)
    assert (most["group"], most["kind"], most["value"]) == ("Web", "int", 2)
    assert switch["applies"] == most["applies"] == "next question"
    settings, errors = store.update({"WEB_SEARCH": False, "WEB_SEARCH_MAX": 3})
    assert errors == {}
    assert (settings.web_search, settings.web_search_max) == (False, 3)
    assert entry(store, "WEB_SEARCH")["source"] == "dashboard"
    settings, errors = store.update({"WEB_SEARCH_MAX": 9})
    assert settings is None and "WEB_SEARCH_MAX" in errors


def test_the_camera_group_applies_at_once(store):
    camera = [e for e in store.view() if e["group"] == "Camera"]
    assert [e["key"] for e in camera] == [
        "CAMERA",
        "EYES_FOLLOW",
        "PRESENCE_AWAY",
        "PRESENCE_GREET_AFTER",
        "CAMERA_FLIP",
        "CAMERA_ROTATE",
    ]
    assert {e["applies"] for e in camera} == {"at once"}
    kinds = {e["key"]: (e["kind"], e["value"]) for e in camera}
    assert kinds["CAMERA"] == ("switch", False)
    assert kinds["EYES_FOLLOW"] == ("switch", True)
    assert kinds["PRESENCE_AWAY"] == ("int", 3)
    assert kinds["PRESENCE_GREET_AFTER"] == ("int", 10)
    labels = {e["key"]: e["label"] for e in camera}
    assert labels["PRESENCE_AWAY"] == "Asleep after (minutes away, 1-60)"
    assert labels["PRESENCE_GREET_AFTER"] == "Welcome back after (minutes away, 0-240; 0 = never)"
    assert "CAMERA_TOKEN" not in {e["key"] for e in store.view()}
    assert {e.key for e in EDITABLE} == DASHBOARD_KEYS
    settings, errors = store.update({"CAMERA": True, "PRESENCE_GREET_AFTER": 0})
    assert errors == {}
    assert (settings.camera, settings.presence_greet_after) == (True, 0)
    for bad in ({"PRESENCE_AWAY": 0}, {"PRESENCE_AWAY": 61}, {"PRESENCE_GREET_AFTER": 241}):
        settings, errors = store.update(bad)
        assert settings is None and list(errors) == list(bad)


def test_the_camera_token_can_never_be_set_from_the_dashboard(store):
    settings, errors = store.update({"CAMERA_TOKEN": "z" * 20})
    assert settings is None and "CAMERA_TOKEN" in errors


def test_the_view_never_holds_a_secret(store):
    text = json.dumps(store.view())
    for secret in (SECRET_KEY, SECRET_TOKEN, SECRET_SPOTIFY, SECRET_CAMERA):
        assert secret not in text


def test_an_update_wins_over_env_and_is_saved(store, tmp_path):
    settings, errors = store.update({"MAX_SENTENCES": 5, "COMPUTER_CONTROL": True})
    assert errors == {}
    assert (settings.max_sentences, settings.computer_control) == (5, True)
    assert entry(store, "MAX_SENTENCES")["source"] == "dashboard"
    saved = json.loads((tmp_path / "app" / "settings.json").read_text(encoding="utf-8"))
    assert saved == {"MAX_SENTENCES": "5", "COMPUTER_CONTROL": "on"}
    # A new store (a restart) reads it back.
    again = SettingsStore(tmp_path / "app" / "settings.json", env_path=store.env_path, environ={})
    assert again.settings().max_sentences == 5


def test_reset_goes_back_to_env_then_default(store):
    store.update({"MAX_SENTENCES": 5, "HISTORY_TURNS": 7})
    settings = store.reset("MAX_SENTENCES")
    assert settings.max_sentences == 3
    assert entry(store, "MAX_SENTENCES")["source"] == "env"
    store.reset("HISTORY_TURNS")
    assert entry(store, "HISTORY_TURNS") | {} == {
        **entry(store, "HISTORY_TURNS"),
        "value": 20,
        "source": "default",
    }


@pytest.mark.parametrize(
    ("changes", "bad"),
    [
        ({"MAX_SENTENCES": 0}, "MAX_SENTENCES"),
        ({"LLM_EFFORT": "turbo"}, "LLM_EFFORT"),
        ({"COMPUTER_CONTROL": "maybe"}, "COMPUTER_CONTROL"),
        ({"OBSIDIAN_VAULT_PATH": "Z:\\nowhere\\at\\all"}, "OBSIDIAN_VAULT_PATH"),
        ({"OBSIDIAN_DAILY_FOLDER": "..\\escape"}, "OBSIDIAN_DAILY_FOLDER"),
        ({"PTT_KEY": "banana"}, "PTT_KEY"),
        ({"ANTHROPIC_API_KEY": "x"}, "ANTHROPIC_API_KEY"),
        ({"SERVER_HOST": "0.0.0.0"}, "SERVER_HOST"),
        ({"MAX_SENTENCES": [1, 2]}, "MAX_SENTENCES"),
        ({"LLM_MODEL": "x" * 1000}, "LLM_MODEL"),
    ],
)
def test_invalid_changes_are_refused_per_field_and_nothing_is_saved(store, tmp_path, changes, bad):
    settings, errors = store.update({**changes, "HISTORY_TURNS": 9})
    assert settings is None
    assert list(errors) == [bad]
    assert not (tmp_path / "app" / "settings.json").exists()  # all or nothing
    assert entry(store, "HISTORY_TURNS")["source"] == "default"


def test_tts_speed_is_validated_for_piper(tmp_path):
    env = tmp_path / ".env"
    env.write_text("ANTHROPIC_API_KEY=k\nTTS_ENGINE=piper\n")
    store = SettingsStore(tmp_path / "s.json", env_path=env, environ={})
    assert "TTS_SPEED" in store.update({"TTS_SPEED": 3})[1]
    assert store.update({"TTS_SPEED": 1.25})[0].tts_speed == 1.25


def test_a_corrupt_file_is_ignored_with_a_banner(tmp_path, env):
    path = tmp_path / "settings.json"
    path.write_text("{not json", encoding="utf-8")
    store = SettingsStore(path, env_path=env, environ={})
    assert store.error and "settings.json" in store.error
    assert store.settings().max_sentences == 3
    store.update({"MAX_SENTENCES": 4})  # saving replaces the broken file
    assert json.loads(path.read_text(encoding="utf-8")) == {"MAX_SENTENCES": "4"}
    assert store.error is None


def test_saves_are_atomic(store, tmp_path, monkeypatch):
    store.update({"MAX_SENTENCES": 4})
    path = tmp_path / "app" / "settings.json"

    def broken_replace(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", broken_replace)
    with pytest.raises(OSError):
        store.update({"MAX_SENTENCES": 6})
    assert json.loads(path.read_text(encoding="utf-8")) == {"MAX_SENTENCES": "4"}
    assert sorted(p.name for p in path.parent.iterdir()) == ["settings.json"]  # no temp left
    assert store.settings().max_sentences == 4  # the failed change didn't stick


def test_an_invalid_saved_value_never_blocks_other_edits(tmp_path, env):
    path = tmp_path / "settings.json"
    gone = tmp_path / "deleted-vault"
    path.write_text(
        json.dumps({"OBSIDIAN_VAULT_PATH": str(gone), "HISTORY_TURNS": "7"}), encoding="utf-8"
    )
    store = SettingsStore(path, env_path=env, environ={})
    vault = entry(store, "OBSIDIAN_VAULT_PATH")
    assert vault["source"] == "invalid"
    assert "not an existing folder" in vault["error"]
    assert vault["value"] == ""  # what CARL actually uses: the fallback
    assert store.settings().history_turns == 7  # the good saved value still counts
    settings, errors = store.update({"MAX_SENTENCES": 4})
    assert errors == {}
    assert settings.max_sentences == 4
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["OBSIDIAN_VAULT_PATH"] == str(gone)  # kept, so the user can see and fix it
    assert store.reset("HISTORY_TURNS").history_turns == 20
    vault_dir = tmp_path / "vault"
    vault_dir.mkdir()
    store.update({"OBSIDIAN_VAULT_PATH": str(vault_dir)})  # fixing it clears the mark
    assert entry(store, "OBSIDIAN_VAULT_PATH")["source"] == "dashboard"
    assert "error" not in entry(store, "OBSIDIAN_VAULT_PATH")


# --- live apply ---


def test_live_settings_apply_at_the_next_question():
    calls = []
    live = LiveSettings(Settings(anthropic_api_key="k"))
    live.on_question(
        lambda old, new: calls.append(("question", old.max_sentences, new.max_sentences))
    )
    live.on_now(lambda old, new: calls.append(("now", new.tts_speed)))
    live.propose(Settings(anthropic_api_key="k", max_sentences=4, tts_speed=1.5))
    assert calls == [("now", 1.5)]  # TTS speed: at once (the next sentence)
    assert live.current.max_sentences == 2  # turns: not yet
    live.apply()
    assert calls == [("now", 1.5), ("question", 2, 4)]
    assert live.current.max_sentences == 4
    live.apply()  # nothing pending: nothing runs
    assert len(calls) == 2


def test_a_failing_hook_never_raises_or_stops_the_others(caplog):
    seen = []
    live = LiveSettings(Settings(anthropic_api_key="k"))

    def broken(old, new):
        raise RuntimeError("no")

    live.on_question(broken)
    live.on_question(lambda old, new: seen.append(new.history_turns))
    live.propose(Settings(anthropic_api_key="k", history_turns=5))
    live.apply()
    assert seen == [5]
    assert "Live setting hook failed" in caplog.text


def test_the_smart_model_is_in_the_thinking_group_right_after_brain(store):
    item = entry(store, "SMART_MODEL")
    assert (item["group"], item["kind"], item["applies"]) == ("Thinking", "text", "next question")
    assert item["value"] == "claude-sonnet-5-5"
    groups = list(dict.fromkeys(e["group"] for e in store.view()))
    assert groups[groups.index("Brain") + 1] == "Thinking"


def test_the_smart_switch_comes_first_in_the_thinking_group(store):
    keys = [e["key"] for e in store.view() if e["group"] == "Thinking"]
    assert keys == ["SMART_THINKING", "SMART_MODEL"]
    item = entry(store, "SMART_THINKING")
    assert (item["kind"], item["applies"], item["value"]) == ("switch", "next question", True)


def test_the_smart_switch_turns_it_off_and_keeps_the_model(store):
    settings, errors = store.update({"SMART_MODEL": "claude-opus-5-5"})
    settings, errors = store.update({"SMART_THINKING": "off"})
    assert errors == {}
    assert settings.smart_thinking is False and settings.active_smart_model == ""
    assert entry(store, "SMART_MODEL")["value"] == "claude-opus-5-5"  # kept for turning on
    settings, _ = store.update({"SMART_THINKING": "on"})
    assert settings.active_smart_model == "claude-opus-5-5"


def test_the_smart_model_can_be_turned_off_on_the_dashboard(store):
    settings, errors = store.update({"SMART_MODEL": "off"})
    assert errors == {}
    assert settings.smart_model == ""
    assert entry(store, "SMART_MODEL")["value"] == "off"  # not blank, which means the default
    settings, errors = store.update({"SMART_MODEL": "bad model!"})
    assert settings is None and "SMART_MODEL" in errors
