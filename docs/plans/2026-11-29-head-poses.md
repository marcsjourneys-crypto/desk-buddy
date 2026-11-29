# Head poses: implementation plan

Approved design: `docs/plans/2026-11-29-head-poses-design.md`.

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan task-by-task.

**Goal:** CARL's head (the pan and tilt servos) takes a pose for each state: idle, thinking, speaking and asleep. You tune the poses on the Eyes tab and can preview them live on the robot. The head never moves while the mic streams.

**Architecture** (modelled on M9, `docs/plans/2026-11-28-m9-expressions.md`):
- **`expressions.py`** gains the head poses: `Pose`, `HEAD_RANGES`, `check_pose`, the library's `head`, and `resolve_pose()`, which turns a state into a pose, or into None for listening.
- **`PoseDriver`** (`pose_driver.py`, a sibling of `LookDriver`) holds the current pose. It sends `pose` to robots that announced `"poses": 1`, sends `sleep_pose` in the welcome and after a save, and runs the "Move on robot" preview.
- **The Eyes tab** gets a Head section. It saves through the same `PUT /api/expressions`, and its preview has endpoints of its own.
- **The firmware** range-checks `pose`. It moves the servos without blocking, and it freezes them (and holds the newest pose) while the mic streams. It keeps `sleep_pose` in NVS.

**Tech stack:** Python 3.12 (FastAPI, pytest) and plain JS, with no build step and no CDN. Firmware is Arduino on ESP32-S3 with ArduinoJson, Preferences, LEDC and Unity. **No new dependencies.** Node, if it's on PATH, runs the page's behaviour cases; they skip without it, as in M9.

---

## Facts the tasks rely on (from today's code)

### Server
- **`expressions.py`:**
  - `RANGES` already has an eye key called `tilt` (−0.8..0.8). The head ranges must live in a separate `HEAD_RANGES`, never inside `RANGES`.
  - `_check_number(raw, key, where, range_key, errors)` reads `RANGES[range_key]`. `_DIGITS = 4` sets the rounding.
  - `check_library` refuses every key except `expressions` and `states`.
  - **Every `Library(...)` construction must carry `head` through.** This includes `reset()`, which builds `Library(tuple(...), old.states)` (line 674): it would otherwise silently put the head poses back to their defaults.
  - `library_version` hashes `to_json()`, so adding `head` to `to_json()` puts the poses under the same lost-update check.
  - Invalid saved entries go into `view()["invalid"]`. The page shows them in `#eyes-note` ("Skipped from the saved file, so the default is used: …"). That note is the "banner" for a bad `head`.
- **`look_driver.py`:**
  - `loop_call_later`, `CallLater`, `_never_raises`, `PREVIEW_INTERVAL` (0.1) and `PREVIEW_SECONDS` (60) are importable. `BUSY` reads "CARL is busy; try again when CARL is idle."
  - Its preview has a session number, a 100 ms coalescing `_flush`, a 60 s `_cap`, and `_welcomed` with a `_delivered` count, so the welcome isn't sent twice.
- **`server.py`:**
  - `create_app(..., looks=..., on_robot=Callable[[bool, bool], None])`.
  - The welcome goes out at lines 232–235 in this order: welcome, `_send_wake_config`, `_send_looks` (sleep_look, then look), then state.
  - `_call_on_robot(on_robot, True, link.looks >= 1)` runs after `switch.attach`, and `(False, False)` when the link goes.
  - `test_server.py:1007` pins today's welcome order.
- **`link/protocol.py`:**
  - `parse()` reads `looks` from the hello: `1 if type(x) is int and x >= 1 else 0`.
  - `_checked_look` is the model for a checked builder.
- **`RobotLink(ws, loop, fw_version, looks=0)`:** `send_look` returns False when `looks < 1` or the link is closed. `DeviceSwitch.send_look` passes it through.
- **`__main__.py`:**
  - `on_state` (167) calls `look_driver.on_state(state)` and then `switch.send_state(state)`.
  - `create_app(looks=look_driver.welcome_looks, on_robot=look_driver.on_robot)` (225).
  - `create_dashboard(..., expressions=, look_driver=)` (294).
- **`dashboard.py`:**
  - The `/api/expressions*` endpoints are at 268–382.
  - Changes go through the `guard` middleware: our Host, and for a change our Origin plus `X-CARL-Token`.
  - The event socket's `finally` (724) calls `look_driver.on_page_closed()`.
  - The route `DELETE /api/expressions/{name}` takes any name, and `head` is a valid expression name. So the head's reset **must not** be a DELETE on that path.
- **Page:**
  - `eyes_tab.js` `createPreview(deps)` hard-codes `PREVIEW_PATH`, `STOP_PATH` and the body `{look}`.
  - app.js: `putLibrary(body, done)` adds the version. The expression and state saves send `{expressions, states}` with no `head`.
  - `handle()` routes `look` to `eyesLookEvent`, and `robot` to `refreshRobotLooks`.
  - Preview releases: the switch's `change`, `leaveEyes`, `visibilitychange` hidden, `pagehide` (`stopPreviewNow`, keepalive) and the socket's `close` (`previewOff(...)`). A 409 turns the switch off.
  - Node cases live in `tests/fixtures/eyes_tab_behaviour.js`, run by `test_dashboard_page_node.py`.

### Firmware
- **`src/servos.cpp`:**
  - An `Axis` uses LEDC, and duty 0 means no pulses at rest. It keeps driving for `kSettleMs` 200 after it arrives.
  - `kSpeed` is a fixed 90°/s, and `kPanLimit` 60 and `kTiltLimit` 20 are local constants.
  - The only API is a blocking `sweep(stop)`, used by the serial `servo` command. `blocksLink` refuses that command while linked.
- **`include/servo_math.h`:** `clampAngle`, `angleToPulseUs`, `pulseToDuty`, and `Motion` (eased; a speed ≤ 0 means go at once).
- **`src/net.cpp`:**
  - `applyMic()` (149) is the **only** place the mic mode changes while linked. The modes come from `gate.mic()`: Off, Wake, Hold (a wake's pre-roll waiting) and Stream.
  - `linkDown()` (174) calls `applyMic()` (Off) and shows the asleep look.
  - `onText` handles `Msg::Look` and `Msg::SleepLook`. `badLogged` logs a bad message once per connection.
- **`src/settings.cpp`:**
  - Namespace `looks` (not wiped by `forget`), key `asleep`, a versioned blob.
  - `flushLook(now)` writes a pending blob at most once every 60 s and is called from `settings::loop`.
- **`include/link_msg.h`:** `readNumber` (a finite JSON number, never a bool), `parseLook`, `buildHello` (adds `"looks": 1`), and the `Msg` enum.
- **`src/main.cpp`:**
  - `kFwVersion = "0.4.0-looks"` (line 20).
  - `setup()` shows the saved asleep look, then runs `servos::begin()`.
  - `loop()` runs `net::loop`, `settings::loop`, `eyes::update`, `pollSerial`, then `delay(1)`.
  - The serial `look` command prints the saved asleep look.
- **Tests:** `test/test_logic/test_main.cpp` (Unity, on the board, `RUN_TEST` in `setup()`). It already tests `servo::Motion`.

### Ranges parity
M9 has **no** automated check that `expressions.RANGES` matches `eye_model.h` `kRanges`. Each side only tests its own edges, with the same numbers, and a comment points at the other. This plan copies that, and also adds one small pytest that reads the firmware header's head-range line (Task 8). There are only three numbers, they are safety-relevant (the pan limit), and the check is cheap.

---

## The pose (the one shape used everywhere)

```json
{"pan": 10, "tilt": 8, "speed": 90}
```

- **Ranges** (`expressions.HEAD_RANGES`, mirrored in `firmware/include/head_pose.h` `head::kRanges`):

| Field | Range | Unit |
|---|---|---|
| pan | −60..60 | degrees; the sign follows how the servo is mounted (confirm on the robot: the thinking pose, pan 10, should turn a little to one side) |
| tilt | −20..20 | degrees; the design takes positive as chin up (speaking 5, asleep −15). If the mounted servo runs the other way, flip the sign in `servos.cpp`, never in the data. Provisional until the head is built |
| speed | 20..180 | °/s, the top speed of the eased move |

- **Rules:** every value must be a real number (not a bool, NaN or inf), rounded to 4 digits. All three keys are required, and unknown keys are refused.
- **States:** `HEAD_STATES = ("idle", "thinking", "speaking", "asleep")`. Listening has no pose.

**Defaults** (`DEFAULT_HEAD`, all at speed 90):

| State | pan | tilt |
|---|---|---|
| idle | 0 | 0 |
| thinking | 10 | 8 |
| speaking | 0 | 5 |
| asleep | 0 | −15 |

- **In `expressions.json`:** `"head": {"idle": {...}, "thinking": {...}, "speaking": {...}, "asleep": {...}}`, next to `states`.
- **On the wire:**
  - `{"type": "pose", "pan": …, "tilt": …, "speed": …}`
  - `{"type": "sleep_pose", "pan": …, "tilt": …, "speed": …}`
  - The hello gets `"poses": 1`.
  - The welcome order is `welcome`, `wake_config`, `sleep_look`, `sleep_pose`, `look`, `pose`, `state`.

---

## Judgement calls (decided here, not in the design)

1. **A sibling `PoseDriver`, not an extended `LookDriver`.**
   - The two drivers differ in what the robot announced (`poses`, not `looks`) and in their inputs (state only, no emotion).
   - The pose driver also has a rule the look driver lacks: listening resolves to None, which means "send nothing and keep what was sent".
   - Folding this into `LookDriver` would put two previews, two capability flags and a None case into a 358-line class that has about 40 tests.
   - A sibling instead copies the preview's ~80 lines (session, the 100 ms flush, the 60 s cap, the welcome trust) and imports the shared helpers. M9's tested code stays untouched.
2. **A PUT without `head` keeps the saved poses.** Today's expression, state and delete saves send `{expressions, states}` only. So `update()` puts the old head back when the body has no `head`. A file without `head` gets the defaults, as the design says.
3. **"Reset to default" saves at once,** like a built-in's reset. The page PUTs the saved library with `head` set to `view.head_defaults`. There's no new DELETE route, because `DELETE /api/expressions/head` would clash with an expression called `head`. `DELETE /api/expressions` (reset all) resets the head too.
4. **A bad saved `head` falls back per pose.** A bad `thinking` pose gets the default thinking pose, and the others are kept. Each problem is listed in `view()["invalid"]` as `{"name": "head", ...}` and logged once.
5. **A preview that ends because CARL starts listening sends nothing:** listening holds still. The robot keeps the preview pose until the thinking pose comes. A preview that ends any other way (switch off, timer, page closed) sends the idle pose again.
6. **"Mic streams" on the robot means `wake::Mic::Hold` or `Stream`.** In Hold, a wake's pre-roll is waiting. In Stream, audio goes to the server.
   - The robot freezes the moment it detects the wake word, before the server even answers.
   - Wake mode (idle, the engine listening for "Hey CARL") doesn't count. Idle poses and previews move then. Wake mode's 2 s hold-off after a state change covers the move to idle, and user check step 4 watches for false wakes during a preview.
7. **The freeze is enforced twice:**
   - by `servos::freeze(true)`, so the servo module itself refuses to move and sends no pulses;
   - by `head::Hold` in `net.cpp`, which keeps the newest pose and applies it when the mic stops.
   - The server also sends nothing for listening.
8. **The servo maths moves into a pure `servo::Axis`** (in `servo_math.h`), so the non-blocking state machine is tested on the board without LEDC. `servos.cpp` keeps only the LEDC writes.
9. **Boot jumps straight to the asleep pose** (the real position is unknown). It's the one move that isn't eased; the design says so.
10. **The main loop drives the servos.** The eyes can take 40–60 ms a frame, so the servo targets update at about 20 Hz, against a 50 Hz PWM period. If moves look steppy on the robot, a later change can move `servos::update` into its own task. That's not needed now (YAGNI).
11. **A serial `pose` command** prints the saved asleep pose (read only), like M9's `look`.

---

## Tasks

Each task: write the failing tests first, then the code. Inside `server/`, run `uv run pytest`, `uv run ruff check` and `uv run ruff format`; then commit. Firmware tasks also run `pio run` from **PowerShell** (`& "$env:USERPROFILE\.platformio\penv\Scripts\pio.exe" run`), and it must build.

`pio test` (`... pio.exe test`) runs on the board. **Ask the user to close their serial monitor (COM9) first, wait for their answer, and never kill it.**

### Task 1: Head poses in the library (`server/src/desk_buddy/expressions.py`)

**Tests first** (`tests/test_expressions.py`):
- `check_pose`: every edge, inside and outside, for pan, tilt and speed. Bools, NaN, inf, text and big ints are refused; a missing key is refused; an unknown key is refused; rounding is to 4 digits.
- `check_head`:
  - the four states are required, and an unknown state is refused;
  - errors read `head thinking pan: must be from -60 to 60.` and `head listening: unknown key.`.
- `check_library`:
  - `head` is optional, and the library is valid without it;
  - with `head` it is checked;
  - a bad head fails the whole library.
- `ExpressionStore`:
  - a file without `head` gets `DEFAULT_HEAD`;
  - a file with one bad pose keeps the other three, uses that pose's default, and lists it in `view()["invalid"]` (name `head`), logged once;
  - a `head` that isn't an object gives all defaults, also listed;
  - `update()` without `head` keeps the saved head, and with `head` replaces it;
  - **`reset(name)` keeps the saved head** (the trap noted above);
  - `reset_all()` resets the head too;
  - a head-only change runs `on_change` and changes `library_version`.
- `view()` has `head_ranges` (`{"pan": [-60, 60], "tilt": [-20, 20], "speed": [20, 180]}`), `head_defaults` and `head_states`.
- `resolve_pose(lib, state)`:
  - idle, thinking and speaking give their pose;
  - listening gives None;
  - asleep and any unknown state give asleep.
- A table test pins `DEFAULT_HEAD` to the design's numbers.

**Code:**
- **Constants:** `HEAD_STATES`, and `HEAD_RANGES`, a read-only `MappingProxyType` with the comment "Mirrored in firmware/include/head_pose.h head::kRanges".
- **`Pose`:** `@dataclass(frozen=True) class Pose: pan: float; tilt: float; speed: float = 90`, with `to_json()` using `_num`.
- **`DEFAULT_HEAD`:** a `MappingProxyType`.
- **`_check_number`:** gains a keyword `ranges: Mapping = RANGES`, and `_range_error` takes the same mapping. Existing calls are unchanged.
- **`check_pose(raw, where="pose") -> (Pose | None, errors)`** and **`check_head(raw, where="head") -> (dict | None, errors)`**.
- **`Library`:** gains `head: Mapping[str, Pose] = field(default_factory=lambda: dict(DEFAULT_HEAD))`, behind a `MappingProxyType` in `__post_init__` (as `states` is). `to_json()` adds `"head": {s: head[s].to_json() for s in HEAD_STATES}`.
- **`check_library`:** allows the key `head`; when it's there, it runs `check_head` and fails the library on errors; when it's missing, it uses `DEFAULT_HEAD`.
- **`update()`:**
  - `keep_head = isinstance(raw, Mapping) and "head" not in raw`;
  - `make(old)` returns `dataclasses.replace(lib, head=old.head)` when `keep_head`;
  - the version check stays as it is.
- **`reset()`:** passes `old.head`.
- **`_load`:** reads `raw.get("head")`. Per pose it falls back to the default and appends `{"name": "head", "errors": [...]}` to `invalid`.
- **`view()`:** adds the three keys.
- **`resolve_pose(lib, state) -> Pose | None`:** as above.

**Commands:** `uv run pytest tests/test_expressions.py`, then the whole suite (the existing expression and look-driver tests must still pass), `uv run ruff check`, `uv run ruff format`.

**Commit:** `Add head poses to the expression library`

### Task 2: Protocol, link and fake robot

**Tests first:**
- `test_link_protocol.py`:
  - the hello's `poses`: missing, 0, 1, 2, `"1"`, `true` and `1.0` give 0 or 1 by the `looks` rule, with `looks` and `poses` independent;
  - `pose(p)` and `sleep_pose(p)` give `{"type": ..., "pan", "tilt", "speed"}` and raise ValueError for a bad pose (out of range, a bool, a missing key).
- `test_link_robot.py`: `send_pose` and `send_sleep_pose` return False and send nothing when `poses` is 0 or the link is closed, and True once queued.
- `test_link_switch.py`: they pass through to the attached robot and return False with none.
- `test_fake_robot.py`:
  - the hello has `"poses": 1` by default and leaves it out with `poses=False`;
  - `last_pose` and `last_sleep_pose` are kept, and both are logged.

**Code:**
- **`link/protocol.py`:**
  - `parse()` adds `"poses"` with the same rule as `looks`;
  - `_checked_pose(kind, pose)` runs `check_pose` and raises `ValueError(f"{kind}: ...")`;
  - adds `pose()` and `sleep_pose()`.
- **`link/robot.py`:** `RobotLink(..., looks=0, poses=0)`, `self.poses`, and `send_pose` / `send_sleep_pose` (as `send_look`).
- **`link/switch.py`:** `send_pose` / `send_sleep_pose`, and the `Robot` protocol gains both.
- **`server.py`:** passes `hello.data["poses"]` to `RobotLink` (only this line here; the welcome comes in Task 4).
- **`fake_robot.py`:**
  - a `poses: bool = True` flag;
  - logs `pose pan=.. tilt=.. speed=..` and `sleep_pose ...`;
  - keeps the last of each.
- **`docs/protocol.md`:**
  - the hello field `poses`;
  - `pose` replaces the "Reserved" row; `sleep_pose` gets a row;
  - a **Poses** section: the fields and ranges, when each is sent, what the robot does (holds while the mic streams, the asleep pose on link loss and at boot), and compatibility (an older robot gets neither, and its head stays still);
  - the welcome order.

**Commands:** `uv run pytest tests/test_link_protocol.py tests/test_link_robot.py tests/test_link_switch.py tests/test_fake_robot.py`, the whole suite, ruff.

**Commit:** `Add pose and sleep_pose to the robot protocol`

### Task 3: The pose driver (`server/src/desk_buddy/pose_driver.py`)

**`PoseDriver(store, switch, bus=NULL_BUS, *, clock=time.monotonic, call_later)`** has the same threading rules as `LookDriver`: one lock; every method is quick, `@_never_raises`, and never raises into the loop; and the store's `on_change` only posts to `call_later(0, ...)`. It imports `CallLater`, `_never_raises`, `PREVIEW_INTERVAL`, `PREVIEW_SECONDS` and `BUSY` from `look_driver`.

**Inputs:**
- `on_state(state)`;
- `on_robot(connected, poses)`;
- the store's `on_change`.

**Sending:**
- The real pose is `resolve_pose(lib, state)`; the shown pose is the preview pose, if any, else the real one.
- `switch.send_pose(shown)` goes out only when `shown` isn't None and differs from the last one **delivered**. An undelivered pose is tried again next time, as in `LookDriver._send`.
- `send_sleep_pose(asleep)` goes out when the asleep pose differs from the last one delivered.
- None (listening) sends nothing and leaves `_sent` alone. So idle → listening → idle sends nothing (the head never moved), and listening → thinking sends the thinking pose.
- It publishes a `pose` event (`keep=False`), `{pose: shown.to_json() or None, preview: bool}`, whenever the pair (shown, previewing) changes. The page uses `preview` to see that the server ended a preview.

**`welcome_poses() -> (asleep, pose | None)`:** the create_app hook. It records `(asleep, pose, delivered)` so the next `on_robot(True, True)` counts them as sent (copy `_welcomed` exactly).

**Preview:**
- `preview(pose) -> (ok, error)`: a mapping is checked with `check_pose`.
  - It is refused with `NO_ROBOT = "Connect the robot to move its head."` unless a poses robot is attached, and with `BUSY` unless the state is idle.
  - At most 10 a second: a later one within 100 ms waits, and only the newest is sent when the 100 ms are up.
  - Each preview restarts a 60 s timer.
  - A pose the robot didn't take ends the preview with `NO_ROBOT`; a send that raises ends it with `FAILED = "Couldn't move the head."`.
- `stop_preview()`, `on_page_closed()`, and the properties `robot_poses` and `previewing`.
- **The preview ends** when:
  - the state leaves idle, and then nothing is sent (judgement call 5);
  - the robot goes or is replaced;
  - `stop_preview` is called;
  - the 60 s run out;
  - a page's event socket closes.
- While previewing, a state or library change updates the real pose silently.

**Tests first** (`tests/test_pose_driver.py`). Copy the fakes from `test_look_driver.py` (`FakeClock`, `FakeTimers`, a `FakeSwitch` with `send_pose`/`send_sleep_pose` that can refuse or raise, `FakeBus`), then test:
- a pose is sent only on a change;
- each state's pose;
- listening sends nothing, and idle → listening → idle sends nothing;
- a robot with `poses` 0 gets nothing;
- the welcome poses aren't sent twice, and a change between the welcome and the attach is sent;
- a disconnect and a reconnect;
- a save that changes the asleep pose sends `sleep_pose`, and one that doesn't sends nothing;
- a save that changes the current state's pose sends it;
- an undelivered pose or sleep_pose is sent again later;
- the preview:
  - refused with no robot and while busy (listening, thinking, speaking);
  - a bad mapping is refused;
  - 10 a second, with the newest sent;
  - the 60 s cap counted from the last preview, and an old cap timer never ends a later preview;
- each way the preview ends, and what each one sends:
  - leaving idle → nothing sent;
  - stop, the cap or a page closing → the idle pose;
  - the robot going → nothing;
- a preview the robot didn't take, and one whose send raises;
- the `pose` events and their `preview` flag, including a preview ended by listening (an event with `preview: false` and `pose: null`);
- the store callback only posts to `call_later`;
- nothing raises into the caller.

**Commands:** `uv run pytest tests/test_pose_driver.py`, the whole suite, ruff.

**Commit:** `Send the head's pose to the robot`

### Task 4: The welcome and the wiring (`server.py`, `__main__.py`)

**Tests first:**
- `test_server.py`:
  - **`test_the_welcome_order_is_welcome_wake_config_sleep_look_sleep_pose_look_pose_state`** replaces the M9 order test;
  - a looks-only robot gets the looks but no poses, a poses-only robot the reverse, and an older robot neither (and the `poses` hook isn't asked);
  - a pose of None (connected while listening) sends no `pose` but still sends `sleep_pose`;
  - a failing `poses` hook or a bad pose skips only those messages (logged), as with looks;
  - `on_robot` gets `(True, looks, poses)`, and `(False, False, False)` when the attached link goes;
  - update the existing `on_robot` tests to three arguments.
- `test_main.py`: the drivers are wired, using a tmp `LOCALAPPDATA` (never the real one). `on_state` reaches both drivers, the look before the pose and both before the state, and the `create_app` hooks are the drivers' methods.

**Code:**
- **`create_app`** gains `poses: Callable[[], tuple[Pose, Pose | None]] | None = None`, and `on_robot` becomes `Callable[[bool, bool, bool], None]` (connected, looks, poses).
- **The welcome:** `_send_looks` becomes `_send_welcome_extras(link, looks, poses)`. It asks each hook only for a robot that announced it (each inside its own try/except), then sends, each send in its own try/except:
  1. `sleep_look`
  2. `sleep_pose`
  3. `look`
  4. `pose` (skipped when None)
- **The docstring** gives the new order.
- **`__main__.py`:**
  - make `pose_driver = PoseDriver(expression_store, switch, bus, call_later=loop_call_later(main_loop))` after `look_driver`;
  - `on_state` calls `look_driver.on_state`, then `pose_driver.on_state`, then `switch.send_state` (the robot holds a pose that comes while it still streams, so the order is only for tidiness);
  - `create_app(poses=pose_driver.welcome_poses, on_robot=on_robot)` with a small `def on_robot(connected, looks, poses)` that calls both drivers.

**Commands:** `uv run pytest tests/test_server.py tests/test_main.py`, the whole suite, ruff.

**Commit:** `Send the poses in the robot's welcome`

### Task 5: Dashboard endpoints

- **`create_dashboard(..., pose_driver: PoseDriver | None = None)`.** `__main__` passes it.
- **`expressions_view()`** adds `robot_poses` (False if the driver is missing or raises, like `robot_looks`).
- **`POST /api/expressions/pose-preview {pose}`:**
  - 400 `{"errors"}` for a bad pose (`check_pose`), 409 `{"error"}` when refused, and `{"ok": true}` otherwise;
  - it runs `pose_driver.preview` with `asyncio.to_thread`.
- **`POST /api/expressions/pose-preview/stop`:** reads the body, as `stop_preview` does.
- **503s:** each of the two is a 503 without the store or the pose driver. GET and PUT still work without the pose driver (`robot_poses` is then False).
- **`PUT /api/expressions`** needs no change: the head goes through `expressions.update`, which keeps the saved head when the body has none.
- **The event socket's `finally`** also calls `pose_driver.on_page_closed()` in its own try/except.

**Tests first** (`test_dashboard.py`):
- both new endpoints: a refused Host, Origin or token (403), a 400 for a bad pose, a 409 with the driver's reason, the ok path, and the 503s;
- a PUT with `head`, then a GET, round trips;
- a PUT without `head` keeps it;
- a stale `version` is still a 409;
- a page socket closing stops the pose preview;
- `robot_poses` is in the view.

**Commands:** `uv run pytest tests/test_dashboard.py tests/test_main.py`, the whole suite, ruff.

**Commit:** `Add the head pose endpoints to the dashboard`

### Task 6: The page's pure parts (`dashboard_static/eyes_tab.js`)

- **`createPreview(deps)`** gains optional `deps.path`, `deps.stopPath`, `deps.key` (the body key) and `deps.value()`.
  - The defaults keep today's behaviour: the eye paths, the key `"look"`, and `deps.look()` as the value.
  - The body becomes `{[key]: value}`.
  - Nothing else changes.
- **`mergeHead(prior, saved)`** returns `{saved, base, draft}`:
  - with no prior, or a prior that isn't dirty (`canon(draft) === canon(base)`): `{saved, base: saved, draft: clone(saved)}`;
  - otherwise the draft is kept and `base` becomes `saved` (Revert goes to the newest).
  - It is exported on `CarlEyesTab`.

**Tests first** (cases in `tests/fixtures/eyes_tab_behaviour.js`, run by `test_dashboard_page_node.py`; add their names to `test_the_cases_are_found`):
- `a_pose_preview_posts_its_own_path_and_key`;
- `a_pose_stop_goes_to_its_own_path`;
- `the_default_preview_still_posts_a_look`;
- `merge_head_takes_the_saved_poses_when_not_edited`;
- `merge_head_keeps_edits_and_moves_revert_to_the_new_save`.

**Commands:** `uv run pytest tests/test_dashboard_page_node.py` (it skips if `node` isn't on PATH; say so in the report if it skipped), the whole suite, ruff.

**Commit:** `Let the preview queue drive the head too`

### Task 7: The Head section on the Eyes tab

**Markup** (`index.html`, inside `#tab-eyes`, after `.eyes-layout`):
- `<div class="panel eyes-head">` with an `<h2>Head</h2>` and a hint: "Where CARL's head points in each state. It holds still while CARL listens, then turns to the thinking pose.";
- the row `<label id="head-robot-label" class="switch"><input type="checkbox" id="head-robot" disabled> Move on robot</label><span id="head-robot-msg" class="msg"></span>`;
- `<div id="head-fields">`;
- `<p id="head-msg" class="msg" role="status" aria-live="polite">`;
- the buttons `head-save`, `head-revert` and `head-reset` ("Reset to default").

**app.js:**
- **State:** `hd = {saved, base, draft, active: "idle", busy}`, from `mergeHead` in `setEyesView`.
- **The fields:** `renderHead()` builds, for each of `view.head_states`, an `h3` (Idle, Thinking, Speaking, Asleep: "Asleep (the robot keeps a copy)") and three rows. Each row has a slider and a number box with `min`/`max` from `view.head_ranges` and step 1, labelled "Turn (left/right)", "Tilt (up/down)" and "Speed (°/s)".
  - Ids are `head-f-<state>-<field>`.
  - Use `el()` and `textContent` only, with listeners added in JS.
  - An input sets the draft, sets `hd.active` to that state, updates the buttons and calls `headPreview.edited()`.
- **Save:** `putLibrary({expressions: view.library.expressions, states: view.library.states, head: clone(hd.draft)})`, and then "Saved: the robot uses it at once." Edits made during the save stay unsaved, as `saveExpression` does.
- **Revert:** goes back to `hd.base`.
- **Reset to default:** a `putLibrary` with `head: view.head_defaults` (judgement call 3), then "Back to the defaults."
- **Errors:** `routeErrors(errors, "head", hasField)`, where a field is `"<state> <field>"`. A field error is shown under its row; the rest go in `#head-msg`.
- **Move on robot:** a second `createPreview({..., path: "/api/expressions/pose-preview", stopPath: "/api/expressions/pose-preview/stop", key: "pose", value: () => clone(hd.draft[hd.active])})`.
  - The switch is disabled unless `view.robot_poses`.
  - When on, the message is "On: the head moves while CARL is idle."
  - A 409 turns it off and shows the reason.
- **Every release path the eye preview has, for the head preview too:**
  - the switch's `change`;
  - `leaveEyes`;
  - `visibilitychange` hidden (with a stop sent at once);
  - `pagehide` (keepalive, through `stopPreviewNow`'s twin);
  - the socket's `close` (next to `previewOff` in `connect()`).
- **Events:**
  - `handle()` gets `case "pose": headPoseEvent(event)`, where `headPreview.ended(event)` turns it off with "Preview ended.". Nothing goes to the Live lists.
  - `refreshRobotLooks` also copies `robot_poses` and re-renders the head switch.
- **Busy:** while `hd.busy` or `ex.busy`, the head buttons are disabled (both use `putLibrary`'s version).

**style.css:** `.eyes-head` spacing and a compact grid for the rows (a slider and a number per row), with no inline styles.

**Tests first** (`test_dashboard_page.py`):
- the section and its controls exist (`head-robot`, `head-fields`, `head-save`, `head-revert`, `head-reset`, `head-msg`);
- app.js posts to both pose-preview paths, and the head save goes through `putLibrary`, so it carries the version and the token;
- each release trigger is listened to for the head preview: grep for `headPreview.off` in the `visibilitychange`, `pagehide`, `close` and `leaveEyes` paths, as M9's test does for the eyes;
- there's a `case "pose"`;
- no `innerHTML`, no inline handlers and no `style=` attributes;
- the CSP is unchanged.

**Commands:** `uv run pytest tests/test_dashboard_page.py tests/test_dashboard_page_node.py`, the whole suite, ruff. Then a quick browser check with `uv run python -m desk_buddy` and the Eyes tab: the sliders work, Save and Revert work, and the switch is greyed out with no robot.

**Commit:** `Add the Head section to the Eyes tab`

### Task 8: Firmware pure logic (headers and Unity tests)

**`include/head_pose.h`** (new, pure):
- `namespace head { struct Pose { float pan = 0, tilt = -15, speed = 90; }; }`, where the defaults are the built-in droop.
- `struct Range { float lo, hi; bool has(float v) const; }`, or reuse `eye::Range` by including `eye_model.h`. Reuse it.
- `struct Ranges { eye::Range pan, tilt, speed; };` and, on **one line**, `constexpr Ranges kRanges = {{-60, 60}, {-20, 20}, {20, 180}};  // pan, tilt, speed: expressions.HEAD_RANGES`.
- `inline bool inRange(const Pose&)`.
- `constexpr uint8_t kPoseBlobVersion = 1; constexpr size_t kPoseBlobSize = 13;`, with `packPose(const Pose&, uint8_t*)` and `unpackPose(const uint8_t*, size_t, Pose*)`. Unpacking checks the size, the version and `inRange`.
- **`struct Hold`** (judgement call 7):
  - `bool offer(const Pose&)` stores the target and returns true if the servos may move now;
  - `bool mic(bool busy, bool moving)` returns true when the target should be applied now: the mic stopped and a pose came, or a move was cut off, while it streamed;
  - `bool has`, `Pose target`.

**`include/servo_math.h`** gains a pure **`servo::Axis`** state machine (judgement call 8). It holds `angle`, `Motion`, `driving`, `arrived` and `arrivedAt`, and has:
- `moveTo(target, limit, now, speed)`;
- `jumpTo(target, limit, now)` (speed 0: at once, then the settle);
- `stop()`, which keeps `angle` where the last update left it;
- `bool moving(now)`;
- `bool update(now, uint32_t* duty)`: true when a duty must be written, and `*duty` 0 means rest. `kSettleMs` 200 moves here.

**`include/link_msg.h`:**
- `Msg::Pose` and `Msg::SleepPose`, and `Parsed` gains `head::Pose pose`;
- `parsePose(JsonDocument&, head::Pose&)`: `pan`, `tilt` and `speed` are each required, through `readNumber`, then `head::inRange`. Keys it doesn't use are ignored, as in `parseLook`;
- `parseServerText` routes `pose` and `sleep_pose` (`Bad` when the check fails);
- `buildHello` adds `"poses": 1`.

**Tests first** (`test/test_logic/test_main.cpp`, `#include "head_pose.h"`, with `RUN_TEST` lines in `setup()`):
- `head::inRange` edges for each field, and NaN and inf;
- `parsePose`:
  - good, an integer and a float;
  - each field missing; each out of range on either side; a bool, a string or null;
  - NaN can't come from JSON, so try a huge exponent, `1e999`. If ArduinoJson reads it as inf, it must be refused; if ArduinoJson refuses the text itself, the message is `Bad` either way;
  - `sleep_pose` maps to `Msg::SleepPose`;
- `buildHello` contains `"looks":1` and `"poses":1`;
- `packPose`/`unpackPose`: a round trip, a wrong version, a wrong size, and an out-of-range blob;
- `head::Hold`:
  - a pose when not busy moves at once;
  - a pose while busy is held, the newest wins, and it's applied once when the mic stops;
  - a move cut off by the mic is re-applied after it;
  - a finished move isn't re-applied;
  - busy → busy is no change;
- `servo::Axis`:
  - an eased move ends at the target;
  - `update` gives no write before a move and duty 0 after the 200 ms settle;
  - `stop()` mid-move gives duty 0 and keeps the angle, and a new `moveTo` starts from that angle;
  - `jumpTo` lands at once;
  - the limit is clamped;
  - across the `millis` wrap.

**Parity test** (server, `tests/test_head_ranges.py`): read `../firmware/include/head_pose.h` (from `Path(__file__).parents[2]`; skip if it's missing), find the `kRanges` line with a regex, and assert that its three pairs equal `HEAD_RANGES`.

**Commands:**
- `uv run pytest tests/test_head_ranges.py` and ruff;
- from PowerShell, `& "$env:USERPROFILE\.platformio\penv\Scripts\pio.exe" run`;
- then **ask the user to close the serial monitor** and run `... pio.exe test`. If they can't now, say so in the report and leave it for the user check.

**Commit:** `Add the head pose logic to the firmware`

### Task 9: Firmware: servos, link, settings and boot

**`src/servos.*`** (non-blocking; uses `servo::Axis`, and the limits come from `head::kRanges`, so the local `kPanLimit`/`kTiltLimit` go):
- `void moveTo(const head::Pose&)`: an eased move of both axes at `pose.speed`. It does nothing while frozen.
- `void jumpTo(const head::Pose&)`: for boot.
- `void freeze(bool on)`: on stops both axes at once (duty 0) and refuses moves until off. Off moves nothing by itself.
- `bool moving()`.
- `void update(uint32_t now)`: called from `loop()`. It writes duties only when `Axis::update` says so, and never while frozen.
- **`sweep(stop)` keeps working:** it runs pan and then tilt through the same steps with `Axis::moveTo` at 90°/s, looping on `update(millis())` with `delay(5)` as today. It's still refused while linked.

**`src/settings.*`:**
- `sleepPose(head::Pose*) -> bool`, `setSleepPose(const head::Pose&)` and `sleepPosePending()`, in namespace `looks`, key `pose`;
- the same rules as the look: write only when the bytes differ, at most once every 60 s, from `settings::loop` (its own pending, timer and error flag; it shares the `Preferences` write pattern);
- `load()` reads it, and `forget()` doesn't touch it.

**`src/net.cpp`:**
- a `head::Hold hold;` in the namespace;
- **`applyMic()`** works out `busy = m == wake::Mic::Hold || m == wake::Mic::Stream`. If busy, `servos::freeze(true)` comes **before** anything else; then `hold.mic(busy, wasMoving)`. If not busy, `servos::freeze(false)`, and when `hold.mic` says so, `servos::moveTo(hold.target)`;
- `Msg::Pose`: `if (hold.offer(m.pose)) servos::moveTo(m.pose);`;
- `Msg::SleepPose`: `settings::setSleepPose(m.pose)`;
- `linkDown()`: after `applyMic()` (Off), offer the saved asleep pose, or `head::Pose{}` (the built-in droop), and move.

**`src/main.cpp`:**
- `kFwVersion = "0.5.0-poses"`;
- in `setup()`, after `servos::begin()`, `servos::jumpTo(saved asleep pose or the built-in)`;
- `loop()` calls `servos::update(millis())`;
- the serial `pose` command prints "Asleep pose: pan …, tilt …, speed …" or "none saved (the built-in droop: pan 0, tilt -15)", plus the pending note (read only, like `look`);
- `printHelp` lists `pose`.

**Check** (on the board, after `pio run`; ask the user as in Task 8):
- `pio test` still passes;
- flash with `... pio.exe run -t upload` (monitor closed);
- at boot the head jumps to the droop;
- `servo` still sweeps when unlinked;
- linked to a server from Task 4, the head moves on state changes and holds still while you talk.

If the user isn't free for it, leave it for the user check and say so in the report.

**Commit:** `Move the head to the server's poses`

### Task 10: Docs

- **`CLAUDE.md`:**
  - repo layout: `pose_driver.py`, `include/head_pose.h`;
  - the dashboard's Eyes tab bullet: the Head section, "Move on robot", `POST /api/expressions/pose-preview` and `/pose-preview/stop`, `head` in the PUT (kept when missing), and Reset to default;
  - the protocol summary: `poses` in the hello, `pose` and `sleep_pose` (no longer reserved), and the welcome order;
  - firmware constraints: the poses (`0.5.0-poses`): non-blocking eased servos driven from `loop()`, frozen while the mic is in Hold or Stream with the newest pose held, `sleep_pose` in NVS namespace `looks`, the asleep pose on link loss and a jump at boot, and tilt still ±20 provisional;
  - the M6 roadmap note ("servos following `pose`" is now done);
  - a roadmap line: **Head poses** (built 2026-11-29, the plan's path, the user's check pending).
- **`docs/decisions.md`** (2026-11-29, Head poses): a pose per state, worked out on the server like M9's looks; listening holds still, enforced on the robot; the sibling `PoseDriver`; a PUT without `head` keeps the saved poses; Reset saves at once; the boot jump. Each with why and the alternatives.
- **`docs/protocol.md`:** checked again against the code.
- **`docs/status.md`:**
  - a new dated entry: what was built, the tests count, firmware built, board tests run or not, not pushed;
  - **at the top of "Waiting for your check"**, the design's user check:
    1. Flash the new firmware (`pio run -t upload` from PowerShell, with the serial monitor closed) and run `pio test` on the board. At boot the head droops.
    2. Say "Hey CARL" and ask something: the head stays still while you talk, takes the thinking tilt, then faces you while speaking.
    3. On the Eyes tab, drag the thinking pose with **Move on robot** on: the head follows. Save.
    4. Stop CARL: the head droops. Start it again: it comes back up.
    5. No false wakes from the servos moving (watch the Live tab, also during step 3).
- **`server/README.md`:** "The Eyes tab" gets a **Head** paragraph: the sliders per state, Move on robot (firmware `0.5.0-poses` or newer), and that it holds still while listening.
- **`firmware/README.md`:**
  - the `pose` command in the table;
  - the `forget` row: "(not the wake word settings, the asleep look or the asleep pose)";
  - a **Poses** paragraph next to Looks.

**Commit:** `Document head poses`
