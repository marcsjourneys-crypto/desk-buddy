"""End to end: a timer set through the tool reaches a FakeRobot's chest over the real app,
and its ending flashes there. The timers run on a fake clock."""

import asyncio

from test_server import TOKEN, NullMic, NullPlayer
from test_timers import FakeClock, FakeTimers

from desk_buddy.chest_driver import ChestDriver
from desk_buddy.fake_robot import FakeRobot
from desk_buddy.link.switch import DeviceSwitch
from desk_buddy.server import create_app, start_server
from desk_buddy.timers import Timers
from desk_buddy.tools.timers import TimerTools


def test_a_timer_set_by_voice_shows_on_the_chest_and_flashes_when_it_ends():
    clock = FakeClock()
    later = FakeTimers(clock)
    alerts = []

    async def run():
        switch = DeviceSwitch(NullMic(), NullPlayer())
        driver = None
        timers = Timers(
            clock=clock,
            call_later=later,
            on_alert=alerts.append,
            on_change=lambda flash: driver.changed(flash),
        )
        driver = ChestDriver(timers, switch, call_later=later)
        tools = TimerTools(timers, post=lambda fn: fn())
        app = create_app(
            token=TOKEN,
            switch=switch,
            events=asyncio.Queue(),
            current_state=lambda: "idle",
            on_robot=lambda connected, looks, poses, chest: driver.on_robot(connected, chest),
        )
        server = await start_server(app, "127.0.0.1", 0)
        try:
            robot = FakeRobot(f"ws://127.0.0.1:{server.port}/robot", TOKEN)
            await robot.connect()
            welcome = await robot.recv_until("chest")
            assert welcome[-1] == {"type": "chest", "timer": None, "pomodoro": None, "flash": None}

            assert tools.timer("set", 15, "pasta") == "Set a 15-minute pasta timer."
            set_msg = await robot.recv()
            later.advance(900)
            frames = []
            while not frames or frames[-1]["flash"] is None:
                frames.append(await robot.recv())
            await robot.close()
            return set_msg, frames
        finally:
            await asyncio.wait_for(server.stop(), 5)

    set_msg, frames = asyncio.run(run())
    assert set_msg == {
        "type": "chest",
        "timer": {"left": 900, "length": 900, "label": "pasta"},
        "pomodoro": None,
        "flash": None,
    }
    # The 30 s resends while it ran, counting down, then the flash once it ended.
    *resends, end = frames
    assert len(resends) == 29
    assert [f["timer"]["left"] for f in resends] == list(range(870, 0, -30))
    assert end == {"type": "chest", "timer": None, "pomodoro": None, "flash": "timer"}
    assert [a.kind for a in alerts] == ["timer"]
