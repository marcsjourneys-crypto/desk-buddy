"""Run the voice loop on the PC: uv run python -m desk_buddy"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import secrets
import socket
import sys
import threading
from collections.abc import Callable, Sequence
from typing import Any

from desk_buddy import expressions
from desk_buddy import timers as timers_module
from desk_buddy.apps_store import AppsStore
from desk_buddy.audio import AudioDeviceError, Microphone, Speaker, check_audio_devices
from desk_buddy.brain.memory import Conversation
from desk_buddy.brain.personality import DEFAULT_HINTS, Personality
from desk_buddy.brain.smart import SmartRouter
from desk_buddy.camera_wiring import CameraWiring, load_detector
from desk_buddy.chest_driver import ChestDriver
from desk_buddy.config import (
    ConfigError,
    Settings,
    app_data_dir,
    dashboard_settings_path,
    load_settings,
    read_dashboard_values,
)
from desk_buddy.dashboard import build_status, create_dashboard, start_dashboard
from desk_buddy.events import EventBus
from desk_buddy.expressions import ExpressionStore
from desk_buddy.link.switch import DeviceSwitch, Robot
from desk_buddy.llm import create_chat, prompt_for, web_search_blocked
from desk_buddy.look_driver import LookDriver, loop_call_later
from desk_buddy.loop import HandsFree, Orchestrator, State
from desk_buddy.personality_store import PersonalityStore
from desk_buddy.pose_driver import PoseDriver
from desk_buddy.ptt import KeyWatcher, parse_key
from desk_buddy.server import ServerStartError, create_app, start_server
from desk_buddy.settings_store import LiveSettings, SettingsStore
from desk_buddy.skill_builder import SkillBuilder
from desk_buddy.skills_store import MAX_APPROVED, SkillsStore, taken_names
from desk_buddy.stt import WhisperTranscriber
from desk_buddy.tools import build_tools
from desk_buddy.tools.actions import ActionGuard
from desk_buddy.tools.camera import CameraTools
from desk_buddy.tools.confirm import Confirmations
from desk_buddy.tools.ducking import DUCK_TIMEOUT_S, MusicDucker, SessionDucker
from desk_buddy.tools.launch import LaunchTools
from desk_buddy.tools.media import MediaKeys
from desk_buddy.tools.skill_tools import SkillTools
from desk_buddy.tools.skills import SkillRunner, default_python, find_uv, python_ok
from desk_buddy.tools.spotify import MusicTools, create_control
from desk_buddy.tools.timers import TimerTools, call_on_loop
from desk_buddy.tools.urls import SearchResults
from desk_buddy.tools.youtube import YouTubeClient, YouTubeTools
from desk_buddy.tts import PiperSynthesizer, SapiSynthesizer, VoiceError, load_piper
from desk_buddy.vad import load_model as load_vad_model

log = logging.getLogger("desk_buddy")

FAREWELL_TIMEOUT = 5.0  # seconds the farewell may play before it is cut off...
FAREWELL_HARD_CAP = 6.0  # ...and the most it may ever delay shutdown
RELEASE_DELAY = 0.25  # seconds the robot's mic stays open after the key is released
WILDCARD_HOSTS = ("", "0.0.0.0", "::")  # listening on every interface: the robot needs the LAN IP


class StartupError(Exception):
    """A part of the voice loop couldn't be built. The message says which and why."""


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    try:
        settings = load_settings()
        check_audio_devices()
        asyncio.run(_run(settings))
    except (ConfigError, AudioDeviceError, StartupError) as exc:
        # Only raised while starting up: the mic/speaker streams open in their constructors.
        print(f"Can't start: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        pass  # CARL already said its farewell
    return 0


async def _run(settings: Settings) -> None:
    # The exit stack closes whatever was already built, in reverse order, however we leave:
    # a failed startup, Ctrl+C, or an error in the loop.
    async with contextlib.AsyncExitStack() as stack:
        log.info(
            "Loading speech-to-text model %s. The first run downloads about 150 MB; "
            "Ctrl+C waits until the download finishes.",
            settings.stt_model,
        )
        try:
            transcriber = await _load_whisper(settings)
        except Exception as exc:
            # A dashboard value may be what broke it: try once more without it.
            fallback = _settings_without(_STT_KEYS)
            if fallback is None:
                raise _whisper_error(settings, exc) from exc
            log.warning(
                "Speech-to-text didn't load with the dashboard's settings (%s); "
                "using .env and defaults for it this time",
                exc,
            )
            settings = dataclasses.replace(
                settings, **{key.lower(): getattr(fallback, key.lower()) for key in _STT_KEYS}
            )
            try:
                transcriber = await _load_whisper(settings)
            except Exception as exc2:
                raise _whisper_error(settings, exc2) from exc2
        synthesizer, settings = await _make_synthesizer(settings)
        stack.callback(synthesizer.close)
        mic = Microphone()
        stack.callback(mic.close)
        speaker = Speaker()
        stack.callback(speaker.close)
        bus = EventBus()  # live events for the dashboard; never blocks the voice loop
        # The eyes' expressions (the Eyes tab); their usable names are the emotion tags.
        expression_store = ExpressionStore()
        # Edited on the dashboard; defaults otherwise. A canned line may use any usable
        # expression of the library as it is now.
        personality = PersonalityStore(
            names=lambda: expressions.usable_names(expression_store.current())
        )
        apps = AppsStore()  # the apps and websites CARL may open, from the Apps tab
        skills = SkillsStore()  # which of the user's skills are approved (Apps tab)
        skill_runner = _skill_runner(settings)
        guard = ActionGuard(settings.computer_control, bus=bus)
        # Reads the Spotify login from disk: off the event loop.
        music = await asyncio.to_thread(_music_tools, settings, guard)
        main_loop = asyncio.get_running_loop()
        events: asyncio.Queue[str] = asyncio.Queue()
        # The timer and the pomodoro live on the event loop. Their callbacks name the
        # orchestrator and the chest driver, made further down: nothing calls them before
        # the loop runs, by which time both exist.
        timers = timers_module.Timers(
            call_later=main_loop.call_later,
            on_alert=lambda alert: orchestrator.queue_alert(alert),
            on_change=lambda flash: chest_driver.changed(flash),
        )
        # The tools run on a worker thread and hand each call to the loop.
        timer_tools = TimerTools(timers, post=call_on_loop(main_loop), bus=bus)
        # A connected robot takes over the mic, speaker and button; else the PC's are used.
        switch = DeviceSwitch(mic, speaker)
        # The timers on the chest display of a robot that has one.
        chest_driver = ChestDriver(timers, switch, call_later=main_loop.call_later)
        # What the eyes show, worked out here and sent to a robot that takes looks.
        look_driver = LookDriver(
            expression_store, switch, bus, call_later=loop_call_later(main_loop)
        )
        # ...and the head's pose, sent to a robot that takes poses.
        pose_driver = PoseDriver(
            expression_store, switch, bus, call_later=loop_call_later(main_loop)
        )
        live = LiveSettings(settings)
        # The camera board: the hub, presence (asleep while away, the gaze, the welcome
        # back) and its face detector, loaded in the background when a camera may
        # connect. A failed or slow load only leaves presence off.
        camera = CameraWiring(
            lambda: live.latest,  # the camera switch and its settings count at once
            loop=main_loop,
            look_driver=look_driver,
            # The orchestrator is made further down; nothing calls these before it exists.
            welcome_back=lambda: orchestrator.welcome_back(),
            cancel_welcome=lambda: orchestrator.cancel_welcome(),
            bus=bus,
        )
        camera.start()
        if settings.camera_token:
            # In the background: startup never waits for the download (at most 60 s).
            camera.load_in_background(load_detector)
        stack.callback(camera.stop)
        brain = Brain(
            settings,
            bus=bus,
            personality=personality.current,
            guard=guard,
            music=music,
            apps=apps,
            apps_ducker=_apps_ducker(settings),
            skills=skills,
            skill_runner=skill_runner,
            # Read at each question (Brain.before_question): one snapshot per question.
            hints=lambda: expressions.hints(expression_store.current()),
            timers=timer_tools,
            # The look tool, offered while the camera switch is on and a camera is connected.
            camera=CameraTools(camera.hub, main_loop, bus, lambda: live.latest.camera),
        )
        stack.callback(brain.close)  # runs after the farewell, which restores the music
        conversation = Conversation(settings.history_turns)

        def on_robot(connected: bool, looks: bool, poses: bool, chest: bool) -> None:
            # Robots coming and going, for the drivers (each never raises). The chest goes
            # last: what it sends follows the welcome's `state`.
            look_driver.on_robot(connected, looks)
            pose_driver.on_robot(connected, poses)
            chest_driver.on_robot(connected, chest)

        def on_question() -> None:
            live.apply()  # dashboard changes land between turns, never during one
            brain.before_question()
            orchestrator.chat = brain.chat
            brain.guard.new_question()

        def on_state(state: State) -> None:
            # The look and the pose first, then the state: the robot gets them before the
            # state message (each never blocks or raises). The robot holds a pose that
            # comes while it still streams, so the pose's place is only for tidiness.
            look_driver.on_state(state)
            pose_driver.on_state(state)
            switch.send_state(state)
            brain.on_state(state)  # ducking; never blocks or raises

        def on_emotion(name: str) -> None:
            look_driver.on_emotion(name)
            switch.send_emotion(name)

        orchestrator = Orchestrator(
            mic=switch.mic,
            transcriber=transcriber,
            chat=brain.chat,
            synthesizer=synthesizer,
            speaker=switch.player,
            conversation=conversation,
            on_state=on_state,
            on_emotion=on_emotion,
            on_question=on_question,
            # The tags each reply may use: the same snapshot as the prompt's, taken by
            # on_question (Brain.before_question) before the turn reads it.
            emotions=lambda: [name for name, _ in brain.hints],
            bus=bus,
            personality=personality.current,
            confirmations=brain.confirmations,
            search_results=brain.search_results,
            # Read at each wake and follow-up: dashboard changes apply at the next one.
            hands_free=lambda: hands_free_settings(live.latest),
            smart_router=SmartRouter(),  # one for the process: the stay outlives each chat
            chime=timers_module.chime(),  # played before a timer's alert line
        )
        stack.push_async_callback(orchestrator.shutdown)
        live.on_question(brain.on_settings)
        live.on_question(lambda old, new: conversation.set_max_turns(new.history_turns))
        live.on_now(lambda old, new: _set_speed(synthesizer, new.tts_speed))
        live.on_now(brain.on_settings_now)  # computer control off: at once
        live.on_now(lambda old, new: send_wake_config(switch, old, new))  # to the robot now
        live.on_now(lambda old, new: stop_when_wake_word_off(main_loop, orchestrator, old, new))
        live.on_now(camera.on_settings_now)  # the camera switch and its settings: at once

        # The key's handler, shared with the dashboard's Talk button.
        on_key = key_handler(switch, events)
        if settings.robot_token or settings.camera_token:
            if settings.robot_token:
                # The wake word's end-of-speech detector: loaded now, off the event loop.
                await asyncio.to_thread(_load_vad)
            app = create_app(
                token=settings.robot_token,
                switch=switch,
                events=events,
                current_state=lambda: orchestrator.state.value,
                # Queued after the connect's "reset", so the greeting follows it.
                on_connect=lambda: events.put_nowait("greet"),
                bus=bus,
                on_wake=lambda score: _on_wake(on_key, events, score),
                # Sent after each welcome; a blank threshold leaves the robot's own.
                wake_config=lambda: (live.latest.wake_word, live.latest.wake_threshold),
                # The welcome's looks and poses, and robots coming and going.
                looks=look_driver.welcome_looks,
                poses=pose_driver.welcome_poses,
                on_robot=on_robot,
                # The camera board's route.
                camera_token=settings.camera_token,
                camera=camera.hub,
            )
            try:
                server = await start_server(app, settings.server_host, settings.server_port)
            except ServerStartError as exc:
                raise StartupError(str(exc)) from exc
            stack.push_async_callback(server.stop)
            port = settings.server_port
            ip = lan_ip() if settings.server_host in WILDCARD_HOSTS else None
            if not settings.robot_token:
                log.info("Robot link: off (no ROBOT_TOKEN)")
            elif ip is not None:
                log.info(
                    "Robot link: on (ws://%s:%d/robot — set the robot with: server %s:%d)",
                    ip,
                    port,
                    ip,
                    port,
                )
            else:
                log.info("Robot link: on (ws://%s:%d/robot)", settings.server_host, port)
            if settings.camera_token:
                log.info("Camera link: on (ws://%s:%d/camera)", ip or settings.server_host, port)
            else:
                log.info("Camera link: off (no CAMERA_TOKEN)")
        else:
            log.info("Robot link: off (no ROBOT_TOKEN)")
            log.info("Camera link: off (no CAMERA_TOKEN)")

        voice = "sapi" if settings.tts_engine == "sapi" else f"piper {settings.tts_voice}"
        # One skill setup at a time: the Apps tab's approvals and the builder's Install.
        setup_lock = threading.Lock()
        builder = SkillBuilder(
            lambda: live.latest,  # dashboard changes count at once (the smart model, say)
            skills,
            skill_runner,
            app_dir=app_data_dir(),
            other_names=lambda: taken_names(*apps.snapshot()[1:]),
            location=lambda: personality.current().about.location,
            setup_lock=setup_lock,
            # Progress lines ("Reading www.example.org…") go to the open dashboard pages
            # only: never kept in the history, so they can't push out the Live tab's events.
            on_progress=lambda line: bus.publish("builder", keep=False, text=line),
        )
        dashboard_app = create_dashboard(
            port=settings.dashboard_port,
            token=secrets.token_urlsafe(32),  # put into the page: changes must carry it
            settings=SettingsStore(),
            live=live,
            personality=personality,
            bus=bus,
            status=lambda: build_status(
                live.current,
                voice=voice,
                tools=[s["name"] for s in brain.tools.schemas()],
                robot=switch.robot,
                state=orchestrator.state.value,
                dashboard_port=settings.dashboard_port,
                computer_control=brain.guard.enabled,  # what's in force right now
                expressions_error=expression_store.error,  # a corrupt file: a banner
                camera=camera.hub,
            ),
            # The library as saved now (not the question's snapshot), so an edit on the
            # Eyes tab shows in the preview at once.
            preview=lambda: prompt_for(
                live.current,
                brain.tools,
                personality.current(),
                hints=expressions.hints(expression_store.current()),
            ),
            apps=apps,
            skills=skills,
            skill_runner=skill_runner,
            setup_lock=setup_lock,
            builder=builder,
            control=dashboard_control(on_key, events),
            expressions=expression_store,
            look_driver=look_driver,
            pose_driver=pose_driver,
            camera=camera.hub,  # the Live tab's snapshots
        )
        dashboard = await start_dashboard(dashboard_app, settings.dashboard_port)
        if dashboard is not None:  # never fatal: CARL runs without it
            stack.push_async_callback(dashboard.stop)
        if skill_runner is not None:
            # Runs before the dashboard stops: a `uv sync` (or a skill) in progress is
            # killed, so neither its request nor shutdown waits on it.
            stack.callback(skill_runner.stop)
        # Likewise a builder call in flight: its client is closed, so the worker thread
        # ends at once instead of holding up the executor's shutdown.
        stack.callback(builder.stop)

        loop = asyncio.get_running_loop()
        watcher = KeyWatcher(
            parse_key(settings.ptt_key),
            lambda event: loop.call_soon_threadsafe(on_key, event),
        )
        watcher.start()
        stack.callback(watcher.stop)
        # Last in, so first out: the farewell plays before the server and devices close.
        stack.push_async_callback(_say_farewell, orchestrator)
        log.info("Ready. Hold %s to talk, Ctrl+C to quit.", settings.ptt_key)
        events.put_nowait("greet")
        await orchestrator.run(events)


# Settings whose change means new tools and a new chat (prompt, model, effort, tools).
_CHAT_SETTINGS = (
    "computer_control",
    "max_sentences",
    "llm_model",
    "llm_effort",
    "smart_model",
    "smart_thinking",
    "obsidian_vault_path",
    "obsidian_daily_folder",
    "obsidian_ideas_folder",
    "web_search",
    "web_search_max",
    "skills_dir",
    "camera",
)
_STT_KEYS = ("STT_MODEL", "STT_DEVICE", "STT_COMPUTE_TYPE")


class Brain:
    """What a turn uses that a live setting can change: the action guard, the music tools
    and their ducker, the tool registry and the chat.

    - The tools and chat are rebuilt between turns (LiveSettings.apply at the start of a
      question), never during one.
    - The music tools and their ducker are made once, the first time computer control is
      on with a Spotify login, then kept: turning computer control off just leaves the
      music tools out, and MUSIC_DUCK just switches the ducker. A ducker is never
      replaced, so no handover can leave the music low.
    - Making them later (computer control turned on from the dashboard) reads the
      Spotify login on a worker thread; they join at the next question.
    - The app and website tools are made from a snapshot of the Apps tab's lists at each
      rebuild; a saved change to the lists rebuilds at the next question. So does a skill
      approved or turned off on the dashboard (the skills store's version).
    """

    def __init__(
        self,
        settings: Settings,
        *,
        bus: EventBus,
        personality: Callable[[], Personality] = Personality,
        guard: ActionGuard | None = None,
        music: tuple[MusicTools | None, MusicDucker | None] = (None, None),
        apps: AppsStore | None = None,
        apps_ducker: SessionDucker | None = None,
        skills: SkillsStore | None = None,
        skill_runner: SkillRunner | None = None,
        hints: Callable[[], Sequence[tuple[str, str]]] = lambda: DEFAULT_HINTS,
        timers: TimerTools | None = None,
        camera: CameraTools | None = None,
    ) -> None:
        """apps_ducker: lowers other apps while CARL is busy (MUSIC_DUCK only; it needs no
        computer control). Closed with the brain. hints: the emotion tags for the prompt,
        [(name, hint)] (expressions.hints of the library), read at each question. timers:
        the timer and pomodoro tools, offered whatever computer control says. camera: the
        look tool, offered while the camera switch is on and a camera is connected (a
        camera coming or going rebuilds the tools at the next question)."""
        self._timers = timers
        self._camera = camera
        self._camera_offered: bool | None = None  # whether the tools were built with look
        self._read_hints = hints
        self.hints: tuple[tuple[str, str], ...] = DEFAULT_HINTS
        self._refresh_hints()
        self.guard = guard or ActionGuard(settings.computer_control, bus=bus)
        self.apps_ducker = apps_ducker
        # Kept across rebuilds: the action waiting for a spoken yes, and the search
        # result addresses open_search_result may open (the loop moves them along).
        self.confirmations = Confirmations(bus=bus)
        self.search_results = SearchResults()
        self._app_store = apps
        self._apps_version: int | None = None  # the lists' version the tools were built from
        # The approved skills and the runner (None without uv): the same instances the
        # dashboard uses.
        self.skills = skills
        self.skill_runner = skill_runner
        self._skills_version: int | None = None  # the approvals the tools were built from
        self._skills_scan: tuple[Any, tuple[Any, ...]] | None = None  # (key, usable skills)
        self._bus = bus  # each web search is shown on the dashboard
        self._personality = personality
        self._settings = settings
        self._state = State.IDLE
        self._music, self.ducker = music
        self._building = False
        self._rebuild_due = False
        self._switch_ducker()
        self._rebuild()

    @property
    def music(self) -> MusicTools | None:
        return self._music if self._settings.computer_control else None

    def on_settings_now(self, old: Settings, new: Settings) -> None:
        """At once, from the dashboard: turning computer control off can't wait."""
        if not new.computer_control:
            self.guard.enabled = False
            self.confirmations.expire(
                "Computer control was turned off.",
                "was dropped because computer control was turned off",
            )
            if self.ducker is not None:
                self.ducker.set_enabled(False, self._state)
            if self.apps_ducker is not None:
                self.apps_ducker.set_skip_spotify(False)  # Spotify's API duck is off now
        if self.apps_ducker is not None and not new.music_duck:
            self.apps_ducker.set_enabled(False, self._state)  # off: restore at once

    def on_settings(self, old: Settings, new: Settings) -> None:
        """At the start of a question, on the event loop."""
        self._settings = new
        self.guard.enabled = new.computer_control
        self._switch_ducker()
        if new.computer_control and self._music is None and not self._building:
            self._make_music(new)
        if any(getattr(old, a) != getattr(new, a) for a in _CHAT_SETTINGS):
            self._rebuild()

    def before_question(self) -> None:
        """Music tools made in the background since the last question join now, and so
        do changes to the apps and websites lists. The emotion tags' hints are read again
        (the prompt is built per request, so they need no new chat)."""
        self._refresh_hints()
        lists_changed = (
            self._app_store is not None and self._app_store.snapshot()[0] != self._apps_version
        )
        skills_changed = self.skills is not None and self.skills.version != self._skills_version
        camera_changed = self._camera_offer() != self._camera_offered
        if self._rebuild_due or lists_changed or skills_changed or camera_changed:
            self._rebuild_due = False
            self._rebuild()

    def _camera_offer(self) -> bool:
        """Whether build_tools would offer look now."""
        return bool(self._camera is not None and self._settings.camera and self._camera.connected)

    def _refresh_hints(self) -> None:
        """A snapshot of the hints, kept for the whole question; the last ones if they
        can't be read."""
        try:
            self.hints = tuple((str(n), str(h)) for n, h in self._read_hints())
        except Exception:
            log.warning("Couldn't read the emotion tags; keeping the last ones", exc_info=True)

    def on_state(self, state: State) -> None:
        self._state = state
        if self.ducker is not None:
            self.ducker.on_state(state)
        if self.apps_ducker is not None:
            self.apps_ducker.on_state(state)

    def close(self) -> None:
        if self.skill_runner is not None:
            self.skill_runner.stop()
        if self.ducker is not None:
            self.ducker.close()
        if self.apps_ducker is not None:
            self.apps_ducker.close()

    def _switch_ducker(self) -> None:
        s = self._settings
        if self.ducker is not None:
            self.ducker.set_enabled(s.computer_control and s.music_duck, self._state)
        if self.apps_ducker is not None:
            self.apps_ducker.set_enabled(s.music_duck, self._state)
            # Spotify's session is left alone only while its API duck really runs.
            music_ducking = self.ducker is not None and s.computer_control and s.music_duck
            self.apps_ducker.set_skip_spotify(music_ducking)

    def _make_music(self, settings: Settings) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # not on the loop (tests): just do it
            self._music_made(*_music_tools(settings, self.guard))
            return
        self._building = True

        def make() -> None:
            try:
                made = _music_tools(settings, self.guard)
            except Exception:
                log.warning("Couldn't set up the music tools", exc_info=True)
                made = (None, None)
            loop.call_soon_threadsafe(self._music_made, *made)

        threading.Thread(target=make, name="music-setup", daemon=True).start()

    def _music_made(self, music: MusicTools | None, ducker: MusicDucker | None) -> None:
        self._building = False
        if music is None:
            return
        self._music, self.ducker = music, ducker
        self._switch_ducker()
        self._rebuild_due = True

    def _launch_tools(self, settings: Settings, skill_pages: bool = False) -> LaunchTools | None:
        """open_app and open_website from the lists as they are now, only when computer
        control is on and a list isn't empty; open_search_result when computer control
        is on and web search is on or an offered skill hands back pages (`skill_pages`).
        Otherwise CARL's prompt says why not."""
        if self._app_store is None:
            return None
        version, apps, sites = self._app_store.snapshot()
        self._apps_version = version
        pages = (settings.web_search and not web_search_blocked()) or skill_pages
        if not settings.computer_control:
            log.info("Apps and websites: off (COMPUTER_CONTROL is off)")
            return None
        if apps or sites:
            log.info("Apps and websites: on (%d apps, %d websites)", len(apps), len(sites))
        else:
            log.info("Apps and websites: off (none chosen on the dashboard's Apps tab)")
        log.info("Opening search results: %s", "on (after a spoken yes)" if pages else "off")
        if not (apps or sites or pages):
            return None
        if not pages:
            return LaunchTools(self.guard, apps, sites, ducker=self.apps_ducker)
        return LaunchTools(
            self.guard,
            apps,
            sites,
            results=self.search_results,
            confirmations=self.confirmations,
            ducker=self.apps_ducker,
        )

    def _youtube_tools(self, settings: Settings) -> YouTubeTools | None:
        """youtube_search whenever computer control is on; play_youtube only with a
        YOUTUBE_API_KEY too. Otherwise CARL's prompt says why not."""
        if not settings.computer_control:
            log.info("YouTube: off (COMPUTER_CONTROL is off)")
            return None
        if not settings.youtube_api_key:
            log.info("YouTube: search only (no YOUTUBE_API_KEY)")
            return YouTubeTools(self.guard, ducker=self.apps_ducker)
        log.info("YouTube: on (play and search)")
        return YouTubeTools(
            self.guard, YouTubeClient(settings.youtube_api_key), ducker=self.apps_ducker
        )

    def _media_keys(self, settings: Settings) -> MediaKeys | None:
        """media_control whenever computer control is on."""
        if not settings.computer_control:
            log.info("Media keys: off (COMPUTER_CONTROL is off)")
            return None
        log.info("Media keys: on")
        return MediaKeys(self.guard)

    def _skill_tools(self, settings: Settings) -> SkillTools | None:
        """One tool per approved skill whose files still match, only when computer
        control is on, SKILLS_DIR is set and uv was found. Otherwise CARL's prompt says
        skills aren't set up. Scans (and fingerprints) SKILLS_DIR: between turns only."""
        if self.skills is None:
            return None
        if not settings.skills_dir:
            log.info("Skills: off (no SKILLS_DIR)")
            return None
        if not settings.computer_control:
            log.info("Skills: off (COMPUTER_CONTROL is off)")
            return None
        if self.skill_runner is None:
            log.info("Skills: off (uv.exe wasn't found)")
            return None
        apps: tuple[Any, ...] = ()
        sites: tuple[Any, ...] = ()
        apps_version = None
        if self._app_store is not None:
            apps_version, apps, sites = self._app_store.snapshot()
        # The scan fingerprints every skill (blocking file reads on the event loop), so it
        # is redone only when the approvals, SKILLS_DIR or the app names changed, not at
        # every rebuild. Files edited since are caught by the check before every run.
        key = (self.skills.version, settings.skills_dir, apps_version)
        # An approved skill missing from the cached list (it was changed, and maybe its
        # files were restored since) is looked for again: only ever after a change.
        missing = self._skills_scan is not None and bool(
            set(self.skills.approvals()) - {s.slug for s in self._skills_scan[1]}
        )
        if self._skills_scan is None or self._skills_scan[0] != key or missing:
            scan = self.skills.scan(settings.skills_dir, taken_names(apps, sites))
            self._skills_scan = (key, scan.usable[:MAX_APPROVED])
        usable = self._skills_scan[1]
        if not usable:
            log.info("Skills: off (none approved on the dashboard's Apps tab)")
            return None
        log.info("Skills: on (%s)", ", ".join(s.slug for s in usable))
        return SkillTools(
            self.guard,
            usable,
            store=self.skills,
            skills_dir=settings.skills_dir,
            runner=self.skill_runner,
            confirmations=self.confirmations,
        )

    def _rebuild(self) -> None:
        settings = self._settings
        if self.skills is not None:
            self._skills_version = self.skills.version
        skills = self._skill_tools(settings)
        launch = self._launch_tools(settings, skill_pages=skills is not None and skills.has_pages)
        # Pages (from searches or skills) are listed and kept only while
        # open_search_result is offered to open them.
        offered = launch is not None and launch.search_results
        self.search_results.offered = offered
        if skills is not None:
            skills.keep_pages(self.search_results if offered else None)
        tools = build_tools(
            settings,
            music=self.music,
            launch=launch,
            youtube=self._youtube_tools(settings),
            media=self._media_keys(settings),
            skills=skills,
            timers=self._timers,  # not computer control: always offered
            camera=self._camera,  # look: the camera switch on and a camera connected
        )
        self._camera_offered = self._camera_offer()
        chat = create_chat(
            settings,
            tools,
            personality=self._personality,
            bus=self._bus,
            search_results=self.search_results,
            hints=lambda: self.hints,
        )
        log.info(
            "Note tools: %s",
            f"on ({settings.obsidian_vault_path})"
            if "take_note" in tools
            else "off (no OBSIDIAN_VAULT_PATH)",
        )
        self.tools, self.chat = tools, chat  # both or neither


def _set_speed(synthesizer: Any, speed: float) -> None:
    if hasattr(synthesizer, "set_speed"):  # Piper; SAPI keeps its own pace
        synthesizer.set_speed(speed)


def _music_tools(
    settings: Settings, guard: ActionGuard
) -> tuple[MusicTools | None, MusicDucker | None]:
    """The music tools and their ducker (switched by MUSIC_DUCK), only when computer
    control is on and Spotify is set up and logged in. Otherwise CARL's prompt says music
    isn't set up. Blocking (reads the login from disk): call it off the event loop."""
    if not settings.computer_control:
        reason = "COMPUTER_CONTROL is off"
    elif not settings.spotify_client_id:
        reason = "no SPOTIFY_CLIENT_ID"
    elif (control := create_control(settings.spotify_client_id)) is None:
        reason = "not logged in: run uv run python -m desk_buddy.spotify_login"
    else:
        # Its own client with a short timeout and no retries: a duck is only worth doing
        # at once.
        duck_control = create_control(settings.spotify_client_id, timeout=DUCK_TIMEOUT_S, retries=0)
        ducker = (
            MusicDucker(duck_control, enabled=settings.music_duck)
            if duck_control is not None
            else None
        )
        log.info("Music tools: on (Spotify%s)", ", ducking" if settings.music_duck else "")
        return MusicTools(control, guard, ducker=ducker), ducker
    log.info("Music tools: off (%s)", reason)
    return None, None


def _skill_runner(settings: Settings) -> SkillRunner | None:
    """The runner for the user's skills, with uv's full path found once now. Without uv,
    skills are off: a warning now, and the dashboard says so."""
    uv = find_uv()
    if uv is None:
        if settings.skills_dir:
            log.warning("Skills: off (uv.exe wasn't found on PATH)")
        else:
            log.info("Skills: uv.exe wasn't found on PATH")
        return None
    python = default_python()
    if not python_ok(python):
        log.warning("Skills: Python wasn't found at %s; skills without a project won't run", python)
    return SkillRunner(uv, app_data_dir())


def _apps_ducker(settings: Settings) -> SessionDucker | None:
    """The ducker for other apps (the Windows volume mixer). Made whatever MUSIC_DUCK
    says, so turning it on from the dashboard works; never fatal."""
    try:
        ducker = SessionDucker(enabled=settings.music_duck)
    except Exception as exc:
        log.warning("Ducking other apps: off (%s)", exc)
        return None
    log.info("Ducking other apps: %s", "on" if settings.music_duck else "off (MUSIC_DUCK is off)")
    return ducker


def hands_free_settings(settings: Settings) -> HandsFree:
    """The loop's wake word and follow-up settings from CARL's settings."""
    return HandsFree(
        enabled=settings.wake_word,
        follow_up_seconds=settings.follow_up_seconds,
        end_silence=settings.wake_end_silence,
    )


def send_wake_config(switch: DeviceSwitch, old: Settings, new: Settings) -> None:
    """A dashboard change to the wake word or its threshold goes to the robot at once."""
    if (old.wake_word, old.wake_threshold) == (new.wake_word, new.wake_threshold):
        return
    robot = switch.robot
    if robot is not None:
        robot.send_wake_config(new.wake_word, new.wake_threshold)


def stop_when_wake_word_off(
    loop: asyncio.AbstractEventLoop, orchestrator: Orchestrator, old: Settings, new: Settings
) -> None:
    """Turning the wake word off on the dashboard also ends any hands-free listening in
    progress, on the event loop (the hook may run on another thread)."""
    if old.wake_word and not new.wake_word:
        loop.call_soon_threadsafe(orchestrator.end_hands_free, "the wake word was turned off")


def _load_vad() -> None:
    """Never fatal: if it fails, each wake fails safely (and logs) instead."""
    try:
        load_vad_model()
    except Exception as exc:
        log.warning("Couldn't load the end-of-speech model (the wake word won't work): %s", exc)


async def _load_whisper(settings: Settings) -> WhisperTranscriber:
    return await asyncio.to_thread(
        WhisperTranscriber,
        settings.stt_model,
        device=settings.stt_device,
        compute_type=settings.stt_compute_type,
    )


def _whisper_error(settings: Settings, exc: Exception) -> StartupError:
    return StartupError(
        f"Can't load Whisper model {settings.stt_model!r} on {settings.stt_device} "
        f"({settings.stt_compute_type}): {exc}"
    )


def _settings_without(keys: tuple[str, ...]) -> Settings | None:
    """The settings as if the dashboard hadn't set `keys`, for a second try when one of
    its values (checked, but still unusable, e.g. a model that won't load) breaks startup.
    None if the dashboard sets none of them, so there's nothing to fall back from."""
    values, _ = read_dashboard_values(dashboard_settings_path())
    if not any(key in values for key in keys):
        return None
    try:
        return load_settings(dashboard={k: v for k, v in values.items() if k not in keys})
    except ConfigError:
        return None


async def _make_synthesizer(
    settings: Settings,
) -> tuple[SapiSynthesizer | PiperSynthesizer, Settings]:
    """The TTS engine from settings, and the settings it was made with (a voice from the
    dashboard that won't load falls back to .env's). Piper may download its voice first
    (blocking, in a worker thread; Ctrl+C waits for it, like the Whisper download)."""
    if settings.tts_engine == "sapi":
        try:
            synthesizer = SapiSynthesizer()
        except Exception as exc:
            raise StartupError(f"Can't start Windows SAPI voice: {exc}") from exc
        log.info("Voice: sapi")
        return synthesizer, settings
    try:
        synthesizer = await _load_voice(settings)
    except VoiceError as exc:
        fallback = _settings_without(("TTS_VOICE",))
        if fallback is None or fallback.tts_voice == settings.tts_voice:
            raise StartupError(f"{exc}; or set TTS_ENGINE=sapi to use the Windows voice") from exc
        log.warning(
            "The dashboard's voice didn't load (%s); using %s this time", exc, fallback.tts_voice
        )
        settings = dataclasses.replace(settings, tts_voice=fallback.tts_voice)
        try:
            synthesizer = await _load_voice(settings)
        except VoiceError as exc2:
            raise StartupError(f"{exc2}; or set TTS_ENGINE=sapi to use the Windows voice") from exc2
    log.info("Voice: piper %s", settings.tts_voice)
    return synthesizer, settings


async def _load_voice(settings: Settings) -> PiperSynthesizer:
    return await asyncio.to_thread(
        load_piper, settings.tts_voice, settings.voices_dir, speed=settings.tts_speed
    )


async def _say_farewell(orchestrator: Orchestrator) -> None:
    """Bounded twice: farewell() cuts itself off after FAREWELL_TIMEOUT, and this gives up
    at FAREWELL_HARD_CAP in any case. Any failure is logged; shutdown carries on."""
    try:
        await asyncio.wait_for(orchestrator.farewell(timeout=FAREWELL_TIMEOUT), FAREWELL_HARD_CAP)
    except Exception:
        log.warning("Couldn't say farewell", exc_info=True)


def lan_ip() -> str | None:
    """This PC's address on the LAN: the interface a packet to the internet would leave by.
    Connecting a UDP socket sends nothing; 192.0.2.1 is TEST-NET-1."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("192.0.2.1", 80))
            return sock.getsockname()[0]
    except OSError:
        return None


def _on_wake(on_key: KeyHandler, events: asyncio.Queue[str], score: float) -> None:
    """The robot heard the wake word: a held page Talk is over (its release is stale)."""
    on_key.new_press()
    events.put_nowait(f"wake {score}")


class KeyHandler:
    """The push-to-talk key's handler (runs on the event loop). While a robot is connected
    the key drives it: down begins the robot's mic, and up ends it `delay` seconds later so
    audio still in flight over Wi-Fi isn't lost.

    A re-press while a release is still pending fires that release at once (end, up),
    then begins again. The robot mic's begin() clears its buffer before the orchestrator
    takes the first clip on that "up", so a double press within `delay` deliberately drops
    the first clip: the orchestrator sees it as an ignored tap, and the second press is
    the turn.

    `presses` counts every press (the key's and the dashboard's "down", and a wake through
    new_press()), so the dashboard can tell that its own press has been taken over."""

    def __init__(
        self, switch: DeviceSwitch, events: asyncio.Queue[str], delay: float = RELEASE_DELAY
    ) -> None:
        self._switch, self._events, self._delay = switch, events, delay
        self._pending: list[tuple[asyncio.TimerHandle, Robot]] = []  # one delayed release
        self.presses = 0

    def new_press(self) -> None:
        """Something else started a question (a wake): earlier presses are over."""
        self.presses += 1

    def _release(self, robot: Robot) -> None:
        self._pending.clear()
        if self._switch.robot is robot:
            robot.mic.end()
        self._events.put_nowait("up")  # always, so the orchestrator never stays listening

    def __call__(self, event: str) -> None:
        if event == "down":
            self.presses += 1
        if self._pending:  # fire a delayed release now, so the order stays down/up/down
            handle, old = self._pending[0]
            handle.cancel()
            self._release(old)
        robot = self._switch.robot
        if robot is None:
            self._events.put_nowait(event)
        elif event == "down":
            robot.mic.begin()
            self._events.put_nowait("down")
        else:
            handle = asyncio.get_running_loop().call_later(self._delay, self._release, robot)
            self._pending.append((handle, robot))


def key_handler(
    switch: DeviceSwitch, events: asyncio.Queue[str], delay: float = RELEASE_DELAY
) -> KeyHandler:
    """The push-to-talk key's handler: see KeyHandler."""
    return KeyHandler(switch, events, delay)


def dashboard_control(on_key: KeyHandler, events: asyncio.Queue[str]) -> Callable[[str], None]:
    """The Live tab's buttons (on the event loop): Talk's "down" and "up" go through the
    key's handler, so a robot's release delay applies exactly as for the key; "stop" and
    "forget" go straight onto the orchestrator's queue. Anything else is a ValueError.

    A page release (or the dashboard's 60 s cap, or its socket closing) only lets go of
    the page's own press: if any press or wake came after it, the release is stale and
    dropped, so it can never cut off the key's question or a wake question. Every
    dashboard tab shares this one hold (accepted: it's one user on one PC)."""
    held: list[int] = []  # the press id of the page's held Talk, if any

    def control(event: str) -> None:
        if event == "down":
            held.clear()
            on_key("down")
            held.append(on_key.presses)
        elif event == "up":
            if not held:
                log.debug("Dashboard: Talk release with no press held; ignored")
                return
            press = held.pop()
            if press != on_key.presses:
                log.debug("Dashboard: stale Talk release (taken over); ignored")
                return
            on_key("up")
        elif event in ("stop", "forget"):
            events.put_nowait(event)
        else:
            raise ValueError(f"Unknown control {event!r}")

    return control


if __name__ == "__main__":
    sys.exit(main())
