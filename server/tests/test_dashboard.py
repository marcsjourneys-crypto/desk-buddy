"""The dashboard server on a real loopback socket: no secret ever leaves it, changes need
the page's token and our Origin, the WebSocket needs our Origin, foreign Host headers
(DNS rebinding) are refused, it binds 127.0.0.1, and a busy port isn't fatal."""

import asyncio
import base64
import contextlib
import json
import logging
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass

import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from desk_buddy.apps_store import AppsStore
from desk_buddy.config import Settings
from desk_buddy.dashboard import build_status, create_dashboard, start_dashboard
from desk_buddy.events import EventBus
from desk_buddy.expressions import ExpressionStore, Pose, default_library
from desk_buddy.look_driver import LookDriver
from desk_buddy.personality_store import PersonalityStore
from desk_buddy.pose_driver import PoseDriver
from desk_buddy.settings_store import LiveSettings, SettingsStore

SECRETS = (
    "sk-ant-PLANTED-0001",
    "robot-token-PLANTED-0002",
    "spotify-id-PLANTED-0003",
    "youtube-key-PLANTED-0004",
    "camera-token-PLANTED-0005",
)
TOKEN = "csrf-token-for-tests"
WINDOWS_APPS = [
    {"Name": "Notepad", "AppID": "Microsoft.WindowsNotepad_8wekyb3d8bbwe!App"},
    {"Name": "<b>Edge</b>", "AppID": "MSEdge"},
]


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@dataclass
class Dash:
    port: int
    live: LiveSettings
    bus: EventBus
    settings: SettingsStore
    personality: PersonalityStore
    apps: AppsStore
    listings: list

    @property
    def base(self):
        return f"http://127.0.0.1:{self.port}"

    @property
    def origin(self):
        return f"http://127.0.0.1:{self.port}"


@contextlib.asynccontextmanager
async def running(tmp_path, **extra):
    env = tmp_path / ".env"
    env.write_text(
        f"ANTHROPIC_API_KEY={SECRETS[0]}\nROBOT_TOKEN={SECRETS[1]}\n"
        f"SPOTIFY_CLIENT_ID={SECRETS[2]}\nYOUTUBE_API_KEY={SECRETS[3]}\n"
        f"CAMERA_TOKEN={SECRETS[4]}\nTTS_ENGINE=sapi\n",
        encoding="utf-8",
    )
    settings = SettingsStore(tmp_path / "settings.json", env_path=env, environ={})
    personality = PersonalityStore(tmp_path / "personality.json")
    live = LiveSettings(settings.settings())
    bus = EventBus()
    listings = []

    def runner(args, timeout):  # never PowerShell
        listings.append(tuple(args))
        return json.dumps(WINDOWS_APPS).encode()

    apps = AppsStore(tmp_path / "apps.json", tmp_path / "bookmarks.json", runner=runner)
    port = free_port()
    app = create_dashboard(
        port=port,
        token=TOKEN,
        settings=settings,
        live=live,
        personality=personality,
        bus=bus,
        status=lambda: build_status(
            live.current, voice="sapi", tools=(), robot=None, state="idle", dashboard_port=port
        ),
        preview=lambda: "THE PROMPT " + personality.current().character,
        apps=apps,
        **extra,
    )
    server = await start_dashboard(app, port)
    assert server is not None
    try:
        yield Dash(port, live, bus, settings, personality, apps, listings)
    finally:
        await asyncio.wait_for(server.stop(), 5)


def request(method, url, *, body=None, headers=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, dict(resp.headers), resp.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read().decode()


async def call(method, url, **kwargs):
    return await asyncio.to_thread(request, method, url, **kwargs)


def change_headers(d, **extra):
    return {"Origin": d.origin, "X-CARL-Token": TOKEN, **extra}


# --- the page and the API ---


def test_the_page_carries_the_token_and_a_strict_policy(tmp_path):
    async def run():
        async with running(tmp_path) as d:
            status, headers, body = await call("GET", d.base + "/")
            assert status == 200
            assert f'content="{TOKEN}"' in body
            assert "__CARL_TOKEN__" not in body
            csp = headers["content-security-policy"]
            assert "default-src 'self'" in csp and "frame-ancestors 'none'" in csp
            assert headers["x-content-type-options"] == "nosniff"
            assert headers["cache-control"] == "no-store"
            for name, kind in (
                ("app.js", "text/javascript"),
                ("eyes.js", "text/javascript"),
                ("style.css", "text/css"),
            ):
                status, headers, _ = await call("GET", f"{d.base}/static/{name}")
                assert status == 200
                assert headers["content-type"].startswith(kind)
                assert headers["content-security-policy"] == csp  # script-src 'self'
                assert "script-src 'self';" in csp
                assert headers["x-content-type-options"] == "nosniff"
            status, _, _ = await call("GET", d.base + "/static/../dashboard.py")
            assert status == 404

    asyncio.run(run())


def test_no_secret_ever_appears_in_any_response(tmp_path):
    async def run():
        async with running(tmp_path) as d:
            bodies = []
            for path in ("/", "/api/status", "/api/settings", "/api/personality"):
                bodies.append((await call("GET", d.base + path))[2])
            bodies.append(
                (
                    await call(
                        "PUT",
                        d.base + "/api/settings",
                        body={"MAX_SENTENCES": 4},
                        headers=change_headers(d),
                    )
                )[2]
            )
            bodies.append(
                (
                    await call(
                        "PUT",
                        d.base + "/api/settings",
                        body={"ANTHROPIC_API_KEY": "x", "MAX_SENTENCES": "zero"},
                        headers=change_headers(d),
                    )
                )[2]
            )
            d.bus.publish("state", name="idle")
            async with connect(f"ws://127.0.0.1:{d.port}/api/events", origin=d.origin) as ws:
                bodies.append(await asyncio.wait_for(ws.recv(), 2))
            return "\n".join(bodies)

    text = asyncio.run(run())
    for secret in SECRETS:
        assert secret not in text


def test_status_has_no_secrets_only_whether_things_are_on():
    s = Settings(
        anthropic_api_key=SECRETS[0],
        robot_token=SECRETS[1],
        spotify_client_id=SECRETS[2],
        youtube_api_key=SECRETS[3],
        camera_token=SECRETS[4],
        computer_control=True,
    )
    status = build_status(
        s, voice="piper x", tools=("play_music",), robot=None, state="idle", dashboard_port=8766
    )
    assert status["robot"] == {"enabled": True, "connected": False, "fw_version": None}
    assert status["music"] is True and status["notes"] is False
    assert status["dashboard"] == "http://127.0.0.1:8766"
    for secret in SECRETS:
        assert secret not in json.dumps(status)
    # Computer control turned off a moment ago: the status says so, music too.
    off = build_status(
        s,
        voice="piper x",
        tools=("play_music",),
        robot=None,
        state="idle",
        dashboard_port=8766,
        computer_control=False,
    )
    assert (off["computer_control"], off["music"]) == (False, False)


def test_settings_change_and_reset_with_the_token(tmp_path):
    async def run():
        async with running(tmp_path) as d:
            status, _, body = await call(
                "PUT",
                d.base + "/api/settings",
                body={"MAX_SENTENCES": 4, "COMPUTER_CONTROL": True},
                headers=change_headers(d),
            )
            assert status == 200, body
            view = {e["key"]: e for e in json.loads(body)["settings"]}
            assert view["MAX_SENTENCES"]["value"] == 4
            assert view["MAX_SENTENCES"]["source"] == "dashboard"
            d.live.apply()
            assert d.live.current.max_sentences == 4  # handed to CARL for the next question
            status, _, body = await call(
                "PUT",
                d.base + "/api/settings",
                body={"MAX_SENTENCES": 0},
                headers=change_headers(d),
            )
            assert status == 400 and "MAX_SENTENCES" in json.loads(body)["errors"]
            status, _, body = await call(
                "DELETE", d.base + "/api/settings/MAX_SENTENCES", headers=change_headers(d)
            )
            assert status == 200
            d.live.apply()
            assert d.live.current.max_sentences == 2
            status, _, _ = await call(
                "DELETE", d.base + "/api/settings/ROBOT_TOKEN", headers=change_headers(d)
            )
            assert status == 404

    asyncio.run(run())


def test_personality_change_preview_and_reset(tmp_path):
    async def run():
        async with running(tmp_path) as d:
            status, _, body = await call(
                "PUT",
                d.base + "/api/personality",
                body={"character": "You are grumpy.", "lines": {"greeting": {"text": "Hmph."}}},
                headers=change_headers(d),
            )
            assert status == 200, body
            view = json.loads(body)
            assert view["preview"] == "THE PROMPT You are grumpy."
            assert view["lines"]["greeting"]["text"] == "Hmph."
            status, _, body = await call(
                "PUT",
                d.base + "/api/personality",
                body={"character": "You are {bad}."},
                headers=change_headers(d),
            )
            assert status == 400 and "character" in json.loads(body)["errors"]
            status, _, body = await call(
                "DELETE", d.base + "/api/personality/character", headers=change_headers(d)
            )
            assert status == 200
            assert d.personality.current().character != "You are grumpy."
            status, _, _ = await call(
                "DELETE", d.base + "/api/personality/system", headers=change_headers(d)
            )
            assert status == 404

    asyncio.run(run())


def test_about_you_change_and_reset_through_the_api(tmp_path):
    me = {"name": "Marta", "city": "Leeds", "region": "", "country": "gb", "notes": "a\nb"}

    async def run():
        async with running(tmp_path) as d:
            status, _, body = await call("GET", d.base + "/api/personality")
            assert status == 200
            view = json.loads(body)
            assert view["about"] == dict.fromkeys(me, "")
            assert view["limits"]["about"]["country"] == 2
            status, _, body = await call(
                "PUT", d.base + "/api/personality", body={"about": me}, headers=change_headers(d)
            )
            assert status == 200, body
            assert json.loads(body)["about"] == {**me, "country": "GB"}
            assert d.personality.current().about.location == {"city": "Leeds", "country": "GB"}
            status, _, body = await call(
                "PUT",
                d.base + "/api/personality",
                body={"about": {"name": "two\nlines", "country": "Britain"}},
                headers=change_headers(d),
            )
            assert status == 400
            assert set(json.loads(body)["errors"]) == {"about.name", "about.country"}
            assert d.personality.current().about.name == "Marta"  # all or nothing
            status, _, body = await call(
                "DELETE", d.base + "/api/personality/about.city", headers=change_headers(d)
            )
            assert status == 200, body
            assert json.loads(body)["about"]["city"] == ""
            assert d.personality.current().about.name == "Marta"
            status, _, _ = await call(
                "DELETE", d.base + "/api/personality/about.shoe", headers=change_headers(d)
            )
            assert status == 404
            # Without the token, nothing changes.
            status, _, _ = await call(
                "PUT",
                d.base + "/api/personality",
                body={"about": {"name": "Mallory"}},
                headers={"Origin": d.origin},
            )
            assert status == 403
            assert d.personality.current().about.name == "Marta"

    asyncio.run(run())


def test_no_secret_appears_in_about_you_responses(tmp_path):
    async def run():
        async with running(tmp_path) as d:
            bodies = []
            for body in (
                {"about": {"name": "Marta", "notes": "Hi."}},
                {"about": {"name": "x" * 500, "country": "nope"}},
                {"about": {"ANTHROPIC_API_KEY": "x"}},
            ):
                bodies.append(
                    (
                        await call(
                            "PUT", d.base + "/api/personality", body=body, headers=change_headers(d)
                        )
                    )[2]
                )
            bodies.append(
                (
                    await call(
                        "DELETE", d.base + "/api/personality/about.name", headers=change_headers(d)
                    )
                )[2]
            )
            bodies.append((await call("GET", d.base + "/api/personality"))[2])
            return "\n".join(bodies)

    text = asyncio.run(run())
    assert "about" in text
    for secret in SECRETS:
        assert secret not in text


def test_a_failed_save_is_a_json_error_never_a_500(tmp_path, monkeypatch):
    import desk_buddy.settings_store as settings_store

    def disk_full(path, data):
        raise OSError("disk full")

    monkeypatch.setattr(settings_store, "write_json_atomic", disk_full)
    import desk_buddy.personality_store as personality_store

    monkeypatch.setattr(personality_store, "write_json_atomic", disk_full)

    async def run():
        async with running(tmp_path) as d:
            results = [
                await call(
                    "PUT",
                    d.base + "/api/settings",
                    body={"MAX_SENTENCES": 4},
                    headers=change_headers(d),
                ),
                await call(
                    "DELETE", d.base + "/api/settings/MAX_SENTENCES", headers=change_headers(d)
                ),
                await call(
                    "PUT",
                    d.base + "/api/personality",
                    body={"character": "Hi."},
                    headers=change_headers(d),
                ),
                await call(
                    "DELETE", d.base + "/api/personality/character", headers=change_headers(d)
                ),
            ]
            return results

    for status, _, body in asyncio.run(run()):
        assert status == 503
        assert "Couldn't save" in json.loads(body)["error"]


@pytest.mark.parametrize("length", ["abc", "-5", str(10**9)])
def test_odd_or_huge_content_lengths_are_refused_cleanly(tmp_path, length):
    import http.client

    async def run():
        async with running(tmp_path) as d:

            def send():
                conn = http.client.HTTPConnection("127.0.0.1", d.port, timeout=5)
                conn.putrequest("PUT", "/api/settings", skip_accept_encoding=True)
                conn.putheader("Origin", d.origin)
                conn.putheader("X-CARL-Token", TOKEN)
                conn.putheader("Content-Length", length)
                conn.endheaders()
                try:
                    return conn.getresponse().status
                finally:
                    conn.close()

            return await asyncio.to_thread(send)

    assert asyncio.run(run()) in (400, 413)


def test_a_body_bigger_than_the_cap_is_refused_even_without_a_length(tmp_path):
    import http.client

    async def run():
        async with running(tmp_path) as d:

            def send():
                conn = http.client.HTTPConnection("127.0.0.1", d.port, timeout=5)
                big = b'{"x": "' + b"a" * (200 * 1024) + b'"}'
                conn.request(
                    "PUT",
                    "/api/settings",
                    body=iter([big]),  # chunked: no Content-Length
                    headers={"Origin": d.origin, "X-CARL-Token": TOKEN},
                    encode_chunked=True,
                )
                try:
                    return conn.getresponse().status
                finally:
                    conn.close()

            return await asyncio.to_thread(send)

    assert asyncio.run(run()) == 413


# --- apps and bookmarks ---


def test_find_apps_then_save_the_allowlist(tmp_path):
    async def run():
        async with running(tmp_path) as d:
            put = {"apps": [{"app_id": "MSEdge", "names": ["Browser", "edge"]}]}
            # Not listed yet: refused.
            status, _, body = await call(
                "PUT", d.base + "/api/apps", body=put, headers=change_headers(d)
            )
            assert status == 400 and "apps.0" in json.loads(body)["errors"]
            status, _, body = await call(
                "GET", d.base + "/api/apps/available", headers={"X-CARL-Token": TOKEN}
            )
            assert status == 200, body
            assert json.loads(body)["apps"] == [
                {"name": "<b>Edge</b>", "app_id": "MSEdge"},  # data, as is
                {"name": "Notepad", "app_id": "Microsoft.WindowsNotepad_8wekyb3d8bbwe!App"},
            ]
            assert len(d.listings) == 1
            status, _, body = await call(
                "PUT", d.base + "/api/apps", body=put, headers=change_headers(d)
            )
            assert status == 200, body
            view = json.loads(body)
            assert view["apps"] == [
                {"app_id": "MSEdge", "title": "<b>Edge</b>", "names": ["browser", "edge"]}
            ]
            assert view["limits"] == {"apps": 50, "names": 3, "name": 40}
            status, _, body = await call("GET", d.base + "/api/apps")
            assert json.loads(body)["apps"] == view["apps"]
            status, _, body = await call(
                "PUT", d.base + "/api/apps", body={"apps": "x"}, headers=change_headers(d)
            )
            assert status == 400

    asyncio.run(run())


def test_bookmarks_round_trip_through_the_api(tmp_path):
    async def run():
        async with running(tmp_path) as d:
            status, _, body = await call("GET", d.base + "/api/bookmarks")
            assert status == 200 and json.loads(body)["bookmarks"] == []
            good = {"bookmarks": [{"name": "Weather", "url": "https://example.com/weather"}]}
            status, _, body = await call(
                "PUT", d.base + "/api/bookmarks", body=good, headers=change_headers(d)
            )
            assert status == 200, body
            assert json.loads(body)["bookmarks"] == [
                {"name": "weather", "url": "https://example.com/weather"}
            ]
            bad = {"bookmarks": [{"name": "evil", "url": "file:///C:/Windows/notepad.exe"}]}
            status, _, body = await call(
                "PUT", d.base + "/api/bookmarks", body=bad, headers=change_headers(d)
            )
            assert status == 400 and "bookmarks.0" in json.loads(body)["errors"]
            assert d.apps.snapshot()[2][0].name == "weather"  # unchanged

    asyncio.run(run())


@pytest.mark.parametrize(
    "headers",
    [{}, {"X-CARL-Token": "wrong"}, {"Origin": "ORIGIN"}],
    ids=["none", "wrong", "origin-only"],
)
def test_listing_the_apps_needs_the_token(tmp_path, headers):
    async def run():
        async with running(tmp_path) as d:
            sent = {k: (d.origin if v == "ORIGIN" else v) for k, v in headers.items()}
            status, _, _ = await call("GET", d.base + "/api/apps/available", headers=sent)
            assert status == 403
            assert d.listings == []  # PowerShell never started

    asyncio.run(run())


def test_a_failed_listing_is_a_json_error(tmp_path):
    from desk_buddy.apps_store import ListError

    async def run():
        async with running(tmp_path) as d:

            def broken(args, timeout):
                raise ListError("Windows took too long to list the apps.")

            d.apps._runner = broken
            status, _, body = await call(
                "GET", d.base + "/api/apps/available", headers={"X-CARL-Token": TOKEN}
            )
            assert status == 503
            assert json.loads(body)["error"] == "Windows took too long to list the apps."

    asyncio.run(run())


def test_a_corrupt_apps_file_shows_as_a_banner(tmp_path):
    (tmp_path / "apps.json").write_text("{broken", encoding="utf-8")

    async def run():
        async with running(tmp_path) as d:
            return [json.loads((await call("GET", d.base + p))[2]) for p in ("/api/apps",)]

    (view,) = asyncio.run(run())
    assert "apps.json" in view["error"] and view["apps"] == []


def test_no_secret_appears_in_apps_responses(tmp_path):
    async def run():
        async with running(tmp_path) as d:
            bodies = [
                (
                    await call(
                        "GET", d.base + "/api/apps/available", headers={"X-CARL-Token": TOKEN}
                    )
                )[2]
            ]
            for path, body in (
                ("/api/apps", {"apps": [{"app_id": "MSEdge", "names": ["browser"]}]}),
                ("/api/apps", {"apps": [{"app_id": "ANTHROPIC_API_KEY", "names": ["k"]}]}),
                ("/api/bookmarks", {"bookmarks": [{"name": "a", "url": "https://a.example"}]}),
                ("/api/bookmarks", {"bookmarks": [{"name": "a", "url": "nope"}]}),
            ):
                bodies.append(
                    (await call("PUT", d.base + path, body=body, headers=change_headers(d)))[2]
                )
            for path in ("/api/apps", "/api/bookmarks"):
                bodies.append((await call("GET", d.base + path))[2])
            return "\n".join(bodies)

    text = asyncio.run(run())
    assert "browser" in text
    for secret in SECRETS:
        assert secret not in text


def test_a_failed_apps_save_is_a_json_error(tmp_path, monkeypatch):
    import desk_buddy.apps_store as apps_store

    def disk_full(path, data):
        raise OSError("disk full")

    monkeypatch.setattr(apps_store, "write_json_atomic", disk_full)

    async def run():
        async with running(tmp_path) as d:
            return [
                await call(
                    "PUT", d.base + "/api/apps", body={"apps": []}, headers=change_headers(d)
                ),
                await call(
                    "PUT",
                    d.base + "/api/bookmarks",
                    body={"bookmarks": []},
                    headers=change_headers(d),
                ),
            ]

    for status, _, body in asyncio.run(run()):
        assert status == 503
        assert "Couldn't save" in json.loads(body)["error"]


# --- CSRF and rebinding ---


@pytest.mark.parametrize(
    "headers",
    [
        {},  # neither
        {"X-CARL-Token": TOKEN},  # no Origin
        {"Origin": "ORIGIN"},  # no token
        {"Origin": "ORIGIN", "X-CARL-Token": "wrong"},
        {"Origin": "http://evil.example", "X-CARL-Token": TOKEN},
        {"Origin": "http://127.0.0.1:1", "X-CARL-Token": TOKEN},
        {"Origin": "null", "X-CARL-Token": TOKEN},
    ],
)
def test_changes_without_the_token_and_our_origin_are_refused(tmp_path, headers):
    async def run():
        async with running(tmp_path) as d:
            sent = {k: (d.origin if v == "ORIGIN" else v) for k, v in headers.items()}
            d.apps.available()  # so a refused app change isn't refused for its ID
            results = [
                await call(
                    "PUT", d.base + "/api/settings", body={"MAX_SENTENCES": 4}, headers=sent
                ),
                await call(
                    "PUT", d.base + "/api/personality", body={"character": "x"}, headers=sent
                ),
                await call("DELETE", d.base + "/api/settings/MAX_SENTENCES", headers=sent),
                await call("DELETE", d.base + "/api/personality/character", headers=sent),
                await call(
                    "PUT",
                    d.base + "/api/apps",
                    body={"apps": [{"app_id": "MSEdge", "names": ["browser"]}]},
                    headers=sent,
                ),
                await call(
                    "PUT",
                    d.base + "/api/bookmarks",
                    body={"bookmarks": [{"name": "x", "url": "https://x.example"}]},
                    headers=sent,
                ),
            ]
            assert [r[0] for r in results] == [403] * 6
            assert d.settings.values == {}
            assert not (tmp_path / "personality.json").exists()
            assert not (tmp_path / "apps.json").exists()
            assert not (tmp_path / "bookmarks.json").exists()

    asyncio.run(run())


def test_localhost_origin_is_ours_too(tmp_path):
    async def run():
        async with running(tmp_path) as d:
            status, _, _ = await call(
                "PUT",
                d.base + "/api/settings",
                body={"MAX_SENTENCES": 4},
                headers=change_headers(d, Origin=f"http://localhost:{d.port}"),
            )
            assert status == 200

    asyncio.run(run())


def test_a_foreign_host_header_is_refused_dns_rebinding(tmp_path):
    async def run():
        async with running(tmp_path) as d:
            for path in ("/", "/api/settings", "/api/status", "/api/apps", "/api/bookmarks"):
                status, _, body = await call(
                    "GET", d.base + path, headers={"Host": f"evil.example:{d.port}"}
                )
                assert status == 403
                assert SECRETS[0] not in body
            status, _, _ = await call(
                "GET",
                d.base + "/api/apps/available",
                headers={"Host": f"evil.example:{d.port}", "X-CARL-Token": TOKEN},
            )
            assert status == 403 and d.listings == []

    asyncio.run(run())


def test_the_event_socket_needs_our_origin(tmp_path):
    async def run():
        async with running(tmp_path) as d:
            for origin in ("http://evil.example", None):
                with pytest.raises(InvalidStatus):
                    async with connect(f"ws://127.0.0.1:{d.port}/api/events", origin=origin):
                        pass

    asyncio.run(run())


def test_the_event_socket_sends_history_then_live_events(tmp_path):
    async def run():
        async with running(tmp_path) as d:
            d.bus.publish("state", name="listening")
            async with connect(f"ws://127.0.0.1:{d.port}/api/events", origin=d.origin) as ws:
                first = json.loads(await asyncio.wait_for(ws.recv(), 2))
                d.bus.publish("heard", text="<b>hello</b>", stt_ms=300)
                second = json.loads(await asyncio.wait_for(ws.recv(), 2))
            return first, second

    first, second = asyncio.run(run())
    assert first["type"] == "state" and first["name"] == "listening"
    assert second["type"] == "heard" and second["text"] == "<b>hello</b>"  # data, as is


# --- where and whether it listens ---


def test_it_binds_localhost_only(tmp_path):
    async def run():
        port = free_port()
        app = create_dashboard(
            port=port,
            token=TOKEN,
            settings=SettingsStore(
                tmp_path / "s.json", env_path=None, environ={"ANTHROPIC_API_KEY": "k"}
            ),
            live=LiveSettings(Settings(anthropic_api_key="k")),
            personality=PersonalityStore(tmp_path / "p.json"),
            bus=EventBus(),
            status=dict,
            preview=str,
        )
        server = await start_dashboard(app, port)
        try:
            return server.host
        finally:
            await server.stop()

    assert asyncio.run(run()) == "127.0.0.1"


def test_a_busy_port_is_not_fatal(tmp_path, caplog):
    caplog.set_level(logging.INFO)

    async def run():
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen()
            port = busy.getsockname()[1]
            app = create_dashboard(
                port=port,
                token=TOKEN,
                settings=SettingsStore(
                    tmp_path / "s.json", env_path=None, environ={"ANTHROPIC_API_KEY": "k"}
                ),
                live=LiveSettings(Settings(anthropic_api_key="k")),
                personality=PersonalityStore(tmp_path / "p.json"),
                bus=EventBus(),
                status=dict,
                preview=str,
            )
            return await start_dashboard(app, port)

    assert asyncio.run(run()) is None
    assert "Dashboard: off" in caplog.text


# --- the controls: Stop, Forget and Talk ---

CONTROLS = (
    ("/api/control/stop", None, "stop"),
    ("/api/control/forget", None, "forget"),
    ("/api/control/talk", {"action": "down"}, "down"),
    ("/api/control/talk", {"action": "up"}, "up"),
)


@pytest.mark.parametrize(("path", "body", "event"), CONTROLS)
def test_each_control_calls_back_with_its_event(tmp_path, path, body, event):
    calls = []

    async def run():
        async with running(tmp_path, control=calls.append) as d:
            status, _, text = await call(
                "POST", d.base + path, body=body, headers=change_headers(d)
            )
            assert (status, json.loads(text)) == (200, {"ok": True})

    asyncio.run(run())
    assert calls == [event]


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-CARL-Token": TOKEN},  # no Origin
        {"Origin": "ORIGIN"},  # no token
        {"Origin": "ORIGIN", "X-CARL-Token": "wrong"},
        {"Origin": "http://evil.example", "X-CARL-Token": TOKEN},
        {"Origin": "ORIGIN", "X-CARL-Token": TOKEN, "Host": "evil.example:HOSTPORT"},
    ],
)
def test_the_controls_need_our_host_origin_and_token(tmp_path, headers):
    calls = []

    async def run():
        async with running(tmp_path, control=calls.append) as d:
            sent = {
                k: (d.origin if v == "ORIGIN" else v.replace("HOSTPORT", str(d.port)))
                for k, v in headers.items()
            }
            statuses = [
                (await call("POST", d.base + path, body=body, headers=sent))[0]
                for path, body, _ in CONTROLS
            ]
            assert statuses == [403] * len(CONTROLS)

    asyncio.run(run())
    assert calls == []


@pytest.mark.parametrize(
    "body", [None, {}, {"action": "hold"}, {"action": "DOWN"}, {"action": 1}, ["down"]]
)
def test_a_bad_talk_action_is_a_400(tmp_path, body):
    calls = []

    async def run():
        async with running(tmp_path, control=calls.append) as d:
            status, _, _ = await call(
                "POST", d.base + "/api/control/talk", body=body, headers=change_headers(d)
            )
            assert status == 400

    asyncio.run(run())
    assert calls == []


def test_without_a_control_callback_the_controls_are_a_503(tmp_path):
    async def run():
        async with running(tmp_path) as d:
            for path, body, _ in CONTROLS:
                status, _, _ = await call(
                    "POST", d.base + path, body=body, headers=change_headers(d)
                )
                assert status == 503

    asyncio.run(run())


def test_a_failing_control_callback_is_a_json_503(tmp_path):
    def broken(event):
        raise RuntimeError("boom")

    async def run():
        async with running(tmp_path, control=broken) as d:
            status, _, text = await call(
                "POST", d.base + "/api/control/stop", headers=change_headers(d)
            )
            assert status == 503 and "error" in json.loads(text)

    asyncio.run(run())


class Timers:
    """A call_later shim: the test fires the timers itself, no real waiting."""

    def __init__(self):
        self.made = []

    def __call__(self, delay, callback):
        timer = FakeTimer(delay, callback)
        self.made.append(timer)
        return timer

    def live(self):
        return [t for t in self.made if not t.cancelled]

    def fire(self):
        for timer in self.live():
            timer.cancelled = True
            timer.callback()


class FakeTimer:
    def __init__(self, delay, callback):
        self.delay, self.callback, self.cancelled = delay, callback, False

    def cancel(self):
        self.cancelled = True


async def press(d, action):
    status, _, _ = await call(
        "POST", d.base + "/api/control/talk", body={"action": action}, headers=change_headers(d)
    )
    assert status == 200


def test_a_held_talk_is_released_by_the_server_after_the_cap(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    calls, timers = [], Timers()

    async def run():
        async with running(tmp_path, control=calls.append, call_later=timers) as d:
            await press(d, "down")
            assert [t.delay for t in timers.live()] == [60.0]
            timers.fire()

    asyncio.run(run())
    assert calls == ["down", "up"]
    assert any("held too long" in m for m in caplog.messages)


def test_the_pages_release_cancels_the_cap(tmp_path):
    calls, timers = [], Timers()

    async def run():
        async with running(tmp_path, control=calls.append, call_later=timers) as d:
            await press(d, "down")
            await press(d, "up")
            assert timers.live() == []

    asyncio.run(run())
    assert calls == ["down", "up"]


def test_a_second_press_restarts_the_cap(tmp_path):
    calls, timers = [], Timers()

    async def run():
        async with running(tmp_path, control=calls.append, call_later=timers) as d:
            await press(d, "down")
            first = timers.live()
            await press(d, "down")
            assert all(t.cancelled for t in first) and len(timers.live()) == 1
            timers.fire()

    asyncio.run(run())
    assert calls == ["down", "down", "up"]


@pytest.mark.parametrize("path", ["/api/control/stop", "/api/control/forget"])
def test_stop_and_forget_cancel_a_pending_cap(tmp_path, path):
    calls, timers = [], Timers()

    async def run():
        async with running(tmp_path, control=calls.append, call_later=timers) as d:
            await press(d, "down")
            status, _, _ = await call("POST", d.base + path, headers=change_headers(d))
            assert status == 200 and timers.live() == []

    asyncio.run(run())
    assert calls == ["down", path.rsplit("/", 1)[1]]


def test_the_event_socket_closing_releases_a_held_talk_at_once(tmp_path):
    calls, timers = [], Timers()

    async def run():
        async with running(tmp_path, control=calls.append, call_later=timers) as d:
            async with connect(f"ws://127.0.0.1:{d.port}/api/events", origin=d.origin):
                await press(d, "down")
            async with asyncio.timeout(2):  # the tab closed while Talk was held
                while calls != ["down", "up"]:
                    await asyncio.sleep(0.01)
            assert timers.live() == []

    asyncio.run(run())
    assert calls == ["down", "up"]


def test_the_event_socket_closing_with_no_hold_sends_nothing(tmp_path):
    calls = []

    async def run():
        async with running(tmp_path, control=calls.append) as d:
            async with connect(f"ws://127.0.0.1:{d.port}/api/events", origin=d.origin):
                await press(d, "down")
                await press(d, "up")
            await asyncio.sleep(0.2)

    asyncio.run(run())
    assert calls == ["down", "up"]


# --- the expression library (M9) ---


class LookSwitch:
    """The driver's switch: records what it was asked to send, and delivers it."""

    def __init__(self):
        self.sent = []

    def send_look(self, look):
        self.sent.append(("look", look))
        return True

    def send_sleep_look(self, look):
        self.sent.append(("sleep_look", look))
        return True

    def send_pose(self, pose):
        self.sent.append(("pose", pose))
        return True

    def send_sleep_pose(self, pose):
        self.sent.append(("sleep_pose", pose))
        return True


def looks_parts(tmp_path):
    """A real store and driver: library changes followed at once, other timers kept."""
    store = ExpressionStore(tmp_path / "expressions.json")
    switch = LookSwitch()
    timers = []

    def call_later(delay, fn):
        if delay == 0:
            fn()
        else:
            timers.append((delay, fn))

    driver = LookDriver(store, switch, call_later=call_later)
    return store, switch, driver


def with_smug(library, *, idle=None):
    """The library plus an own expression, smug (optionally the idle state's look)."""
    lib = json.loads(json.dumps(library))
    look = dict(lib["expressions"][0]["look"], color="#ff8800")
    lib["expressions"].append({"name": "smug", "hint": "being smug", "usable": True, "look": look})
    if idle:
        lib["states"]["idle"] = idle
    return lib


def test_expressions_get_needs_our_host_only_and_shows_the_robot_and_the_look(tmp_path):
    store, _, driver = looks_parts(tmp_path)

    async def run():
        async with running(tmp_path, expressions=store, look_driver=driver) as d:
            status, _, body = await call("GET", d.base + "/api/expressions")  # no token
            assert status == 200, body
            view = json.loads(body)
            assert view["library"] == default_library().to_json()
            assert view["builtins"][0] == "neutral" and view["limit"] == 24
            assert view["error"] is None and view["invalid"] == []
            assert view["robot_looks"] is False
            assert view["current"] == {
                "look": default_library().look("neutral").to_json(),
                "preview": False,
            }
            driver.on_robot(True, True)
            _, _, body = await call("GET", d.base + "/api/expressions")
            assert json.loads(body)["robot_looks"] is True
            status, _, _ = await call(
                "GET", d.base + "/api/expressions", headers={"Host": f"evil.example:{d.port}"}
            )
            assert status == 403

    asyncio.run(run())


def test_expressions_get_survives_a_failing_driver(tmp_path):
    store = ExpressionStore(tmp_path / "expressions.json")

    class Broken:
        @property
        def robot_looks(self):
            raise RuntimeError("boom")

        @property
        def current_look(self):
            raise RuntimeError("boom")

    async def run():
        async with running(tmp_path, expressions=store, look_driver=Broken()) as d:
            status, _, body = await call("GET", d.base + "/api/expressions")
            assert status == 200, body
            view = json.loads(body)
            assert (view["robot_looks"], view["current"]) == (False, None)
            assert view["library"] == default_library().to_json()

    asyncio.run(run())


def test_expressions_put_then_get_round_trip(tmp_path):
    store, switch, driver = looks_parts(tmp_path)

    async def run():
        async with running(tmp_path, expressions=store, look_driver=driver) as d:
            _, _, body = await call("GET", d.base + "/api/expressions")
            lib = with_smug(json.loads(body)["library"], idle="smug")
            status, _, body = await call(
                "PUT", d.base + "/api/expressions", body=lib, headers=change_headers(d)
            )
            assert status == 200, body
            put_view = json.loads(body)
            _, _, body = await call("GET", d.base + "/api/expressions")
            return lib, put_view, json.loads(body)

    lib, put_view, got = asyncio.run(run())
    assert put_view == got  # the PUT answers with the fresh GET body
    assert got["library"] == lib
    assert got["current"]["look"]["color"] == "#ff8800"  # idle now shows smug
    assert store.current().get("smug").hint == "being smug"
    assert json.loads((tmp_path / "expressions.json").read_text(encoding="utf-8")) == lib


def test_a_put_with_a_stale_version_is_a_409_and_saves_nothing(tmp_path):
    store, _, driver = looks_parts(tmp_path)

    async def run():
        async with running(tmp_path, expressions=store, look_driver=driver) as d:
            _, _, body = await call("GET", d.base + "/api/expressions")
            view = json.loads(body)
            stale = view["version"]
            # This tab saves with the version it read: fine, and the version moves on.
            mine = {**with_smug(view["library"]), "version": stale}
            status, _, body = await call(
                "PUT", d.base + "/api/expressions", body=mine, headers=change_headers(d)
            )
            assert status == 200, body
            assert json.loads(body)["version"] != stale
            # Another tab still holds the old version: refused, nothing saved.
            theirs = {**view["library"], "version": stale}
            theirs["expressions"][1]["hint"] = "lost update"
            status, _, body = await call(
                "PUT", d.base + "/api/expressions", body=theirs, headers=change_headers(d)
            )
            return status, json.loads(body)

    status, body = asyncio.run(run())
    assert status == 409
    assert body == {"error": "The expressions changed in another tab; reloaded."}
    assert store.current().get("smug") is not None
    assert store.current().get("happy").hint == "good news, jokes, warmth"


def test_a_put_without_a_version_still_saves_and_a_bad_version_is_a_400(tmp_path):
    store, _, driver = looks_parts(tmp_path)

    async def run():
        async with running(tmp_path, expressions=store, look_driver=driver) as d:
            lib = with_smug(default_library().to_json())
            ok = await call("PUT", d.base + "/api/expressions", body=lib, headers=change_headers(d))
            bad = await call(
                "PUT",
                d.base + "/api/expressions",
                body={**lib, "version": 7},
                headers=change_headers(d),
            )
            return ok[0], bad[0], json.loads(bad[2])

    ok, bad, body = asyncio.run(run())
    assert ok == 200 and bad == 400 and body["errors"]


@pytest.mark.parametrize(
    "body",
    [
        {"expressions": [], "states": {}},
        {"expressions": "all", "states": {}},
        {"library": {}},
    ],
)
def test_a_bad_library_is_a_400_with_its_errors(tmp_path, body):
    store, _, driver = looks_parts(tmp_path)

    async def run():
        async with running(tmp_path, expressions=store, look_driver=driver) as d:
            return await call(
                "PUT", d.base + "/api/expressions", body=body, headers=change_headers(d)
            )

    status, _, text = asyncio.run(run())
    errors = json.loads(text)["errors"]
    assert status == 400 and errors and all(isinstance(e, str) for e in errors)
    assert not (tmp_path / "expressions.json").exists()
    assert store.current() == default_library()


def test_a_body_that_isnt_a_json_object_is_a_400(tmp_path):
    store, _, driver = looks_parts(tmp_path)

    async def run():
        async with running(tmp_path, expressions=store, look_driver=driver) as d:
            return [
                (await call(method, d.base + path, body=["x"], headers=change_headers(d)))[0]
                for method, path in (
                    ("PUT", "/api/expressions"),
                    ("POST", "/api/expressions/preview"),
                )
            ]

    assert asyncio.run(run()) == [400, 400]


def test_deleting_an_expression_a_state_uses_is_refused(tmp_path):
    store, _, driver = looks_parts(tmp_path)

    async def run():
        async with running(tmp_path, expressions=store, look_driver=driver) as d:
            lib = with_smug(default_library().to_json(), idle="smug")
            status, _, _ = await call(
                "PUT", d.base + "/api/expressions", body=lib, headers=change_headers(d)
            )
            assert status == 200
            lib["expressions"] = [e for e in lib["expressions"] if e["name"] != "smug"]
            return await call(
                "PUT", d.base + "/api/expressions", body=lib, headers=change_headers(d)
            )

    status, _, text = asyncio.run(run())
    assert status == 400
    assert json.loads(text)["errors"] == [
        "states idle: idle uses smug, which isn't in the library."
    ]
    assert store.current().get("smug") is not None


def test_reset_one_built_in_or_everything(tmp_path):
    store, _, driver = looks_parts(tmp_path)

    async def run():
        async with running(tmp_path, expressions=store, look_driver=driver) as d:
            lib = with_smug(default_library().to_json())
            lib["expressions"][1]["hint"] = "very good news"  # happy
            status, _, _ = await call(
                "PUT", d.base + "/api/expressions", body=lib, headers=change_headers(d)
            )
            assert status == 200
            status, _, body = await call(
                "DELETE", d.base + "/api/expressions/happy", headers=change_headers(d)
            )
            assert status == 200, body
            names = [e["name"] for e in json.loads(body)["library"]["expressions"]]
            assert "smug" in names and "robot_looks" in json.loads(body)
            assert store.current().get("happy").hint == "good news, jokes, warmth"
            for name in ("nope", "smug"):  # unknown, and an own one (not a built-in)
                status, _, body = await call(
                    "DELETE", d.base + f"/api/expressions/{name}", headers=change_headers(d)
                )
                assert status == 404 and "error" in json.loads(body)
            status, _, body = await call(
                "DELETE", d.base + "/api/expressions", headers=change_headers(d)
            )
            assert status == 200, body
            assert json.loads(body)["library"] == default_library().to_json()

    asyncio.run(run())
    assert store.current() == default_library()


def test_preview_refused_bad_shown_and_stopped(tmp_path):
    store, switch, driver = looks_parts(tmp_path)
    look = dict(default_library().look("neutral").to_json(), color="#00ff00")

    async def run():
        async with running(tmp_path, expressions=store, look_driver=driver) as d:
            url = d.base + "/api/expressions/preview"
            status, _, body = await call(
                "POST", url, body={"look": look}, headers=change_headers(d)
            )
            assert status == 409
            assert json.loads(body) == {"error": "Connect the robot to show a look on it."}
            driver.on_robot(True, True)
            for bad in ({"look": {"kind": "wink"}}, {"look": None}, {}):
                status, _, body = await call("POST", url, body=bad, headers=change_headers(d))
                assert status == 400 and json.loads(body)["errors"], bad
            status, _, body = await call(
                "POST", url, body={"look": look}, headers=change_headers(d)
            )
            assert (status, json.loads(body)) == (200, {"ok": True})
            assert driver.previewing
            assert switch.sent[-1][0] == "look" and switch.sent[-1][1].color == "#00ff00"
            driver.on_state("thinking")  # busy now: refused
            status, _, body = await call(
                "POST", url, body={"look": look}, headers=change_headers(d)
            )
            assert status == 409 and "busy" in json.loads(body)["error"]
            driver.on_state("idle")
            status, _, _ = await call("POST", url, body={"look": look}, headers=change_headers(d))
            assert status == 200 and driver.previewing
            status, _, body = await call("POST", url + "/stop", headers=change_headers(d))
            assert (status, json.loads(body)) == (200, {"ok": True})
            assert not driver.previewing
            assert switch.sent[-1][1] == default_library().look("neutral")

    asyncio.run(run())


def test_a_closing_page_socket_ends_the_preview(tmp_path):
    store, switch, driver = looks_parts(tmp_path)
    driver.on_robot(True, True)
    look = dict(default_library().look("neutral").to_json(), color="#00ff00")

    async def run():
        async with running(tmp_path, expressions=store, look_driver=driver) as d:
            async with connect(f"ws://127.0.0.1:{d.port}/api/events", origin=d.origin):
                status, _, _ = await call(
                    "POST",
                    d.base + "/api/expressions/preview",
                    body={"look": look},
                    headers=change_headers(d),
                )
                assert status == 200 and driver.previewing
            async with asyncio.timeout(2):
                while driver.previewing:
                    await asyncio.sleep(0.01)

    asyncio.run(run())
    assert switch.sent[-1][1] == default_library().look("neutral")


def test_a_failing_page_closed_hook_never_breaks_the_socket(tmp_path, caplog):
    store = ExpressionStore(tmp_path / "expressions.json")
    closed = []

    class Broken:
        robot_looks = False
        current_look = None

        def on_page_closed(self):
            closed.append(True)
            raise RuntimeError("boom")

    async def run():
        async with running(tmp_path, expressions=store, look_driver=Broken()) as d:
            async with connect(f"ws://127.0.0.1:{d.port}/api/events", origin=d.origin):
                pass
            async with asyncio.timeout(2):
                while not closed:
                    await asyncio.sleep(0.01)
            async with connect(f"ws://127.0.0.1:{d.port}/api/events", origin=d.origin) as ws:
                d.bus.publish("state", name="idle")
                assert json.loads(await asyncio.wait_for(ws.recv(), 2))["type"] == "state"

    asyncio.run(run())
    assert "the look driver's page-closed hook failed" in caplog.text


EXPRESSION_CHANGES = (
    ("PUT", "/api/expressions", default_library().to_json()),
    ("DELETE", "/api/expressions/happy", None),
    ("DELETE", "/api/expressions", None),
    ("POST", "/api/expressions/preview", {"look": default_library().look("neutral").to_json()}),
    ("POST", "/api/expressions/preview/stop", None),
)


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-CARL-Token": TOKEN},  # no Origin
        {"Origin": "ORIGIN"},  # no token
        {"Origin": "ORIGIN", "X-CARL-Token": "wrong"},
        {"Origin": "http://evil.example", "X-CARL-Token": TOKEN},
        {"Origin": "ORIGIN", "X-CARL-Token": TOKEN, "Host": "evil.example:HOSTPORT"},
    ],
)
def test_expression_changes_need_our_host_origin_and_token(tmp_path, headers):
    store, switch, driver = looks_parts(tmp_path)
    driver.on_robot(True, True)
    sent_before = list(switch.sent)

    async def run():
        async with running(tmp_path, expressions=store, look_driver=driver) as d:
            sent = {
                k: (d.origin if v == "ORIGIN" else v.replace("HOSTPORT", str(d.port)))
                for k, v in headers.items()
            }
            return [
                (await call(method, d.base + path, body=body, headers=sent))[0]
                for method, path, body in EXPRESSION_CHANGES
            ]

    assert asyncio.run(run()) == [403] * len(EXPRESSION_CHANGES)
    assert not (tmp_path / "expressions.json").exists()
    assert switch.sent == sent_before and not driver.previewing


@pytest.mark.parametrize("which", ["neither", "no store", "no driver"])
def test_without_a_store_or_driver_every_expressions_endpoint_is_a_503(tmp_path, which):
    store, _, driver = looks_parts(tmp_path)
    extra = {
        "neither": {},
        "no store": {"look_driver": driver},
        "no driver": {"expressions": store},
    }[which]

    async def run():
        async with running(tmp_path, **extra) as d:
            results = [(await call("GET", d.base + "/api/expressions"))[0]]
            for method, path, body in EXPRESSION_CHANGES:
                results.append(
                    (await call(method, d.base + path, body=body, headers=change_headers(d)))[0]
                )
            return results

    assert asyncio.run(run()) == [503] * (len(EXPRESSION_CHANGES) + 1)


def test_a_failed_expressions_save_is_a_json_error(tmp_path, monkeypatch):
    import desk_buddy.expressions as expressions

    def disk_full(path, data):
        raise OSError("disk full")

    store, _, driver = looks_parts(tmp_path)
    monkeypatch.setattr(expressions, "write_json_atomic", disk_full)

    async def run():
        async with running(tmp_path, expressions=store, look_driver=driver) as d:
            return [
                await call(
                    "PUT",
                    d.base + "/api/expressions",
                    body=with_smug(default_library().to_json()),
                    headers=change_headers(d),
                ),
                await call("DELETE", d.base + "/api/expressions/happy", headers=change_headers(d)),
                await call("DELETE", d.base + "/api/expressions", headers=change_headers(d)),
            ]

    for status, _, body in asyncio.run(run()):
        assert status == 503
        assert "Couldn't save" in json.loads(body)["error"]


def test_a_corrupt_expressions_file_shows_in_the_view_and_the_status(tmp_path):
    (tmp_path / "expressions.json").write_text("{nope", encoding="utf-8")
    store, _, driver = looks_parts(tmp_path)

    async def run():
        async with running(tmp_path, expressions=store, look_driver=driver) as d:
            _, _, body = await call("GET", d.base + "/api/expressions")
            return json.loads(body)

    view = asyncio.run(run())
    assert "expressions.json" in view["error"]
    status = build_status(
        Settings(anthropic_api_key="k"),
        voice="sapi",
        tools=(),
        robot=None,
        state="idle",
        dashboard_port=8766,
        expressions_error=store.error,
    )
    assert status["expressions_error"] == store.error
    plain = build_status(
        Settings(anthropic_api_key="k"),
        voice="sapi",
        tools=(),
        robot=None,
        state="idle",
        dashboard_port=8766,
    )
    assert plain["expressions_error"] is None


def test_an_oversized_expressions_put_is_a_413_and_nothing_is_written(tmp_path):
    import http.client

    store, _, driver = looks_parts(tmp_path)

    async def run():
        async with running(tmp_path, expressions=store, look_driver=driver) as d:

            def send():
                # The guard answers on the length alone, before any body is read.
                conn = http.client.HTTPConnection("127.0.0.1", d.port, timeout=5)
                conn.putrequest("PUT", "/api/expressions", skip_accept_encoding=True)
                conn.putheader("Origin", d.origin)
                conn.putheader("X-CARL-Token", TOKEN)
                conn.putheader("Content-Type", "application/json")
                conn.putheader("Content-Length", str(64 * 1024 + 1))
                conn.endheaders()
                try:
                    return conn.getresponse().status
                finally:
                    conn.close()

            return await asyncio.to_thread(send)

    assert asyncio.run(run()) == 413
    assert not (tmp_path / "expressions.json").exists()
    assert store.current() == default_library()


def test_a_chunked_oversized_expressions_put_is_a_413_and_nothing_is_written(tmp_path):
    import http.client

    store, _, driver = looks_parts(tmp_path)

    async def run():
        async with running(tmp_path, expressions=store, look_driver=driver) as d:

            def send():
                conn = http.client.HTTPConnection("127.0.0.1", d.port, timeout=5)
                big = b'{"x": "' + b"a" * (200 * 1024) + b'"}'
                conn.request(
                    "PUT",
                    "/api/expressions",
                    body=iter([big]),  # chunked: no Content-Length
                    headers={"Origin": d.origin, "X-CARL-Token": TOKEN},
                    encode_chunked=True,
                )
                try:
                    return conn.getresponse().status
                finally:
                    conn.close()

            return await asyncio.to_thread(send)

    assert asyncio.run(run()) == 413
    assert not (tmp_path / "expressions.json").exists()


@pytest.mark.parametrize("name", ["..%2Fx", "a" * 300, "SAD", "smug"])
def test_resetting_anything_but_a_built_in_is_a_404_and_writes_nothing(tmp_path, name):
    store, _, driver = looks_parts(tmp_path)
    resets = []
    real_reset = store.reset
    store.reset = lambda n: resets.append(n) or real_reset(n)

    async def run():
        async with running(tmp_path, expressions=store, look_driver=driver) as d:
            return await call(
                "DELETE", d.base + f"/api/expressions/{name}", headers=change_headers(d)
            )

    status, _, _ = asyncio.run(run())
    assert status == 404
    assert resets == []  # refused before the store is asked
    assert not (tmp_path / "expressions.json").exists()


def test_a_view_that_fails_after_a_save_still_says_it_was_saved(tmp_path, caplog):
    store, _, driver = looks_parts(tmp_path)

    def broken_view():
        raise RuntimeError("boom")

    async def run():
        async with running(tmp_path, expressions=store, look_driver=driver) as d:
            store.view = broken_view
            results = [
                await call(
                    "PUT",
                    d.base + "/api/expressions",
                    body=with_smug(default_library().to_json()),
                    headers=change_headers(d),
                ),
                await call("DELETE", d.base + "/api/expressions/happy", headers=change_headers(d)),
                await call("DELETE", d.base + "/api/expressions", headers=change_headers(d)),
            ]
            get = await call("GET", d.base + "/api/expressions")
            return results, get

    results, get = asyncio.run(run())
    for status, _, body in results:
        assert (status, json.loads(body)) == (200, {"ok": True, "saved": True})
    assert get[0] == 503  # a plain read that fails is still a 503
    assert (tmp_path / "expressions.json").exists()
    assert "couldn't read the expressions" in caplog.text


# --- the head's poses ---


def poses_parts(tmp_path):
    """looks_parts plus a real pose driver on the same store and switch."""
    store, switch, look_driver = looks_parts(tmp_path)

    def call_later(delay, fn):
        if delay == 0:
            fn()

    pose_driver = PoseDriver(store, switch, call_later=call_later)
    return store, switch, look_driver, pose_driver


def pose_json(pan=0, tilt=0, speed=90):
    return {"pan": pan, "tilt": tilt, "speed": speed}


POSE_CHANGES = (
    ("POST", "/api/expressions/pose-preview", {"pose": pose_json(pan=20)}),
    ("POST", "/api/expressions/pose-preview/stop", None),
)


def test_robot_poses_is_in_the_view_and_follows_the_driver(tmp_path):
    store, _, look_driver, pose_driver = poses_parts(tmp_path)

    async def run():
        async with running(
            tmp_path, expressions=store, look_driver=look_driver, pose_driver=pose_driver
        ) as d:
            _, _, body = await call("GET", d.base + "/api/expressions")
            before = json.loads(body)
            pose_driver.on_robot(True, True)
            _, _, body = await call("GET", d.base + "/api/expressions")
            return before, json.loads(body)

    before, after = asyncio.run(run())
    assert before["robot_poses"] is False and after["robot_poses"] is True
    assert after["robot_looks"] is False  # the two flags are separate
    assert after["head_states"] == ["idle", "thinking", "speaking", "asleep"]


def test_robot_poses_is_false_without_a_pose_driver_or_when_it_fails(tmp_path):
    store, _, look_driver = looks_parts(tmp_path)

    class Broken:
        @property
        def robot_poses(self):
            raise RuntimeError("boom")

    async def run(**extra):
        async with running(tmp_path, expressions=store, look_driver=look_driver, **extra) as d:
            status, _, body = await call("GET", d.base + "/api/expressions")
            return status, json.loads(body)

    for extra in ({}, {"pose_driver": Broken()}):
        status, view = asyncio.run(run(**extra))
        assert status == 200 and view["robot_poses"] is False
        assert view["library"] == default_library().to_json()


def test_a_put_with_head_round_trips_and_a_put_without_head_keeps_it(tmp_path):
    store, _, look_driver, pose_driver = poses_parts(tmp_path)

    async def run():
        async with running(
            tmp_path, expressions=store, look_driver=look_driver, pose_driver=pose_driver
        ) as d:
            _, _, body = await call("GET", d.base + "/api/expressions")
            view = json.loads(body)
            lib = view["library"]
            lib["head"]["thinking"] = pose_json(pan=-30, tilt=12, speed=45)
            status, _, body = await call(
                "PUT",
                d.base + "/api/expressions",
                body={**lib, "version": view["version"]},
                headers=change_headers(d),
            )
            assert status == 200, body
            _, _, body = await call("GET", d.base + "/api/expressions")
            got = json.loads(body)
            assert got["library"]["head"] == lib["head"]
            # An expression save from a page that sends no head keeps the saved poses.
            no_head = with_smug(got["library"])
            del no_head["head"]
            status, _, body = await call(
                "PUT",
                d.base + "/api/expressions",
                body={**no_head, "version": got["version"]},
                headers=change_headers(d),
            )
            assert status == 200, body
            return lib, json.loads(body)

    lib, view = asyncio.run(run())
    assert view["library"]["head"] == lib["head"]
    assert "smug" in [e["name"] for e in view["library"]["expressions"]]
    assert store.current().head["thinking"].to_json() == pose_json(pan=-30, tilt=12, speed=45)


def test_a_head_save_with_a_stale_version_is_a_409_and_a_bad_head_a_400(tmp_path):
    store, _, look_driver, pose_driver = poses_parts(tmp_path)

    async def run():
        async with running(
            tmp_path, expressions=store, look_driver=look_driver, pose_driver=pose_driver
        ) as d:
            _, _, body = await call("GET", d.base + "/api/expressions")
            view = json.loads(body)
            stale = view["version"]
            mine = json.loads(json.dumps(view["library"]))
            mine["head"]["idle"] = pose_json(pan=5)
            first = await call(
                "PUT",
                d.base + "/api/expressions",
                body={**mine, "version": stale},
                headers=change_headers(d),
            )
            theirs = json.loads(json.dumps(view["library"]))
            theirs["head"]["idle"] = pose_json(pan=-5)
            second = await call(
                "PUT",
                d.base + "/api/expressions",
                body={**theirs, "version": stale},
                headers=change_headers(d),
            )
            bad = json.loads(json.dumps(view["library"]))
            bad["head"]["idle"] = pose_json(pan=99)
            third = await call(
                "PUT", d.base + "/api/expressions", body=bad, headers=change_headers(d)
            )
            return first[0], second, third

    first, second, third = asyncio.run(run())
    assert first == 200
    assert second[0] == 409
    assert json.loads(second[2]) == {"error": "The expressions changed in another tab; reloaded."}
    assert third[0] == 400
    assert json.loads(third[2])["errors"] == ["head idle pan: must be from -60 to 60."]
    assert store.current().head["idle"].to_json() == pose_json(pan=5)


def test_pose_preview_refused_bad_shown_and_stopped(tmp_path):
    store, switch, look_driver, pose_driver = poses_parts(tmp_path)

    async def run():
        async with running(
            tmp_path, expressions=store, look_driver=look_driver, pose_driver=pose_driver
        ) as d:
            url = d.base + "/api/expressions/pose-preview"
            good = {"pose": pose_json(pan=20, tilt=-10, speed=60)}
            status, _, body = await call("POST", url, body=good, headers=change_headers(d))
            assert status == 409
            assert json.loads(body) == {"error": "Connect the robot to move its head."}
            pose_driver.on_robot(True, True)
            for bad in (
                {"pose": pose_json(pan=61)},
                {"pose": {"pan": 0, "tilt": 0}},
                {"pose": {**pose_json(), "roll": 1}},
                {"pose": {"pan": True, "tilt": 0, "speed": 90}},
                {"pose": None},
                {},
            ):
                status, _, body = await call("POST", url, body=bad, headers=change_headers(d))
                errors = json.loads(body)["errors"]
                assert status == 400 and errors and all(isinstance(e, str) for e in errors), bad
            status, _, body = await call("POST", url, body=["x"], headers=change_headers(d))
            assert status == 400
            assert not pose_driver.previewing
            status, _, body = await call("POST", url, body=good, headers=change_headers(d))
            assert (status, json.loads(body)) == (200, {"ok": True})
            assert pose_driver.previewing
            assert switch.sent[-1] == ("pose", Pose(20, -10, 60))
            pose_driver.on_state("thinking")  # busy now: refused
            status, _, body = await call("POST", url, body=good, headers=change_headers(d))
            assert status == 409 and "busy" in json.loads(body)["error"]
            pose_driver.on_state("idle")
            status, _, _ = await call("POST", url, body=good, headers=change_headers(d))
            assert status == 200 and pose_driver.previewing
            status, _, body = await call("POST", url + "/stop", headers=change_headers(d))
            assert (status, json.loads(body)) == (200, {"ok": True})
            assert not pose_driver.previewing
            assert switch.sent[-1] == ("pose", default_library().head["idle"])

    asyncio.run(run())


def test_the_pose_preview_never_touches_the_look_preview(tmp_path):
    store, _, look_driver, pose_driver = poses_parts(tmp_path)
    look_driver.on_robot(True, True)
    pose_driver.on_robot(True, True)
    look = dict(default_library().look("neutral").to_json(), color="#00ff00")

    async def run():
        async with running(
            tmp_path, expressions=store, look_driver=look_driver, pose_driver=pose_driver
        ) as d:
            await call(
                "POST",
                d.base + "/api/expressions/preview",
                body={"look": look},
                headers=change_headers(d),
            )
            await call(
                "POST",
                d.base + "/api/expressions/pose-preview",
                body={"pose": pose_json(pan=20)},
                headers=change_headers(d),
            )
            assert look_driver.previewing and pose_driver.previewing
            await call(
                "POST", d.base + "/api/expressions/pose-preview/stop", headers=change_headers(d)
            )
            assert look_driver.previewing and not pose_driver.previewing
            await call("POST", d.base + "/api/expressions/preview/stop", headers=change_headers(d))
            assert not look_driver.previewing

    asyncio.run(run())


def test_a_closing_page_socket_ends_the_pose_preview(tmp_path):
    store, switch, look_driver, pose_driver = poses_parts(tmp_path)
    pose_driver.on_robot(True, True)

    async def run():
        async with running(
            tmp_path, expressions=store, look_driver=look_driver, pose_driver=pose_driver
        ) as d:
            async with connect(f"ws://127.0.0.1:{d.port}/api/events", origin=d.origin):
                status, _, _ = await call(
                    "POST",
                    d.base + "/api/expressions/pose-preview",
                    body={"pose": pose_json(pan=20)},
                    headers=change_headers(d),
                )
                assert status == 200 and pose_driver.previewing
            async with asyncio.timeout(2):
                while pose_driver.previewing:
                    await asyncio.sleep(0.01)

    asyncio.run(run())
    assert switch.sent[-1] == ("pose", default_library().head["idle"])


def test_a_failing_pose_page_closed_hook_still_ends_the_look_preview(tmp_path, caplog):
    store, _, look_driver = looks_parts(tmp_path)
    look_driver.on_robot(True, True)
    look = default_library().look("neutral").to_json()
    closed = []

    class Broken:
        robot_poses = False

        def on_page_closed(self):
            closed.append(True)
            raise RuntimeError("boom")

    async def run():
        async with running(
            tmp_path, expressions=store, look_driver=look_driver, pose_driver=Broken()
        ) as d:
            async with connect(f"ws://127.0.0.1:{d.port}/api/events", origin=d.origin):
                await call(
                    "POST",
                    d.base + "/api/expressions/preview",
                    body={"look": look},
                    headers=change_headers(d),
                )
                assert look_driver.previewing
            async with asyncio.timeout(2):
                while not closed or look_driver.previewing:
                    await asyncio.sleep(0.01)
            async with connect(f"ws://127.0.0.1:{d.port}/api/events", origin=d.origin) as ws:
                d.bus.publish("state", name="idle")
                assert json.loads(await asyncio.wait_for(ws.recv(), 2))["type"] == "state"

    asyncio.run(run())
    assert "the pose driver's page-closed hook failed" in caplog.text


def test_a_failing_look_page_closed_hook_still_ends_the_pose_preview(tmp_path, caplog):
    store, switch, _, pose_driver = poses_parts(tmp_path)
    pose_driver.on_robot(True, True)
    closed = []

    class Broken:
        robot_looks = False

        def on_page_closed(self):
            closed.append(True)
            raise RuntimeError("boom")

    async def run():
        async with running(
            tmp_path, expressions=store, look_driver=Broken(), pose_driver=pose_driver
        ) as d:
            async with connect(f"ws://127.0.0.1:{d.port}/api/events", origin=d.origin):
                status, _, _ = await call(
                    "POST",
                    d.base + "/api/expressions/pose-preview",
                    body={"pose": pose_json(pan=20)},
                    headers=change_headers(d),
                )
                assert status == 200 and pose_driver.previewing
            async with asyncio.timeout(2):
                while not closed or pose_driver.previewing:
                    await asyncio.sleep(0.01)

    asyncio.run(run())
    assert switch.sent[-1] == ("pose", default_library().head["idle"])
    assert "the look driver's page-closed hook failed" in caplog.text


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-CARL-Token": TOKEN},  # no Origin
        {"Origin": "ORIGIN"},  # no token
        {"Origin": "ORIGIN", "X-CARL-Token": "wrong"},
        {"Origin": "http://evil.example", "X-CARL-Token": TOKEN},
        {"Origin": "ORIGIN", "X-CARL-Token": TOKEN, "Host": "evil.example:HOSTPORT"},
    ],
)
def test_pose_changes_need_our_host_origin_and_token(tmp_path, headers):
    store, switch, look_driver, pose_driver = poses_parts(tmp_path)
    pose_driver.on_robot(True, True)
    sent_before = list(switch.sent)

    async def run():
        async with running(
            tmp_path, expressions=store, look_driver=look_driver, pose_driver=pose_driver
        ) as d:
            sent = {
                k: (d.origin if v == "ORIGIN" else v.replace("HOSTPORT", str(d.port)))
                for k, v in headers.items()
            }
            return [
                (await call(method, d.base + path, body=body, headers=sent))[0]
                for method, path, body in POSE_CHANGES
            ]

    assert asyncio.run(run()) == [403] * len(POSE_CHANGES)
    assert switch.sent == sent_before and not pose_driver.previewing


@pytest.mark.parametrize("which", ["no pose driver", "no store", "no look driver"])
def test_the_pose_endpoints_are_a_503_without_the_store_or_a_driver(tmp_path, which):
    store, _, look_driver, pose_driver = poses_parts(tmp_path)
    pose_driver.on_robot(True, True)
    extra = {
        "no pose driver": {"expressions": store, "look_driver": look_driver},
        "no store": {"look_driver": look_driver, "pose_driver": pose_driver},
        "no look driver": {"expressions": store, "pose_driver": pose_driver},
    }[which]

    async def run():
        async with running(tmp_path, **extra) as d:
            return [
                (await call(method, d.base + path, body=body, headers=change_headers(d)))
                for method, path, body in POSE_CHANGES
            ]

    for status, _, body in asyncio.run(run()):
        assert status == 503 and "error" in json.loads(body)
    assert not pose_driver.previewing


def test_get_and_put_still_work_without_the_pose_driver(tmp_path):
    store, _, look_driver = looks_parts(tmp_path)

    async def run():
        async with running(tmp_path, expressions=store, look_driver=look_driver) as d:
            lib = default_library().to_json()
            lib["head"]["asleep"] = pose_json(tilt=-20)
            put = await call(
                "PUT", d.base + "/api/expressions", body=lib, headers=change_headers(d)
            )
            get = await call("GET", d.base + "/api/expressions")
            return put, get

    put, get = asyncio.run(run())
    assert put[0] == 200 and get[0] == 200
    assert json.loads(get[2])["library"]["head"]["asleep"] == pose_json(tilt=-20)


# --- the camera: snapshots on the Live tab ---

JPEG = b"\xff\xd8\xff\xe0PLANTED-SNAPSHOT-BYTES\xff\xd9"


class FakeHub:
    def __init__(self, kept=None, connected=True, sensor="GC2145"):
        self.kept = dict(kept or {})
        self.connected = connected
        self.sensor = sensor

    def get(self, id_):
        return self.kept.get(id_)


def get_raw(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def test_a_kept_snapshot_comes_back_as_a_jpeg_that_is_never_cached(tmp_path):
    async def run():
        async with running(tmp_path, camera=FakeHub({7: JPEG})) as d:
            return await asyncio.to_thread(
                get_raw, d.base + "/api/camera/snapshot/7", {"X-CARL-Token": TOKEN}
            )

    status, headers, body = asyncio.run(run())
    assert status == 200
    assert body == JPEG
    assert headers["content-type"] == "image/jpeg"
    assert headers["cache-control"] == "no-store"
    assert headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize(
    "headers",
    [{}, {"X-CARL-Token": "wrong"}, {"Origin": "ORIGIN"}],
    ids=["none", "wrong", "origin-only"],
)
def test_a_snapshot_needs_the_token(tmp_path, headers):
    async def run():
        async with running(tmp_path, camera=FakeHub({7: JPEG})) as d:
            sent = {k: (d.origin if v == "ORIGIN" else v) for k, v in headers.items()}
            return await asyncio.to_thread(get_raw, d.base + "/api/camera/snapshot/7", sent)

    status, _, body = asyncio.run(run())
    assert status == 403
    assert JPEG not in body


def test_a_snapshot_needs_our_host(tmp_path):
    async def run():
        async with running(tmp_path, camera=FakeHub({7: JPEG})) as d:
            return await asyncio.to_thread(
                get_raw,
                d.base + "/api/camera/snapshot/7",
                {"X-CARL-Token": TOKEN, "Host": f"evil.example:{d.port}"},
            )

    status, _, body = asyncio.run(run())
    assert status == 403
    assert JPEG not in body


@pytest.mark.parametrize(
    ("hub", "path"),
    [
        ("hub", "8"),  # never kept, or no longer
        ("none", "7"),  # no camera hub at all
        ("hub", "seven"),
        ("hub", "-7"),
        ("hub", "7.0"),
        ("hub", "99999999999999999999"),
    ],
)
def test_an_unknown_snapshot_is_a_404_with_no_detail(tmp_path, hub, path):
    extra = {"camera": FakeHub({7: JPEG})} if hub == "hub" else {}

    async def run():
        async with running(tmp_path, **extra) as d:
            return await asyncio.to_thread(
                get_raw, f"{d.base}/api/camera/snapshot/{path}", {"X-CARL-Token": TOKEN}
            )

    status, _, body = asyncio.run(run())
    assert status == 404
    assert body == b""


def test_the_policy_allows_blob_pictures(tmp_path):
    async def run():
        async with running(tmp_path) as d:
            return await call("GET", d.base + "/")

    _, headers, _ = asyncio.run(run())
    assert "img-src 'self' data: blob:;" in headers["content-security-policy"]


def test_the_status_says_whether_the_camera_is_on_never_its_token():
    s = Settings(anthropic_api_key=SECRETS[0], camera_token=SECRETS[4])
    common = {"voice": "sapi", "tools": (), "robot": None, "state": "idle", "dashboard_port": 1}
    linked = build_status(s, camera=FakeHub(), **common)
    assert linked["camera"] == {"enabled": True, "connected": True, "sensor": "GC2145"}
    gone = build_status(s, camera=FakeHub(connected=False, sensor=""), **common)
    assert gone["camera"] == {"enabled": True, "connected": False, "sensor": ""}
    no_hub = build_status(s, **common)
    assert no_hub["camera"] == {"enabled": True, "connected": False, "sensor": ""}
    off = build_status(Settings(anthropic_api_key="k"), **common)
    assert off["camera"]["enabled"] is False
    for status in (linked, gone, no_hub):
        assert SECRETS[4] not in json.dumps(status)


def test_no_snapshot_bytes_reach_any_event(tmp_path):
    from desk_buddy.tools.camera import CameraTools

    class Hub(FakeHub):
        def snapshot_threadsafe(self, loop, timeout):
            from desk_buddy.camera import Snapshot

            self.kept[9] = JPEG
            return Snapshot(9, JPEG)

    hub = Hub()

    async def run():
        async with running(tmp_path, camera=hub) as d:
            tools = CameraTools(hub, asyncio.get_running_loop(), d.bus, enabled=lambda: True)
            await asyncio.to_thread(tools.look)
            history = json.dumps(d.bus.recent())
            async with connect(f"ws://127.0.0.1:{d.port}/api/events", origin=d.origin) as ws:
                sent = [await asyncio.wait_for(ws.recv(), 2) for _ in range(2)]
            return history, sent

    history, sent = asyncio.run(run())
    assert '"snapshot"' in history and '"snapshot_id": 9' in history
    assert '"outcome": "ok", "snapshot_id": 9' in history  # the look line carries it too
    for text in (history, *sent):
        assert "PLANTED-SNAPSHOT-BYTES" not in text
        assert base64.b64encode(JPEG).decode() not in text  # nor as base64
        assert JPEG.hex() not in text  # nor as hex
