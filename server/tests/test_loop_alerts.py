"""Timer alerts in the voice loop: queued on the loop, played as a turn of their own
(the chime, then a canned line) once CARL is idle, never remembered."""

import asyncio
import logging
import threading

from test_loop import ONE_SECOND, FakeChat, FakeClock, FakeMic, FakeSpeaker, FakeSynth, make, until

import desk_buddy.loop as loop_module
from desk_buddy.brain.personality import GREETING
from desk_buddy.loop import ALERT_MAX_WAIT, WELCOME_KIND, WELCOME_MAX_WAIT, HandsFree, State
from desk_buddy.timers import ALERT_EMOTION, Alert
from desk_buddy.tools.confirm import Confirmations, PendingAction
from desk_buddy.vad import Event

CHIME = b"CHIME"  # FakeSpeaker decodes what it plays
PASTA = Alert("timer", "Your 15-minute pasta timer is done.")
BREAK = Alert("pomodoro", "Break time: 5 minutes.")
REPLY = ["Hello there.", "How are you?"]


class Bus:
    def __init__(self):
        self.events: list[tuple[str, dict]] = []

    def publish(self, type_, **fields):
        self.events.append((type_, fields))

    def of(self, kind):
        return [fields for type_, fields in self.events if type_ == kind]


def rig(**overrides):
    overrides.setdefault("chime", CHIME)
    overrides.setdefault("bus", Bus())
    overrides.setdefault("clock", FakeClock())
    return make(**overrides)  # parts has the chime, bus and clock too


async def settle(orch):
    """Until nothing is posted and no turn runs (an alert started from IDLE included)."""
    await until(lambda: not orch._posting and (orch._turn is None or orch._turn.done()))


def test_an_alert_plays_at_once_when_idle_and_is_not_remembered():
    orch, parts, states = rig()

    async def scenario():
        orch.queue_alert(PASTA)  # before run(): the _post fallback
        await settle(orch)

    asyncio.run(scenario())
    speaker = parts["speaker"]
    assert speaker.played == ["CHIME", PASTA.text]
    assert speaker.tokens == [0, 0]
    assert parts["emotions"] == [ALERT_EMOTION] == ["happy"]
    assert parts["bus"].of("line") == [{"text": PASTA.text, "emotion": "happy", "alert": "timer"}]
    assert states == [State.SPEAKING, State.IDLE]
    assert parts["conversation"].messages() == []
    assert ALERT_MAX_WAIT == 60.0


def test_queue_alert_logs_it(caplog):
    orch, _, _ = rig()

    async def scenario():
        with caplog.at_level(logging.INFO, logger="desk_buddy.loop"):
            orch.queue_alert(PASTA)
            await settle(orch)

    asyncio.run(scenario())
    assert f"Alert queued: {PASTA.text}" in caplog.text
    assert f"CARL [happy]: {PASTA.text}" in caplog.text


def test_an_alert_waits_while_the_key_is_held_and_plays_after_the_reply():
    orch, parts, states = rig()

    async def scenario():
        await orch.handle("down")
        orch.queue_alert(PASTA)
        await settle(orch)
        assert parts["speaker"].played == []
        assert orch.state is State.LISTENING
        await orch.handle("up")
        await settle(orch)

    asyncio.run(scenario())
    assert parts["speaker"].played == [*REPLY, "CHIME", PASTA.text]
    assert states[-1] is State.IDLE
    # The reply is remembered; the alert isn't.
    assert [m["role"] for m in parts["conversation"].messages()] == ["user", "assistant"]
    assert PASTA.text not in str(parts["conversation"].messages())


def test_an_alert_waits_while_thinking():
    orch, parts, _ = rig()

    async def scenario():
        await orch.handle("down")
        await orch.handle("up")
        assert orch.state is State.THINKING
        orch.queue_alert(PASTA)
        await settle(orch)

    asyncio.run(scenario())
    assert parts["speaker"].played == [*REPLY, "CHIME", PASTA.text]


def test_an_alert_waits_for_a_canned_line():
    orch, parts, _ = rig()

    async def scenario():
        assert orch.say(GREETING)
        orch.queue_alert(PASTA)
        await settle(orch)

    asyncio.run(scenario())
    assert parts["speaker"].played == [GREETING.text, "CHIME", PASTA.text]


def test_an_alert_waits_for_a_canned_line_that_failed():
    """A greeting that couldn't be synthesised never left IDLE; the alert still plays."""

    class Synth(FakeSynth):
        def synthesize(self, text):
            if text == GREETING.text:
                raise RuntimeError("no voice")
            return super().synthesize(text)

    orch, parts, _ = rig(synthesizer=Synth())

    async def scenario():
        assert orch.say(GREETING)
        orch.queue_alert(PASTA)
        await settle(orch)

    asyncio.run(scenario())
    assert parts["speaker"].played == ["CHIME", PASTA.text]


def _recording(orch):
    handled = []
    handle = orch.handle

    async def recording(event):
        handled.append(event)
        await handle(event)

    orch.handle = recording
    return handled


def test_a_key_press_queued_before_the_alert_wins():
    orch, parts, _ = rig()
    events: asyncio.Queue[str] = asyncio.Queue()
    handled = _recording(orch)

    async def scenario():
        task = asyncio.create_task(orch.run(events))
        await until(lambda: orch._events is not None)
        events.put_nowait("down")
        orch.queue_alert(PASTA)
        await until(lambda: handled == ["down", "alert"])
        await settle(orch)
        assert orch.state is State.LISTENING
        assert parts["speaker"].played == []
        events.put_nowait("up")
        await until(lambda: len(parts["speaker"].played) == 4)
        task.cancel()

    asyncio.run(scenario())
    assert parts["speaker"].played == [*REPLY, "CHIME", PASTA.text]


class HandsFreeMic(FakeMic):
    def __init__(self):
        super().__init__(ONE_SECOND)
        self.on_frame = None

    def begin_hands_free(self, on_frame):
        self.on_frame = on_frame
        return True

    def end_hands_free(self, *, keep_recording=False):
        self.on_frame = None


class ScriptedEndpointer:
    def __init__(self, script):
        self.script = script

    def feed(self, pcm):
        return self.script.pop(0) if self.script else None


def hands_free_rig(**overrides):
    script: list[Event] = []
    mic = HandsFreeMic()
    orch, parts, states = rig(
        mic=mic,
        hands_free=lambda: HandsFree(follow_up_delay=0.0),
        endpointer=lambda **kw: ScriptedEndpointer(script),
        **overrides,
    )
    return orch, parts, states, mic, script


async def end_recording(mic, script, event):
    script.append(event)
    mic.on_frame(b"\x00\x00")


def test_a_wake_queued_before_the_alert_wins():
    orch, parts, _, _, _ = hands_free_rig()
    events: asyncio.Queue[str] = asyncio.Queue()
    handled = _recording(orch)

    async def scenario():
        task = asyncio.create_task(orch.run(events))
        await until(lambda: orch._events is not None)
        events.put_nowait("wake 0.9")
        orch.queue_alert(PASTA)
        await until(lambda: handled == ["wake 0.9", "alert"])
        await settle(orch)
        task.cancel()

    asyncio.run(scenario())
    assert orch.state is State.LISTENING
    assert parts["speaker"].played == []


def test_a_key_press_cuts_the_alert_off_and_it_is_not_replayed():
    speaker = FakeSpeaker(block=True)
    orch, parts, _ = rig(speaker=speaker)

    async def scenario():
        orch.queue_alert(PASTA)
        assert await asyncio.to_thread(speaker.started.wait, 2)
        await orch.handle("down")
        assert speaker.stops == 1
        await orch.handle("up")
        await settle(orch)

    asyncio.run(scenario())
    assert speaker.played == ["CHIME", *REPLY]


def test_stop_ends_the_alert_with_no_replay():
    speaker = FakeSpeaker(block=True)
    orch, parts, states = rig(speaker=speaker)

    async def scenario():
        orch.queue_alert(PASTA)
        assert await asyncio.to_thread(speaker.started.wait, 2)
        await orch.handle("stop")
        await settle(orch)

    asyncio.run(scenario())
    assert speaker.played == ["CHIME"]
    assert states[-1] is State.IDLE


def test_stop_while_an_alert_waits_plays_it_after():
    orch, parts, _ = rig()

    async def scenario():
        await orch.handle("down")
        orch.queue_alert(PASTA)
        await orch.handle("stop")
        await settle(orch)

    asyncio.run(scenario())
    assert parts["speaker"].played == ["CHIME", PASTA.text]


class HookChat(FakeChat):
    """Runs `hook` (on the loop) while the reply streams."""

    def __init__(self, hook):
        super().__init__()
        self.hook = hook

    async def stream_reply(self, history, text):
        self.hook()
        async for delta in super().stream_reply(history, text):
            yield delta


def test_an_alert_waits_through_the_follow_up_window():
    holder = {}
    orch, parts, states, mic, script = hands_free_rig(
        chat=HookChat(lambda: holder["orch"].queue_alert(PASTA))
    )
    holder["orch"] = orch

    async def scenario():
        await orch.handle("wake 0.9")
        await end_recording(mic, script, Event.END)
        await until(lambda: states[-1] is State.LISTENING and len(states) > 3)
        await settle(orch)
        assert parts["speaker"].played == REPLY  # the window is open, no alert yet
        await end_recording(mic, script, Event.NO_SPEECH)
        await settle(orch)

    asyncio.run(scenario())
    assert parts["speaker"].played == [*REPLY, "CHIME", PASTA.text]
    assert states[-4:] == [State.LISTENING, State.IDLE, State.SPEAKING, State.IDLE]


def test_an_alert_that_waited_60_s_takes_the_place_of_the_follow_up(caplog):
    holder = {}
    clock = FakeClock()

    def hook():
        holder["orch"].queue_alert(PASTA)
        clock.now += ALERT_MAX_WAIT

    orch, parts, states, mic, script = hands_free_rig(chat=HookChat(hook), clock=clock)
    holder["orch"] = orch

    async def scenario():
        with caplog.at_level(logging.INFO, logger="desk_buddy.loop"):
            await orch.handle("wake 0.9")
            await end_recording(mic, script, Event.END)
            await until(lambda: len(parts["speaker"].played) == 4)
            await settle(orch)

    asyncio.run(scenario())
    assert parts["speaker"].played == [*REPLY, "CHIME", PASTA.text]
    assert states == [
        State.LISTENING,
        State.THINKING,
        State.SPEAKING,
        State.IDLE,
        State.SPEAKING,
        State.IDLE,
    ]
    assert "No follow-up: an alert has waited 60 s" in caplog.text


def test_one_waiting_alert_per_kind_oldest_first():
    orch, parts, _ = rig()
    clock = parts["clock"]

    async def scenario():
        await orch.handle("down")
        orch.queue_alert(Alert("timer", "Old timer."))
        clock.now += 1
        orch.queue_alert(BREAK)
        clock.now += 1
        orch.queue_alert(PASTA)  # replaces the old timer alert, and goes to the back
        await orch.handle("stop")
        await settle(orch)

    asyncio.run(scenario())
    assert parts["speaker"].played == ["CHIME", BREAK.text, "CHIME", PASTA.text]


def test_a_synth_failure_plays_only_the_chime(caplog):
    class Synth(FakeSynth):
        def synthesize(self, text):
            raise RuntimeError("no voice")

    orch, parts, states = rig(synthesizer=Synth())

    async def scenario():
        orch.queue_alert(PASTA)
        await settle(orch)

    asyncio.run(scenario())
    assert parts["speaker"].played == ["CHIME"]
    assert states == [State.SPEAKING, State.IDLE]
    assert "no voice" in caplog.text


def test_an_empty_chime_plays_only_the_line():
    orch, parts, _ = rig(chime=b"")

    async def scenario():
        orch.queue_alert(PASTA)
        await settle(orch)

    asyncio.run(scenario())
    assert parts["speaker"].played == [PASTA.text]


def test_an_alert_event_with_nothing_waiting_does_nothing():
    orch, parts, states = rig()
    asyncio.run(orch.handle("alert"))
    assert parts["speaker"].played == [] and states == []


class GatedSynth(FakeSynth):
    """Holds the first synthesis of `text` until released."""

    def __init__(self, text):
        self.text, self.held = text, 1
        self.started, self.release = threading.Event(), threading.Event()

    def synthesize(self, text):
        if text == self.text and self.held:
            self.held -= 1
            self.started.set()
            self.release.wait(5)
        return super().synthesize(text)


class GateSpeaker(FakeSpeaker):
    """Blocks every play until the next stop()."""

    def __init__(self):
        super().__init__(block=True)

    def play(self, pcm, token):
        self._release.clear()
        super().play(pcm, token)


def test_the_alert_leaves_idle_at_once_and_chimes_while_the_line_is_synthesized():
    synth = GatedSynth(PASTA.text)
    orch, parts, states = rig(synthesizer=synth)

    async def scenario():
        orch.queue_alert(PASTA)
        assert await asyncio.to_thread(synth.started.wait, 2)
        await until(lambda: parts["speaker"].played == ["CHIME"])
        assert orch.state is State.SPEAKING  # a wake now isn't silently dropped
        synth.release.set()
        await settle(orch)

    asyncio.run(scenario())
    assert parts["speaker"].played == ["CHIME", PASTA.text]
    assert parts["speaker"].tokens == [0, 0]
    assert states == [State.SPEAKING, State.IDLE]


def test_a_reset_while_the_line_is_synthesized_puts_the_alert_back():
    synth = GatedSynth(PASTA.text)
    orch, parts, states = rig(synthesizer=synth)

    async def scenario():
        orch.queue_alert(PASTA)
        assert await asyncio.to_thread(synth.started.wait, 2)
        await orch.handle("reset")  # a robot connected
        synth.release.set()
        await settle(orch)

    asyncio.run(scenario())
    assert parts["speaker"].played == ["CHIME", "CHIME", PASTA.text]
    assert states[-1] is State.IDLE


def test_a_reset_during_the_chime_puts_the_alert_back_first_with_its_queue_time():
    speaker = FakeSpeaker(block=True)
    orch, parts, _ = rig(speaker=speaker)
    clock = parts["clock"]

    async def scenario():
        orch.queue_alert(PASTA)
        assert await asyncio.to_thread(speaker.started.wait, 2)
        clock.now += 5
        orch.queue_alert(BREAK)  # waits behind it
        await orch.handle("reset")
        assert [(t, a) for t, a, *_ in orch._alerts] == [(0.0, PASTA), (5.0, BREAK)]
        await settle(orch)

    asyncio.run(scenario())
    assert speaker.played == ["CHIME", "CHIME", PASTA.text, "CHIME", BREAK.text]


def test_an_alert_cut_off_by_two_resets_is_dropped(caplog):
    speaker = GateSpeaker()
    orch, parts, states = rig(speaker=speaker)

    async def scenario():
        with caplog.at_level(logging.INFO, logger="desk_buddy.loop"):
            orch.queue_alert(PASTA)
            await until(lambda: speaker.played == ["CHIME"])
            await orch.handle("reset")
            await until(lambda: speaker.played == ["CHIME", "CHIME"])
            await orch.handle("reset")
            await settle(orch)

    asyncio.run(scenario())
    assert speaker.played == ["CHIME", "CHIME"]
    assert orch._alerts == [] and states[-1] is State.IDLE
    assert "Alert put back" in caplog.text and "Alert dropped" in caplog.text


def test_a_key_press_during_synthesis_uses_the_alert_up():
    synth = GatedSynth(PASTA.text)
    orch, parts, _ = rig(synthesizer=synth)

    async def scenario():
        orch.queue_alert(PASTA)
        assert await asyncio.to_thread(synth.started.wait, 2)
        await orch.handle("down")
        synth.release.set()
        await orch.handle("up")
        await settle(orch)

    asyncio.run(scenario())
    assert parts["speaker"].played == ["CHIME", *REPLY]


def test_forget_during_synthesis_uses_the_alert_up():
    synth = GatedSynth(PASTA.text)
    orch, parts, _ = rig(synthesizer=synth)

    async def scenario():
        orch.queue_alert(PASTA)
        assert await asyncio.to_thread(synth.started.wait, 2)
        await orch.handle("forget")
        synth.release.set()
        await settle(orch)

    asyncio.run(scenario())
    assert PASTA.text not in parts["speaker"].played
    assert parts["speaker"].played.count("CHIME") == 1


class YesChat(FakeChat):
    """The first question proposes an action that needs a yes (the server then asks),
    and queues an alert that has already waited ALERT_MAX_WAIT."""

    def __init__(self, hook, confirmations):
        super().__init__()
        self.hook, self.confirmations = hook, confirmations

    async def stream_reply(self, history, text):
        if not self.prompts:
            self.hook()
            self.confirmations.propose(
                PendingAction("open_search_result", "{}", "{}", "the page on bbc.co.uk", str)
            )
        async for delta in super().stream_reply(history, text):
            yield delta


def test_a_waiting_yes_keeps_the_follow_up_window_over_an_old_alert(caplog):
    holder = {}
    clock = FakeClock()
    confirmations = Confirmations()

    def hook():
        holder["orch"].queue_alert(PASTA)
        clock.now += ALERT_MAX_WAIT

    orch, parts, states, mic, script = hands_free_rig(
        chat=YesChat(hook, confirmations), clock=clock, confirmations=confirmations
    )
    holder["orch"] = orch
    ask = "Shall I open the page on bbc.co.uk?"

    async def scenario():
        await orch.handle("wake 0.9")
        await end_recording(mic, script, Event.END)
        await until(lambda: states[-1] is State.LISTENING and len(states) > 3)
        await settle(orch)
        assert parts["speaker"].played == [*REPLY, ask]  # the window is open, no alert
        assert confirmations.pending is not None and confirmations.pending.armed
        await end_recording(mic, script, Event.NO_SPEECH)
        await settle(orch)

    asyncio.run(scenario())
    assert parts["speaker"].played == [*REPLY, ask, "CHIME", PASTA.text]


def test_a_failed_synth_with_no_chime_warns_with_the_alerts_kind(caplog):
    class Synth(FakeSynth):
        def synthesize(self, text):
            raise RuntimeError("no voice")

    orch, parts, _ = rig(synthesizer=Synth(), chime=b"")

    async def scenario():
        with caplog.at_level(logging.WARNING, logger="desk_buddy.loop"):
            orch.queue_alert(PASTA)
            await settle(orch)

    asyncio.run(scenario())
    assert parts["speaker"].played == []
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("timer alert played nothing" in m for m in warnings)
    assert orch._alerts == []  # used up


def test_queue_alert_never_raises(monkeypatch):
    orch, _, _ = rig()

    def broken(event):
        raise RuntimeError("no loop")

    monkeypatch.setattr(orch, "_post", broken)
    orch.queue_alert(PASTA)  # logged, not raised
    assert loop_module.ALERT_MAX_WAIT == ALERT_MAX_WAIT


# --- The welcome-back line: an alert with no chime and its own emotion ---

WELCOME = "Welcome back."


def test_alerts_chime_and_are_happy_by_default():
    assert PASTA.chime is True and PASTA.emotion == ALERT_EMOTION == "happy"
    assert Alert("welcome", "Hi.", chime=False, emotion="curious").emotion == "curious"


def test_welcome_back_plays_with_no_chime_and_the_lines_emotion():
    orch, parts, states = rig()

    async def scenario():
        orch.welcome_back()
        await settle(orch)

    asyncio.run(scenario())
    assert parts["speaker"].played == [WELCOME]
    assert parts["emotions"] == ["happy"]
    assert parts["bus"].of("line") == [{"text": WELCOME, "emotion": "happy", "alert": "welcome"}]
    assert states == [State.SPEAKING, State.IDLE]
    assert parts["conversation"].messages() == []


def test_welcome_back_uses_the_edited_line():
    from desk_buddy.brain.personality import DEFAULT_LINES, Line, Personality

    lines = dict(DEFAULT_LINES, welcome_back=Line("curious", "Oh, hello again."))
    orch, parts, _ = rig(personality=lambda: Personality(lines=lines))

    async def scenario():
        orch.welcome_back()
        await settle(orch)

    asyncio.run(scenario())
    assert parts["speaker"].played == ["Oh, hello again."]
    assert parts["emotions"] == ["curious"]


def test_welcome_back_with_an_emotion_no_longer_usable_is_neutral(tmp_path):
    from desk_buddy.brain.emotion import EMOTIONS
    from desk_buddy.personality_store import PersonalityStore

    path = tmp_path / "personality.json"
    path.write_text(
        '{"lines": {"welcome_back": {"text": "Hey there.", "emotion": "giddy"}}}',
        encoding="utf-8",
    )
    store = PersonalityStore(path, names=lambda: EMOTIONS)
    orch, parts, _ = rig(personality=store.current)

    async def scenario():
        orch.welcome_back()
        await settle(orch)

    asyncio.run(scenario())
    assert parts["speaker"].played == ["Hey there."]
    assert parts["emotions"] == ["neutral"]


def test_no_welcome_while_the_key_is_held(caplog):
    orch, parts, _ = rig()

    async def scenario():
        with caplog.at_level(logging.INFO, logger="desk_buddy.loop"):
            await orch.handle("down")
            orch.welcome_back()
            assert orch._alerts == []
            await orch.handle("up")
            await settle(orch)

    asyncio.run(scenario())
    assert parts["speaker"].played == REPLY
    assert "Welcome back skipped: CARL is listening" in caplog.text


def test_no_welcome_while_thinking_or_speaking():
    speaker = FakeSpeaker(block=True)
    orch, parts, _ = rig(speaker=speaker)

    async def scenario():
        await orch.handle("down")
        await orch.handle("up")
        assert orch.state is State.THINKING
        orch.welcome_back()
        assert await asyncio.to_thread(speaker.started.wait, 2)
        assert orch.state is State.SPEAKING
        orch.welcome_back()
        assert orch._alerts == []
        speaker.stop()
        await settle(orch)

    asyncio.run(scenario())
    assert WELCOME not in speaker.played


def test_no_welcome_during_a_wake_recording():
    orch, parts, _, _, _ = hands_free_rig()

    async def scenario():
        await orch.handle("wake 0.9")
        assert orch.state is State.LISTENING
        orch.welcome_back()

    asyncio.run(scenario())
    assert orch._alerts == []


def test_no_welcome_while_a_timer_alert_plays():
    """The user arrived while CARL was speaking (the alert), so a greeting would be stale."""
    speaker = FakeSpeaker(block=True)
    orch, parts, _ = rig(speaker=speaker)

    async def scenario():
        orch.queue_alert(PASTA)
        assert await asyncio.to_thread(speaker.started.wait, 2)
        orch.welcome_back()
        assert orch._alerts == []
        speaker.stop()
        await settle(orch)

    asyncio.run(scenario())
    assert WELCOME not in speaker.played


def test_a_welcome_queued_while_idle_plays_and_is_not_remembered():
    orch, parts, _ = rig()

    async def scenario():
        await orch.handle("down")
        await orch.handle("up")
        await settle(orch)
        assert orch.state is State.IDLE
        orch.welcome_back()
        await settle(orch)

    asyncio.run(scenario())
    assert parts["speaker"].played == [*REPLY, WELCOME]
    assert WELCOME not in str(parts["conversation"].messages())


def waiting_welcome(orch):
    """Queue the welcome while idle, holding back its "alert" event: the moment when
    another event (a key press, a wake, Stop) is already ahead of it in the queue."""
    post = orch._post
    orch._post = lambda event: None
    try:
        orch.welcome_back()
    finally:
        orch._post = post
    assert [a.kind for _, a, *_ in orch._alerts][-1:] == [WELCOME_KIND]


def test_a_key_press_stops_welcome_back():
    speaker = FakeSpeaker(block=True)
    orch, parts, _ = rig(speaker=speaker)

    async def scenario():
        orch.welcome_back()
        assert await asyncio.to_thread(speaker.started.wait, 2)
        await orch.handle("down")
        assert speaker.stops == 1
        await orch.handle("up")
        await settle(orch)

    asyncio.run(scenario())
    assert speaker.played == [WELCOME, *REPLY]


def test_welcome_back_is_never_put_back_after_a_reset():
    synth = GatedSynth(WELCOME)
    orch, parts, states = rig(synthesizer=synth)

    async def scenario():
        orch.welcome_back()
        assert await asyncio.to_thread(synth.started.wait, 2)
        await orch.handle("reset")  # a robot connected
        synth.release.set()
        await settle(orch)

    asyncio.run(scenario())
    assert parts["speaker"].played == []
    assert orch._alerts == [] and states[-1] is State.IDLE


def test_a_reset_puts_a_timer_back_ahead_of_a_waiting_welcome():
    speaker = FakeSpeaker(block=True)
    orch, parts, _ = rig(speaker=speaker)

    async def scenario():
        orch.queue_alert(PASTA)
        assert await asyncio.to_thread(speaker.started.wait, 2)
        orch._alerts.append((0.0, Alert(WELCOME_KIND, WELCOME, chime=False, optional=True), False))
        await orch.handle("reset")
        assert [a.kind for _, a, *_ in orch._alerts] == ["timer", "welcome"]
        await settle(orch)

    asyncio.run(scenario())
    assert speaker.played == ["CHIME", "CHIME", PASTA.text, WELCOME]


def test_the_welcome_is_an_optional_alert():
    assert WELCOME_KIND == "welcome" and WELCOME_MAX_WAIT == 15.0
    assert PASTA.optional is False and BREAK.optional is False
    orch, _, _ = rig()
    waiting_welcome(orch)
    [(_, alert, _)] = orch._alerts
    assert (alert.kind, alert.chime, alert.optional) == (WELCOME_KIND, False, True)


def test_a_key_press_drops_a_waiting_welcome():
    orch, parts, _ = rig()

    async def scenario():
        waiting_welcome(orch)
        await orch.handle("down")
        assert orch._alerts == []
        await orch.handle("up")
        await settle(orch)

    asyncio.run(scenario())
    assert parts["speaker"].played == REPLY


def test_a_key_press_keeps_a_waiting_timer_alert():
    speaker = FakeSpeaker(block=True)
    orch, parts, _ = rig(speaker=speaker)

    async def scenario():
        await orch.handle("down")
        orch.queue_alert(PASTA)
        await orch.handle("up")
        assert await asyncio.to_thread(speaker.started.wait, 2)  # the reply plays
        await orch.handle("down")  # cuts it off; the timer alert stays
        assert [a.kind for _, a, *_ in orch._alerts] == ["timer"]
        await orch.handle("up")
        await settle(orch)

    asyncio.run(scenario())
    assert speaker.played[-2:] == ["CHIME", PASTA.text]


def test_a_wake_drops_a_waiting_welcome():
    orch, parts, _, _, _ = hands_free_rig()

    async def scenario():
        waiting_welcome(orch)
        orch._alerts.append((0.0, PASTA, False))
        await orch.handle("wake 0.9")

    asyncio.run(scenario())
    assert orch.state is State.LISTENING
    assert [a.kind for _, a, *_ in orch._alerts] == ["timer"]


def test_stop_drops_a_waiting_welcome():
    orch, parts, _ = rig()

    async def scenario():
        waiting_welcome(orch)
        await orch.handle("stop")
        await settle(orch)

    asyncio.run(scenario())
    assert parts["speaker"].played == []
    assert orch._alerts == []


def test_forget_drops_a_waiting_welcome():
    from desk_buddy.brain.personality import FORGET_LINE

    orch, parts, _ = rig()

    async def scenario():
        waiting_welcome(orch)
        await orch.handle("forget")
        await settle(orch)

    asyncio.run(scenario())
    assert parts["speaker"].played == [FORGET_LINE.text]


def test_a_welcome_that_waited_too_long_is_dropped_not_played(caplog):
    orch, parts, _ = rig()
    clock = parts["clock"]

    async def scenario():
        with caplog.at_level(logging.INFO, logger="desk_buddy.loop"):
            waiting_welcome(orch)
            clock.now += WELCOME_MAX_WAIT + 0.1
            await orch.handle("alert")
            await settle(orch)

    asyncio.run(scenario())
    assert parts["speaker"].played == []
    assert orch._alerts == []
    assert "Alert dropped (waited too long)" in caplog.text


def test_a_welcome_just_inside_its_wait_still_plays():
    orch, parts, _ = rig()
    clock = parts["clock"]

    async def scenario():
        waiting_welcome(orch)
        clock.now += WELCOME_MAX_WAIT - 0.1
        await orch.handle("alert")
        await settle(orch)

    asyncio.run(scenario())
    assert parts["speaker"].played == [WELCOME]


# A welcome can't be queued during a turn any more, so these put one in the queue
# directly: the follow-up rule must still ignore an optional alert.

OLD_WELCOME = Alert(WELCOME_KIND, WELCOME, chime=False, optional=True)


def test_a_waiting_welcome_never_takes_the_follow_up_window():
    holder = {}
    clock = FakeClock()

    def hook():
        holder["orch"]._alerts.append((clock.now, OLD_WELCOME, False))
        clock.now += ALERT_MAX_WAIT

    orch, parts, states, mic, script = hands_free_rig(chat=HookChat(hook), clock=clock)
    holder["orch"] = orch

    async def scenario():
        await orch.handle("wake 0.9")
        await end_recording(mic, script, Event.END)
        await until(lambda: states[-1] is State.LISTENING and len(states) > 3)
        await settle(orch)
        assert parts["speaker"].played == REPLY  # the window opened
        await end_recording(mic, script, Event.NO_SPEECH)
        await settle(orch)

    asyncio.run(scenario())
    assert parts["speaker"].played == REPLY  # by then the welcome was too old


def test_an_old_timer_alert_behind_a_welcome_still_takes_the_follow_up_window(caplog):
    holder = {}
    clock = FakeClock()

    def hook():
        holder["orch"]._alerts.append((clock.now, OLD_WELCOME, False))
        holder["orch"].queue_alert(PASTA)
        clock.now += ALERT_MAX_WAIT

    orch, parts, states, mic, script = hands_free_rig(chat=HookChat(hook), clock=clock)
    holder["orch"] = orch

    async def scenario():
        with caplog.at_level(logging.INFO, logger="desk_buddy.loop"):
            await orch.handle("wake 0.9")
            await end_recording(mic, script, Event.END)
            await until(lambda: PASTA.text in parts["speaker"].played)
            await settle(orch)

    asyncio.run(scenario())
    assert parts["speaker"].played == [*REPLY, "CHIME", PASTA.text]
    assert State.LISTENING not in states[1:]
    assert "No follow-up: an alert has waited 60 s" in caplog.text


def test_a_newer_timer_alert_behind_an_old_welcome_lets_the_window_open():
    holder = {}
    clock = FakeClock()

    def hook():
        holder["orch"]._alerts.append((clock.now, OLD_WELCOME, False))
        clock.now += ALERT_MAX_WAIT
        holder["orch"].queue_alert(PASTA)  # waited 0 s

    orch, parts, states, mic, script = hands_free_rig(chat=HookChat(hook), clock=clock)
    holder["orch"] = orch

    async def scenario():
        await orch.handle("wake 0.9")
        await end_recording(mic, script, Event.END)
        await until(lambda: states[-1] is State.LISTENING and len(states) > 3)
        await settle(orch)
        assert parts["speaker"].played == REPLY
        await end_recording(mic, script, Event.NO_SPEECH)
        await settle(orch)

    asyncio.run(scenario())
    assert parts["speaker"].played == [*REPLY, "CHIME", PASTA.text]


def test_cancel_welcome_removes_it_and_leaves_timer_alerts_alone():
    orch, parts, _ = rig()

    async def scenario():
        waiting_welcome(orch)
        await orch.handle("down")
        orch.queue_alert(PASTA)
        orch._alerts.append((0.0, OLD_WELCOME, False))
        orch.queue_alert(BREAK)
        orch.cancel_welcome()
        assert [a.kind for _, a, *_ in orch._alerts] == ["timer", "pomodoro"]
        orch.cancel_welcome()  # nothing waiting: nothing happens
        await orch.handle("stop")
        await settle(orch)

    asyncio.run(scenario())
    assert parts["speaker"].played == ["CHIME", PASTA.text, "CHIME", BREAK.text]


def test_cancel_welcome_withdraws_one_queued_while_idle():
    orch, parts, _ = rig()

    async def scenario():
        waiting_welcome(orch)
        orch.cancel_welcome()
        await orch.handle("alert")
        await settle(orch)

    asyncio.run(scenario())
    assert parts["speaker"].played == [] and orch._alerts == []


def test_cancel_welcome_never_raises():
    orch, _, _ = rig()
    orch._alerts = None  # broken
    orch.cancel_welcome()  # logged, not raised
