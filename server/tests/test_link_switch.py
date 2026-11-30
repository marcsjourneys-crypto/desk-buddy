import asyncio

import pytest

from desk_buddy import expressions
from desk_buddy.link.robot import RobotLink
from desk_buddy.link.switch import DeviceSwitch
from desk_buddy.loop import State
from desk_buddy.timers import ChestState


class Mic:
    def __init__(self, pcm):
        self.pcm, self.started, self.stopped = pcm, 0, 0

    def start(self):
        self.started += 1

    def stop(self):
        self.stopped += 1
        return self.pcm


class Player:
    def __init__(self):
        self.gen, self.played, self.stops = 0, [], 0

    def current_token(self):
        return self.gen

    def play(self, pcm, token):
        if token == self.gen:
            self.played.append(pcm)

    def stop(self):
        self.stops += 1
        self.gen += 1


class Robot:
    def __init__(self):
        self.mic, self.player, self.sent = Mic(b"robot"), Player(), []

    def send(self, item):
        self.sent.append(item)


def make():
    pc_mic, pc_speaker = Mic(b"pc"), Player()
    return DeviceSwitch(pc_mic, pc_speaker), pc_mic, pc_speaker


def test_pc_devices_when_no_robot():
    switch, pc_mic, pc_speaker = make()
    switch.mic.start()
    assert pc_mic.started == 1
    assert switch.mic.stop() == b"pc"
    assert pc_mic.stopped == 1
    switch.player.play(b"a", switch.player.current_token())
    assert pc_speaker.played == [b"a"]


def test_robot_takes_over_and_gives_back():
    switch, pc_mic, pc_speaker = make()
    robot = Robot()
    assert switch.attach(robot) is None
    assert switch.robot is robot
    switch.mic.start()
    assert robot.mic.started == 1 and pc_mic.started == 0
    assert switch.mic.stop() == b"robot"
    assert pc_mic.stopped == 1  # both stopped, so the PC mic can't be left recording
    switch.player.play(b"a", switch.player.current_token())
    assert robot.player.played == [b"a"] and pc_speaker.played == []
    assert switch.detach(robot) is True
    assert switch.robot is None
    switch.player.play(b"b", switch.player.current_token())
    assert pc_speaker.played == [b"b"]


def test_attach_returns_the_replaced_robot_and_stale_detach_is_ignored():
    switch, _, _ = make()
    old, new = Robot(), Robot()
    switch.attach(old)
    assert switch.attach(new) is old
    assert switch.detach(old) is False
    assert switch.robot is new


def test_stop_invalidates_tokens_and_stops_every_device():
    switch, _, pc_speaker = make()
    robot = Robot()
    switch.attach(robot)
    token = switch.player.current_token()
    switch.player.stop()
    switch.player.play(b"late", token)
    assert robot.player.played == [] and pc_speaker.played == []
    assert robot.player.stops == 1 and pc_speaker.stops == 1


class BrokenPlayer(Player):
    def stop(self):
        super().stop()
        raise ConnectionError("device gone")


def test_a_failing_pc_stop_still_stops_the_robot():
    pc_speaker = BrokenPlayer()
    switch = DeviceSwitch(Mic(b"pc"), pc_speaker)
    robot = Robot()
    switch.attach(robot)
    switch.player.stop()
    assert pc_speaker.stops == 1 and robot.player.stops == 1
    assert switch.player.current_token() == 1


def test_a_failing_robot_stop_still_stops_the_pc():
    switch, _, pc_speaker = make()
    robot = Robot()
    robot.player = BrokenPlayer()
    switch.attach(robot)
    switch.player.stop()
    assert pc_speaker.stops == 1 and robot.player.stops == 1
    assert switch.player.current_token() == 1


def test_stop_without_a_robot_stops_the_pc_speaker():
    switch, _, pc_speaker = make()
    switch.player.stop()
    assert pc_speaker.stops == 1
    assert switch.player.current_token() == 1


def test_play_uses_the_device_token_not_the_switch_token():
    switch, _, pc_speaker = make()
    pc_speaker.gen = 7  # the device's own generation differs from the switch's
    switch.player.play(b"a", switch.player.current_token())
    assert pc_speaker.played == [b"a"]


def test_state_and_emotion_go_to_the_robot_only_when_attached():
    switch, _, _ = make()
    switch.send_state(State.IDLE)  # no robot: nothing happens
    switch.send_emotion("happy")
    robot = Robot()
    switch.attach(robot)
    switch.send_state(State.THINKING)
    switch.send_emotion("happy")
    assert robot.sent == [
        {"type": "state", "name": "thinking"},
        {"type": "emotion", "name": "happy"},
    ]


HAPPY = expressions.BUILTINS[1].look
ASLEEP = expressions.default_library().look("asleep")


class LookRobot(Robot):
    """A robot double that records the looks it is asked to send."""

    def __init__(self, result=True):
        super().__init__()
        self.looks, self.result = [], result

    def send_look(self, look):
        self.looks.append(("look", look))
        return self.result

    def send_sleep_look(self, look):
        self.looks.append(("sleep_look", look))
        return self.result


def test_looks_without_a_robot_do_nothing():
    switch, _, _ = make()
    assert switch.send_look(HAPPY) is False
    assert switch.send_sleep_look(ASLEEP) is False


def test_looks_pass_through_to_the_attached_robot():
    switch, _, _ = make()
    robot = LookRobot()
    switch.attach(robot)
    assert switch.send_look(HAPPY) is True
    assert switch.send_sleep_look(ASLEEP) is True
    assert robot.looks == [("look", HAPPY), ("sleep_look", ASLEEP)]
    switch.detach(robot)
    assert switch.send_look(HAPPY) is False
    assert len(robot.looks) == 2


def test_a_robot_that_declines_a_look_is_reported():
    switch, _, _ = make()
    switch.attach(LookRobot(result=False))
    assert switch.send_look(HAPPY) is False
    assert switch.send_sleep_look(ASLEEP) is False


class FakeWebSocket:
    def __init__(self):
        self.sent = []

    async def send_json(self, data):
        self.sent.append(data)

    async def send_bytes(self, data):
        self.sent.append(data)

    async def close(self, code=1000):
        pass


@pytest.mark.parametrize(("looks", "expected"), [(0, []), (1, ["look", "sleep_look"])])
def test_a_real_link_gets_looks_only_if_it_announced_them(looks, expected):
    ws = FakeWebSocket()

    async def run():
        link = RobotLink(ws, asyncio.get_running_loop(), looks=looks)
        sender = asyncio.create_task(link.run_sender())
        switch, _, _ = make()
        switch.attach(link)
        switch.send_look(HAPPY)
        switch.send_sleep_look(ASLEEP)
        await asyncio.sleep(0.05)
        await link.close()
        await asyncio.wait_for(sender, 2)

    asyncio.run(run())
    assert [m["type"] for m in ws.sent] == expected


# --- poses (head poses) ---

THINKING = expressions.DEFAULT_HEAD["thinking"]
ASLEEP_POSE = expressions.DEFAULT_HEAD["asleep"]


class PoseRobot(Robot):
    """A robot double that records the poses it is asked to send."""

    def __init__(self, result=True):
        super().__init__()
        self.poses, self.result = [], result

    def send_pose(self, pose):
        self.poses.append(("pose", pose))
        return self.result

    def send_sleep_pose(self, pose):
        self.poses.append(("sleep_pose", pose))
        return self.result


def test_poses_without_a_robot_do_nothing():
    switch, _, _ = make()
    assert switch.send_pose(THINKING) is False
    assert switch.send_sleep_pose(ASLEEP_POSE) is False


def test_poses_pass_through_to_the_attached_robot():
    switch, _, _ = make()
    robot = PoseRobot()
    switch.attach(robot)
    assert switch.send_pose(THINKING) is True
    assert switch.send_sleep_pose(ASLEEP_POSE) is True
    assert robot.poses == [("pose", THINKING), ("sleep_pose", ASLEEP_POSE)]
    switch.detach(robot)
    assert switch.send_pose(THINKING) is False
    assert len(robot.poses) == 2


def test_a_robot_that_declines_a_pose_is_reported():
    switch, _, _ = make()
    switch.attach(PoseRobot(result=False))
    assert switch.send_pose(THINKING) is False
    assert switch.send_sleep_pose(ASLEEP_POSE) is False


@pytest.mark.parametrize(("poses", "expected"), [(0, []), (1, ["pose", "sleep_pose"])])
def test_a_real_link_gets_poses_only_if_it_announced_them(poses, expected):
    ws = FakeWebSocket()

    async def run():
        link = RobotLink(ws, asyncio.get_running_loop(), poses=poses)
        sender = asyncio.create_task(link.run_sender())
        switch, _, _ = make()
        switch.attach(link)
        switch.send_pose(THINKING)
        switch.send_sleep_pose(ASLEEP_POSE)
        await asyncio.sleep(0.05)
        await link.close()
        await asyncio.wait_for(sender, 2)

    asyncio.run(run())
    assert [m["type"] for m in ws.sent] == expected


# --- chest (the timers on the chest display) ---

CHEST = ChestState(timer=(60, 60, "tea"))


class ChestRobot(Robot):
    """A robot double that records the chest states it is asked to send."""

    def __init__(self, result=True):
        super().__init__()
        self.chests, self.result = [], result

    def send_chest(self, state):
        self.chests.append(state)
        return self.result


def test_chest_without_a_robot_does_nothing():
    switch, _, _ = make()
    assert switch.send_chest(CHEST) is False


def test_chest_passes_through_to_the_attached_robot():
    switch, _, _ = make()
    robot = ChestRobot()
    switch.attach(robot)
    assert switch.send_chest(CHEST) is True
    assert robot.chests == [CHEST]
    switch.detach(robot)
    assert switch.send_chest(CHEST) is False
    assert robot.chests == [CHEST]


def test_a_robot_that_declines_a_chest_is_reported():
    switch, _, _ = make()
    switch.attach(ChestRobot(result=False))
    assert switch.send_chest(CHEST) is False


@pytest.mark.parametrize(("chest", "expected"), [(0, []), (1, ["chest"])])
def test_a_real_link_gets_chest_only_if_it_announced_it(chest, expected):
    ws = FakeWebSocket()

    async def run():
        link = RobotLink(ws, asyncio.get_running_loop(), looks=1, poses=1, chest=chest)
        sender = asyncio.create_task(link.run_sender())
        switch, _, _ = make()
        switch.attach(link)
        assert switch.send_chest(CHEST) is bool(chest)
        await asyncio.sleep(0.05)
        await link.close()
        await asyncio.wait_for(sender, 2)

    asyncio.run(run())
    assert [m["type"] for m in ws.sent] == expected
