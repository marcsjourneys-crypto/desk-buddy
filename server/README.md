# Desk Buddy server

The Python brain for Desk Buddy (Windows). Managed with [uv](https://docs.astral.sh/uv/).

- Set up: `uv sync`, then copy `.env.example` to `.env` and fill it in.
- Run: `uv run python -m desk_buddy`, then hold Right Ctrl to talk (change the key with `PTT_KEY`). The character is CARL-42 (CARL): it greets you at startup and says goodbye on Ctrl+C. Its personality and lines are in `src/desk_buddy/brain/personality.py`, and can be edited on the dashboard.
- Dashboard: while CARL runs, open `http://127.0.0.1:8766` (the startup log says `Dashboard: http://127.0.0.1:8766`; change the port with `DASHBOARD_PORT`). It only listens on this PC.
  - **Live:** CARL's state and eye, what you said and what CARL said (with timings), and every action on this PC.
  - **Settings:** non-secret settings. A value set here wins over `.env`, each shows where it comes from and when a change applies (next question, next sentence or after a restart), and Reset goes back to `.env` or the default. Saved in `%LOCALAPPDATA%\desk-buddy\settings.json`. Secrets, hosts and ports stay in `.env`.
  - **Personality:** an About you card (your name, town, region, two-letter country code such as GB, and a short note; all optional), CARL's character paragraph and signature lines, with a reset for each and a read-only preview of the full prompt. Saved in `%LOCALAPPDATA%\desk-buddy\personality.json`. About you goes to Anthropic with every question, and the location to the search provider when CARL searches.
  - **Controls** on the Live tab: hold **Talk** to ask something (like Right Ctrl: through the robot when it's connected, else the PC mic; letting go, leaving the tab or closing it ends the question, and the server ends a hold after 60 s). **Stop** cuts CARL off, ends any listening and cancels a "Shall I…?" still waiting for your yes. **Forget** does that and clears the conversation, like saying "forget that". If CARL was restarted, the page reloads itself when you press one.
  - If the port is busy, CARL runs without the dashboard. If a saved file is broken, it is ignored and the page shows a banner. Delete the file to start afresh.
- Voice: CARL speaks with Piper's `en_GB-northern_english_male-medium` by default. On the first run it is downloaded (about 60 MB) into `%LOCALAPPDATA%\desk-buddy\voices` (`VOICES_DIR`). Change it with `TTS_VOICE` (another Piper voice name, or a path to an `.onnx` file with its `.onnx.json` next to it) and the pace with `TTS_SPEED` (0.5–2.0). `TTS_ENGINE=sapi` uses the built-in Windows voice instead (no download). The startup log shows `Voice: piper <name>` or `Voice: sapi`.
- Notes: set `OBSIDIAN_VAULT_PATH` in `.env` to an existing folder (CARL's own vault) to turn on `take_note` / `read_notes`. Daily notes go in `Daily/`, ideas in `Ideas/` (`OBSIDIAN_DAILY_FOLDER`, `OBSIDIAN_IDEAS_FOLDER`). Leave it blank to turn the tools off.
- Web search: CARL looks up current facts (news, weather, scores, opening hours) with Anthropic's web search tool, using your About-you location for local answers. On by default: `WEB_SEARCH=off` turns it off, `WEB_SEARCH_MAX` (1–5, default 2) sets the searches per question; both are on the dashboard's Settings tab too. Each search is logged as `Action: web_search {"query": …} -> ok (N results)` and shown on the Live tab. Web search may need turning on for your organisation in the Anthropic Console (it's billed per search). If the API says it isn't enabled, CARL logs a hint, answers without it and keeps it off until the next restart.
- Music (Spotify Premium): CARL can play, pause, skip, change the music volume and say what's playing. Set it up once:
  1. At developer.spotify.com, open the Dashboard and create an app (pick "Web API") with the redirect URI `http://127.0.0.1:8888/callback`. Copy its Client ID.
  2. In `.env`: `SPOTIFY_CLIENT_ID=<id>` and `COMPUTER_CONTROL=on`.
  3. Run `uv run python -m desk_buddy.spotify_login` and click Agree in the browser. The login is saved in `%LOCALAPPDATA%\desk-buddy\spotify_token.json` (never print or share it).

  The startup log says `Music tools: on (Spotify, ducking)` or why they're off. At most 3 actions per question and 8 a minute; each is logged as `Action: …`. If Spotify isn't running, CARL opens it. `MUSIC_DUCK=off` stops CARL lowering the music while it listens and talks.
- Apps and websites (needs `COMPUTER_CONTROL=on`): on the dashboard's **Apps** tab, click Find apps (it asks Windows for its Start apps), tick the ones CARL may open and give each one to three spoken names ("browser"); add bookmarks (a name and an `https://` address). Saved in `%LOCALAPPDATA%\desk-buddy\apps.json` and `bookmarks.json`; changes apply at the next question. Then "open notepad" or "open the weather". After a web search, "open that page" makes the robot ask "Shall I open the page on <site>?" once CARL has replied: answer "yes" (or "yeah, go ahead", "okay, open it") within a minute, at your very next question, and it opens in your browser; anything else cancels it. CARL never opens pages on this PC or your local network. Every attempt is logged as `Action: …` and shown on the Live tab.
- YouTube (needs `COMPUTER_CONTROL=on`): "search YouTube for bread recipes" opens the results page, with no key needed. To let CARL play a chosen video ("play lo-fi beats on YouTube", "play the latest video from <channel>"), get a YouTube Data API key once:
  1. At console.cloud.google.com, create a project (or pick one).
  2. Under APIs & Services → Library, enable "YouTube Data API v3".
  3. Under APIs & Services → Credentials, create an API key and restrict it to "YouTube Data API v3".
  4. In `.env`: `YOUTUBE_API_KEY=<key>` (a secret: it's never shown on the dashboard or logged), then restart.

  The free quota is enough for about 100 plays a day. The startup log says `YouTube: on (play and search)`, `YouTube: search only (no YOUTUBE_API_KEY)` or `YouTube: off (COMPUTER_CONTROL is off)`.
- Media keys (needs `COMPUTER_CONTROL=on`): "pause the video", "next", "resume it" press the PC's play/pause, next, previous and stop keys for whatever is playing (Windows sends them to the app that last played media). Spotify is still controlled through its API. Startup log: `Media keys: on`.
- Skills (needs `COMPUTER_CONTROL=on` and [uv](https://docs.astral.sh/uv/) on `PATH`): your own Python scripts, run by voice ("run hello time", "email the team that I'm running late"). Set `SKILLS_DIR` (Settings tab, "Skills" group) to a folder, put one subfolder per skill in it, and tick the ones CARL may run on the **Apps** tab. Try the two in `examples/skills/` first (copy them into your folder). Startup log: `Skills: on (<slugs>)` or why they're off. See [Writing a skill](#writing-a-skill).
- Morning brief (a skill, so the same needs): "morning brief" or "the news" gets today's weather and the three newest world, AI and robotics headlines, numbered 1-9; "just the AI news" or "what's the weather" gets one section. "Open number 4" then opens that article after the robot asks and you say yes (it needs no web search). Set it up once:
  1. Copy `examples/skills/morning-brief` into your `SKILLS_DIR` folder (e.g. `carl-skills`).
  2. In its `config.json`, set your place: either `"name"` (a town, looked up with Open-Meteo's free geocoding) or `"latitude"` and `"longitude"` (numbers; these win, and the name is then only what CARL says). Set `"units"` to `"fahrenheit"` or `"celsius"`. With no place, CARL says to set one and gives only the headlines.
  3. The feeds are BBC News World (`feeds.bbci.co.uk/news/world/rss.xml`), TechCrunch AI (`techcrunch.com/category/artificial-intelligence/feed/`) and IEEE Spectrum robotics (`spectrum.ieee.org/feeds/topic/robotics.rss`). Swap any for another RSS or Atom feed's `https://` address (leave one blank to skip that section). `"per_feed"` is 1-3 headlines each.
  4. Tick it on the **Apps** tab, and tick it again after every edit to `config.json` (any edit switches a skill off).

  Weather comes from Open-Meteo (free, no key). A feed that can't be reached is mentioned and the rest still comes through. No packages are needed.
- Ducking: with `MUSIC_DUCK` on (the default), CARL lowers Spotify through its API (when music is set up) and every other app playing sound (YouTube in the browser, a podcast) in the Windows volume mixer while it listens and talks, then puts each back, unless you changed it meanwhile. It needs no computer control. If CARL crashes mid-turn, it puts the apps back at the next start (`%LOCALAPPDATA%\desk-buddy\ducked_apps.json`). Startup log: `Ducking other apps: on`.
- Robot link: set `ROBOT_TOKEN` in `.env` to turn on the robot WebSocket (`ws://127.0.0.1:8765/robot`; change it with `SERVER_HOST` / `SERVER_PORT`). Generate a token with `uv run python -c "import secrets; print(secrets.token_urlsafe(24))"`. Leave it blank to turn the link off. Protocol: `docs/protocol.md`.
- Real robot (M6): set `SERVER_HOST=0.0.0.0` in `.env` and add the Private-only Windows Firewall rule for the port, once, as administrator (PowerShell and cmd versions in `docs/protocol.md`). At startup CARL logs the PC's LAN address and the exact robot command, e.g. `Robot link: on (ws://192.168.1.20:8765/robot — set the robot with: server 192.168.1.20:8765)`. Type that `server …` line into the robot's serial menu (`firmware/README.md`). While the robot is connected, hold Right Ctrl in the CARL window to talk through the robot.
- Fake robot: with CARL running, start `uv run python -m desk_buddy.fake_robot` in a second terminal. It connects with the same `.env` and acts like the real robot: it streams the PC mic while CARL is listening and plays replies on the PC speaker. Talk by holding Right Ctrl in the CARL window (not the fake robot's).
- Test: `uv run pytest`
- Integration tests (real audio, COM, models, network): `uv run pytest -m integration`
- Lint / format: `uv run ruff check` and `uv run ruff format`

## "Hey CARL"

With the robot connected, say "Hey CARL" and then your question, no key needed. The robot hears the phrase itself, then streams your question; CARL decides when you've finished (about 0.8 s of silence), so you can say it in one breath ("Hey CARL, what's the time?") or pause after the phrase.

- **Follow-up:** after answering a question that started with "Hey CARL", CARL keeps listening for 5 s, so you can ask the next thing without the phrase. If you say nothing it goes back to sleep. At most 5 follow-ups in a row; after an error or a refusal there is none.
- **The key always wins:** holding Right Ctrl during a hands-free question or a follow-up takes over, and it still interrupts a reply.
- **A spoken "yes"** in the follow-up window answers "Shall I open …?" like any other question; the Live tab marks it `(yes in follow-up)`.
- **Settings** (the dashboard's "Wake word" group, or `.env`):
  - `WAKE_WORD` (on/off): off tells the robot to stop listening and ends any hands-free listening at once.
  - `WAKE_THRESHOLD` (0.50–0.99): higher means fewer false wakes but more misses. Blank leaves the robot's own (set over its serial menu); a threshold sent earlier stays until the robot restarts.
  - `FOLLOW_UP_SECONDS` (0–15, 0 turns follow-ups off) and `WAKE_END_SILENCE` (0.4–2.0 s): at the next wake.
- **Live tab:** each wake (with its score), each false wake (nothing followed, or only the phrase), and follow-ups starting and ending.
- **Privacy:** the robot sends no audio until it hears the phrase or you press the key, except in a follow-up window after a hands-free reply (5 s of listening, up to 15 s if you speak, at most 5 in a row). Your words then go to the PC, which transcribes them locally; only the text goes to Anthropic, as with the key.
- No robot connected: the PC mic stays push-to-talk only.

## The Eyes tab

CARL's eye looks live in an expression library on the dashboard's **Eyes** tab (saved in `%LOCALAPPDATA%\desk-buddy\expressions.json`). The page draws the eyes with the robot's own maths, so what you see is what the robot shows.

- **Tune a look:** pick an expression on the left. Change its kind (a shape, or the thinking, surprised or excited animation), colour and sliders; tick **Right eye differs** for a second set (otherwise the right eye mirrors the left, tilt only). **Save** sends it to the robot at once; **Revert** drops your edits; **Reset to default** puts a built-in back. Unsaved edits are kept (marked with a dot) when you switch expressions or tabs.
- **Add an expression:** **Add expression**, a name of 2–20 lowercase letters (like `smug`), and a one-line hint for CARL ("pleased with itself"). With **CARL may use it** ticked, the name becomes an emotion tag CARL can start a reply with, from the next question. The seven built-ins (neutral, happy, sad, surprised, sleepy, thinking, curious) can't be removed or renamed; **Delete** removes your own, unless a state uses it. At most 24 expressions.
- **States:** pick the look for idle, listening, thinking and asleep. The robot keeps a copy of the asleep look and shows it whenever CARL isn't running.
- **Show on robot** (needs the robot connected, with firmware `0.4.0-looks` or newer): your edits show on the robot's eyes as you move the sliders, while CARL is idle. It stops, and the real look comes back, when you switch it off, leave or hide the tab, after 60 s without an edit, or as soon as CARL starts listening ("Hey CARL" or the key always win).
- **Head:** where CARL's head points in each state: idle, thinking, speaking and asleep, each with a turn (−60 to 60°), a tilt (−20 to 20°, positive is chin up) and a speed (20–180°/s). **Save**, **Revert** and **Reset to default** (saves the defaults at once). There's no listening pose: the head holds still while CARL listens (the servos are loud next to the mic), then turns to the thinking pose. The robot keeps a copy of the asleep pose for when CARL isn't running.
- **Move on robot** (needs the robot connected, with firmware `0.5.0-poses` or newer): the head follows the pose you're editing, while CARL is idle. It stops, and the real pose comes back, when you switch it off, leave or hide the tab, after 60 s without an edit, or as soon as CARL starts listening (the head then just holds still).
- **Two tabs:** if the library was saved in another tab since you opened this one, Save is refused and the page reloads the library.
- An older robot firmware keeps its own built-in looks; the new expressions then only show on the page. A firmware older than `0.5.0-poses` gets no poses, and its head stays still.

## Smarter answers

CARL answers on Haiku (fast and cheap). For a hard question it uses a stronger model, Sonnet 5.5 by default:

- **Ask for it:** say "think hard", "think harder", "think carefully", "think deeply", "think it through" or "big brain" anywhere in the question ("Hey CARL, think hard: …").
- **Or let Haiku decide:** for maths, code, puzzles or careful reasoning, Haiku may hand the question over itself.
- **It stays on** for 2 minutes after the hard question, so follow-ups get it too, then CARL goes back to Haiku (follow-ups don't extend it; saying "think hard" again does). "Forget that" ends it too.
- **It's silent:** the reply may take a few seconds longer (the pondering line covers a long wait). The Live tab labels each such reply, e.g. `sonnet-5-5 · asked`, `handed over` or `follow-on`; `unavailable` means the stronger model failed and Haiku answered.
- **Settings** (the dashboard's "Thinking" group, or `.env`): **Use a smarter model for hard questions** (`SMART_THINKING`, on by default; untick it for Haiku only) and **Smart model** (`SMART_MODEL`: blank for Sonnet 5.5, or another Claude model id). A model your API key can't use is switched off until restart, with a hint in the log.
- **Cost:** about 2–5 cents per smart question (Sonnet is about 20× Haiku per token). Most questions stay on Haiku.

## Timers and the pomodoro

CARL keeps one countdown timer and one pomodoro, and both can run at once. They work with computer control off and need no "yes".

- **A timer:** "Hey CARL, set a timer for 15 minutes", "a 10-minute tea timer", "90 seconds". Up to 24 hours. A label is optional (up to 20 plain letters, digits and spaces, like "pasta"). Setting a new one replaces the old one. Ask "how long is left?" or "cancel the timer".
- **A pomodoro:** "start a pomodoro". By default 25 minutes of work, 5-minute breaks, and a 15-minute long break after every 4th round. You can change any of them when you start it ("a pomodoro with 50-minute work and 10-minute breaks"): work 1–120 minutes, breaks 1–60, 2–8 rounds before the long break. It moves on by itself until you stop it. Also "pause", "resume", "skip" (to the next phase), "stop" and "where am I?".
- **When time is up:** a chime, then one line from CARL ("Your 15-minute pasta timer is done.", "Break time: 5 minutes.", "Back to work: round 3 of 4."). Press the key to stop it. If CARL is busy (listening, thinking or talking), the alert waits until he's idle; after 60 s it takes the place of the next hands-free follow-up. It never cuts off a reply or your question.
- **The chest display** (needs the robot with firmware `0.6.0-chest` or newer) counts down, shows both when both run, and flashes when time is up. With no robot, the chime and the line play on the PC.
- **The Live tab** shows each timer action (`timer set 15 min pasta`, `pomodoro start 25/5/15 x4`).
- **Nothing is saved:** restarting CARL clears the timer and the pomodoro.

## Building a skill without code

You don't need to write Python to give CARL a new skill: describe it, and CARL's smart model writes it for you as a **recipe**: a short description of which addresses to look up and what sentence to say, which CARL's own interpreter runs. No code written by the model ever runs.

**What you need:** **computer control** on (Settings), a **skills folder** (`SKILLS_DIR`, Settings, "Skills" group), the **smart model** on (Settings, "Thinking"), an Anthropic API key, and uv on `PATH` (CARL needs it for every skill). If something is missing, the "Build a skill" panel on the Apps tab says what.

**Step by step:**

1. Open the dashboard's **Apps** tab and find **Build a skill**.
2. Say what you want in your own words, e.g. "Tell me the weather in my town in one sentence", and press **Send** (or Enter). The builder may ask one or two short questions first. It can look things up on the web while it works; the panel shows what it's reading.
3. A **card** appears: the skill's name, the words you'll use to ask CARL for it, what it does, the websites it reaches ("Reaches"), **How it works** in plain lines ("Looks up api.open-meteo.com", "Says: Right now in … it's …", "Lists the first 3 items"), and what it can't do ("Can't: send anything, see your files or run programs").
4. If it needs a **key** (some services want a free sign-up), the card says where to get one. Paste the key into the box and press **Save** (a key shorter than 4 characters is refused). The page then only shows "key saved": the key is stored with the skill on this PC and is never shown again, sent to the builder or written to the log.
5. Press **Try it** (change the example inputs first if you like). CARL runs the recipe for real. If it fails, the builder sees why (and, when a field it expected wasn't in the reply, an outline of what the site sent), fixes it and tries again by itself, at most 3 runs a click. You see the result.
6. Not quite right? Tell the builder ("say it in Celsius"), then Try it again.
7. When the result looks right, press **Install**. The skill appears in the skills list, ticked, with a "recipe" badge. Ask CARL for it by one of its names ("Hey CARL, weather").

**Changing it later:** press **Change** next to a recipe skill in the skills list. Its files go back into the builder, you chat as before, Try it, and **Install the new version**. Until then the old version keeps working.

**Start over** throws the draft away. One draft at a time; if CARL restarts, the draft's files stay and the chat starts again from them.

**What a recipe skill can do:** look things up and nothing else. It reads up to 3 web addresses on the sites on its card (and only those), from services that answer in JSON or as RSS/Atom news feeds, one after another (a later one can use what an earlier one found, like a town's coordinates and then its weather), and fills in one sentence for CARL to say, maybe followed by a short list (the first few headlines, say), whose pages you can open by number after a spoken "yes".

**What it can't do:** send, post, buy, book or delete anything, open apps or pages by itself, see your files, or run programs: a recipe isn't a program, so there's nothing in it that could. It can't read ordinary web pages, and it has no "if this, then that" and no sums. If you ask for something that sends ("text my partner when I leave"), the builder explains that it can only look things up. What you say can only land in the part of an address after the site's name, encoded, so it can't send a request anywhere else. A key only ever goes to the one website it's for, over a secure (https) connection, and is blanked out of anything that comes back.

**Costs:** your messages and the pages the builder reads go to Anthropic. A skill usually costs 5 to 25 cents to build (a long chat costs more; each draft stops at a budget of 2 million tokens, about $4 at most); the panel shows a running estimate and how many messages are left (30 per draft). Using the skill afterwards costs nothing extra beyond the normal question.

**Limits:** at most 3 fetches a run (30 seconds in all, 10 seconds and 1 MB each), 2 keys and 5 websites a skill, and CARL reads out at most 1000 characters. For anything more, write a Python skill yourself (below).

**Older built skills:** a skill made by the earlier version of the builder (with `"built": true` and a `main.py`) shows as invalid on the Apps tab. Rebuild it in the Build a skill panel.

**Removing the old sandbox (optional):** the earlier builder left a copy of Python and a Windows app profile on the PC. They're unused now and harmless to leave; to remove them, in PowerShell:

```powershell
Remove-Item -Recurse "$env:LOCALAPPDATA\desk-buddy\sandbox-python"
Remove-Item -Recurse "$env:LOCALAPPDATA\Packages\DeskBuddy.Skills"
```

or in a Command Prompt:

```bat
rmdir /s /q "%LOCALAPPDATA%\desk-buddy\sandbox-python"
rmdir /s /q "%LOCALAPPDATA%\Packages\DeskBuddy.Skills"
```

## Writing a recipe by hand

A recipe skill is a folder in `SKILLS_DIR` with exactly these files, and nothing else (no subfolders, no links):

```
<SKILLS_DIR>/
  weather/              the slug, as for any skill
    skill.json          the manifest, with "recipe": true and "sites"
    recipe.json         the recipe (UTF-8 JSON, at most 32 KB)
    .env                optional: its keys, NAME=value lines
```

`skill.json` is the usual manifest (below), plus `"recipe": true`, `"sites"` (1-5 host names it fetches from, like `api.open-meteo.com`) and, if it needs them, `"keys"` (at most 2 of `{"name": "NEWS_API_KEY", "where": "where to get one", "site": "the one site it goes to"}`). Its `description` is one line of at most 300 characters, with no web address or `<` `>`; it can't have `needs_yes`; it may have `"pages": true`.

```json
{
  "values": {"latitude": 53.48, "longitude": -2.24, "place": "Manchester"},
  "fetch": [
    {"name": "wx", "url": "https://api.open-meteo.com/v1/forecast?latitude={value.latitude}&longitude={value.longitude}&current=temperature_2m,weather_code"},
    {"name": "news", "url": "https://feeds.bbci.co.uk/news/world/rss.xml"}
  ],
  "say": "In {value.place} it's {wx.current.temperature_2m|round} degrees and {wx.current.weather_code|map:sky}.",
  "maps": {"sky": {"0": "clear", "3": "cloudy", "61": "raining", "*": "changeable"}},
  "list": {"from": "news.items", "first": 3, "say": "{item.title}", "join": ". ", "page": "{item.link}"}
}
```

(This one needs `"sites": ["api.open-meteo.com", "feeds.bbci.co.uk"]` and `"pages": true`.)

- **`values`** (optional): up to 20 fixed numbers or short texts, used as `{value.<name>}`.
- **`fetch`**: 1-3 fetches, run in order, each `{"name", "url", "headers"}` (headers optional: at most 10 of `Accept`, `Accept-Language`, `User-Agent`, `Authorization`, `X-Api-Key` and other `X-` names). The address starts with `https://` (or `http://`) and the site written out, which must be in `"sites"`; placeholders go only in the path and query, and CARL encodes what it fills in. Each reply is read as JSON, or as an RSS/Atom feed, which becomes `{"title", "items": [{"title", "link", "date", "summary"}]}` (at most 50 items). Anything else, an ordinary web page included, fails.
- **`say`**: the sentence CARL is given (at most 500 characters). If more than half of its placeholders come out blank, the run fails.
- **`maps`** (optional): up to 10 tables turning a value into words; `"*"` catches anything not listed.
- **`list`** (optional): the first 1-10 items of a list in a reply, each said with its own `say` (`{item.…}`), joined by `join` (default `". "`), after the main sentence. With `"page"` (and `"pages": true`), each item's page can be opened by number afterwards, if it's on one of the card's sites.
- **Placeholders** are `{path}` or `{path|filter|filter:arg}`. A path starts with `input.text` (if the skill has a text input) or `input.<choice>`, `value.<name>`, `now.date` (YYYY-MM-DD), `now.time` (HH:MM) or `now.weekday`, an earlier fetch's name (`wx.current.temperature_2m`, list positions as numbers: `wx.daily.time.0`), or `item` in the list. A path that isn't there is blank; in an address it stops the run.
- **Filters:** `round` or `round:1`..`round:3`, `upper`, `lower`, `first:N` (the first N characters, up to 500), `date:<format>` (from ISO, RFC 822 or epoch seconds, using only `%a %A %b %B %d %m %y %Y %H %I %M %p`, spaces and `, : - / .`, like `date:%A %d %B`), `map:<name>`, and `default:<text>` (for a blank value). There are no others.
- **Keys:** write `{{NEWS_API_KEY}}` in an https fetch's address or a header, to that key's own site only, and put `NEWS_API_KEY=...` in the skill's `.env` (at least 4 characters). CARL fills it in when it fetches and blanks it out of anything that comes back.

Then tick it on the **Apps** tab, like any skill: CARL checks the folder and the recipe (any problem is shown, and it stays off), records its fingerprint, and from then on any edit switches it off until you tick it again. A recipe needs no setup. Or press **Change** on it and let the builder take it from there.

## Writing a skill

A skill is a folder inside `SKILLS_DIR`. CARL runs its `main.py`, hands it the inputs as JSON on stdin, and says what it prints in its own words. Three working examples are in `examples/skills/` at the repo root: `hello-time` (a choice, no packages), `send-note-email` (free text and a spoken "yes"; it only prints what it would send) and `morning-brief` (a choice, network calls with the standard library, and [pages](#returning-pages)).

### The folder

```
<SKILLS_DIR>/
  order-check/          the folder name is the skill's slug: 1-40 of a-z, 0-9 and -
    skill.json          the manifest (required)
    main.py             what runs (required)
    pyproject.toml      optional: the skill's own packages (needs uv.lock after setup)
    .env                optional: the skill's own secrets; CARL never reads it
    ...                 any other files and subfolders the script uses
```

The slug can't be a name Windows keeps for devices (`con`, `prn`, `aux`, `nul`, `com1`-`com9`, `lpt1`-`lpt9`). CARL's tool for it is `skill_<slug>`, with `-` becoming `_`.

### The manifest (`skill.json`)

UTF-8 JSON (a BOM is fine), at most 16 KB. Unknown keys and keys given twice are errors; the Apps tab shows each problem next to the skill, with the field it's in.

```json
{
  "name": "Send note email",
  "spoken_names": ["send note email", "note email"],
  "description": "Emails a short message to the user's team. Use it only when the user asks to email or tell the team something.",
  "inputs": {
    "choices": {
      "priority": {
        "options": ["normal", "urgent"],
        "description": "urgent only if the user says so.",
        "default": "normal"
      }
    },
    "text": {"description": "the message to send", "max_length": 200, "required": true}
  },
  "needs_yes": true,
  "timeout_seconds": 20
}
```

| Key | Rule |
|---|---|
| `name` | Required. 1-40 characters, one line. Shown on the dashboard and said in the question ("Shall I run Send note email with: ...?"). |
| `spoken_names` | Required. 1-3 names, each 1-40 letters, digits, spaces, `-`, `'` and `.` (lowercased). No two skills, apps or bookmarks may share one. |
| `description` | Required. 1-500 characters; new lines and tabs allowed, no other control characters. It goes into CARL's tool description word for word, so say clearly what the skill does and when to use it. |
| `inputs` | Optional object with `choices` and/or `text`. |
| `inputs.choices` | Optional object of up to 4 choices: `{"<name>": {"options": [...], "description": "...", "default": "..."}}`. A name is 1-20 of `a-z` and `_`; `text` is reserved. `options`: 2-10 distinct options, each 1-40 of `a-z`, `0-9`, space, `_` and `-`, with no space at either end. `description`: optional, 1-200 characters, one line. `default`: optional, one of the options; a choice without a default is required. |
| `inputs.text` | Optional: the one free-text input. `description` (required, 1-200 characters, one line), `max_length` (1-500, default 300), `required` (default `false`). |
| `needs_yes` | Optional, default `false`. Use `true` for anything that sends, posts, deletes or spends: the robot reads the request back and it runs only after a spoken "yes". Such a skill takes at most 200 characters of text, on one line (all of it is read back; longer text is refused, never cut). |
| `timeout_seconds` | Optional, 1-120, default 30. Past it the script and everything it started are killed. |
| `pages` | Optional, default `false` (must be `true` or `false`, not `1` or `"true"`). With `true`, the script prints JSON with pages the user can open afterwards: see [Returning pages](#returning-pages). |

### Inputs, output and exit codes

The script gets one JSON object on stdin (UTF-8): every choice (with its default filled in when the user didn't pick one), plus `"text"` when text was given (empty text is left out). Nothing is ever put on the command line.

```json
{"priority": "normal", "text": "I'm running late"}
```

```python
import json
import sys

inputs = json.load(sys.stdin)
print(f"Would send: {inputs['text']}")  # what CARL reads, and sums up
sys.exit(0)
```

- **Exit 0** is success: CARL gets the first 1000 characters of stdout (marked as untrusted data, so it can't steer CARL) and says it in its own words. Print nothing and CARL just gets "Done.". Keep it short: one or two sentences.
- **Any other exit code** is a failure, and CARL is told only "failed (exit N)".
- **stderr** never reaches CARL or the dashboard; on a failure its last 500 characters go to the server log, for you.
- The log and the Live tab show the skill, its choices and the first 60 characters of the text, and "Ran <name>." as the result, never what the script printed. For a skill that needs a yes, the Live tab's `waiting` line shows the request as it is read back.
- One skill runs at a time. A skill that needs a yes runs as soon as you say it, and CARL says its "contemplating" line if it takes more than 4 seconds.

### Returning pages

With `"pages": true` in the manifest, stdout must be exactly one JSON object (at most 64 KB) instead of plain text:

```json
{"text": "World: 1. Calm seas. 2. Robot wins.", "pages": [{"title": "Calm seas", "url": "https://news.example.com/a1"}, {"title": "Robot wins", "url": "https://news.example.com/a2"}]}
```

- `text` is what CARL reads, with the same 1000-character cap and untrusted marking as plain output (empty means "Done.").
- `pages` (it may be empty) holds at most 10 pages, each exactly a `title` and a `url` string; any past the tenth are ignored. A page whose address isn't `http`/`https`, has a user name or password, has a host that isn't plain ASCII letters, digits, dots and hyphens, points at this PC or the local network (`localhost`, `.local`, private or loopback IPs, single-label names), or repeats an earlier one is dropped but keeps its number: CARL's list shows it as "(not available)" and it can't be opened. The log says "dropped N pages", never the address. Titles become one line (control and invisible characters removed) and are cut to 120 characters.
- Anything else (not JSON, a missing or extra key, a wrong type) makes the run `failed (bad output)`; the log gets a short reason, never the output.
- The pages join the numbered list that web search fills, ahead of any search results from the same question: at your next question CARL sees "1. Calm seas (news.example.com)…", and "open number 2" (then, or a few questions later) opens that page after your spoken "yes", exactly like a search result. Page *i* is always number *i*, so number your `text` the same way as `pages`. If a second pages skill runs in the same question, its numbers carry on from the first's, and CARL is told where they start. The list lasts until a later search or pages skill replaces it, you say "forget that", or 10 minutes pass. Opening works with web search off too, but needs computer control.
- The Live tab shows "Ran <name> (N links).", never the text or the addresses.

### Packages and secrets

- **No packages:** leave out `pyproject.toml`. The skill runs with CARL's own Python (`python -s main.py`), standard library only, and needs no setup.
- **Packages:** add a `pyproject.toml` (a `[project]` with `name`, `version`, `requires-python` and `dependencies`). Ticking the skill runs `uv sync --no-config --no-editable` in its folder, into `%LOCALAPPDATA%\desk-buddy\skill-envs\<slug>` (never a `.venv` in the folder), and it must leave a `uv.lock` there. A failed setup shows its last 1000 characters on the Apps tab and the skill stays off. It then runs with `uv run --no-sync --offline`, so nothing is installed or downloaded during a question.
- **Secrets:** keep them in the skill's own `.env` (top level of its folder) or the Windows Credential Manager. CARL never reads, hashes, logs or passes that file, and the script starts with a clean environment that holds none of CARL's keys, so **the script loads its own `.env` itself** (see the comments in `examples/skills/send-note-email/main.py`).
- The environment has the usual Windows variables (`PATH`, `TEMP`, `USERPROFILE`, `APPDATA`, `LOCALAPPDATA` and the like), UTF-8 output, and no user site-packages.

### Approving and editing

- New skills appear on the **Apps** tab, unticked. Tick one to approve it: CARL checks it, sets it up if it has packages, and records a fingerprint of every file in the folder (except the top-level `.env`). CARL can use it from the next question.
- **Any edit switches it off.** A change to any covered file (an edit, a `git pull`, a new data file) shows the skill as "changed: re-approve", and CARL won't run it until you tick it again. The files are checked again just before every run, and again when you say "yes".
- At most 20 skills can be on at once.

### Limits and caveats

- **Where to keep `SKILLS_DIR`:** outside any other Python or uv project (a skill with packages inside another project is refused, because uv would install that project's code), and outside OneDrive folders that keep files online-only (those are reparse points, and links of any kind make a skill invalid).
- **At most 200 files and 5 MB** per skill folder, not counting `.venv`, `__pycache__` and dot-folders.
- **What the fingerprint can't do:** it catches edits and updates, but not a live attacker on this PC who swaps files between the check and the run. A skill that executes data files or downloads code is beyond it.
- **Process trees:** at the timeout the whole process tree is killed, but a process that detached itself from the tree may survive.
- **Output** is read into memory until the script ends or its timeout, so don't print megabytes.
- **Restoring files:** if you put a changed skill's files back exactly, it shows as on again, and CARL offers it again the next time it rebuilds its tools (after any change on the dashboard). To bring it back at once, untick it and tick it again (or approve it again through the API: a skill that's already on needs no setup, and CARL looks at the skills again at the next question).
- **Approving trusts the files as they are when you tick.** Edits made while the setup runs are checked again afterwards, but you aren't shown them: look at the folder before ticking.
