# Status

Where the project stands, so work can resume after a break. Update this when a milestone moves.

## 2026-12-13 — Camera (in progress: tasks 1–11 of 13 done)

- **Plan:** `docs/plans/2026-12-13-camera.md` (design `…-camera-design.md`, probe `docs/spikes/2026-12-13-camera-probe/`). A separate ESP32-S3-CAM board (GC2145 sensor, COM11) on CARL's face: "what do you see?" (`look`) and presence (welcome back, asleep while away, the eyes follow).
- **Done and reviewed:** 1 settings and `CAMERA_TOKEN`, 2 the `/camera` protocol, 3 the camera hub and link, 4 the face detector (YuNet on onnxruntime, now a direct dependency), 5 presence, 6 the eyes (gaze, asleep while away), 7 the welcome-back line (optional alert: skipped while CARL is busy, dropped on a key, wake, Stop or Forget or after 15 s), 8 the `look` tool (picture to Claude only, `(you took a snapshot)` in memory), 9 the Live tab thumbnail and camera chip (`GET /api/camera/snapshot/{id}`, token-gated), 10 the wiring (`camera_wiring.py`; the face model loads in the background with a 60 s deadline, and the camera streams only once it has). 4039 server tests pass.
- **Changed 2026-12-14 after a real-face test:** the presence stream is colour (160×120 RGB565, 38.4 KB a frame), not gray: YuNet scored the user's face 0.45–0.77 in colour against 0.10–0.55 in gray (`docs/decisions.md`). The byte order (big-endian) must be confirmed on the board in Task 11.
- **Task 11** (`camera/`: header, RGB565 shrink 31.6 ms a VGA frame, message parsing; 18/18 Unity tests on the board) committed as 935cdbc and reviewed (ready to merge). Fold into Task 12: `buildHello` refuses a token over 256, fw over 40 or a bad sensor name (or `token` in the serial menu caps it); tests for `\\`/`\n` escaping and the exact buffer boundary in both builders; in `cam.cpp` check the frame's format, 640×480 and length before the shrink; the 38,408-byte presence buffer allocated once on the heap.
- **Next:** 12 (camera firmware: capture, link, serial menu; needs the user: they type `wifi`/`token` over serial and add `CAMERA_TOKEN` to `server/.env` themselves; confirm the RGB565 byte order with something red), 13 (docs, incl. the `snapshot_id` rename, and the check).
- **Left for later (optional):** in `look_driver._checked_gaze`, also catch `ArithmeticError` and require a 2-item tuple.
- **Not pushed.** Push only when the user asks.

## Waiting for your check

1. **M9 expressions** (`docs/plans/2026-11-28-m9-expressions.md`, the dashboard's Eyes tab):
   1. Flash the new firmware (`pio run -t upload` from PowerShell, with the serial monitor closed) and run `pio test` on the board.
   2. On the Eyes tab, tune happy with **Show on robot** on: the robot matches the page. Save.
   3. Add `smug` with a hint, ask CARL something smug-worthy, and see the Live tab show `smug`.
   4. Change the listening state's look and say "Hey CARL": the robot shows it.
   5. Stop the server: the robot shows the asleep look you set. Then restart it.
2. **Recipe skills** (`docs/plans/2026-11-27-recipe-skills.md`, Apps tab, "Build a skill"). **Partly done:** on 2026-11-28 the user built, tried and installed a 5-day forecast recipe, which covers building, Try and Install (steps 1 and 2). Still to check: asking it by voice, and steps 3 and 4.
   1. Ask for "the temperature where I am". The card lists the sites, the plain-words summary ("How it works") and what to say; **Try it** gives a sensible sentence.
   2. **Install** it (it's ticked with a "recipe" badge), then ask CARL by voice: it answers with the temperature.
   3. Build "the top 3 BBC world headlines", with pages: CARL reads 3 headlines, and "open number 2" asks for a yes, then opens it.
   4. **Change** the weather skill ("say it in Celsius"), Try it, Install: the new version answers.
3. **Dashboard controls** (`docs/plans/2026-11-26-dashboard-controls.md`): hold Talk, ask and let go (robot and, with no robot, the PC mic); Stop during a long answer; Forget, then "what did I just ask?"; hold Talk and switch tabs; hold Talk and close the tab (CARL should stop listening at once, not after 60 s); Stop during "Shall I open…?" then "yes" (nothing opens).
4. **Morning brief**: tick it off (it already works in real use).
5. **A TV evening** counting false wakes on the Live tab.

## 2026-11-29 — Timers and the chest display (user check passed)

- **Built:** `docs/plans/2026-11-29-timers.md` (design in `…-timers-design.md`). By voice, one countdown timer and one pomodoro, which can run at once (`timer` and `pomodoro`, plain tools that work with computer control off). When time is up CARL plays a chime and says one line, once he's idle (after 60 s an alert takes the place of a follow-up window). The pomodoro moves from work to break by itself. The server keeps the time (`timers.py`) and sends `chest` to a robot that says `"chest": 1` (`chest_driver.py`). Nothing is saved. Why: `docs/decisions.md`.
- **Chest OLED brought up** earlier the same day: the serial `oled` test passed with both eyes clean (wiring in `docs/wiring.md`).
- **Firmware** `0.6.0-chest`: the chest draws the timers, counts down locally, flashes when time runs out, dims after 2 minutes and goes dark on link loss. Built and **flashed**; **125/125 Unity tests pass on the board**.
- **Tests:** 3662 server tests pass (30 integration tests deselected).
- **User check passed** (2026-11-29): timer, check and cancel, the pomodoro moving on by itself with pause, resume and skip, both at once, the dimmed chest readable and the eyes clean. Pushed 2026-11-29.

## 2026-11-29 — Head poses (user check passed)

- **Built:** `docs/plans/2026-11-29-head-poses.md` (design in `…-head-poses-design.md`). The head (pan and tilt servos) takes a pose per state: idle, thinking, speaking and asleep. A **Head** section on the Eyes tab tunes them (turn, tilt and speed), and **Move on robot** previews edits live while CARL is idle. The server works out the pose (`expressions.resolve_pose`, `pose_driver.py`) and sends `pose` and `sleep_pose` to a robot that says `"poses": 1`. Listening has no pose: the head holds still while the mic streams. Why: `docs/decisions.md`.
- **Firmware** `0.5.0-poses`: non-blocking eased servos driven from the main loop, frozen while the mic streams (the newest pose is applied after), the asleep pose kept in NVS (moved to on link loss, jumped to at boot), and a serial `pose` command. Built and **flashed**; **106/106 Unity tests pass on the board**.
- **Tests:** 3413 server tests pass.
- **Wi-Fi once refused:** after one flash on 2026-11-29 the board logged "Association refused too many times". That's the router's side; check whether it happens again.
- **User check passed** (2026-11-29): still while listening, the thinking tilt, facing the user while speaking, Move on robot, the droop when CARL stops, no false wakes, directions right as built.
- **Next: the chest OLED** (2.42" SPI, 128×64, likely SSD1309) for timers and a pomodoro. With it wired onto the eyes' SPI bus, one eye went dark. Likely the 80 MHz bus on breadboard wires with a third chip (or the OLED's floating CS/RES); plan to drop the bus to about 40 MHz and drive the OLED's CS (GPIO 38) and RES (GPIO 39) first.
- Pushed 2026-11-29.

## 2026-11-29 — Breadboards rebuilt, servo sweep passed

- **Servo sweep passed** (user, 2026-11-29): both MG90S on the external 5 V supply with a shared ground, `servo` ran pan ±45° and tilt ±15° correctly, no flicker or resets. This closes M5. Still waiting on the build: servos following `pose`, the antenna LED and the touch pad.
- **False wakes after the rebuild, fixed by wiring:** with the mic sharing a rail with the eyes, every eye redraw put pulse bursts on the mic and the robot false-woke every 8–10 s while linked (`wake test` stayed quiet). Ruled out: the M9 firmware (0.3.0 did the same), Wi-Fi traffic (a ping flood), the mic itself. Fixed by giving the mic its own 3V3 and GND pins; see `docs/wiring.md`. No false wakes since, on 0.3.0 and on 0.4.0 (reflashed).

## 2026-11-28 — M9 expressions (user check pending)

- **Built:** `docs/plans/2026-11-28-m9-expressions.md` (design in `…-m9-expressions-design.md`). An **Eyes** tab on the dashboard: tune CARL's eye looks (shapes and the three animations, a colour each, an optional different right eye), add expressions that become emotion tags with a hint for CARL, and pick the look for idle, listening, thinking and asleep. The page draws the eyes with the firmware's maths (`eyes.js`, also on the Live tab, replacing the SVG eye). The server works out the look (`expressions.py`, `look_driver.py`) and sends its numbers (`look`, `sleep_look`) to a robot that says `"looks": 1`; **Show on robot** previews edits live while CARL is idle. Saves carry a version, so two tabs can't overwrite each other. Why: `docs/decisions.md`.
- **Firmware** `0.4.0-looks`: applies the server's looks, keeps the asleep look in NVS (shown with no link), and a serial `look` command. It builds (`pio run`); **the Unity tests haven't been run on the board yet** (step 1 of the check).
- **Tests:** 3218 server tests pass (30 integration tests deselected).
- **Not pushed yet.** Push only when the user asks.

## 2026-11-27 — Recipe skills replace the sandbox (user check pending)

- **Built:** `docs/plans/2026-11-27-recipe-skills.md` (design in `…-recipe-skills-design.md`). The skill builder now writes **recipes**: `recipe.json`, data that CARL's own interpreter (`recipe.py`) runs, with up to 3 fetches from JSON APIs or RSS/Atom feeds on the card's sites, filters, maps and a short list (with pages). No model-written code runs, so the AppContainer sandbox, the fetch broker's pipe side and the code check are gone; the fetch rules moved unchanged into `skill_fetch.py`. Recipes can also be written by hand (`server/README.md`). Why: `docs/decisions.md`.
- **Tests:** 2829 server tests pass (30 integration tests deselected).
- **Leftovers on this PC:** `%LOCALAPPDATA%\desk-buddy\sandbox-python` and the `DeskBuddy.Skills` profile; optional to remove (commands in `server/README.md`).
- **Not pushed yet.** Push only when the user asks.

## 2026-11-27 — Skill builder (superseded the same day by recipe skills)

- **Built:** `docs/plans/2026-11-27-skill-builder.md`. A "Build a skill" chat on the Apps tab: describe a look-up skill, the smart model (Sonnet 5.5) writes it, you Try it and Install it (Install is the approval). Built skills run in a Windows AppContainer sandbox (no network, none of your files, one process, 256 MB, half the CPU at most) and fetch pages only through CARL, from the sites on their card. Keys go in a write-only box and are filled in by CARL, only for their own site, over https. A Change button brings a built skill back into the builder.
- **Revised mid-way:** the first lock (a code check plus Python audit hooks) was escaped in review, so the sandbox and fetch broker replaced it; the code check stays as advice. The spike is in `docs/spikes/`.
- **Tests:** 2771 server tests pass (65 integration tests deselected).
- **Live test:** `uv run pytest -m integration tests/integration/test_skill_builder_live.py -s` is written but not run (it costs cents; only with your yes).
- **Not pushed yet.** Push only when the user asks.

## 2026-11-27 — Smart model switch and stay

- **Changed after the user's check:** an on/off switch (`SMART_THINKING`) heads the Thinking group, so turning the smart model off no longer means typing `off`; and the 2-minute stay counts from the "think hard" (or handover) question, so follow-ons no longer keep Sonnet on for good.
- **Tests:** 2103 server tests pass (28 integration tests deselected).
- **Check by the user: passed 2026-11-27** (all five smart model steps, the switch and the new stay).
- **Not pushed yet.** Push only when the user asks.

## 2026-11-26 — Dashboard controls (user check pending)

- **Built:** Talk (hold), Stop and Forget on the Live tab. Talk works like Right Ctrl (robot or PC mic) and only ever releases its own press; the server caps a hold at 60 s and releases when the page disconnects. Stop drops everything and cancels a waiting yes; Forget also clears the conversation and says the fresh-start line.
- **Review fixes:** the cap and page releases tied to their press (a later key or wake question can't be cut off), a `keepalive` release on tab close plus a server release when the page's socket closes, no release for a refused press, a reload on a 403, Stop cancels a waiting yes (a change from the plan: pressing Stop during "Shall I…?" means no).
- **Tests:** 2093 server tests pass (28 integration tests deselected).
- **Pushed** 2026-11-26 (`71df65e`).

## 2026-11-26 — Smart model for hard questions (user check passed 2026-11-27)

- **Built:** `docs/plans/2026-11-26-smarter-model.md`. Haiku answers by default; Sonnet 5.5 (`SMART_MODEL`) answers when the user says "think hard" (and similar phrases) or when Haiku hands the question over with `think_harder`, and stays on for questions within 2 minutes. A failure falls back to Haiku; a model the key can't use is blocked until restart. The Live tab labels smart replies.
- **Also since the last push:** a 0.25 s pause after each spoken sentence, the page list kept until a newer one, the follow-up opening sooner, a bare "please" as yes, 5 follow-ups in a row.
- **Tests:** 2038 server tests pass (28 integration tests deselected). The optional live test `uv run pytest -m integration tests/integration/test_smart_model_live.py` costs a few cents; never run it without asking.
- **Check by the user (pending):** the steps at the end of the plan.
- **Pushed** 2026-11-26 (`6ce90ce`).
- **Next:** the user check, then M9 expressions; later the skill builder (the smart model writes a skill from a description, approved on the Apps tab as usual).

## 2026-11-26 — Wake word done (user check passed)

- **Built:** "Hey CARL" end to end (`docs/plans/2026-11-25-wake-word.md`).
  - **Robot:** a microWakeWord model on TFLite Micro, listening only while linked and idle; on a detection the eyes open, it sends `wake {score}` and, once the server says `listening`, streams a pre-roll from 300 ms before the detection, then live audio. One mic reader task feeds the wake engine, the pre-roll or the link. Arenas in internal RAM. `wake on|off` and `wake threshold` over serial; the server's `wake_config` overrides them.
  - **Server:** `wake` and `wake_config` in the protocol; a streaming end-of-speech detector (`vad.py`, Silero); a wake starts a question that ends itself (0.8 s of silence, 4 s with no speech is a false wake, 15 s cap); a follow-up window after hands-free replies (5 s, at most 3 in a row); the key always wins; a "Wake word" group on the dashboard and wake, false wake and follow-up lines on the Live tab.
- **Tests:** 1955 server tests pass (26 integration tests deselected).
- **Check by the user: passed 2026-11-26** ("Hey CARL" on the real robot, the follow-up, the key).
- **Watch:** the Phase 0 crash ("Cache error, MMU entry fault" in `MicroInterpreter::Invoke()`) hasn't recurred since the arenas moved to internal RAM. If the monitor ever shows `Last reset: PANIC`, note what was happening.
- **Not pushed yet:** everything since `9aceb97` (the local skills check): the local skills follow-ups, the morning brief and the wake word. Push only when the user asks.
- **Next:** the morning brief check, a TV evening counting false wakes on the Live tab, a write-only Keys section and first-run setup, the servo check, in-page controls, or M9 expressions (a softer follow-up look).

## 2026-11-26 — Morning brief built (user check pending)

- **Built:**
  - **Skills can hand back pages** (`"pages": true` in `skill.json`): the script prints `{"text", "pages": [{"title", "url"}]}`, the runner checks the shape and every address (public http/https only), and the pages join the numbered list web search fills. "Open number 4" opens one through `open_search_result` after the spoken yes. Skill pages come first in the list and keep their numbers even when one is dropped. `open_search_result` is offered with a pages skill even when web search is off.
  - **The `morning-brief` example skill** (`examples/skills/morning-brief`, standard library only): today's weather from Open-Meteo and the three newest world (BBC), AI (TechCrunch) and robotics (IEEE Spectrum) headlines, numbered 1-9 in the same order as its pages. Place, units and feeds in its `config.json`; setup in `server/README.md`.
  - Review fixes: stable slots, skill pages first, gating on `open_search_result`, adds stamped with their question, titles without control or format characters.
- **Plan:** `docs/plans/2026-11-26-morning-brief.md`.
- **Tests:** 1774 server tests pass (25 integration tests deselected; the morning brief's live run passes on this PC: 9 pages, the weather and all three sections).
- **Check by the user (pending):**
  1. Copy `morning-brief` into `carl-skills`, set your place in `config.json`, and tick it on the Apps tab.
  2. "Morning brief": CARL gives the weather and the world, AI and robotics headlines.
  3. "Open number 4": the robot asks "Shall I open the page on …?". Say yes and the article opens.
  4. "Just the AI news": only that section.
  5. "Tell me more about the second AI story": CARL searches the web.
- **Wake word ("Hey CARL"):** Phase 0 still waits on the user training the model (Task 0.1 in `docs/plans/2026-11-25-wake-word.md`).
- **Not pushed yet:** everything since `9aceb97` (the local skills check): the morning brief design, skill pages and the morning brief. Push only when the user asks.
- **Next:** the morning brief check, then wake word training, a write-only Keys section and first-run setup, the servo check, in-page controls, or M9 expressions.

## 2026-11-26 — Local skills done (user check passed)

- **Built:**
  - **Skills:** the user's own Python scripts, one folder each in `SKILLS_DIR` (a Settings-tab setting), with a `skill.json` manifest and `main.py` (`skills_store.py`). Each approved skill is a tool, `skill_<slug>`, with its choices as enums and one optional text field, sent as JSON on stdin (`tools/skill_tools.py`).
  - **Approval on the Apps tab** (`skills_setup.py`, a Skills section): ticking checks the skill, runs `uv sync` for one with packages (into an environment outside its folder), and saves a fingerprint of every file but its `.env`. Any edit switches it off ("changed: re-approve"); the files are checked again before every run.
  - **Running** (`tools/skills.py` `SkillRunner`): a clean environment with none of CARL's keys, CARL's Python for skills without packages and `uv run --offline` for the rest, one at a time, the whole tree killed at the timeout. The output (≤ 1000 characters) goes to Claude as untrusted data, never to the log or the Live tab.
  - **The spoken yes for `needs_yes` skills:** "Shall I run Send note email with: I'm running late?" reads back exactly what will be sent (at most 200 characters, longer is refused).
  - **Examples:** `examples/skills/hello-time` and `examples/skills/send-note-email` (only prints "Would send: …"). "Writing a skill" in `server/README.md`.
  - Review fixes: the fingerprint covers every file and refuses links, environments and bytecode caches live outside the skill folder, skills without packages run without uv, no skill inside another uv project, the strict-tool budget, the read-back refused rather than cut, a "still running" note.
- **Plan:** `docs/plans/2026-11-26-local-skills.md`.
- **Tests:** 1631 server tests pass (24 integration tests deselected; the skill runner's and the examples' integration tests pass on this PC).
- **Check by the user (passed 2026-11-26).** Two prompt fixes came out of it: CARL reworded the text ("I'm running late" became "Marc is running late this morning") and said "Say yes to confirm" before the call, so the rules now keep the user's own words and allow no text before a needs-yes call; and CARL said a "Would send" result had been sent, so it now reports only what the result says. The steps:
  1. Set `SKILLS_DIR` to a folder (outside any Python project and OneDrive) and copy both examples into it. On the Apps tab both appear, unticked. Tick them.
  2. "Run hello time, the long format": CARL says the time from the script.
  3. "Email the team that I'm running late": the robot asks "Shall I run Send note email with: I'm running late?". Say "yes": CARL reports "Would send: I'm running late". Repeat and say "no": nothing runs, and the Live tab shows `cancelled`.
  4. Edit hello-time's `main.py`: the skill shows "changed: re-approve", and asking for it gets "isn't available". Tick it again and it works.
  5. Turn `COMPUTER_CONTROL` off: CARL says skills aren't set up.
- **Wake word ("Hey CARL"):** Phase 0's test firmware is built (`docs/plans/2026-11-25-wake-word.md`); it waits on the user training the model in Colab (Task 0.1). Phase 1 only after the Phase 0 numbers are agreed.
- **Not pushed yet:** everything since the web search and About you check (`2382d8f`): M7 apps and websites, YouTube, media keys and ducking, the wake word Phase 0 firmware, and local skills. Push only when the user asks.
- **Next:** wake word training (the user is training on Colab's CPU), a write-only Keys section and first-run setup, the servo check, in-page controls, or M9 expressions.

## 2026-11-25 — M7 done (YouTube, media keys and ducking)

- **Built:**
  - **YouTube** (`tools/youtube.py`): `play_youtube` (a video, or a channel's newest upload, through the YouTube Data API v3; needs `YOUTUBE_API_KEY`) and `youtube_search` (opens the results page, no key). The key never reaches a log, an error, the dashboard or a tool result (tested with a planted key).
  - **Media keys** (`tools/media.py`): `media_control` presses play/pause, next, previous or stop with `SendInput`. The prompt sends Spotify to `music_control` and videos and other players to `media_control`.
  - **Ducking other apps** (`SessionDucker`, `tools/winaudio.py`): with `MUSIC_DUCK` on, every other app playing sound is lowered to a fifth in the volume mixer while CARL listens and talks, and put back exactly at idle unless the user changed it. A crash is undone at the next start.
  - **Dropped by the user:** the PC volume tool (`pc_volume`).
  - Review fixes: sessions known by their stable identifier, active sessions only, Spotify's session skipped only while its API duck runs, failed restores retried, new sessions ducked after a tool opens something, no exception context on YouTube errors.
- **Plan:** `docs/plans/2026-11-25-m7-youtube-media-volume.md`.
- **Tests:** 1299 server tests pass (19 integration tests deselected; the new read-only mixer test passes on this PC).
- **Check by the user (passed 2026-11-25):**
  1. Add `YOUTUBE_API_KEY` to `server/.env` and restart. "Play lo-fi beats on YouTube": a video opens and plays.
  2. "Play the latest video from <a channel you like>."
  3. "Search YouTube for bread recipes": the results page opens.
  4. "Pause the video", then "resume it". Then "pause the music" while Spotify plays: Spotify pauses, and the video doesn't toggle.
  5. Ask a question while a YouTube video plays: the video dips while CARL listens and talks, then comes back.
- **Next:** local skills (allowlisted scripts by name, spoken yes for powerful ones), a write-only Keys section and first-run setup, the servo check, in-page controls, or M9 expressions.

## 2026-11-25 — M7 apps and websites done

- **Built:**
  - **The Apps tab:** Find apps (Windows' own Start-app list), a filter, ticking apps with 1–3 spoken names each, and bookmarks. Saved in `apps.json` and `bookmarks.json` (`apps_store.py`).
  - **`open_app` and `open_website`** (`tools/launch.py`): names from an enum only, apps started as `explorer.exe shell:AppsFolder\<id>` by full path, bookmarks opened in the default browser. Both need `COMPUTER_CONTROL=on` and go through the guard.
  - **`open_search_result` after a spoken "yes"** (`tools/confirm.py`): a page from the last question's search by its number (CARL sees a numbered list of titles and sites on the user's message), or an exact address from this question's search, never a local one. The turn ends at the tool call and the robot asks "Shall I open the page on <site>?" (the user may cut it off to answer); only a strict, short yes at the very next question, within a minute, opens it.
  - Review fixes: the server asks instead of the model, a strict yes vocabulary, the next question only, refusals counted through the guard, no local pages, UTF-8 app listing, full exe paths.
  - **First user check (failed, fixed):** "open that page" in the question after a search got "I don't have the exact address", and a second try made CARL offer instead of calling the tool. Now the last search's pages are numbered for CARL, and the prompt says to call the tool straight away and leave the asking to the robot.
  - **Second user check (failed, fixed):** after calling the tool, CARL still asked and repeated itself in another API round. The user cut that off to answer, so the robot never asked, and "Yes." found nothing waiting while CARL claimed it was opening the page. Now the turn ends at the tool call and the robot asks straight away. The question arms the action as soon as it starts, so cutting it off to answer works, and it's remembered as heard. Whenever nothing opened, Claude gets a note saying so.
- **Plan:** `docs/plans/2026-11-25-m7-apps-websites.md`.
- **Tests:** 1176 server tests pass (17 integration tests deselected).
- **Check by the user (passed 2026-11-25, after two fixes):**
  1. On the Apps tab, find apps, tick Notepad and your browser, and give the browser the name "browser". "Open notepad" opens it.
  2. Add a bookmark ("weather" → a forecast page). "Open the weather" opens it.
  3. Ask a question that needs a search, then "open that page". After CARL's reply, the robot asks "Shall I open the page on <site>?". Say "yes" and it opens.
  4. Repeat, but say "no, never mind": nothing opens, and the Live tab shows "cancelled".
  5. Repeat, wait more than a minute, then say "yes": nothing opens (expired).
  6. With `COMPUTER_CONTROL` off, "open notepad" gets "that isn't switched on".
- **Next:** YouTube and media keys (the rest of M7; PC volume was later dropped), the servo check, or in-page controls.

## 2026-11-25 — Web search and About you done

- **Built:**
  - **About you:** a card at the top of the Personality tab (name, town, region, ISO country code, a short note; all optional), saved in `personality.json`. It becomes an "About the user" block in the prompt, and the card says what goes to Anthropic and the search provider.
  - **Web search:** Anthropic's `web_search_20250305` server tool, on by default (`WEB_SEARCH`, `WEB_SEARCH_MAX` 1–5, default 2, in a new "Web" group on the Settings tab), using the About-you location. Searches show on the Live tab and in the log as `Action: web_search …`, and are remembered as a system note on the user's message. If the API key doesn't allow search, CARL logs a hint and carries on without it until the restart.
  - Review fixes: no sentence breaks inside cited answers, a narrower "search is off" check, searches reported as soon as their results arrive, and stricter About-you checks.
- **Plan:** `docs/plans/2026-11-25-web-search-about-you.md`.
- **Tests:** 909 server tests pass (17 integration tests deselected, including the new live web search test, not yet run).
- **Check by the user (passed 2026-11-25):**
  1. Fill in About you (name, town, country, a note). Ask "what's my name?" and check that CARL knows.
  2. "What's the weather tomorrow?": CARL searches, answers for your town, and the dashboard shows the search with its sources.
  3. "Who won <a recent match>?" gets a current answer without reading out web addresses.
  4. Set `WEB_SEARCH` off on the dashboard, ask again, and check that CARL says it can't look things up.
  5. Ask "where did you find that?" after a search: CARL knows it searched.
- **Next:** optionally `uv run pytest -m integration tests/integration/test_web_search_live.py` (it needs web search enabled for the organisation in the Anthropic Console), local skills (allowlisted scripts by name, spoken yes for powerful ones), a write-only Keys section and first-run setup, the servo check, then in-page controls or the rest of M7.

## 2026-11-25 — M8 dashboard done

- **Built:**
  - `http://127.0.0.1:8766` (`DASHBOARD_PORT`), served from CARL's own event loop. Its Live tab shows the state, an SVG eye, the transcript with timings, and actions. Its Settings tab edits non-secret settings: the dashboard wins over `.env`, and each one shows its source, when it applies and a reset. Its Personality tab edits the character and the signature lines, with a prompt preview.
  - `events.py` (the event bus), `settings_store.py` (the settings file and live apply), `personality_store.py`, `dashboard.py` and `dashboard_static/`.
  - Safety: Host, Origin and token checks, CSP, `textContent` only, and no secrets in any response (tested).
- **Plan:** `docs/plans/2026-11-25-m8-dashboard.md`.
- **Tests:** 810 server tests pass (16 integration tests deselected).
- **Browser check by the user (passed 2026-11-25):**
  1. Open the page while talking to CARL: the transcript, state and actions update live.
  2. Turn ducking off, then ask a question with music playing: the music doesn't duck.
  3. Change the greeting, restart CARL, and hear the new one.
  4. Make the character grumpier: the next answer sounds different. Then reset it.
- **Next:** web search through the Anthropic API (to be planned), the servo check, then in-page controls or the rest of M7.

## 2026-11-25 — M7 Spotify control built (voice check pending)

- **Built:**
  - Untrusted-text wrapping for tool results (`tools/untrusted.py`), used by `read_notes` and the music tools, with a prompt rule.
  - `ActionGuard` (`tools/actions.py`): `COMPUTER_CONTROL` off by default, 3 actions per question and 8 per minute, one `Action:` log line per attempt.
  - Spotify (`spotipy==2.26.0`): `tools/spotify.py` with device choice and start-and-wait, and the tools `play_music`, `music_control`, `music_volume` and `now_playing`. Login: `python -m desk_buddy.spotify_login` (PKCE).
  - Ducking while CARL listens and talks (`tools/ducking.py`, `MUSIC_DUCK`).
- **Plan:** `docs/plans/2026-11-25-m7-spotify.md`.
- **Tests:** 620 server tests pass (16 integration tests deselected; the live Spotify search passes with the user's login).
- **Voice check by the user (pending):** "Play some Queen"; pause, resume, skip and back; "What's playing?"; "Turn the music down"; ask a question while music plays (it ducks and comes back); with Spotify closed, ask for music (CARL starts it); ask for 4 things in one go (CARL stops at 3).
- **Next:** the voice check, the servo check, then the rest of M7 (media keys, apps, websites; PC volume was later dropped) or M8 (the dashboard).

## 2026-11-25 — CARL's voice (Piper) done (voice check pending)

- **Built:** Piper TTS (`piper-tts==1.8.0`) as the default engine, with CARL's voice `en_GB-northern_english_male-medium`, chosen by the user from an audition of 8 voices. New settings: `TTS_VOICE`, `TTS_SPEED`, `VOICES_DIR`. A missing voice downloads at startup (about 60 MB); `TTS_ENGINE=sapi` is the fallback. Piper's 22050 Hz output is resampled to 16 kHz in numpy (`tts.resample`).
- **Speed (i7-1355U, measured outside the app):** 90–210 ms per typical sentence including resampling (about 20× real time); SAPI took 16–20 ms. So first audio should come roughly 0.1–0.2 s later than with SAPI.
- **Tests:** 478 server tests pass (15 integration tests deselected, including 2 new real-Piper ones, which pass).
- **Voice check by the user (pending):** start CARL and listen to the greeting in the new voice; ask a question and note the first-audio time in the log; try it through the robot too.
- **Next:** the servo check, then M7 (PC computer control). Before M7, mark `read_notes` output as untrusted.

## 2026-11-25 — CARL-42 personality done (voice check pending)

- **Built:**
  - The character is renamed Buddy → **CARL-42** (CARL), with a light *Hitchhiker's* prompt: a dry, cosmic aside about one reply in four, and the 42 rule. Logs read `CARL [happy]: …`. Package and commands keep the `desk_buddy` name.
  - Signature lines (`brain/personality.py`), none remembered, all interruptible: `GREETING` at startup and on robot connect (deduped within 60 s), `FAREWELL` on Ctrl+C (bounded to 5 s, hard cap 6 s, replaces "Bye"), `PONDERING` when no reply audio 4 s after transcription ends (at most every 5 min), `TASK_DONE` after a successful tool call one time in four.
  - New error line: "Sorry, my brain seems to be on the other side of the galaxy right now."
- **Plan:** `docs/plans/2026-11-25-carl-personality.md`.
- **Tests:** 432 server tests pass (13 integration tests deselected).
- **Voice check by the user (pending):** the greeting at startup; dry asides now and then, not every time; an unknowable question (maybe 42); a slow question gets the pondering line; a note sometimes gets "Another mystery of the universe solved."; Ctrl+C says the farewell; a robot linking later is greeted, one linking right after startup isn't.
- **Next:** the Piper voice audition, the servo check, then M7 (PC computer control). Before M7, mark `read_notes` output as untrusted.

## 2026-11-24 — M6 robot joins the link done

- **Built (server):**
  - The PC key (Right Ctrl, in the Buddy window) drives a connected robot's mic, with a 250 ms release delay.
  - Hardening for the LAN: a per-IP bad-token throttle, a cap on half-open connections, a button-down rate limit and a 128-item send queue that closes with `1011` on overflow.
  - The LAN IP and the exact robot `server …` command are logged at startup when `SERVER_HOST=0.0.0.0`.
  - The fake robot streams while Buddy is listening, like the real one.
  - Speech goes to the robot in 100 ms frames (the ESP32's TCP stack couldn't keep up with 20 ms ones).
- **Built (firmware, `0.2.0-m6`):**
  - Settings in NVS over serial (`wifi`, `server`, `token`, `config`, `forget`) and a `net` status command.
  - A Wi-Fi and WebSocket client (`src/net.cpp`) with its own back-off and a timing-based refusal rule (the library hides close codes).
  - A mic task that streams DC-blocked 20 ms frames while the state is `listening`, and a playback task fed from a 1 s PSRAM ring.
  - The eyes follow state and emotion, with new looks (`sad` with tilt; the lead's crescents, `lookaround`, and the animated thinking swirl, surprised burst and `excited` sparkle).
- **Plan:** `docs/plans/2026-11-24-m6-robot-joins.md` (design: `…-m6-robot-joins-design.md`). Protocol: `docs/protocol.md`.
- **Tests:** 51 Unity tests pass on the board; 400 server tests pass (13 integration tests deselected).
- **Voice check by the user, passed:** the robot linked over Wi-Fi; a question through its mic was transcribed correctly; the reply played on its speaker; an interrupt and a reconnect worked. A graceful server stop and a hard kill are both noticed within ~0.5 s (the eyes sleep). Measured from key release: STT 1048 ms for 2.9 s of audio, first token 2577 ms, first audio 2969 ms.
- **To do by the user:** add the Private-only firewall rule for port 8765 (`docs/protocol.md`). Without it, each connect to a stopped server hangs the robot for about 5 s. A DHCP reservation for the PC is recommended.
- **Still waiting on hardware:** the servo check (servos on the 5 V supply), servos following `look`, the antenna LED and the touch pad. Their messages stay reserved.
- **Next:** the servo check, then M7 (PC computer control). Before M7, mark `read_notes` output as untrusted.

## 2026-11-24 — M5 firmware bring-up (servo check pending)

- **Built** (`firmware/`): one ESP32-S3 app with a serial test menu (`help`, `info`, `eyes idle|happy|sleep|blink|test`, `fps`, `tone`, `vol`, `mic`, `rec`/`play`, `servo`).
  - Eyes: parametric two-lid model, blending, idle blinks, 25.7 fps on both GC9A01s.
  - Audio: I2S speaker and INMP441 mic, 16 kHz 16-bit mono, record/playback loopback.
  - Servos: eased, speed-limited moves with no PWM at rest.
- **Plan:** `docs/plans/2026-11-24-m5-firmware-bringup.md` (design: `…-m5-firmware-bringup-design.md`). Pin map: `docs/wiring.md`.
- **Tests:** 28 Unity tests pass on the board; the server's 377 still pass.
- **Hardware checks by the user, passed:** LED and PSRAM (8 MB), both eyes, tone and volume, mic levels, record/playback.
- **Pending:** wire the servos to the 5 V supply (with the 1000 µF cap and a common ground), centre the horns by hand, then run `servo`.
- **Wiring notes:** the amp is on 3.3 V because the board's 5V pin gives no USB power; it moves to the 5 V supply later. Use `pio device monitor -p COM9` so the monitor never grabs a Bluetooth port.
- **Next:** the servo check, then M6 (the robot joins the link: Wi-Fi, WebSocket client, streaming mic and speech, eyes follow state and emotion).

## 2026-11-24 — M4 robot link done

- **Built:**
  - A FastAPI `/robot` WebSocket in the same loop as the voice loop (`server.py`), with token auth (`ROBOT_TOKEN`; blank means off).
  - `link/`: the protocol, `RobotLink` with `RobotMic` and `RobotPlayer`, and `DeviceSwitch`, which hands the mic, speaker and button to the robot while it is connected.
  - The fake robot: `python -m desk_buddy.fake_robot` (a test client and a voice tool).
  - `docs/protocol.md`, the final protocol, including the M6 LAN and firewall steps.
- **Plan:** `docs/plans/2026-11-23-m4-robot-link.md` (design: `…-m4-robot-link-design.md`).
- **Tests:** 377 unit tests pass, including a real loopback server driven by the fake robot. Integration tests are unchanged (13).
- **Voice check by the user:** a question, an interrupt and a disconnect through the fake robot. The follow-up after an interrupt no longer mentions it (the M2 fix, now checked).
- **Not checked by hand:** Right Ctrl after the robot disconnects (covered by tests).
- **Deferred to M6:** auth-failure throttling, a connection cap, button-flood limits, bounded queues.
- **Next:** M5 (firmware bring-up) and then M6 (the robot joins the link). Before M7, mark `read_notes` output as untrusted.

## 2026-11-23 — M3 Obsidian dictation done

- **Built:**
  - `take_note` (daily line or idea file) and `read_notes`, in `tools/notes.py`.
  - The tool registry, in `tools/registry.py`.
  - A streaming tool loop in `ClaudeChat` (up to 3 rounds).
  - `OBSIDIAN_VAULT_PATH`. When it's blank, the tools are off and Buddy says notes aren't set up.
- **Plan:** `docs/plans/2026-11-23-m3-obsidian.md`.
- **Tests:** 256 unit and 13 integration tests pass. The integration tests include a live note round trip on the real API.
- **Voice check by the user:** a daily note, an idea file whose misheard title was cleaned up, and a read-back summary. All worked.
- **Not checked by hand:** that cutting Buddy off and then asking a follow-up no longer makes it say "interrupted" (the M2 fix).
- **Before M7:** mark `read_notes` output as untrusted (see `decisions.md`).
- **Next:** M4, the robot link (WebSocket server, token auth, `docs/protocol.md`, a fake robot client). Decide FastAPI vs plain websockets there.

## 2026-11-23 — M2 personality done

- **Built:**
  - Character prompt.
  - Emotion tags, shown in the log as `Buddy [happy]: …` and stripped from speech.
  - Memory until restart (`HISTORY_TURNS`, default 20).
  - "New topic" / "forget that" clears the memory.
- **Plan:** `docs/plans/2026-11-23-m2-personality.md`.
- **Tests:** 171 unit and 12 integration tests pass. The integration tests include a live Labrador follow-up.
- **Voice check by the user:**
  - The follow-up "Are they good hunters?" worked.
  - "New topic" cleared the memory.
  - Interrupts worked.
  - The replies were short and calm.
- **Fixed after the voice check:** Claude had copied the "(interrupted)" marker into a reply. Interruptions are now noted on the user's next message instead.
- **Not checked by hand:** the M1 quick-tap check and the check with another window focused.
- **Next:** M3, Obsidian dictation (`take_note` and `read_notes` tools).

## 2026-11-23 — M1 voice loop working end to end

First live run: the user asked about owls and Buddy answered out loud. STT 666 ms, first token 1245 ms, first audio 1815 ms (from key release). Startup, reply and the "Bye" on exit are confirmed. Decisions, `CLAUDE.md` and `server/README.md` are updated.

**Still to check by hand before calling M1 closed** (Task 11, Step 1):
- Pressing the key mid-reply stops speech and logs "Interrupted".
- A quick tap logs "Ignored … tap".
- Holding the key in silence for 2 s logs "No speech detected".
- It works while another window has focus.

**Next after that:** M2 (personality).

## Earlier on 2026-11-23 — M1 (voice loop on the PC): code done, manual check blocked

**Done** (all pushed to `main`, up to `95ddefd`):
- M0 repo setup.
- M1 design: `docs/plans/2026-11-23-m1-voice-loop-design.md`.
- M1 plan: `docs/plans/2026-11-23-m1-voice-loop.md`.
- M1 Tasks 1–10: config, push-to-talk, sentence splitter, Claude client with the `LLM_PROVIDER` seam, mic/speaker, SAPI TTS, Whisper STT with VAD, orchestrator, entry point. Every task was code-reviewed, and the fixes are committed.
- Tests:
  - `uv run pytest`: 113 passed.
  - `uv run pytest -m integration`: 10 passed, 1 skipped (live Claude, no key yet).
  - Ruff clean.
- Measured on the i7-1355U laptop:
  - Whisper `base.en` int8 takes ~0.75 s for a 3 s clip, and the transcription was exact.
  - Silence is rejected in <10 ms.
  - The SAPI voice renders correctly at 16 kHz.

**Mic fixed (later on 2026-11-23).** The cause was the Microsoft Store Python, not the driver: its app package has no mic capability. `server/pyproject.toml` now forces uv's own Python. After rebuilding `.venv`, every mic opens and all tests pass. If the mic fails again, check `uv run python -c "import sys; print(sys._base_executable)"` isn't under `WindowsApps`. The notes below are kept for history.

**Was blocked: the PC mic can't be opened.**
- **Symptom:** opening the built-in "Microphone Array (Intel® Smart Sound)" fails in every host API (MME error 1, DirectSound E_FAIL, WASAPI invalid device), every format, including its native one. Output works.
- **Ruled out:**
  - the sample rate or format
  - the Claude Code sandbox (it fails the same with the sandbox off)
  - Windows privacy settings (all Allow)
  - a restricted process token (medium integrity)
  - another app holding the mic
- **Context:** Teams used the mic on 2026-11-21. Python never appears in Windows' mic-usage list.
- **Next step:** reboot (suspected stuck audio driver), then run the probe from `server/`:
  `uv run python scripts/probe_mic.py`
  - If it says OK, continue with Task 11.
  - If it still fails, check Settings → System → Sound → Input → "Test your microphone" and any mic-mute key. Try the fifine USB mic as a second device.
  - Desk Buddy now fails at startup with a clear message naming the device and format.

**Remaining for M1 (Task 11 in the plan):**
1. Create `server/.env` from `.env.example` and set `ANTHROPIC_API_KEY`. The user does this; Claude never edits `.env`.
2. Run `uv run python -m desk_buddy` (from `server/`), hold Right Ctrl, and work through the manual checklist in Task 11.
3. Record the M1 decisions and measured latencies in `docs/decisions.md`, update `CLAUDE.md` (Server stack lines) and `server/README.md`, then commit.

**Decided during M1, not yet in `decisions.md`** (Task 11 writes them up):
- LLM provider seam: `LLM_PROVIDER` with only `anthropic` for now. OpenAI-compatible providers (e.g. Kimi) come after M3.
- New `.env` keys: `LLM_PROVIDER`, `LLM_EFFORT` (default `low`) and `PTT_KEY` (default `right_ctrl`).
- `anthropic` SDK 2.x uses `httpx2`, not `httpx`.
