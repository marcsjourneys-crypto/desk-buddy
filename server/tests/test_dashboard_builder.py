"""The dashboard's skill builder API on a real loopback socket: the usual Host/Origin/token
checks on every route (GET too), body limits, a 503 without a builder, each route calling
the builder with the right arguments on a worker thread, progress lines as `builder`
events, and a key that never comes back (a planted-secret test with the real builder, a
fake Anthropic client and a fake runner: nothing reaches the API or the network)."""

import asyncio
import json
import logging
import threading

import pytest
from test_dashboard import TOKEN, call, running
from test_skill_builder import FakeRunner, FakeStream, Rig, keyed_draft, ok_result, text
from websockets.asyncio.client import connect

from desk_buddy.skills_setup import Outcome

PLANTED_KEY = "builder-key-PLANTED-7f3e9c2a5b"


@pytest.fixture(autouse=True)
def _no_real_app_data(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))  # never the real one


class FakeBuilder:
    """Records each call (and the thread it ran on), reports one progress line, and
    answers `outcome`; with `gate`, waits for it first."""

    def __init__(self, outcome=None, *, gate=None, error=None):
        self.outcome = outcome or Outcome(200, {"message": "fine"})
        self.gate = gate
        self.error = error
        self.on_progress = None
        self.calls: list[tuple] = []
        self.threads: list[threading.Thread] = []
        self.started = threading.Event()

    def _op(self, *call):
        self.calls.append(call)
        self.threads.append(threading.current_thread())
        if self.on_progress is not None:
            self.on_progress(f"Working on {call[0]}…")
        self.started.set()
        if self.gate is not None:
            assert self.gate.wait(10)
        if self.error is not None:
            raise self.error
        return self.outcome

    def state(self):
        self.threads.append(threading.current_thread())
        return {"available": True, "busy": False, "chat": [{"role": "user", "text": "hi"}]}

    def send(self, text):
        return self._op("send", text)

    def try_it(self, inputs=None):
        return self._op("try_it", inputs)

    def save_key(self, name, value):
        return self._op("save_key", name, value)

    def install(self):
        return self._op("install")

    def change(self, slug):
        return self._op("change", slug)

    def discard(self):
        return self._op("discard")


ROUTES = [
    (
        "POST",
        "/api/builder/message",
        {"text": "Tell me the weather"},
        ("send", "Tell me the weather"),
    ),
    ("POST", "/api/builder/try", {"inputs": {"day": "today"}}, ("try_it", {"day": "today"})),
    ("POST", "/api/builder/key", {"name": "K", "value": "v"}, ("save_key", "K", "v")),
    ("POST", "/api/builder/install", {}, ("install",)),
    ("POST", "/api/builder/change", {"slug": "weather"}, ("change", "weather")),
    ("POST", "/api/builder/discard", {}, ("discard",)),
]
ALL_ROUTES = [("GET", "/api/builder", None, None), *ROUTES]


def headers_for(d, **extra):
    return {"Origin": d.origin, "X-CARL-Token": TOKEN, **extra}


async def send(d, method, path, body=None, headers=None):
    status, _, raw = await call(
        method, d.base + path, body=body, headers=headers_for(d) if headers is None else headers
    )
    return status, json.loads(raw), raw


# --- who may call it ---


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-CARL-Token": "wrong"},
        {"Origin": "ORIGIN"},
        {"Origin": "ORIGIN", "X-CARL-Token": "wrong"},
        {"Origin": "http://evil.example", "X-CARL-Token": TOKEN},
        {"Origin": "null", "X-CARL-Token": TOKEN},
        {"Host": "evil.example:PORT", "X-CARL-Token": TOKEN, "Origin": "ORIGIN"},
    ],
    ids=[
        "none",
        "wrong-token",
        "origin-only",
        "origin-wrong-token",
        "evil-origin",
        "null-origin",
        "evil-host",
    ],
)
def test_every_builder_route_needs_our_host_origin_and_token(tmp_path, headers):
    fake = FakeBuilder()

    async def run():
        async with running(tmp_path, builder=fake) as d:
            sent = {
                k: v.replace("ORIGIN", d.origin).replace("PORT", str(d.port))
                for k, v in headers.items()
            }
            return [await call(m, d.base + p, body=b, headers=sent) for m, p, b, _ in ALL_ROUTES]

    results = asyncio.run(run())
    assert [r[0] for r in results] == [403] * len(ALL_ROUTES)
    for _, _, body in results:
        assert "hi" not in json.loads(body).get("chat", "")
    assert fake.calls == [] and fake.threads == []


def test_the_view_needs_the_token_but_no_origin(tmp_path):
    # The page's own GET may come without an Origin header; the token is what counts.
    async def run():
        async with running(tmp_path, builder=FakeBuilder()) as d:
            return await send(d, "GET", "/api/builder", headers={"X-CARL-Token": TOKEN})

    status, body, _ = asyncio.run(run())
    assert status == 200 and body["chat"] == [{"role": "user", "text": "hi"}]


# --- what each route does ---


@pytest.mark.parametrize(("method", "path", "body", "expected"), ROUTES, ids=[r[1] for r in ROUTES])
def test_each_route_calls_the_builder_and_returns_its_outcome(
    tmp_path, method, path, body, expected
):
    fake = FakeBuilder(Outcome(409, {"error": "The builder is busy."}))

    async def run():
        async with running(tmp_path, builder=fake) as d:
            return await send(d, method, path, body)

    status, answer, _ = asyncio.run(run())
    assert (status, answer) == (409, {"error": "The builder is busy."})
    assert fake.calls == [expected]
    assert fake.threads[0] is not threading.main_thread()  # a worker thread


def test_the_limits_are_inclusive(tmp_path):
    fake = FakeBuilder()

    async def run():
        async with running(tmp_path, builder=fake) as d:
            return [
                await send(d, "POST", "/api/builder/message", {"text": "m" * 2000}),
                await send(d, "POST", "/api/builder/key", {"name": "K", "value": "v" * 200}),
                # Surrounding whitespace doesn't count (the builder strips it).
                await send(
                    d, "POST", "/api/builder/key", {"name": "K", "value": f" {'v' * 200}\n"}
                ),
                await send(d, "POST", "/api/builder/try", {"inputs": {}}),
            ]

    assert [r[0] for r in asyncio.run(run())] == [200, 200, 200, 200]
    assert [c[0] for c in fake.calls] == ["send", "save_key", "save_key", "try_it"]


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/api/builder/message", {}),
        ("/api/builder/message", {"text": 5}),
        ("/api/builder/message", {"text": None}),
        ("/api/builder/message", {"text": ""}),
        ("/api/builder/message", {"text": "  \n "}),
        ("/api/builder/message", {"text": "m" * 2001}),
        ("/api/builder/message", ["text"]),
        ("/api/builder/try", {}),
        ("/api/builder/try", {"inputs": ["today"]}),
        ("/api/builder/try", {"inputs": "today"}),
        ("/api/builder/try", {"inputs": None}),
        ("/api/builder/key", {"value": "v"}),
        ("/api/builder/key", {"name": 5, "value": "v"}),
        ("/api/builder/key", {"name": "", "value": "v"}),
        ("/api/builder/key", {"name": "K" * 65, "value": "v"}),
        ("/api/builder/key", {"name": "K"}),
        ("/api/builder/key", {"name": "K", "value": 5}),
        ("/api/builder/key", {"name": "K", "value": ""}),
        ("/api/builder/key", {"name": "K", "value": "   "}),
        ("/api/builder/key", {"name": "K", "value": "v" * 201}),
        ("/api/builder/change", {}),
        ("/api/builder/change", {"slug": 5}),
        ("/api/builder/change", {"slug": ""}),
        ("/api/builder/change", "weather"),
    ],
)
def test_bad_bodies_are_a_400_and_never_reach_the_builder(tmp_path, path, body):
    fake = FakeBuilder()

    async def run():
        async with running(tmp_path, builder=fake) as d:
            return await send(d, "POST", path, body)

    status, answer, _ = asyncio.run(run())
    assert status == 400 and isinstance(answer["error"], str) and answer["error"]
    assert fake.calls == []


def test_a_body_that_isnt_json_is_a_400(tmp_path):
    fake = FakeBuilder()

    async def run():
        async with running(tmp_path, builder=fake) as d:
            import urllib.request

            def post():
                req = urllib.request.Request(
                    d.base + "/api/builder/message",
                    data=b"{not json",
                    method="POST",
                    headers=headers_for(d, **{"Content-Type": "application/json"}),
                )
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.status
                except urllib.error.HTTPError as exc:
                    return exc.code

            return await asyncio.to_thread(post)

    assert asyncio.run(run()) == 400
    assert fake.calls == []


def test_without_a_builder_every_route_is_a_503(tmp_path):
    async def run():
        async with running(tmp_path) as d:
            results = [await send(d, m, p, b) for m, p, b, _ in ALL_ROUTES]
            # Whatever the body: there's nothing to send it to.
            results.append(await send(d, "POST", "/api/builder/message", {"text": 5}))
            return results

    results = asyncio.run(run())
    assert [r[0] for r in results] == [503] * (len(ALL_ROUTES) + 1)
    assert all(r[1]["error"] == "The skill builder isn't available." for r in results)


def test_a_failing_builder_is_a_json_500_that_logs_only_its_type(tmp_path, caplog):
    fake = FakeBuilder(error=RuntimeError(f"boom {PLANTED_KEY}"))

    async def run():
        async with running(tmp_path, builder=fake) as d:
            return await send(d, "POST", "/api/builder/key", {"name": "K", "value": PLANTED_KEY})

    caplog.set_level(logging.DEBUG)
    status, answer, raw = asyncio.run(run())
    assert status == 500 and answer == {"error": "That didn't work."}
    assert "RuntimeError" in caplog.text
    assert PLANTED_KEY not in caplog.text and PLANTED_KEY not in raw


# --- progress and the event loop ---


def wire(builder, d):
    """What `__main__` does: progress lines go to the open pages, never the history."""
    builder.on_progress = lambda line: d.bus.publish("builder", keep=False, text=line)


async def events_until_done(ws):
    seen = []
    while True:
        event = json.loads(await asyncio.wait_for(ws.recv(), 5))
        seen.append(event)
        if event["type"] == "builder" and event.get("done"):
            return seen


def test_progress_lines_and_the_end_go_out_as_builder_events(tmp_path):
    fake = FakeBuilder(Outcome(200, {"reply": "Here it is."}))

    async def run():
        async with running(tmp_path, builder=fake) as d:
            assert fake.on_progress is None  # the dashboard leaves it to __main__
            wire(fake, d)
            async with connect(f"ws://127.0.0.1:{d.port}/api/events", origin=d.origin) as ws:
                answer = await send(d, "POST", "/api/builder/message", {"text": "weather"})
                return answer, await events_until_done(ws), d.bus.recent()

    (status, body, _), seen, history = asyncio.run(run())
    assert (status, body) == (200, {"reply": "Here it is."})
    builder_events = [e for e in seen if e["type"] == "builder"]
    assert [e.get("text") for e in builder_events] == ["Working on send…", None]
    done = builder_events[-1]
    assert done["done"] is True and done["op"] == "message" and done["status"] == 200
    # Neither is kept: the Live tab's history is never filled with builder events.
    assert not [e for e in history if e["type"] == "builder"]


def test_a_slow_builder_never_blocks_the_event_loop(tmp_path):
    gate = threading.Event()
    fake = FakeBuilder(gate=gate)

    async def run():
        async with running(tmp_path, builder=fake) as d:
            wire(fake, d)
            async with connect(f"ws://127.0.0.1:{d.port}/api/events", origin=d.origin) as ws:
                slow = asyncio.create_task(
                    send(d, "POST", "/api/builder/message", {"text": "weather"})
                )
                assert await asyncio.to_thread(fake.started.wait, 5)
                try:
                    # Meanwhile: the progress line arrives, and other requests are served.
                    event = json.loads(await asyncio.wait_for(ws.recv(), 2))
                    status = await asyncio.wait_for(call("GET", d.base + "/api/status"), 3)
                    view = await asyncio.wait_for(
                        call("GET", d.base + "/api/builder", headers={"X-CARL-Token": TOKEN}), 3
                    )
                    assert not slow.done()
                finally:
                    gate.set()
                return event, status[0], view[0], (await slow)[0]

    event, status, view, slow = asyncio.run(run())
    assert event["type"] == "builder" and event["text"] == "Working on send…"
    assert (status, view, slow) == (200, 200, 200)
    assert all(t is not threading.main_thread() for t in fake.threads)


# --- the key never comes back ---


def test_a_saved_key_appears_in_no_response_event_or_log(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    (tmp_path / "rig").mkdir()
    rig = Rig(tmp_path / "rig", runner=FakeRunner(ok_result()))
    rig.save(keyed_draft())  # a draft that declares WEATHER_KEY (fake API, no network)
    rig.add(FakeStream([text("Glad it works.")]))

    async def run():
        bodies, events = [], []
        async with running(tmp_path, builder=rig.builder) as d:
            wire(rig.builder, d)
            async with connect(f"ws://127.0.0.1:{d.port}/api/events", origin=d.origin) as ws:
                calls = [
                    ("POST", "/api/builder/key", {"name": "WEATHER_KEY", "value": PLANTED_KEY}),
                    ("GET", "/api/builder", None),
                    ("POST", "/api/builder/try", {"inputs": {}}),
                    ("POST", "/api/builder/message", {"text": "It works, thanks."}),
                    ("GET", "/api/builder", None),
                ]
                for method, path, body in calls:
                    status, answer, raw = await send(d, method, path, body)
                    bodies.append((path, status, answer, raw))
                    if method == "POST":
                        events += await events_until_done(ws)
            events += d.bus.recent()
        return bodies, events

    bodies, events = asyncio.run(run())
    key_status, key_answer = bodies[0][1], bodies[0][2]
    assert (key_status, key_answer) == (200, {"message": "saved"})
    card = bodies[1][2]["card"]
    assert card["summary"][0] == "Looks up api.open-meteo.com"  # plain lines, no address
    assert all("/v1/forecast" not in line for line in card["summary"])
    assert [(k["name"], k["saved"]) for k in card["keys"]] == [
        ("WEATHER_KEY", True),
        ("OTHER_KEY", False),
    ]
    assert bodies[2][1] == 200 and bodies[2][2]["result"]["ok"] is True
    assert bodies[3][1:3] == (200, {"reply": "Glad it works."})
    assert any(e["type"] == "builder" and e.get("text") for e in events)  # progress went out
    env = (rig.drafts / "weather" / ".env").read_text(encoding="utf-8")
    assert PLANTED_KEY in env  # it was saved...
    everything = [raw for *_, raw in bodies] + [json.dumps(e) for e in events]
    everything += [caplog.text, *rig.client.dumps]
    for part in everything:  # ...and appears nowhere else
        assert PLANTED_KEY not in part
