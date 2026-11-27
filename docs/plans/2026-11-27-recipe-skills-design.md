# Recipe skills: design

Approved by the user on 2026-11-27. This replaces the code-writing skill builder (`2026-11-27-skill-builder.md`).

## Why

The skill builder had the smart model write Python, so every built skill was code nobody had read. Making that safe needed a Windows AppContainer sandbox, a fetch broker over pipes, job limits and a long list of review fixes. All of it is complex Windows code that has to be maintained, and it would ship to everyone the user shares CARL with.

A recipe is data, not code. CARL's own small interpreter runs it, so no model-written code ever runs and no sandbox is needed. This is the same idea as Zapier, IFTTT and Apple Shortcuts.

## Decisions

- **The sandboxed code path is removed, not kept behind a setting.** That means `sandbox.py`, the pipe and sandbox side of `skill_broker.py`, the code check in `skill_check.py`, the runner's built path, and their live tests. The pending registry deny-entry decision goes with them. The spike stays in `docs/spikes/` as history. A skill with `"built": true` shows as invalid ("rebuild it as a recipe").
- **Recipes read JSON APIs and RSS/Atom feeds.** They don't read HTML pages.
- **Logic is limited to chained fetches and fixed filters.** There are no conditions and no loops beyond "the first N items".
- **Hand-written Python skills are unchanged.** People may also write a `recipe.json` by hand.

## The recipe

A recipe skill's folder holds:
- `skill.json`: the manifest as today (name, spoken names, description, inputs, `sites`, `keys`, `pages`), with `"recipe": true` in place of `"built": true`;
- `recipe.json`;
- an optional `.env` for keys.

There is no `main.py`.

```json
{
  "fetch": [
    {"name": "geo", "url": "https://geocoding-api.open-meteo.com/v1/search?name={input.text|url}&count=1"},
    {"name": "wx",  "url": "https://api.open-meteo.com/v1/forecast?latitude={geo.results.0.latitude}&longitude={geo.results.0.longitude}&current=temperature_2m,weather_code"}
  ],
  "say": "It's {wx.current.temperature_2m|round} degrees and {wx.current.weather_code|map:sky} in {geo.results.0.name}.",
  "maps": {"sky": {"0": "clear", "61": "light rain", "*": "changeable"}},
  "list": {"from": "news.items", "first": 3, "say": "{title}", "page": "{link}"}
}
```

- **Fetches:** at most 3, run in order. Each response is read as JSON or as an RSS/Atom feed, and CARL detects which. A later fetch may use values from an earlier one.
- **Placeholders:** `{a.b.0.c}` is a dotted path into an input (`input.<name>`), an earlier fetch, a declared key (`{{NAME}}`, in a fetch only), or the current list item. Paths only: no expressions and no `eval`. Each template is filled in one pass, so a fetched value containing `{…}` is never expanded.
- **Filters**, from a fixed list: `round`, `round:N`, `upper`, `lower`, `first:N`, `date:<format>`, `map:<table>` (with a `*` fallback), `url` and `default:<text>`.
- **`list`:** speaks the first N items of an array or feed. With `page`, their links become pages, openable by number as the morning brief's are.
- **Limits:**
  - the whole run has 30 s;
  - the spoken result is at most 1000 characters, treated as untrusted;
  - `say` is at most 500 characters;
  - maps hold at most 100 entries.

## Safety

The interpreter runs in-process on the tool thread, as other skills do. It never runs a subprocess.

The fetch checks move out of the broker, unchanged, into a plain fetch module:
- GET only;
- the card's sites only;
- standard ports only;
- every resolved address must be public, and the connection is pinned to the checked one (the host name is kept for TLS and Host);
- at most 3 redirects, each one checked again;
- 10 s per fetch, read up to 1 MB, an allowlist of character sets;
- an allowlist of headers.

In a recipe's address:
- the scheme, host and port are literal, and the host is one of the card's sites;
- a filled-in value can only land in the path or the query, URL-encoded;
- keys are filled in only in a request to their own site, only over https;
- keys are scrubbed from every reply, result and log line.

Feeds with a `DOCTYPE` are refused.

## The builder

- **The chat, the panel and the model stay the same.** It still uses web search and web fetch, mostly to find a free API and read its docs. `save_draft` takes `{slug, manifest, recipe, example_inputs}`.
- **The recipe check, on every save:**
  - a strict schema, with unknown keys refused;
  - every fetch host is one of the card's sites;
  - every placeholder names something known;
  - every filter and map exists;
  - keys appear only in fetches.

  Errors come back to the model in plain words.
- **Try it** runs the real interpreter. On a missing path, the model gets a trimmed outline of the response (keys and a few sample values, wrapped as untrusted) so it can fix the path. At most 3 runs a click.
- **The card** gives a plain-words summary built from the recipe: which site each fetch reaches and the `say` template. The key box, Install, Change and the cost line stay as they are.
- **Available when** the smart model is on, there's an API key, `SKILLS_DIR` is set and computer control is on. The builder no longer needs uv or a sandbox self-test.

## Errors

| Problem | Claude is told | The log gets |
|---|---|---|
| A fetch is refused or fails | `failed (couldn't reach <site>)` | the host and status, never the address |
| A path is missing | `failed (unexpected reply)` | the missing path |
| A filter can't apply to a value | the field is blank, or uses its `default:` | — |
| A bad recipe file | — (the skill shows as invalid on the Apps tab) | — |
| Out of time | `failed: timed out` | — |

## Testing

Unit tests use a fake fetcher, with no network.

- **Interpreter:**
  - the path cases;
  - every filter;
  - maps and the `*` fallback;
  - `list` with pages;
  - JSON, RSS and Atom detection;
  - a `DOCTYPE` is refused;
  - the caps.
- **Injection:**
  - a spoken input containing `/ ? # @ .. %2F` or a newline stays encoded and can't change the host;
  - a key can't reach another site or go over http;
  - a fetched value containing `{…}` is never expanded.
- **Recipe check:** every rule.
- **Builder:** the existing tests, moved over to recipes, plus the card summary.
- **Fetch module:** the broker's fetch tests move over.
- **Live test:** one optional end-to-end test, a cent or two, run only with the user's yes.
