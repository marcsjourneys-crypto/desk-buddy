import asyncio
import logging
import threading

import pytest
from fastapi import WebSocketDisconnect

from desk_buddy import expressions
from desk_buddy.audio import BYTES_PER_SECOND, CHUNK_BYTES
from desk_buddy.link.robot import ROBOT_CHUNK_BYTES, RobotLink, RobotMic, RobotPlayer
from desk_buddy.timers import ChestState


class FakeWebSocket:
    def __init__(self, fail_after: int | None = None, error: Exception | None = None):
        self.sent, self.closed_with = [], None
        self.fail_after = fail_after
        self.error = error or ConnectionError("socket gone")

    async def _record(self, item):
        if self.fail_after is not None and len(self.sent) >= self.fail_after:
            raise self.error
        self.sent.append(item)

    async def send_bytes(self, data):
        await self._record(data)

    async def send_json(self, data):
        await self._record(data)

    async def close(self, code=1000):
        self.closed_with = code


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.slept = []

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


def make_player(**kw):
    sent, clock = [], FakeClock()
    player = RobotPlayer(sent.append, clock=clock.clock, sleep=clock.sleep, **kw)
    return player, sent, clock


def test_mic_buffers_only_between_begin_and_end():
    mic = RobotMic()
    mic.feed(b"\x01\x00")  # before begin: dropped
    mic.begin()
    mic.feed(b"\x02\x00" * 4)
    mic.feed(b"\x03")  # odd length: dropped
    mic.end()
    mic.feed(b"\x04\x00")  # after end: dropped
    mic.start()  # orchestrator's start() must not clear what begin() captured
    assert mic.stop() == b"\x02\x00" * 4
    assert mic.stop() == b""


def test_mic_begin_clears_old_audio():
    mic = RobotMic()
    mic.begin()
    mic.feed(b"\x01\x00")
    mic.begin()
    mic.feed(b"\x02\x00")
    assert mic.stop() == b"\x02\x00"


def test_mic_stop_takes_the_buffer_but_does_not_end_recording():
    # A fast re-press: the orchestrator handles the first "up" (stop) after the link has
    # already begun the second clip. The second clip's start must not be lost.
    mic = RobotMic()
    mic.begin()
    mic.feed(b"\x01\x00")
    assert mic.stop() == b"\x01\x00"
    mic.feed(b"\x02\x00")  # still recording: begin() was not followed by end()
    assert mic.stop() == b"\x02\x00"
    mic.end()
    mic.feed(b"\x03\x00")
    assert mic.stop() == b""


def test_mic_is_capped():
    mic = RobotMic(max_seconds=0.01)
    mic.begin()
    mic.feed(b"\x00" * BYTES_PER_SECOND)
    assert len(mic.stop()) == int(0.01 * BYTES_PER_SECOND)


def test_play_sends_start_chunks_end():
    player, sent, _ = make_player()
    pcm = b"\x01\x00" * (ROBOT_CHUNK_BYTES // 2) * 3  # 300 ms
    player.play(pcm, player.current_token())
    assert sent[0] == {"type": "audio_start", "rate": 16000}
    assert sent[1:4] == [
        pcm[:ROBOT_CHUNK_BYTES],
        pcm[ROBOT_CHUNK_BYTES : 2 * ROBOT_CHUNK_BYTES],
        pcm[2 * ROBOT_CHUNK_BYTES :],
    ]
    assert sent[4] == {"type": "audio_end"}
    assert len(sent) == 5


def test_play_drops_a_trailing_odd_byte():
    player, sent, _ = make_player()
    player.play(b"\x01\x00\x02", player.current_token())
    assert sent[1] == b"\x01\x00"


def test_play_is_paced_to_real_time_with_lead():
    player, sent, clock = make_player(lead=0.2)
    pcm = b"\x00" * BYTES_PER_SECOND  # 1 s
    player.play(pcm, player.current_token())
    # It returns when about `lead` of the sentence is left, so it blocked about 0.8 s.
    assert 0.75 <= clock.now <= 0.85
    assert max(clock.slept) <= 0.02 + 1e-9
    assert sent[-1] == {"type": "audio_end"}


def test_play_never_runs_more_than_lead_ahead():
    sent, clock = [], FakeClock()
    ahead = []

    def send(item):
        sent.append(item)
        if isinstance(item, bytes):
            audio_sent = sum(len(m) for m in sent if isinstance(m, bytes)) / BYTES_PER_SECOND
            ahead.append(audio_sent - clock.now)

    player = RobotPlayer(send, clock=clock.clock, sleep=clock.sleep, lead=0.2)
    player.play(b"\x00" * BYTES_PER_SECOND, player.current_token())
    # A chunk is sent once the previous one is within `lead`, so at most lead + one chunk.
    assert max(ahead) <= 0.2 + ROBOT_CHUNK_BYTES / BYTES_PER_SECOND + 1e-9


def test_robot_frames_are_100_ms():
    # Full-size TCP segments: the ESP32 only queues 6 segments per socket (see robot.py).
    assert ROBOT_CHUNK_BYTES == BYTES_PER_SECOND // 10


def test_stale_token_sends_nothing():
    player, sent, _ = make_player()
    token = player.current_token()
    player.stop()
    sent.clear()
    player.play(b"\x00" * CHUNK_BYTES, token)
    assert sent == []


def test_stop_sends_audio_stop_and_halts_a_play_in_progress():
    sent, stop_after = [], 5

    class StoppingClock(FakeClock):
        def sleep(self, seconds):
            super().sleep(seconds)
            if sum(isinstance(m, bytes) for m in sent) >= stop_after:
                player.stop()

    clock = StoppingClock()
    player = RobotPlayer(sent.append, clock=clock.clock, sleep=clock.sleep)
    player.play(b"\x00" * BYTES_PER_SECOND, player.current_token())
    assert {"type": "audio_stop"} in sent
    assert {"type": "audio_end"} not in sent
    assert sum(isinstance(m, bytes) for m in sent) < 50


def test_close_makes_play_a_no_op():
    player, sent, _ = make_player()
    player.close()
    player.play(b"\x00" * CHUNK_BYTES, player.current_token())
    assert sent == []


def test_stop_bumps_the_token_even_if_send_fails():
    def send(item):
        raise ConnectionError("socket gone")

    player = RobotPlayer(send)
    player.stop()  # must not raise: the orchestrator's interrupt must finish
    assert player.current_token() == 1


def test_stop_after_close_sends_nothing():
    player, sent, _ = make_player()
    player.close()
    player.stop()
    assert sent == []


def test_stop_from_another_thread_is_safe():
    player, sent, _ = make_player()
    threads = [threading.Thread(target=player.stop) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert player.current_token() == 10
    assert sent == [{"type": "audio_stop"}] * 10


def test_link_sends_in_order_from_any_thread_until_closed():
    ws = FakeWebSocket()

    async def run():
        link = RobotLink(ws, asyncio.get_running_loop(), "1.0")
        sender = asyncio.create_task(link.run_sender())
        link.send({"type": "welcome"})
        await asyncio.to_thread(link.send, b"\x01\x00")
        link.send({"type": "audio_end"})
        await asyncio.sleep(0.05)
        await link.close(4003)
        link.send({"type": "late"})  # after close: dropped
        await asyncio.wait_for(sender, 2)
        return link

    link = asyncio.run(run())
    assert ws.sent == [{"type": "welcome"}, b"\x01\x00", {"type": "audio_end"}]
    assert ws.closed_with == 4003
    assert link.closed and link.fw_version == "1.0"


def test_link_close_halts_its_player():
    ws = FakeWebSocket()

    async def run():
        link = RobotLink(ws, asyncio.get_running_loop())
        token = link.player.current_token()
        await link.close()
        link.player.play(b"\x00" * CHUNK_BYTES, token)
        link.player.stop()

    asyncio.run(run())
    assert ws.sent == []


def test_a_failed_send_closes_the_link():
    ws = FakeWebSocket(fail_after=1)

    async def run():
        link = RobotLink(ws, asyncio.get_running_loop())
        sender = asyncio.create_task(link.run_sender())
        link.send({"type": "welcome"})
        link.send({"type": "state", "name": "idle"})
        await asyncio.wait_for(sender, 2)
        return link

    link = asyncio.run(run())
    assert link.closed
    assert ws.sent == [{"type": "welcome"}]
    assert ws.closed_with == 1011


def test_a_full_outbox_closes_the_link_1011(caplog):
    from desk_buddy.link.robot import MAX_OUTBOX

    ws = FakeWebSocket()

    async def run():
        link = RobotLink(ws, asyncio.get_running_loop())  # no sender: nothing drains
        for _ in range(MAX_OUTBOX + 5):
            link.send(b"\x00\x00")
        await asyncio.sleep(0.05)
        assert link.closed
        size = link._outbox.qsize()
        link.send(b"\x00\x00")  # ignored once closed
        await asyncio.sleep(0.01)
        assert link._outbox.qsize() == size
        return link

    asyncio.run(run())
    assert ws.closed_with == 1011
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1


def test_close_does_not_hang_on_a_stalled_peer(monkeypatch):
    import desk_buddy.link.robot as robot_module

    monkeypatch.setattr(robot_module, "CLOSE_TIMEOUT", 0.1)

    class StalledWebSocket(FakeWebSocket):
        async def close(self, code=1000):
            await asyncio.sleep(60)

    async def run():
        link = RobotLink(StalledWebSocket(), asyncio.get_running_loop())
        await asyncio.wait_for(link.close(1011), 2)
        return link

    assert asyncio.run(run()).closed


def test_a_send_to_a_disconnected_robot_is_not_a_warning(caplog):
    ws = FakeWebSocket(fail_after=0, error=WebSocketDisconnect(1001))

    async def run():
        link = RobotLink(ws, asyncio.get_running_loop())
        sender = asyncio.create_task(link.run_sender())
        link.send({"type": "welcome"})
        await asyncio.wait_for(sender, 2)
        return link

    with caplog.at_level(logging.DEBUG, logger="desk_buddy"):
        link = asyncio.run(run())
    assert link.closed
    robot_logs = [r for r in caplog.records if r.name.startswith("desk_buddy")]
    assert robot_logs and all(r.levelno == logging.DEBUG for r in robot_logs)


# --- looks (M9) ---

HAPPY = expressions.BUILTINS[1].look
ASLEEP = expressions.default_library().look("asleep")


def sent_by(looks, *sends):
    """What a link with this `looks` value puts on the socket for each send, and what
    each send returned."""
    ws = FakeWebSocket()

    async def run():
        kw = {} if looks is None else {"looks": looks}
        link = RobotLink(ws, asyncio.get_running_loop(), "1.0", **kw)
        sender = asyncio.create_task(link.run_sender())
        results = [send(link) for send in sends]
        await asyncio.sleep(0.05)
        await link.close()
        await asyncio.wait_for(sender, 2)
        return link, results

    link, results = asyncio.run(run())
    return link, ws.sent, results


def test_a_link_has_no_looks_by_default():
    link, sent, results = sent_by(
        None, lambda link: link.send_look(HAPPY), lambda link: link.send_sleep_look(ASLEEP)
    )
    assert link.looks == 0
    assert sent == [] and results == [False, False]


def test_a_link_without_looks_sends_none():
    _link, sent, results = sent_by(
        0, lambda link: link.send_look(HAPPY), lambda link: link.send_sleep_look(ASLEEP)
    )
    assert sent == [] and results == [False, False]


def test_a_link_with_looks_sends_both():
    link, sent, results = sent_by(
        1, lambda link: link.send_look(HAPPY), lambda link: link.send_sleep_look(ASLEEP)
    )
    assert link.looks == 1
    assert results == [True, True]
    assert sent == [
        {"type": "look", **HAPPY.to_json()},
        {"type": "sleep_look", **ASLEEP.to_json()},
    ]


def test_a_bad_look_raises_before_anything_is_sent():
    ws = FakeWebSocket()

    async def run():
        link = RobotLink(ws, asyncio.get_running_loop(), looks=1)
        sender = asyncio.create_task(link.run_sender())
        with pytest.raises(ValueError):
            link.send_look({"kind": "shape"})
        with pytest.raises(ValueError):
            link.send_sleep_look({"kind": "shape"})
        await asyncio.sleep(0.05)
        await link.close()
        await asyncio.wait_for(sender, 2)

    asyncio.run(run())
    assert ws.sent == []


def test_a_closed_link_says_it_sent_no_look():
    ws = FakeWebSocket()

    async def run():
        link = RobotLink(ws, asyncio.get_running_loop(), looks=1)
        await link.close()
        return link.send_look(HAPPY), link.send_sleep_look(ASLEEP)

    assert asyncio.run(run()) == (False, False)
    assert ws.sent == []


# --- poses (head poses) ---

THINKING = expressions.DEFAULT_HEAD["thinking"]
ASLEEP_POSE = expressions.DEFAULT_HEAD["asleep"]


def poses_sent_by(poses, *sends):
    """As sent_by(), for a link with this `poses` value."""
    ws = FakeWebSocket()

    async def run():
        kw = {} if poses is None else {"poses": poses}
        link = RobotLink(ws, asyncio.get_running_loop(), "1.0", **kw)
        sender = asyncio.create_task(link.run_sender())
        results = [send(link) for send in sends]
        await asyncio.sleep(0.05)
        await link.close()
        await asyncio.wait_for(sender, 2)
        return link, results

    link, results = asyncio.run(run())
    return link, ws.sent, results


SEND_POSES = (
    lambda link: link.send_pose(THINKING),
    lambda link: link.send_sleep_pose(ASLEEP_POSE),
)


def test_a_link_has_no_poses_by_default():
    link, sent, results = poses_sent_by(None, *SEND_POSES)
    assert link.poses == 0
    assert sent == [] and results == [False, False]


def test_a_link_without_poses_sends_none():
    _link, sent, results = poses_sent_by(0, *SEND_POSES)
    assert sent == [] and results == [False, False]


def test_a_link_with_poses_sends_both():
    link, sent, results = poses_sent_by(1, *SEND_POSES)
    assert link.poses == 1 and link.looks == 0
    assert results == [True, True]
    assert sent == [
        {"type": "pose", **THINKING.to_json()},
        {"type": "sleep_pose", **ASLEEP_POSE.to_json()},
    ]


def test_looks_and_poses_are_independent_on_a_link():
    _link, sent, results = sent_by(1, lambda link: link.send_pose(THINKING))
    assert sent == [] and results == [False]


def test_a_bad_pose_raises_before_anything_is_sent():
    ws = FakeWebSocket()

    async def run():
        link = RobotLink(ws, asyncio.get_running_loop(), poses=1)
        sender = asyncio.create_task(link.run_sender())
        with pytest.raises(ValueError):
            link.send_pose({"pan": 99, "tilt": 0, "speed": 90})
        with pytest.raises(ValueError):
            link.send_sleep_pose({"pan": 0, "tilt": 0})
        await asyncio.sleep(0.05)
        await link.close()
        await asyncio.wait_for(sender, 2)

    asyncio.run(run())
    assert ws.sent == []


def test_a_closed_link_says_it_sent_no_pose():
    ws = FakeWebSocket()

    async def run():
        link = RobotLink(ws, asyncio.get_running_loop(), poses=1)
        await link.close()
        return link.send_pose(THINKING), link.send_sleep_pose(ASLEEP_POSE)

    assert asyncio.run(run()) == (False, False)
    assert ws.sent == []


# --- chest (the timers on the chest display) ---

CHEST = ChestState(timer=(899, 900, "pasta"), pomodoro=(1499, "work", 2, 4, False))


def chest_sent_by(chest, *sends, **kw):
    """As sent_by(), for a link with this `chest` value (and any other hello flags)."""
    ws = FakeWebSocket()

    async def run():
        if chest is not None:
            kw["chest"] = chest
        link = RobotLink(ws, asyncio.get_running_loop(), "1.0", **kw)
        sender = asyncio.create_task(link.run_sender())
        results = [send(link) for send in sends]
        await asyncio.sleep(0.05)
        await link.close()
        await asyncio.wait_for(sender, 2)
        return link, results

    link, results = asyncio.run(run())
    return link, ws.sent, results


def test_a_link_has_no_chest_by_default():
    link, sent, results = chest_sent_by(None, lambda link: link.send_chest(CHEST))
    assert link.chest == 0
    assert sent == [] and results == [False]


def test_a_link_without_chest_sends_none_even_with_looks_and_poses():
    _link, sent, results = chest_sent_by(0, lambda link: link.send_chest(CHEST), looks=1, poses=1)
    assert sent == [] and results == [False]


def test_a_link_with_chest_sends_it():
    link, sent, results = chest_sent_by(
        1, lambda link: link.send_chest(CHEST), lambda link: link.send_chest(CHEST.to_json())
    )
    assert link.chest == 1 and link.looks == 0 and link.poses == 0
    assert results == [True, True]
    assert sent == [{"type": "chest", **CHEST.to_json()}] * 2


def test_a_bad_chest_raises_before_anything_is_sent():
    ws = FakeWebSocket()

    async def run():
        link = RobotLink(ws, asyncio.get_running_loop(), chest=1)
        sender = asyncio.create_task(link.run_sender())
        with pytest.raises(ValueError):
            link.send_chest({"flash": "alarm"})
        await asyncio.sleep(0.05)
        await link.close()
        await asyncio.wait_for(sender, 2)

    asyncio.run(run())
    assert ws.sent == []


def test_a_closed_link_says_it_sent_no_chest():
    ws = FakeWebSocket()

    async def run():
        link = RobotLink(ws, asyncio.get_running_loop(), chest=1)
        await link.close()
        return link.send_chest(CHEST)

    assert asyncio.run(run()) is False
    assert ws.sent == []
