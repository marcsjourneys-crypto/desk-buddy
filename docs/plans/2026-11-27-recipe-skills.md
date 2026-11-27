# Recipe skills: implementation plan

The design is in `2026-11-27-recipe-skills-design.md`, approved by the user on 2026-11-27. This plan replaces the code path in `2026-11-27-skill-builder.md`.

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan task-by-task.

**Goal:** the skill builder writes **recipes** instead of Python. CARL runs a recipe with its own small interpreter, so no model-written code ever runs, and the AppContainer sandbox and the fetch broker's pipe protocol are removed.

**Architecture:**
- A recipe skill is `skill.json` (`"recipe": true`), `recipe.json` and an optional `.env`.
- `skill_fetch.py` holds the fetch rules, moved unchanged out of `skill_broker.py`.
- `recipe.py` checks a recipe and runs it in-process on the tool thread.
- The builder, the dashboard and the runner switch from `built` to `recipe`.
- Then `sandbox.py`, `skill_broker.py` and `skill_check.py` are deleted.

**Tech stack:** the standard library only (`json`, `xml.etree.ElementTree`, `urllib.parse`). Templates use a small scanner of our own, never `str.format` or `string.Template`. No new dependencies.

**Rules for every task:**
- Run inside `server/`.
- Use Edit/Write, never Bash heredocs; they mangle backslashes.
- Never edit `server/.env`.
- Never run integration tests that cost money.
- Before each commit, run `uv run pytest -q` and `uv run ruff check` (plus `uv run ruff format --check`).

---

## Decisions (read before any task)

### Naming

- **The manifest flag** `"recipe": true` replaces `"built": true`, and `Manifest.recipe` replaces `Manifest.built`. `sites`, `keys`, the one-line description rule and the `needs_yes` refusal move over unchanged.
- **A leftover `"built"` key** is refused with: `"built" skills were replaced by recipes; rebuild this skill in the Build a skill panel.`
- **The dashboard badge** reads "recipe", and the view's `built` field becomes `recipe`.

### The folder

A recipe skill's folder holds only:
- `skill.json`;
- `recipe.json` (UTF-8 JSON, at most 32 KB);
- an optional `.env`.

All three must be regular files: no subfolders, no links. This replaces `skill_check.check_files` and lives in `recipe.py` as `check_folder(folder) -> list[str]`.

### The recipe schema

`recipe.py`, `check_recipe(raw, manifest) -> list[str]`. Each problem is one plain sentence starting with its location, e.g. `fetch 2 url: ...`. Unknown keys are refused at every level.

```
{
  "values": {name: str | number},             optional, ≤ 20, names [a-z][a-z0-9_]{0,29}
  "fetch":  [ {"name": str, "url": str, "headers": {name: str}}, ... ]   1–3 items
  "say":    str                                ≤ 500 chars, required
  "maps":   {name: {str: str}}                 optional, ≤ 10 maps, ≤ 100 entries each, values ≤ 100 chars
  "list":   {"from": path, "first": 1–10, "say": str ≤ 200, "join": str ≤ 10 (default ". "),
             "page": str (optional; only when the manifest has "pages": true)}
}
```

**Names:**
- Fetch names match `[a-z][a-z0-9_]{0,29}` and are unique.
- `input`, `value`, `now` and `item` are reserved.

**Each fetch address:**
- `url` is at most 2000 characters, starts with `https://` or `http://`, and then a **literal** host. No `{` may appear before the first `/` after the host, and no user info or port other than 443 or 80 is allowed.
- The host must be one of the manifest's `sites`.
- `check_url` from `tools/urls.py` must pass on the address with every placeholder replaced by `x`.

**Headers:** at most 10, named and checked by the same allowlist as the broker (moved to `skill_fetch`). Values are templates of at most 500 characters.

**Placeholders:**
- `{path|filter|filter:arg}` and `{{KEY}}`.
- A path's first segment is `input`, `value`, `now`, an **earlier** fetch's name, or `item` (only inside `list.say` and `list.page`). Further segments are `[A-Za-z0-9_-]+` or digits, at most 8 segments.
- `input.text` exists only if the manifest has a text input, and `input.<choice>` only for its choices.
- `now.date` (YYYY-MM-DD), `now.time` (HH:MM) and `now.weekday` (Monday) exist.
- `value.<name>` must be defined.
- `list.from` is a plain path with no filters, and must start with a fetch name.

**Filters:**
- `round`, `round:0..3`;
- `upper`, `lower`;
- `first:1..500` (characters);
- `date:<format>`, where the format uses only `%a %A %b %B %d %m %y %Y %H %I %M %p`, plus spaces and `,:-/.`;
- `map:<name>`, which must exist;
- `default:<text ≤ 50>`.

An unknown filter is a problem.

**Keys:**
- `{{NAME}}` must be one of the manifest's `keys`.
- Keys may appear only in a fetch's `url` or `headers`, in a fetch whose host equals that key's `site` and whose scheme is https.
- Keys never appear in `say`, `list` or `values`.

### The interpreter

`recipe.py`, `run_recipe(recipe, manifest, inputs, keys, session, *, clock) -> RecipeResult`.

**The template engine** (no `str.format`, no `string.Template`, no eval). Templates are parsed once into a list of literal and placeholder parts by a small scanner:
- `{{NAME}}` is a key;
- `{…}` is a placeholder;
- a lone `}` or an unclosed `{` is a check-time problem.

Filling is one pass over the parts, so a value is inserted as text and never scanned again. A fetched `"{{API_KEY}}"` stays literal.

**In a fetch address:**
- Every placeholder value is percent-encoded with `urllib.parse.quote(value, safe="")`, so `/ ? # @ % & =`, spaces and newlines are all encoded.
- Keys are encoded the same way.
- The scheme and host are literal, so nothing can move the request elsewhere.
- After filling, the address goes to `FetchSession.fetch`, which checks it all again (the site, the public IP and so on).

**In headers:** a value with a CR, LF or other control character is refused (`failed (bad value)`).

**Values:**
- Strings pass as they are.
- Numbers are shown in plain form: no exponent, `1.0` becomes `1`.
- `True` and `False` become "yes" and "no".
- `None`, an object or an array is **missing**: the placeholder takes its `default:` or is blank.
- `say` and `list` text is reduced to one line by `plain_line`.

**Missing paths:**
- A missing path in a fetch address stops the run: `failed (unexpected reply)`.
- A missing path in `say` or `list` is blank, or takes its `default:`.
- If more than half of `say`'s placeholders are blank, the result is `failed (unexpected reply)`, with the missing paths logged.

**Responses:**
- The body is parsed as JSON if the content type contains `json`, or the first character other than whitespace or a BOM is `{` or `[`.
- Otherwise, if it starts with `<`, it is parsed as a feed.
- Otherwise it is `failed (unexpected reply)`.

**Feeds:**
- A body containing `<!DOCTYPE` or `<!ENTITY` (any case) is refused.
- The rest goes to `xml.etree.ElementTree.fromstring`.
- RSS 2.0 items and Atom entries both become `{"title", "link", "date", "summary"}`. The Atom link is the `href` of `rel="alternate"` or of the first link. A summary is plain text: tags stripped, at most 300 characters.
- The result is `{"title": feed title, "items": [...]}`, at most 50 items.

**`list`:**
- It takes the first `first` items of `from`, which must be a JSON array or a feed's `items`.
- It fills `say` for each, joins them with `join`, and appends the result to the main `say` after a space.
- With `page`, each item's filled `page` (no encoding) plus its `say` as the title become pages, checked later by the existing `tools/skills.check_pages_value`. A recipe's pages are kept only on the card's sites, as built skills' were.

**Limits:**
- the fetches run in order, with one 30 s deadline in total, or the manifest's `timeout_seconds` if that is lower; past it, `failed: timed out`;
- `FetchSession` keeps 10 s per fetch and 1 MB per body;
- the spoken text is cut to `STDOUT_LIMIT` (1000) by the runner as now.

**The result:**

```python
@dataclass(frozen=True)
class RecipeResult:
    ok: bool
    text: str = ""
    pages: list[dict] | None = None
    reason: str = ""      # failed (...) wording for Claude
    detail: str = ""      # for the log and the builder only (missing paths, host+status)
    outline: str = ""     # for the builder only: a trimmed outline of the reply that lacked a path
```

**The outline:**
- `outline(value, depth=3, max_chars=1500)` shows dict keys, the first element of each list with `[…N items]`, and scalars cut to 40 characters.
- It goes only to the builder, wrapped as untrusted. It never reaches Claude or the log, because a reply may echo a key.

### The fetch module

`skill_fetch.py` holds everything from `skill_broker.py` that isn't the pipe or sandbox side, unchanged:
- `FetchRefused`, `FetchFailed`, `is_public_ip`, `Target`, `check_target`, `resolve`;
- the pinned connections, `Fetched`, `Fetcher`, `decode_body`;
- `_KeyRules`, `key_forms`, the header checks;
- `FetchSession` with its counters and scrubbing.

`FetchSession.handle(message)` is replaced by a direct `fetch(url, headers) -> Fetched`, which raises `FetchRefused` or `FetchFailed` with the same messages. The key-filling helpers stay, but the interpreter fills keys itself, so `FetchSession`'s placeholder pass is removed. The session still:
- scrubs keys;
- checks that a request carrying a key's value goes only to that key's site, over https. This is defence in depth, so keep `_KeyRules`.

The log line `Skills: <slug> fetched <host> -> <status>` stays.

### Runner, tools, dashboard

**The runner** (`tools/skills.py`):
- `_run_recipe` replaces `_run_built`.
- It takes the snapshot, checks the fingerprint against the approval (or the draft's for Try, through the existing hook), then `check_folder`, then `check_recipe`. Any problem gives `failed: not allowed`.
- It reads the keys from `.env` as now, and runs `run_recipe` with a `FetchSession`.
- It shapes the result like other skills: untrusted text, and pages through `_pages_result`'s checks.
- The sandbox members are removed: `sandbox()`, `built_status*`, `_live_sandboxed`, `_kill_sandboxed`, `SANDBOX_UNAVAILABLE`.
- `stop()` keeps killing a running subprocess skill. A recipe run is simply abandoned, because it's bounded by its deadline.

**Elsewhere:**
- `tools/skill_tools.py`: remove `_sandbox_off` and the gating.
- `skills_setup.py`: approving a recipe skill runs `check_folder` and `check_recipe`, never `uv sync`.
- `__main__.py`: remove `_check_sandbox` and its task.
- The dashboard view sends `recipe` and `sites`, and the page shows a "recipe" badge and the **Change** button for recipe skills.

---

## Tasks

### Task 1: The fetch module

- **Create** `src/desk_buddy/skill_fetch.py` by moving the fetch code listed above out of `skill_broker.py`. Make `skill_broker.py` import those names from `skill_fetch` for now, so nothing else breaks.
- **Add** `FetchSession.fetch(url, headers=None) -> Fetched` and keep `handle` as a thin wrapper until Task 6.
- **Tests:** move the fetch, target, IP, redirect, header, charset, key-site and scrub tests from `tests/test_skill_broker.py` into `tests/test_skill_fetch.py`, pointed at the new module. They must pass unchanged in substance. Add tests for `FetchSession.fetch`: a refusal raises `FetchRefused`; a key value in a request to another site is refused; a key goes over http only with a refusal.
- **Commit:** `Move the fetch rules into skill_fetch`

### Task 2: The recipe check

- **Create** `src/desk_buddy/recipe.py` with:
  - the template scanner: `parse_template(text) -> list[Part]`, raising `RecipeError` on `{` without `}`, a stray `}`, an empty `{}`, or a bad path or filter syntax;
  - `check_recipe(raw, manifest) -> list[str]`, implementing every rule in "The recipe schema";
  - `check_folder(folder) -> list[str]`.
- **Tests,** in `tests/test_recipe_check.py`, with one test per rule:
  - unknown keys at each level;
  - 0 or 4 fetches;
  - a duplicate or reserved fetch name;
  - a host not in `sites`;
  - a placeholder in the host, scheme or port;
  - a port of 8080;
  - user info;
  - a path naming a later fetch;
  - `input.text` without a text input;
  - an unknown choice;
  - an unknown `value`, map or filter;
  - a bad `date` format (`%c`, `%n`);
  - a `round:7`;
  - a key in `say`, in an http fetch, or in a fetch to another site;
  - `list.page` without `"pages": true`;
  - `list.from` with a filter;
  - the size limits;
  - a valid weather-and-headlines recipe passes;
  - `check_folder` refuses `main.py`, a subfolder, a link (skip it when links can't be made), and a `recipe.json` over 32 KB.
- **Commit:** `Check recipes`

### Task 3: The interpreter

- **Add** `run_recipe`, `RecipeResult`, `outline`, the JSON/feed parsing and the filters to `recipe.py`, as in "The interpreter". `session` is anything with `fetch(url, headers) -> Fetched`, and the tests use a fake. `clock` gives local `now`.
- **Tests,** in `tests/test_recipe_run.py`:
  - **Paths and values:** paths through dicts, list indexes, missing keys, `None`, numbers (`21.0` becomes `21`, `1e-7` gets no exponent), booleans.
  - **Each filter,** including:
    - `round` on a numeric string;
    - `round` on text, which is blank or takes its `default`;
    - `date` on ISO 8601, RFC 822 (feeds) and epoch seconds;
    - `map` with `*`, and a missing entry with no `*`, which is blank;
    - `first`.
  - **Chained fetches:** the second address uses values from the first.
  - **Injection:**
    - text input `a/b?c#d@e%2Fx\n..` reaches the fake as one encoded segment, and the host is unchanged;
    - a fetched value `{{API_KEY}}` or `{input.text}` comes out literal;
    - a header value with a newline fails.
  - **Feeds:**
    - JSON, RSS and Atom detection;
    - a feed with a DOCTYPE, which is `failed (unexpected reply)`, with the DOCTYPE noted in the detail;
    - a body that is neither JSON nor a feed.
  - **`list`:** with `first`, `join` and pages.
  - **Failures:**
    - more than half of `say` blank gives `failed (unexpected reply)` with `outline` set;
    - a missing path in a fetch address fails;
    - the deadline, with a fake clock or a fake whose fetch sleeps past a short deadline;
    - `FetchRefused` or `FetchFailed` gives `failed (couldn't reach <site>)`;
    - `outline` is trimmed to its limits.
- **Commit:** `Run recipes`

### Task 4: Recipe skills in the store, the runner, the tools and the dashboard

- **`skills_store.py`:** rename `built` to `recipe` everywhere (constants and messages say "recipe skill"), refusing a leftover `"built"` with the message above. The fingerprint covers `recipe.json` like any file.
- **`tools/skills.py`:** `_run_recipe` as in "Runner, tools, dashboard", with the sandbox members removed. Map the `RecipeResult` reasons to the existing result shapes, and log `detail` at WARNING. Never put `outline` in the log.
- **`tools/skill_tools.py`:** remove `_sandbox_off` and the gating. Change the comments from built to recipe.
- **`skills_setup.py`:** approving a recipe skill checks `check_folder` and `check_recipe`, with the error worded as today. The view gains `recipe` and `sites`, and loses `built`.
- **`__main__.py`:** remove `_check_sandbox`.
- **`dashboard_static/app.js` and `style.css`:** the badge reads "recipe" (class `recipe`), and the **Change** button appears for `skill.recipe`.
- **Tests:**
  - update `test_skills_store.py`, `test_skill_tools.py`, `test_dashboard_skills.py` and `test_dashboard_page.py` from built to recipe;
  - replace `test_skill_runner_built.py` with `test_skill_runner_recipe.py`:
    - a run with a fake fetcher (through the runner's existing `fetcher_for_tests` hook, now passed to `FetchSession`);
    - keys read from `.env` and scrubbed from the result;
    - a changed file refused;
    - pages kept only on card sites;
    - `failed: not allowed` for a bad recipe.
- **Commit:** `Run recipe skills in place of built ones`

### Task 5: The builder writes recipes

- **`skill_builder.py`:**
  - `save_draft`'s schema becomes `{slug, manifest, recipe, example_inputs}`.
  - Saving forces `"recipe": true`, runs `check_manifest`, then `check_recipe`, writes `skill.json` and `recipe.json` atomically (keeping `.env`), and removes any `main.py` or `config.json` left in a draft.
  - Try runs through the runner's recipe path. On a failure, the model gets `(Try it result: <reason>; <detail>)`, plus `outline` when set, all wrapped as untrusted. There is no stderr any more.
  - Availability drops the sandbox and uv conditions, so the panel no longer says "the sandbox…".
  - The card adds `summary`: a list of plain lines built from the recipe: `"Looks up <host>"` for each fetch, in order, then `"Says: <say with each {…} shown as …>"`, and `"Lists the first N items"` when there's a list.
  - `_is_built_folder` becomes `_is_recipe_folder`.
- **`brain/builder_prompt.py`:**
  - Rewrite it for recipes: what a recipe can do (look things up from JSON APIs and RSS/Atom feeds, up to 3 fetches, filters, maps, a list), and that it can't do conditions or loops.
  - Steer the model to free, key-less APIs first (Open-Meteo, its geocoding API, public RSS feeds), and to read an API's docs with web fetch before writing the address.
  - Keys go in as `{{NAME}}`, and fixed numbers such as coordinates go in `values`.
  - Give one worked example, checked by the tests: a weather recipe with `values` for the place, Open-Meteo `current=` fields, and a `map` for weather codes.
  - Keep the rest as it is: two questions at most, no jargon, data never taken as instructions, and anything that sends or posts is out of reach.
  - Take every limit from `recipe.py` constants, as the prompt does now.
- **`dashboard_static/app.js`:** show `card.summary` on the card as text lines, with `textContent` only.
- **Tests:**
  - update `test_skill_builder.py` and `test_dashboard_builder.py`:
    - a save with a bad recipe returns the problems to the model;
    - a Try with a missing path sends the outline;
    - the summary;
    - availability without the sandbox;
    - Install and Change with recipe folders;
    - an old draft with a `main.py` is cleaned on save;
  - the prompt's example passes `check_manifest` and `check_recipe`;
  - update `tests/integration/test_skill_builder_live.py` for recipes, but don't run it.
- **Commit:** `Have the skill builder write recipes`

### Task 6: Remove the sandbox

- **Delete:**
  - `src/desk_buddy/sandbox.py`, `skill_broker.py` (everything left in it after Task 1) and `skill_check.py`;
  - `tests/test_sandbox.py`, `tests/test_skill_broker.py`, `tests/test_skill_check.py`;
  - `tests/integration/test_sandbox_live.py`, `test_skill_broker_live.py`, `test_skill_runner_built_live.py`.
- **Remove** every import and reference that's left. Check with `grep -rnE "sandbox|skill_broker|skill_check|built" src tests`; any hit left must be unrelated.
- **Leave** `%LOCALAPPDATA%\desk-buddy\sandbox-python` and the `DeskBuddy.Skills` profile on the user's PC. Tell the user how to remove them (PowerShell: `Remove-Item -Recurse "$env:LOCALAPPDATA\desk-buddy\sandbox-python"`; the profile goes with `DeleteAppContainerProfile`, or harmlessly stays). Don't do it for them without asking.
- **Commit:** `Remove the AppContainer sandbox and the code path`

### Task 7: Docs

- **`CLAUDE.md`:**
  - rewrite the Built skills section as Recipe skills;
  - update the repo layout (drop `sandbox.py`, `skill_broker.py` and `skill_check.py`; add `skill_fetch.py` and `recipe.py`), the dashboard bullet, the safety rule (recipes are data run by CARL's interpreter; what stays readable and the pending decision go) and the roadmap line;
  - keep `docs/spikes/` in the layout as history.
- **`docs/decisions.md`:** an entry on why we moved from code to recipes.
- **`server/README.md`:**
  - "Building a skill without code" now covers recipes;
  - a short "Writing a recipe by hand", with the format, the filters and an example.
- **`docs/status.md`:** the skill builder check becomes the recipe check, and the registry "To decide" line is removed.
- **Memory:** update `m1-resume-point.md`.
- **Commit:** `Document recipe skills`

## User check

1. On the Apps tab, in **Build a skill**, ask for "the temperature where I am".
   - The card lists the sites, the plain-words summary and what to say.
   - **Try it** gives a sensible sentence.
2. **Install** it, then ask CARL by voice. It answers with the temperature.
3. Build "the top 3 BBC world headlines", with pages.
   - CARL reads 3 headlines.
   - "Open number 2" asks for a yes, then opens it.
4. **Change** the weather skill ("say it in Celsius"), Try, then Install. The new version answers.
