"""The dashboard: a local web page for CARL (live events, settings, personality, the apps
and websites CARL may open).

It listens on 127.0.0.1 only (DASHBOARD_PORT, default 8766), in CARL's own event loop.
Nothing off this PC can connect, so there's no password, but a web page in the user's own
browser could still try to reach it, so:

- every request must carry our Host (127.0.0.1:<port> or localhost:<port>), which stops
  DNS rebinding from reading anything;
- every change (PUT/POST/DELETE) must carry our Origin and the X-CARL-Token header, a random
  per-process token put into the page we serve (CSRF);
- listing Windows' apps (it starts PowerShell), listing the skills (it reads the skill
  folders), the skill builder's view (it reads the draft) and the camera's snapshots need
  the X-CARL-Token header too;
- the event WebSocket must carry our Origin;
- anything else gets a 403.

No secret ever goes out: the settings view only has editable, non-secret keys; the status
only says whether things are on. Text from CARL's world (transcripts, Spotify names) is
sent as JSON strings, and the page only ever renders it with textContent.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import re
import threading
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import HTMLResponse, JSONResponse, Response

import desk_buddy
from desk_buddy import skills_setup
from desk_buddy.apps_store import AppsStore, ListError
from desk_buddy.camera import CameraHub
from desk_buddy.config import ConfigError, Settings
from desk_buddy.events import EventBus
from desk_buddy.expressions import (
    BUILTIN_NAMES,
    ExpressionsChanged,
    ExpressionStore,
    check_look,
    check_pose,
)
from desk_buddy.look_driver import LookDriver
from desk_buddy.personality_store import PersonalityStore
from desk_buddy.pose_driver import PoseDriver
from desk_buddy.server import RunningServer, ServerStartError, start_server
from desk_buddy.settings_store import LiveSettings, SettingsStore
from desk_buddy.skill_builder import MAX_KEY_VALUE, MAX_MESSAGE, SkillBuilder
from desk_buddy.skills_store import SkillsStore, taken_names
from desk_buddy.tools.skills import SkillRunner, run_sync

log = logging.getLogger(__name__)

HOST = "127.0.0.1"
STATIC_DIR = Path(__file__).with_name("dashboard_static")
STATIC_FILES = {
    "app.js": "text/javascript; charset=utf-8",
    "eyes.js": "text/javascript; charset=utf-8",
    "eyes_tab.js": "text/javascript; charset=utf-8",
    "style.css": "text/css; charset=utf-8",
}
TOKEN_PLACEHOLDER = "__CARL_TOKEN__"
MAX_BODY = 64 * 1024
CHANGES = ("PUT", "POST", "DELETE", "PATCH")
# A Talk held on the page longer than this is let go by the server (a lost release).
TALK_MAX_HOLD = 60.0
TALK_ACTIONS = ("down", "up")
SNAPSHOT_ID = re.compile(r"[0-9]{1,5}")  # the camera's ids are 1..65535


def build_status(
    settings: Settings,
    *,
    voice: str,
    tools: Iterable[str],
    robot: Any,
    state: str,
    dashboard_port: int,
    computer_control: bool | None = None,
    expressions_error: str | None = None,
    camera: CameraHub | None = None,
) -> dict[str, Any]:
    """What the page's status bar shows. Whether things are on, never their secrets.
    `computer_control` is what's in force now (turning it off applies at once).
    `expressions_error`: why the expressions file couldn't be used (a banner on any tab).
    `camera`: the CameraHub, if there is one (whether a camera is connected, its sensor)."""
    names = set(tools)
    connected = camera is not None and bool(camera.connected)
    if computer_control is None:
        computer_control = settings.computer_control
    return {
        "version": desk_buddy.__version__,
        "state": state,
        "voice": voice,
        "notes": "take_note" in names,
        "music": "play_music" in names and computer_control,
        "computer_control": computer_control,
        "robot": {
            "enabled": bool(settings.robot_token),
            "connected": robot is not None,
            "fw_version": getattr(robot, "fw_version", None) or None,
        },
        "camera": {
            "enabled": bool(settings.camera_token),
            "connected": connected,
            "sensor": (camera.sensor or "") if connected and camera is not None else "",
        },
        "dashboard": f"http://{HOST}:{dashboard_port}",
        "expressions_error": expressions_error,
    }


def create_dashboard(
    *,
    port: int,
    token: str,
    settings: SettingsStore,
    live: LiveSettings,
    personality: PersonalityStore,
    bus: EventBus,
    status: Callable[[], dict[str, Any]],
    preview: Callable[[], str],
    apps: AppsStore | None = None,
    skills: SkillsStore | None = None,
    skill_runner: SkillRunner | None = None,
    skill_sync: skills_setup.Sync = run_sync,
    setup_lock: threading.Lock | None = None,
    builder: SkillBuilder | None = None,
    control: Callable[[str], None] | None = None,
    talk_max_hold: float = TALK_MAX_HOLD,
    call_later: Callable[[float, Callable[[], None]], Any] | None = None,
    expressions: ExpressionStore | None = None,
    look_driver: LookDriver | None = None,
    pose_driver: PoseDriver | None = None,
    camera: CameraHub | None = None,
) -> FastAPI:
    """The dashboard app. Without `apps`, there is no Apps API; without `skills`, no
    Skills API. `skill_runner` is None when uv wasn't found (skills can't be approved);
    `skill_sync` runs `uv sync` (a fake in tests). `setup_lock` allows one skill setup at
    a time (shared with the skill builder's Install; a new one by default). Without
    `builder`, the skill builder's API answers 503; the end of each operation goes out as
    a `builder` event (its progress lines are wired to the bus in `__main__`). `control`
    takes the Live tab's buttons as events ("stop", "forget", and the talk button's
    "down" and "up"), on the event loop; without it the controls answer 503. A talk held
    longer than `talk_max_hold` seconds is released by the server, and so is one held
    when an event socket closes (the tab went away). `call_later` schedules that cap (the
    running loop's by default; a fake in tests). Without both `expressions` (the
    expression library) and `look_driver` (what the eyes show, and the preview), the
    Eyes API answers 503; a closing event socket ends the look driver's preview.
    `pose_driver` (the head's poses) runs the head's preview; without it only the two
    pose-preview endpoints answer 503, and the view says no robot takes poses. `camera`
    serves the look tool's kept snapshots to the Live tab (without it, every one is a 404)."""
    app = FastAPI(title="CARL dashboard", docs_url=None, redoc_url=None, openapi_url=None)
    hosts = {f"{HOST}:{port}", f"localhost:{port}"}
    origins = {f"http://{h}" for h in hosts}
    csp = (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; "
        f"connect-src 'self' ws://{HOST}:{port} ws://localhost:{port}; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'none'; object-src 'none'"
    )

    @app.middleware("http")
    async def guard(request: Request, call_next: Callable[[Request], Any]) -> Response:
        if request.headers.get("host") not in hosts:
            if request.method in CHANGES:
                await _read_capped(request)  # read it, so the connection closes cleanly
            return _refused("Unknown host.")
        if request.method in CHANGES:
            try:
                length = int(request.headers.get("content-length") or 0)
            except ValueError:
                return JSONResponse({"error": "Bad Content-Length."}, status_code=400)
            if length > MAX_BODY or length < 0:
                return JSONResponse({"error": "Too big."}, status_code=413)
            sent = request.headers.get("x-carl-token", "").encode()
            ours = request.headers.get("origin") in origins
            if not (ours and hmac.compare_digest(sent, token.encode())):
                await _read_capped(request)  # read it, so the connection closes cleanly
                return _refused("Changes must come from the dashboard page.")
        response: Response = await call_next(request)
        response.headers["Content-Security-Policy"] = csp
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        return response

    # --- the page ---

    @app.get("/")
    async def page() -> HTMLResponse:
        html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        return HTMLResponse(html.replace(TOKEN_PLACEHOLDER, token))

    @app.get("/static/{name}")
    async def static(name: str) -> Response:
        if name not in STATIC_FILES:  # a fixed list: no paths, no traversal
            return JSONResponse({"error": "Not found."}, status_code=404)
        body = (STATIC_DIR / name).read_bytes()
        return Response(body, media_type=STATIC_FILES[name])

    # --- status ---

    @app.get("/api/status")
    async def get_status() -> dict[str, Any]:
        return status()

    # --- the camera's snapshots ---

    @app.get("/api/camera/snapshot/{id_}")
    async def get_snapshot(id_: str, request: Request) -> Response:
        # A picture of the room, so it needs the page's token like listing the apps does
        # (a foreign page can't send that header without a preflight we never allow).
        sent = request.headers.get("x-carl-token", "").encode()
        if not hmac.compare_digest(sent, token.encode()):
            return _refused("Only the dashboard page can see the snapshots.")
        jpeg = None
        if camera is not None and SNAPSHOT_ID.fullmatch(id_):
            jpeg = camera.get(int(id_))
        if jpeg is None:  # never taken, no longer kept, no camera, or not an id
            return Response(status_code=404)
        return Response(jpeg, media_type="image/jpeg")

    # --- settings ---

    def settings_view() -> dict[str, Any]:
        return {"settings": settings.view(), "error": settings.error}

    @app.get("/api/settings")
    async def get_settings() -> dict[str, Any]:
        return await asyncio.to_thread(settings_view)

    @app.put("/api/settings")
    async def put_settings(request: Request) -> Response:
        changes = await _json_object(request)
        if isinstance(changes, Response):
            return changes
        try:
            new, errors = await asyncio.to_thread(settings.update, changes)
        except (ConfigError, OSError) as exc:
            return _store_failed(exc)
        if errors:
            return JSONResponse({"errors": errors}, status_code=400)
        live.propose(new)
        log.info("Dashboard: settings changed (%s)", ", ".join(sorted(changes)))
        return JSONResponse(await asyncio.to_thread(settings_view))

    @app.delete("/api/settings/{key}")
    async def reset_setting(key: str) -> Response:
        try:
            new = await asyncio.to_thread(settings.reset, key)
        except KeyError:
            return JSONResponse({"error": "No such setting."}, status_code=404)
        except (ConfigError, OSError) as exc:
            return _store_failed(exc)
        live.propose(new)
        log.info("Dashboard: %s reset", key)
        return JSONResponse(await asyncio.to_thread(settings_view))

    # --- personality ---

    def personality_view() -> dict[str, Any]:
        return {**personality.view(), "preview": preview()}

    @app.get("/api/personality")
    async def get_personality() -> dict[str, Any]:
        return await asyncio.to_thread(personality_view)

    @app.put("/api/personality")
    async def put_personality(request: Request) -> Response:
        changes = await _json_object(request)
        if isinstance(changes, Response):
            return changes
        try:
            _, errors = await asyncio.to_thread(personality.update, changes)
        except OSError as exc:
            return _store_failed(exc)
        if errors:
            return JSONResponse({"errors": errors}, status_code=400)
        log.info("Dashboard: personality changed")
        return JSONResponse(await asyncio.to_thread(personality_view))

    @app.delete("/api/personality/{item}")
    async def reset_personality(item: str) -> Response:
        try:
            await asyncio.to_thread(personality.reset, item)
        except KeyError:
            return JSONResponse({"error": "No such item."}, status_code=404)
        except OSError as exc:
            return _store_failed(exc)
        log.info("Dashboard: personality %s reset", item)
        return JSONResponse(await asyncio.to_thread(personality_view))

    # --- the expression library and the eyes (M9) ---

    def no_expressions() -> JSONResponse:
        return JSONResponse({"error": "The expression library isn't available."}, status_code=503)

    def expressions_view() -> dict[str, Any]:
        """The library's view, whether a robot that takes looks (and poses) is connected,
        and the look shown now. The drivers' parts never fail the view: a safe default."""
        assert expressions is not None and look_driver is not None
        view = expressions.view()
        try:
            robot_looks = bool(look_driver.robot_looks)
        except Exception:
            log.exception("Dashboard: couldn't read whether the robot takes looks")
            robot_looks = False
        robot_poses = False
        if pose_driver is not None:
            try:
                robot_poses = bool(pose_driver.robot_poses)
            except Exception:
                log.exception("Dashboard: couldn't read whether the robot takes poses")
        try:
            current = look_driver.current_look
        except Exception:
            log.exception("Dashboard: couldn't read the current look")
            current = None
        return {
            **view,
            "robot_looks": robot_looks,
            "robot_poses": robot_poses,
            "current": current,
        }

    async def expressions_answer(*, saved: bool = False) -> Response:
        """The fresh view. If it can't be built: after a save (`saved`), a 200 that says
        the save went through (the page reloads the view later); otherwise a 503."""
        try:
            return JSONResponse(await asyncio.to_thread(expressions_view))
        except Exception as exc:
            log.warning("Dashboard: couldn't read the expressions (%s)", type(exc).__name__)
            if saved:
                return JSONResponse({"ok": True, "saved": True})
            return JSONResponse(
                {"error": f"Couldn't read the expressions ({type(exc).__name__})."},
                status_code=503,
            )

    @app.get("/api/expressions")
    async def get_expressions() -> Response:
        # Our Host only, like /api/personality: the library holds no secret.
        if expressions is None or look_driver is None:
            return no_expressions()
        return await expressions_answer()

    @app.put("/api/expressions")
    async def put_expressions(request: Request) -> Response:
        body = await _json_object(request)
        if expressions is None or look_driver is None:
            return no_expressions()
        if isinstance(body, Response):
            return body
        # The version the page read: a change from another tab since then is refused.
        version = body.pop("version", None)
        if version is not None and not isinstance(version, str):
            return JSONResponse({"errors": ["version: must be text."]}, status_code=400)
        try:
            _, errors = await asyncio.to_thread(expressions.update, body, version)
        except ExpressionsChanged:
            return JSONResponse(
                {"error": "The expressions changed in another tab; reloaded."}, status_code=409
            )
        except OSError as exc:
            return _store_failed(exc)
        if errors:
            return JSONResponse({"errors": errors}, status_code=400)
        log.info("Dashboard: expressions changed")
        return await expressions_answer(saved=True)

    @app.delete("/api/expressions")
    async def reset_expressions(request: Request) -> Response:
        await _read_capped(request)  # no body is needed; read it, so it closes cleanly
        if expressions is None or look_driver is None:
            return no_expressions()
        try:
            await asyncio.to_thread(expressions.reset_all)
        except OSError as exc:
            return _store_failed(exc)
        log.info("Dashboard: expressions reset")
        return await expressions_answer(saved=True)

    @app.delete("/api/expressions/{name}")
    async def reset_expression(name: str, request: Request) -> Response:
        await _read_capped(request)
        if expressions is None or look_driver is None:
            return no_expressions()
        if name not in BUILTIN_NAMES:  # only a built-in has a default to go back to
            return JSONResponse({"error": "No such built-in expression."}, status_code=404)
        try:
            await asyncio.to_thread(expressions.reset, name)
        except OSError as exc:
            return _store_failed(exc)
        log.info("Dashboard: expression %s reset", name)  # a built-in's name: plain letters
        return await expressions_answer(saved=True)

    @app.post("/api/expressions/preview")
    async def preview_look(request: Request) -> Response:
        body = await _json_object(request)
        if expressions is None or look_driver is None:
            return no_expressions()
        if isinstance(body, Response):
            return body
        look, errors = check_look(body.get("look"))
        if look is None:
            return JSONResponse({"errors": errors}, status_code=400)
        ok, why = await asyncio.to_thread(look_driver.preview, look)
        if not ok:
            return JSONResponse({"error": why or "Couldn't show the look."}, status_code=409)
        return JSONResponse({"ok": True})

    @app.post("/api/expressions/preview/stop")
    async def stop_preview(request: Request) -> Response:
        await _read_capped(request)
        if expressions is None or look_driver is None:
            return no_expressions()
        await asyncio.to_thread(look_driver.stop_preview)
        return JSONResponse({"ok": True})

    # The head's preview. Not under /api/expressions/{name}: `head` is an expression name.
    def no_poses() -> bool:
        return expressions is None or look_driver is None or pose_driver is None

    def poses_unavailable() -> JSONResponse:
        return JSONResponse({"error": "The head's poses aren't available."}, status_code=503)

    @app.post("/api/expressions/pose-preview")
    async def preview_pose(request: Request) -> Response:
        body = await _json_object(request)
        if no_poses():
            return poses_unavailable()
        assert pose_driver is not None
        if isinstance(body, Response):
            return body
        pose, errors = check_pose(body.get("pose"))
        if pose is None:
            return JSONResponse({"errors": errors}, status_code=400)
        ok, why = await asyncio.to_thread(pose_driver.preview, pose)
        if not ok:
            return JSONResponse({"error": why or "Couldn't move the head."}, status_code=409)
        return JSONResponse({"ok": True})

    @app.post("/api/expressions/pose-preview/stop")
    async def stop_pose_preview(request: Request) -> Response:
        await _read_capped(request)
        if no_poses():
            return poses_unavailable()
        assert pose_driver is not None
        await asyncio.to_thread(pose_driver.stop_preview)
        return JSONResponse({"ok": True})

    # --- apps and bookmarks ---

    def other_names() -> frozenset[str]:
        """The spoken names apps and bookmarks use: a skill can't take them."""
        if apps is None:
            return frozenset()
        _, chosen, sites = apps.snapshot()
        return taken_names(chosen, sites)

    def skill_clashes(
        items: Any, names_of: Callable[[Any], list[Any]], prefix: str
    ) -> dict[str, str]:
        """Errors for apps or bookmarks that take an approved skill's spoken name."""
        if skills is None:
            return {}
        owners = skills_setup.approved_names(skills, live.latest.skills_dir, other_names())
        return skills_setup.name_clashes(items, names_of, prefix, owners)

    if apps is not None:

        @app.get("/api/apps/available")
        async def get_available(request: Request) -> Response:
            # It starts PowerShell, so it needs the page's token like a change does
            # (a foreign page can't send that header without a preflight we never allow).
            sent = request.headers.get("x-carl-token", "").encode()
            if not hmac.compare_digest(sent, token.encode()):
                return _refused("Only the dashboard page can list the apps.")
            try:
                listing = await asyncio.to_thread(apps.available)
            except ListError as exc:
                log.warning("Dashboard: couldn't list the apps: %s", exc)
                return JSONResponse({"error": str(exc)}, status_code=503)
            return JSONResponse({"apps": listing})

        @app.get("/api/apps")
        async def get_apps() -> dict[str, Any]:
            return apps.apps_view()

        @app.put("/api/apps")
        async def put_apps(request: Request) -> Response:
            body = await _json_object(request)
            if isinstance(body, Response):
                return body
            clashes = await asyncio.to_thread(skill_clashes, body.get("apps"), _app_names, "apps")
            if clashes:
                return JSONResponse({"errors": clashes}, status_code=400)
            try:
                errors = await asyncio.to_thread(apps.update_apps, body.get("apps"))
            except OSError as exc:
                return _store_failed(exc)
            if errors:
                return JSONResponse({"errors": errors}, status_code=400)
            return JSONResponse(apps.apps_view())

        @app.get("/api/bookmarks")
        async def get_bookmarks() -> dict[str, Any]:
            return apps.bookmarks_view()

        @app.put("/api/bookmarks")
        async def put_bookmarks(request: Request) -> Response:
            body = await _json_object(request)
            if isinstance(body, Response):
                return body
            clashes = await asyncio.to_thread(
                skill_clashes, body.get("bookmarks"), _bookmark_names, "bookmarks"
            )
            if clashes:
                return JSONResponse({"errors": clashes}, status_code=400)
            try:
                errors = await asyncio.to_thread(apps.update_bookmarks, body.get("bookmarks"))
            except OSError as exc:
                return _store_failed(exc)
            if errors:
                return JSONResponse({"errors": errors}, status_code=400)
            return JSONResponse(apps.bookmarks_view())

    # --- skills ---

    # One setup at a time, held by the worker thread for the whole approval (its `uv sync`
    # included, or the skill builder's Install); turning a skill off waits for none and is
    # refused meanwhile.
    setting_up = setup_lock or threading.Lock()

    if skills is not None:

        def skills_view() -> dict[str, Any]:
            return skills_setup.skills_view(
                skills,
                live.latest.skills_dir,
                other_names(),
                uv_found=skill_runner is not None,
            )

        @app.get("/api/skills")
        async def get_skills(request: Request) -> Response:
            # It reads the skill folders, so it needs the page's token like a change.
            sent = request.headers.get("x-carl-token", "").encode()
            origin = request.headers.get("origin")
            if not hmac.compare_digest(sent, token.encode()) or (
                origin is not None and origin not in origins
            ):
                return _refused("Only the dashboard page can list the skills.")
            try:
                view = await asyncio.to_thread(skills_view)
            except OSError as exc:
                return JSONResponse(
                    {"error": f"Couldn't read the skills ({type(exc).__name__})."}, status_code=503
                )
            return JSONResponse(view)

        @app.post("/api/skills/{slug}/approve")
        async def approve_skill(slug: str, request: Request) -> Response:
            await _read_capped(request)  # no body is needed; read it, so it closes cleanly
            # Off the event loop: `uv sync` can take minutes, and the voice loop must
            # never wait for it.
            try:
                outcome = await asyncio.to_thread(
                    skills_setup.approve,
                    skills,
                    skill_runner,
                    live.latest.skills_dir,
                    slug,
                    other_names,
                    lock=setting_up,
                    sync=skill_sync,
                )
            except OSError as exc:
                return _store_failed(exc)
            return JSONResponse(outcome.body, status_code=outcome.status)

        @app.post("/api/skills/{slug}/disable")
        async def disable_skill(slug: str, request: Request) -> Response:
            await _read_capped(request)
            try:
                outcome = await asyncio.to_thread(
                    skills_setup.disable,
                    skills,
                    live.latest.skills_dir,
                    slug,
                    other_names,
                    lock=setting_up,
                    uv_found=skill_runner is not None,
                )
            except OSError as exc:
                return _store_failed(exc)
            return JSONResponse(outcome.body, status_code=outcome.status)

    # --- the skill builder ---

    def no_builder() -> JSONResponse:
        return JSONResponse({"error": "The skill builder isn't available."}, status_code=503)

    async def builder_body(request: Request) -> dict[str, Any] | Response:
        """The request's JSON object; a 503 without a builder, whatever was sent."""
        body = await _json_object(request)
        return no_builder() if builder is None else body

    async def build(op: str, fn: Callable[[SkillBuilder], skills_setup.Outcome]) -> Response:
        """Run one builder operation on a worker thread (API calls and recipe runs take
        a while; the voice loop never waits), then tell the page it's done. A failure is
        logged by its type only: nothing a request carried (a key) reaches the log."""
        if builder is None:
            return no_builder()
        try:
            outcome = await asyncio.to_thread(fn, builder)
        except Exception as exc:
            log.warning("Dashboard: the skill builder's %s failed (%s)", op, type(exc).__name__)
            outcome = skills_setup.Outcome(500, {"error": "That didn't work."})
        # To the open pages only (never the history, like the progress lines `__main__`
        # wires to the bus): they refresh the builder and the skills list.
        bus.publish("builder", keep=False, done=True, op=op, status=outcome.status)
        return JSONResponse(outcome.body, status_code=outcome.status)

    @app.get("/api/builder")
    async def get_builder(request: Request) -> Response:
        # It reads the draft's files, so it needs the page's token like a change.
        sent = request.headers.get("x-carl-token", "").encode()
        origin = request.headers.get("origin")
        if not hmac.compare_digest(sent, token.encode()) or (
            origin is not None and origin not in origins
        ):
            return _refused("Only the dashboard page can open the skill builder.")
        if builder is None:
            return no_builder()
        try:
            view = await asyncio.to_thread(builder.state)
        except Exception as exc:
            log.warning("Dashboard: couldn't read the skill builder (%s)", type(exc).__name__)
            return JSONResponse(
                {"error": f"Couldn't read the draft ({type(exc).__name__})."}, status_code=503
            )
        return JSONResponse(view)

    @app.post("/api/builder/message")
    async def builder_message(request: Request) -> Response:
        body = await builder_body(request)
        if isinstance(body, Response):
            return body
        text = body.get("text")
        if not isinstance(text, str) or not text.strip():
            return _bad("Write a message first.")
        if len(text) > MAX_MESSAGE:
            return _bad(f"A message can be at most {MAX_MESSAGE} characters.")
        return await build("message", lambda b: b.send(text))

    @app.post("/api/builder/try")
    async def builder_try(request: Request) -> Response:
        body = await builder_body(request)
        if isinstance(body, Response):
            return body
        inputs = body.get("inputs")
        if not isinstance(inputs, dict):
            return _bad('Send {"inputs": {...}}.')
        return await build("try", lambda b: b.try_it(inputs))

    @app.post("/api/builder/key")
    async def builder_key(request: Request) -> Response:
        # Never logged, never echoed: the answer is only "saved" or why not.
        body = await builder_body(request)
        if isinstance(body, Response):
            return body
        name, value = body.get("name"), body.get("value")
        if not isinstance(name, str) or not name or len(name) > 64:
            return _bad("Say which key.")
        if not isinstance(value, str) or not value.strip():
            return _bad("Paste the key first.")
        if len(value.strip()) > MAX_KEY_VALUE:
            return _bad(f"A key can be at most {MAX_KEY_VALUE} characters.")
        return await build("key", lambda b: b.save_key(name, value))

    @app.post("/api/builder/install")
    async def builder_install(request: Request) -> Response:
        await _read_capped(request)  # no body is needed; read it, so it closes cleanly
        # Approving goes through the skills store, so CARL's tools are rebuilt at the
        # next question, as after a tick on the Apps tab.
        return await build("install", lambda b: b.install())

    @app.post("/api/builder/change")
    async def builder_change(request: Request) -> Response:
        body = await builder_body(request)
        if isinstance(body, Response):
            return body
        slug = body.get("slug")
        if not isinstance(slug, str) or not slug:
            return _bad("Say which skill.")
        return await build("change", lambda b: b.change(slug))

    @app.post("/api/builder/discard")
    async def builder_discard(request: Request) -> Response:
        await _read_capped(request)
        return await build("discard", lambda b: b.discard())

    # --- the controls: Stop, Forget and Talk (not computer-control actions) ---

    # The pending release (the cap) of a Talk held on the page, if any. Every dashboard
    # tab shares this one hold: a press in one tab and a release (or a closing socket) in
    # another count as the same press (accepted: one user, one PC). `control` itself
    # drops a release whose press was taken over by the key or a wake.
    hold: list[Any] = []

    def cancel_hold() -> None:
        while hold:
            hold.pop().cancel()

    def release_held(why: str) -> None:
        cancel_hold()
        log.warning("Dashboard: Talk released (%s)", why)
        try:
            control("up")  # type: ignore[misc]
        except Exception:
            log.exception("Dashboard: couldn't release the talk button")

    def send(event: str) -> Response:
        if control is None:
            return JSONResponse({"error": "The controls aren't available."}, status_code=503)
        try:
            control(event)
        except Exception:
            log.exception("Dashboard: the %s control failed", event)
            return JSONResponse({"error": "That didn't work."}, status_code=503)
        return JSONResponse({"ok": True})

    @app.post("/api/control/stop")
    async def control_stop(request: Request) -> Response:
        await _read_capped(request)  # no body is needed; read it, so it closes cleanly
        cancel_hold()  # the recording is dropped: nothing for the cap to release
        return send("stop")

    @app.post("/api/control/forget")
    async def control_forget(request: Request) -> Response:
        await _read_capped(request)
        cancel_hold()
        return send("forget")

    @app.post("/api/control/talk")
    async def control_talk(request: Request) -> Response:
        body = await _json_object(request)
        if isinstance(body, Response):
            return body
        action = body.get("action")
        if not isinstance(action, str) or action not in TALK_ACTIONS:
            return JSONResponse({"error": 'Send {"action": "down"} or "up".'}, status_code=400)
        cancel_hold()  # the page's next press or release replaces the cap
        response = send(action)
        if action == "down" and control is not None and response.status_code == 200:
            schedule = call_later or asyncio.get_running_loop().call_later
            hold.append(
                schedule(
                    talk_max_hold, lambda: release_held(f"held too long: {talk_max_hold:.0f} s")
                )
            )
        return response

    # --- live events ---

    @app.websocket("/api/events")
    async def events(ws: WebSocket) -> None:
        if ws.headers.get("host") not in hosts or ws.headers.get("origin") not in origins:
            await ws.close(code=1008)  # before accept: the browser gets a 403
            return
        await ws.accept()
        queue, history = bus.subscribe()
        receiver = asyncio.create_task(_until_closed(ws))
        getter: asyncio.Task[Any] | None = None
        try:
            for event in history:
                await ws.send_json(event)
            while not receiver.done():
                getter = asyncio.create_task(queue.get())
                done, _ = await asyncio.wait(
                    {getter, receiver}, return_when=asyncio.FIRST_COMPLETED
                )
                if getter not in done:
                    break
                await ws.send_json(getter.result())
        except Exception:
            pass  # the page went away
        finally:
            if hold:  # the tab went away holding Talk: its release may never come
                release_held("the page went away")
            if look_driver is not None:  # nor can it stop its preview any more
                try:
                    look_driver.on_page_closed()  # quick: takes the driver's lock only
                except Exception:
                    log.exception("Dashboard: the look driver's page-closed hook failed")
            if pose_driver is not None:  # ...and the head's preview
                try:
                    pose_driver.on_page_closed()  # quick: takes the driver's lock only
                except Exception:
                    log.exception("Dashboard: the pose driver's page-closed hook failed")
            bus.unsubscribe(queue)
            receiver.cancel()
            if getter is not None:
                getter.cancel()  # never leave a queue.get() pending
            with contextlib.suppress(Exception):
                await ws.close()

    return app


async def start_dashboard(app: FastAPI, port: int) -> RunningServer | None:
    """Serve the dashboard on 127.0.0.1:port. Never fatal: if it can't listen, CARL runs
    without it."""
    try:
        server = await start_server(app, HOST, port, name="Dashboard")
    except ServerStartError as exc:
        log.warning("Dashboard: off (%s)", exc)
        return None
    log.info("Dashboard: http://%s:%d", HOST, server.port)
    return server


def _app_names(item: Any) -> list[Any]:
    names = item.get("names")
    return names if isinstance(names, list) else []


def _bookmark_names(item: Any) -> list[Any]:
    return [item.get("name")]


def _bad(message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=400)


def _refused(message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=403)


def _store_failed(exc: Exception) -> JSONResponse:
    """A save that failed (the disk, or settings that no longer load): a JSON error the
    page can show, never a 500."""
    log.warning("Dashboard: couldn't save: %s", exc)
    if isinstance(exc, ConfigError):
        return JSONResponse({"error": f"Couldn't save: {exc}"}, status_code=400)
    return JSONResponse({"error": f"Couldn't save: {type(exc).__name__}"}, status_code=503)


async def _read_capped(request: Request) -> bytes | None:
    """The body, read as it streams in; None once it passes MAX_BODY (whatever
    Content-Length said, e.g. a chunked body)."""
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY:
            return None
    return bytes(body)


async def _json_object(request: Request) -> dict[str, Any] | JSONResponse:
    body = await _read_capped(request)
    if body is None:
        return JSONResponse({"error": "Too big."}, status_code=413)
    try:
        data = json.loads(body or b"null")
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return JSONResponse({"error": "Send a JSON object."}, status_code=400)
    return data


async def _until_closed(ws: WebSocket) -> None:
    """The page sends nothing; this ends when it goes away."""
    while True:
        message = await ws.receive()
        if message["type"] == "websocket.disconnect":
            return
