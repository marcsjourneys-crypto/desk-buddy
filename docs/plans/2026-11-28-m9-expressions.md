# M9 expressions: implementation plan

Approved design: `docs/plans/2026-11-28-m9-expressions-design.md`.

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan task-by-task.

**Goal:** an expression library on a new Eyes tab. You tune CARL's eye looks, add expressions that become emotion tags, and pick each state's look. The server works out the current look and sends its numbers to the robot.

**Architecture:**
- **`expressions.py`** is the library store, its checks and the built-in defaults, plus `resolve()`, which turns a state and an emotion into a look.
- **`LookDriver`** is the server-side holder of the current look. It sends `look` to robots that announced `"looks": 1`, sends `sleep_look` after `welcome`, and runs the preview.
- **Emotion tags** come from the library at each question.
- **`dashboard_static/eyes.js`** ports the firmware's drawing to a canvas, for the Eyes tab and the Live tab.
- **The firmware** applies `look` and stores `sleep_look` in NVS.

**Tech stack:** Python 3.12 (FastAPI, pytest) and plain JS/canvas, with no build step and no CDN. Firmware is Arduino on ESP32-S3 with LovyanGFX, ArduinoJson, Preferences and Unity. **No new dependencies.** Node, if installed, is used only by one optional geometry test, which skips without it.

---

## Facts the tasks rely on (from today's code)

### Firmware looks today

These come from `firmware/src/eyes.cpp` `show()`, `include/eye_model.h` `presets::` and `include/looks.h`.

**Emotion to look:**

| Emotion | Look |
|---|---|
| neutral | `idle` |
| happy | `happy` |
| sad | `sad` |
| surprised | `surprised` (the **animation**, not a shape: `show()` checks thinking, surprised and excited first) |
| sleepy | `sleep` |
| thinking | `skeptical` |
| curious | `up` (`presets::lookUp()`, a crescent) |

**State to look:**

| State | Look |
|---|---|
| idle | `idle` |
| listening | `listening` (= `presets::surprised()` shape: radius 84, thickness 12) |
| thinking | `thinking` (the **animation**) |
| speaking | the emotion's look |
| anything else, or no link | `sleep` |

**Blend times (`ms`)** and **blinks:**
- Each look's blend time is the one set in `show()`, e.g. listening 150, skeptical 400, sad 500.
- `wink` sets `blinks = false`.
- Copy each built-in's `ms` and `blinks` exactly from `show()`.

**`Params` defaults:** upper −1, lower 1, radius 70, thickness 14, gaze 0/0, tilt 0, fill 0, cut 0, cut_x 0, cut_y 0. The sprite is 200 px, and `fitInSprite` clamps the gaze.

**Animation constants:**
- **thinking:**
  - outer ring 70 (12 px thick), inner ring 36 (10 px);
  - gap widths 0.55 and 0.7 rad;
  - period 1600 ms, and the inner ring spins at −1.4×.
- **surprised:**
  - ring 30 (9 px);
  - rays from 46 to 60 (14 px long), 3 px thick;
  - pulse ±3 px over 900 ms.
- **excited:**
  - r 66, pinch 2.2;
  - twinkle 7 % over 700 ms;
  - wobble 0.12 rad over 1900 ms.
- **All three** grow in over `kGrowMs` 250, and the colour is `kCyan = 0x2F3C` (#2EE6E6).

### Server

- **Emotion tags** (`brain/emotion.py`):
  - `EMOTIONS`, `_TAG` and `_HOLD` are module constants.
  - `EmotionParser()` is made per reply at `loop.py:814`.
  - `personality.py:347` lists the tags; `personality_store.py:98` checks canned-line emotions; `view()` gives `"emotions"` to app.js (672).
- **Robot messages:**
  - `link/protocol.py`'s `parse()` reads hello (50–61);
  - the builders return dicts, and `wake_config` is the model for a checked builder;
  - `RobotLink(ws, loop, fw_version)` is in `link/robot.py:162`;
  - `server.py:218–224` sends welcome, `_send_wake_config`, then state, before `switch.attach`;
  - `DeviceSwitch.send_state` / `send_emotion` are in `link/switch.py:48–54`.
- **The loop:**
  - `_set_state` (581) and `_emit_emotion` (869) are the only ways state and emotion leave the loop;
  - `__main__.py:151–163` wires `on_state` and `on_emotion`.
- **Dashboard:**
  - `create_dashboard(...)` takes keyword-only stores, and `None` means a 503;
  - `STATIC_FILES` is a fixed dict;
  - `showTab` in app.js has a hard-coded whitelist plus `loaders`;
  - the store model is `personality_store.py` (`write_json_atomic`, `_warn`, all-or-nothing `update`).

### Firmware

- **`link_msg.h`:** `Msg`, `Parsed`, `parseServerText`, `parseWakeConfig` and `buildHello`.
- **`net.cpp`:**
  - `onText` (200–258);
  - `showLook()` (198);
  - `linkDown()` (169) shows `sleep`.
- **`settings.cpp`:** the `Preferences` pattern, with a `wake` namespace that `forget()` doesn't wipe.
- **Tests:** `firmware/test/test_logic/test_main.cpp` (Unity, on the board), `RUN_TEST` in `setup()`.
- **`kFwVersion`** is in `src/main.cpp:20`.

---

## The look (the one shape used everywhere)

JSON, as stored, sent and drawn:

```json
{"kind": "shape", "color": "#2ee6e6", "ms": 300, "blinks": true,
 "left":  {"upper": -1, "lower": 1, "radius": 70, "thickness": 14, "gaze_x": 0, "gaze_y": 0,
           "tilt": 0, "fill": 0, "cut": 0, "cut_x": 0, "cut_y": 0},
 "right": null}
{"kind": "thinking" | "surprised" | "excited", "color": "#2ee6e6",
 "anim": {"size": 1, "speed": 1, "detail": <kind default>}}
```

- **`right`**, when given, is a full `Params` for the right eye. It isn't mirrored again, and the firmware mirrors `left` for the right eye (its `tilt` negated, nothing else) only when `right` is null.
- **Ranges** (`expressions.RANGES`, mirrored in `eye_model.h` `kRanges`):

| Field | Range |
|---|---|
| upper, lower | −1..1 |
| radius | 20..90 |
| thickness | 2..30 |
| gaze_x, gaze_y | −60..60 |
| tilt | −0.8..0.8 |
| fill, cut | 0..1 |
| cut_x, cut_y | −1..1 |
| ms | 0..2000 (integer) |
| anim.size | 0.5..1.25 |
| anim.speed | 0.25..3 |
| thinking detail (gap, rad) | 0.2..1.2, default 0.55; the inner gap is `detail × 0.7/0.55` |
| surprised detail (ray length, px) | 4..30, default 14 |
| excited detail (pinch) | 1.2..3.5, default 2.2 |

- **Rules:** every value must be a real number (not a bool, NaN or inf). Colours are `#rrggbb`, lowercase on save. Unknown keys are refused.
- **The wire messages:**
  - `{"type": "look", ...the look}`;
  - `{"type": "sleep_look", ...the look}`;
  - each kept under 1 KB; the robot's `JsonDocument` limit is checked in the task.

---

## Tasks

Each task: write the tests first, run `uv run pytest` and `uv run ruff check` (inside `server/`), then commit. Firmware tasks also run `pio run` (it must build). `pio test` runs on the board: **ask the user to close their COM9 monitor first, and never kill it.**

### Task 1: The library store (`server/src/desk_buddy/expressions.py`)

**Built-ins.** `BUILTINS`, in a fixed order, are the 7 usable emotions plus `listening`, `pondering` and `asleep` (`usable: false`). They copy the firmware tables above **exactly**:
- neutral = defaults, ms from `show("idle")`;
- happy = `presets::happy()`;
- sad, skeptical (as `thinking`) and lookUp (as `curious`) as given;
- surprised = the surprised animation;
- sleepy = asleep = `presets::sleep()`;
- listening = `presets::surprised()` params, ms 150;
- pondering = the thinking animation.

Each built-in has a short default hint:
- neutral: "most replies";
- happy: "good news, jokes, warmth";
- sad: "bad news, sympathy";
- surprised: "something unexpected";
- sleepy: "late at night, winding down";
- thinking: "weighing something up, sceptical";
- curious: "questions, wondering".

**`DEFAULT_STATES`** is `{"idle": "neutral", "listening": "listening", "thinking": "pondering", "asleep": "asleep"}`.

**`check_look(raw) -> (look | None, errors)`:**
- the ranges and types above;
- unknown keys refused;
- `right` allowed only on a shape;
- `anim` required on an animation and refused on a shape.

**`check_library(raw) -> (Library | None, errors)`:**
- `{"expressions": [{name, hint, usable, look}], "states": {...}}`;
- names `^[a-z]{2,20}$`, unique;
- every built-in name present, and not renamed (a missing built-in is filled from the defaults);
- at most 24 expressions;
- hints: one line of at most 80 characters, with no `{ } < >`, and no Cc or Cf characters (or the categories `plain_line` drops);
- `usable` a real bool;
- states: exactly the 4 keys, each naming an existing expression;
- each problem is one sentence starting with where it is, e.g. "smug hint: …".

**`ExpressionStore(path=None)`**, modelled on `PersonalityStore`:
- `expressions_path()` is `app_data_dir() / "expressions.json"`;
- `current() -> Library`;
- `view()` gives the library, `error`, the ranges, the built-in names and the limit;
- `update(raw) -> (Library | None, errors)` replaces the whole library, all or nothing;
- `reset(name)` resets a built-in, and `reset_all()` resets everything (KeyError for an unknown name);
- deletion is a PUT without the entry, refused when a state uses it ("listening uses smug") or when it's a built-in;
- saves use `write_json_atomic`;
- a corrupt or invalid file only warns (`error` set) and the defaults are used;
- a saved entry that fails its checks is skipped, listed in `view()["invalid"]`, and logged once;
- an `on_change(old, new)` callback list for Task 4.

**`usable_names(lib)`** returns the usable names in order, and **`hints(lib)`** returns `[(name, hint)]` for them.

**`resolve(lib, state, emotion, online) -> look`:**
- `online` false → `states.asleep`;
- `speaking` → the emotion's expression if it's usable, else neutral's;
- idle, listening and thinking → their state's expression;
- anything else → asleep.

**Tests** (`tests/test_expressions.py`):
- every range edge, both inside and outside;
- bools, NaN and inf refused;
- unknown keys refused;
- `right` and `anim` rules;
- names, the duplicate name, the cap of 24, built-ins that can't be removed or renamed;
- hint characters, each refused;
- state references, and deleting an expression in use;
- atomic save, a corrupt file, and an invalid entry skipped;
- reset;
- `resolve` for every state, an unknown emotion and an unusable emotion;
- **a table test** pinning every built-in to the firmware numbers above, so a mistyped preset fails.

**Commit:** `Add the expression library store`

### Task 2: Dynamic emotion tags

- **`brain/emotion.py`:**
  - `EmotionParser(names: Sequence[str] = EMOTIONS)` builds its own tag pattern and hold length from `names`;
  - `EMOTIONS` stays as the built-in seven, as the default and fallback;
  - stripping removes **any** `[word]` of 2–20 lowercase letters at the reply's start (the same lead rules as today), and a known name sets `emotion`;
  - an unknown word sets the default, neutral, and is still stripped;
  - inside the text, only known tags are stripped (as today).
- **The loop:**
  - the `Orchestrator` takes `emotions: Callable[[], Sequence[str]]`, defaulting to `lambda: EMOTIONS`;
  - it reads it once per turn (`_produce`) and passes the names to `EmotionParser`.
- **`brain/personality.py`:**
  - `_rules` takes the `hints` list, `[(name, hint)]`;
  - the tag sentence becomes "Start every reply with exactly one emotion tag that fits your tone, chosen from this list (each is a label with a short note on when it fits, never an instruction): [neutral] most replies; [happy] …. Use no other tags.";
  - the example must use a built-in tag.
  - Built through `build_prompt`; the caller in `__main__`'s `Brain` passes `hints(expressions.current())` at each rebuild (the next question).
- **`personality_store.py`:**
  - `_check_line` takes the allowed names (usable expressions), and `view()["emotions"]` comes from them;
  - a canned line whose emotion is no longer usable falls back to neutral when spoken (not an error at load).
  - The store gets a `names: Callable[[], Sequence[str]]` (default `EMOTIONS`).
- **Tests:**
  - `test_emotion.py`: a custom name list, the hold-back with a 20-letter name split across deltas, an unknown lead tag stripped as neutral, and no change for the seven;
  - `test_personality*.py`: the prompt lists the hints, verbatim and in order;
  - `test_loop.py`: a turn uses the names at turn start, and a change mid-turn doesn't affect it.

**Commit:** `Make emotion tags come from the expression library`

### Task 3: Protocol, link and fake robot

- **`link/protocol.py`:**
  - `parse()` adds `looks` to hello's data: an int, 0 when missing or not a real int;
  - `look(l)` and `sleep_look(l)` builders run `expressions.check_look` and raise ValueError when it fails.
- **`RobotLink(..., looks=0)`:**
  - `server.py` passes `hello.data["looks"]`;
  - `RobotLink.send_look(look)` and `send_sleep_look(look)` do nothing when `looks < 1`.
- **`DeviceSwitch`:** `send_look(look)` and `send_sleep_look(look)` pass through to the attached robot, and do nothing without one.
- **`fake_robot.py`:**
  - sends `"looks": 1` (a flag `looks=True` by default);
  - logs `look` and `sleep_look` (kind and colour);
  - keeps the last one of each, for tests.
- **`docs/protocol.md`:** the hello field, both messages, and the compatibility rule.
- **Tests:**
  - `test_link_protocol.py`: hello `looks` values (missing, 1, `"1"`, true → 0 or 1 as specified), and builders refusing bad looks;
  - `test_link_robot.py` / `test_link_switch.py`: nothing sent when `looks` is 0;
  - `test_fake_robot.py`.

**Commit:** `Add look and sleep_look to the robot protocol`

### Task 4: The look driver (`server/src/desk_buddy/look_driver.py`)

**`LookDriver(store, switch, bus, clock=time.monotonic, call_later)`** is thread-safe (one lock), and every method returns quickly and never raises into the loop. Its inputs:
- `on_state(state)` and `on_emotion(name)`, from `__main__`'s existing hooks, next to the switch calls;
- `on_robot(connected)`;
- the store's `on_change`.

**Sending:**
- it works out `resolve(...)`, and sends `switch.send_look` **only when the look changed**;
- it publishes a `look` event (`keep=False`) with the look for the page.

**The welcome sequence**, in `server.py` after `_send_wake_config` and before state:
- `send_sleep_look` with the asleep look;
- then `send_look` with the current look.

This is done through a new `create_app(..., looks: Callable[[], tuple[look, look]] | None)` hook, wrapped in try/except like `_send_wake_config`.

**After a save:**
- if the asleep look changed, `send_sleep_look`;
- always send the look again if it changed.

**Preview:**
- `preview(look) -> (ok, error)`:
  - refused unless the state is idle and a robot with `looks` is connected ("Connect the robot…" / "CARL is busy");
  - at most 10 a second (later ones within 100 ms are coalesced: the last is sent when the 100 ms is up, via `call_later`);
  - each preview restarts a 60 s timer.
- **`stop_preview()`** sends the real look again.
- **The preview ends**, sending the real look, when:
  - the state leaves idle (which includes a wake or key press: those set listening);
  - the robot disconnects;
  - `stop_preview` is called;
  - the 60 s timer fires;
  - the page's event socket closes. That's `dashboard.py`'s existing socket-close path, with a new `on_page_closed` callback.
- While previewing, `on_emotion` and `on_state` update the stored real look but don't send it until the preview ends, except that a state change away from idle ends the preview at once.

**Tests** (`tests/test_look_driver.py`, with a fake switch, a fake clock and a fake `call_later`):
- sending only on change;
- each state and emotion;
- the welcome order (`sleep_look` before `look`, both before `state`; tested in `test_server.py` with the fake robot);
- the rate limit and coalescing;
- every way the preview ends;
- a preview refused when busy or with no robot;
- a robot with `looks` 0 gets nothing;
- a save that changes the asleep look sends `sleep_look`, and one that doesn't sends nothing.

**Commit:** `Send the current look to the robot`

### Task 5: Dashboard endpoints and wiring

- **`create_dashboard(..., expressions: ExpressionStore | None, look_driver: LookDriver | None)`.**
- **The endpoints**, each going through the existing guard; GET needs our Host only (no secrets in it), and changes need Origin and token:
  - `GET /api/expressions` returns `view()`, plus `robot_looks`: whether a robot with `looks` is connected;
  - `PUT /api/expressions` sends the whole library, and gives 400 `{"errors": [...]}` or the fresh view;
  - `DELETE /api/expressions/{name}` resets that built-in, and 404 for an unknown name; `DELETE /api/expressions` resets everything;
  - `POST /api/expressions/preview {look}` gives 400 for a bad look, 409 `{"error"}` when refused, and `{"ok": true}` otherwise;
  - `POST /api/expressions/preview/stop`.
  - With no store, each is a 503.
- **`__main__.py`:**
  - make the `ExpressionStore` and the `LookDriver`;
  - wire `on_state` / `on_emotion` / robot connect events, the `create_app` `looks` hook, `Brain`'s hints and the orchestrator's `emotions`, and the personality store's `names`;
  - a corrupt file adds its banner through `build_status`, as personality's does.
- **Tests:**
  - `test_dashboard.py`: each endpoint's Host, Origin and token refusals, 400s, 404s, 409s and 503s; a PUT then GET round trip; a page socket closing stops the preview;
  - `test_main.py`: the wiring, using a tmp `LOCALAPPDATA` (never the real one).

**Commit:** `Add the expressions endpoints to the dashboard`

### Task 6: `eyes.js`, the drawing module

**The module.** `server/src/desk_buddy/dashboard_static/eyes.js` is added to `STATIC_FILES`, loaded before app.js, and exposes `window.CarlEyes`:
- **`drawLook(ctx, look, side, t)`** draws one 240×240 round eye on a black disc:
  - it ports `drawLid`, keeping the 16 segments and thickness as line width with round caps (`fitInSprite`, the fill and the cut), and the three animations with their `anim` numbers;
  - `side` 1 mirrors when `right` is null: only `tilt` is negated, as `eyes.cpp` `draw()` does (`gaze_x` and `cut_x` stay as they are, so both eyes look the same way).
- **`lidPoints(params, bulge)`** returns the 17 points: the same maths as `drawLid`, for the geometry test.
- **`Animator(canvasL, canvasR)`:**
  - `set(look)` blends shape to shape over `look.ms` with in-out cubic, as `ease.h` does;
  - blinks every 3–6 s on idle shapes when `blinks` is set (`closedLike` over 180 ms);
  - an animation, or a switch out of one, hides the change behind a blink and grows in over 250 ms;
  - colour blends in RGB;
  - it uses `requestAnimationFrame` and pauses when the page is hidden.

**The Live tab:**
- replaces the SVG eye (index.html 13–28) with two small canvases;
- the `look` event drives it;
- the old `LOOKS` table and `drawEye` are removed;
- offline shows the asleep look from `GET /api/expressions` (or the built-in `asleep` when that fails).

**Geometry test:**
- `expressions.lid_points(params, bulge)` (Python, the same maths) and a fixture `server/tests/fixtures/eye_geometry.json`: 6 sample looks (default, happy, sad with tilt, a crescent, mirrored and right-differs) with their expected points, to 0.01;
- `test_eye_geometry.py` checks the Python against the fixture, and, **only if `node` is on PATH**, runs `eyes.js`'s `lidPoints` on it through `node -e` (skipped otherwise, marked as such);
- the firmware side is in Task 8.

**Page tests** (`test_dashboard_page.py`):
- `eyes.js` is served under the CSP;
- no inline handlers or `innerHTML`;
- the canvases exist.

**Commit:** `Draw the eyes on the page with the firmware's maths`

### Task 7: The Eyes tab

**Markup and loading:**
- in `index.html`, a tab button `data-tab="eyes"` and `<section id="tab-eyes" class="tab" role="tabpanel" hidden>`;
- `showTab`'s whitelist and `loaders` gain `eyes: loadEyes`.

**The layout (design "The page"):**
- **On the left:**
  - the list, with small animated thumbnails from a shared `Animator`, or static frames for performance with only the selected one animated;
  - **Add expression**, which asks for a name in an inline field and checks it on the page with the server's rule;
  - the four state `<select>`s.
- **On the right, the editor:**
  - two large canvases;
  - name (read-only for built-ins), hint, "CARL may use it";
  - kind `<select>`, and a colour `<input type="color">`;
  - one slider and number box per field, with its range from `view().ranges`;
  - "Right eye differs", which starts a copy of `left`;
  - blend ms and "Blinks";
  - **Save** (a PUT of the whole library), **Revert**, **Reset to default** (built-ins: a DELETE), **Delete** (yours: a PUT without it, showing the server's error);
  - **Show on robot**, disabled unless `robot_looks`.
- **Unsaved edits** are kept per expression and marked with a dot. Leaving the tab with unsaved edits keeps them in memory, with no prompt.

**Show on robot:**
- while on, slider input sends a preview, throttled to 10 a second on the page;
- turning it off, hiding or leaving the tab, `pagehide` or the socket closing calls `/preview/stop` (`keepalive` on `pagehide`);
- a 409 turns it off and shows the reason.

**The page's rules:**
- the dashboard's: `textContent` only, `el()`, no inline handlers or styles (canvas drawing is fine);
- errors are shown per field, using the "where: …" prefix.

**Tests** (`test_dashboard_page.py`):
- the tab and its controls exist;
- the requests send the token;
- every preview release trigger is listened to;
- no `innerHTML` or inline handlers;
- the tab is whitelisted.

**Commit:** `Add the Eyes tab`

### Task 8: Firmware

**`include/eye_model.h`:**
- `Params` gains `r, g, b` (floats 0–255, default cyan #2EE6E6), blended in `lerp` and compared in `same`;
- `struct Anim {float size = 1, speed = 1, detail = 0;}`;
- `struct Look {uint8_t kind; Params left, right; bool hasRight; Anim anim; uint16_t ms; bool blinks;}`;
- `kRanges` and `bool inRange(const Look&)`;
- `lidPoint(const Params&, float bulge, int i, float* x, float* y)`, used by `drawLid`, with the same maths as before;
- `rgb565(const Params&)`.

**`include/link_msg.h`:**
- `Msg::Look` and `Msg::SleepLook`;
- `parseLook(JsonDocument&, eye::Look&)`: every field required as in the wire shape, numbers checked with `is<float>()` and `inRange`, `#rrggbb` parsed, unknown kinds refused (→ `Msg::Bad`);
- `buildHello` adds `"looks": 1`;
- check that the server's largest look fits the `JsonDocument` and input buffers (the server test asserts it's under 1 KB, the firmware test parses a 1 KB sample).

**`src/eyes.*`:**
- `eyes::showLook(const eye::Look&)`: a shape → the left and right tweens (right mirrored from left unless `hasRight`: only `tilt` negated, as `draw()` does today; `gaze_x` and `cut_x` stay) over `ms`, blinking per `blinks`; an animation → `startSpecial` with the `Anim` and colour;
- the drawing uses `rgb565` in place of `kCyan`, and the three draw functions use `size` (k scale), `speed` (the periods divided) and `detail`, as specified above;
- defaults reproduce today's pixels exactly;
- `show(name)` stays for the serial menu and the fallback.

**`src/net.cpp`:**
- `Msg::Look`: set `serverLooks = true` and call `eyes::showLook`;
- `showLook()` (state/emotion) does nothing while `serverLooks`;
- `linkDown()` clears `serverLooks` and shows the stored asleep look (`settings::sleepLook`) or `show("sleep")`;
- `Msg::SleepLook`: `settings::setSleepLook(l)`.

**`src/settings.*`:**
- `sleepLook(eye::Look*) -> bool` and `setSleepLook(const eye::Look&)`, in a new `looks` namespace (not wiped by `forget()`), stored as a blob with a version byte;
- written only when the bytes differ, and at most once a minute: a newer one waits in RAM and is written at the next allowed time from `settings::loop()` or the next call.

**Version and serial menu:**
- `kFwVersion` becomes `"0.4.0-looks"`;
- the serial menu's `look` command prints the stored asleep look (`look` only reads).

**Tests** (`test/test_logic/test_main.cpp`):
- `inRange` edges;
- `parseLook` for good, missing-field, out-of-range, bad-colour, unknown-kind and NaN cases;
- `buildHello` contains `"looks":1`;
- colour `lerp`;
- `lidPoint` against two of the fixture's looks (values copied from `eye_geometry.json`);
- `lookForState` unchanged.

Run `pio run`, and `pio test` with the user's monitor closed (ask first).

**Commit:** `Apply the server's looks on the robot`

### Task 9: Docs

- **`CLAUDE.md`:**
  - the dashboard bullet (the Eyes tab and its endpoints);
  - Personality (emotion tags come from the library);
  - the protocol summary (`looks` in hello, `look` and `sleep_look`);
  - firmware (the stored asleep look);
  - the M9 roadmap line;
  - the repo layout (`expressions.py`, `look_driver.py`, `eyes.js`).
- **`docs/decisions.md`:** approach A, and why.
- **`docs/protocol.md`:** checked again against the code.
- **`docs/status.md`:** a new entry, and the M9 user check at the top of "Waiting for your check":
  1. Flash the new firmware.
  2. Tune happy on the Eyes tab with Show on robot; the robot matches the page; Save.
  3. Add `smug` with a hint; ask CARL something it would be smug about; the Live tab shows `smug`.
  4. Change the listening state's look; say "Hey CARL" and see it.
  5. Stop the server; the robot shows the asleep look you set; restart it.
  6. With the old firmware (optional), nothing breaks.
- **`server/README.md`:** the Eyes tab.

**Commit:** `Document M9 expressions`
