"""The skill builder: a chat on the dashboard in which the smart model writes a recipe
skill (data that CARL's own interpreter runs, never code).

- One draft at a time, in `<app data>\\skill-drafts\\<slug>`: skill.json, recipe.json
  and, once the user saves a key, .env. The chat lives in memory (gone after a restart;
  the draft's files stay and the chat starts again from them).
- The model gets one client tool, `save_draft`, plus Anthropic's web search and web fetch
  (server tools). Every save is checked here (check_manifest with "recipe" forced true,
  check_recipe on the very bytes written, the slug and the spoken names against
  SKILLS_DIR, apps and bookmarks) and written atomically, keeping the draft's .env (and
  removing a main.py or config.json an older draft left).
- "Try it" runs the draft through the SkillRunner's recipe-only entry (run_draft: nothing
  but a recipe ever runs there). A failure goes back to the model as untrusted data: the
  reason, where it stopped and, when a path was missing, an outline of the reply; if it
  saves a fix, it's tried again (at most MAX_TRY_RUNS runs a click). A success sets
  "tried"; every save clears it.
- Install needs "tried" with the files unchanged since, copies the draft (with .env) into
  SKILLS_DIR (replacing only a recipe skill of the same slug) and approves it through
  skills_setup.approve.
- Keys: the user types them into the card; they go only into the draft's .env. Never into
  a message to the model, the log, a progress line or state(): the card says only
  whether a key is saved.

Every public method blocks (API calls, recipe runs, file copies): the dashboard calls
them on a worker thread. One operation at a time; a second one gets "busy".
"""

from __future__ import annotations

import html
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anthropic

from desk_buddy.brain.builder_prompt import SAVE_DRAFT, system_prompt
from desk_buddy.brain.memory import merge_consecutive
from desk_buddy.config import Settings
from desk_buddy.llm import smart_blocked
from desk_buddy.personality_store import LINE_BREAKERS
from desk_buddy.recipe import (
    MAX_RECIPE_BYTES,
    RECIPE_FILE,
    Literal,
    RecipeError,
    check_folder,
    check_recipe,
    load_recipe,
    parse_template,
)
from desk_buddy.skill_fetch import MIN_SCRUBBED_KEY
from desk_buddy.skills_setup import NO_FOLDER, NO_UV, Outcome
from desk_buddy.skills_setup import approve as approve_skill
from desk_buddy.skills_store import (
    ENTRY,
    MANIFEST,
    MAX_MANIFEST_BYTES,
    SECRETS_FILE,
    TEXT_KEY,
    Manifest,
    Skill,
    SkillsStore,
    check_manifest,
    check_slug,
    find_clashes,
    inspect_skill,
    is_link,
)
from desk_buddy.tools.skills import REFUSED_BUSY, parse_env, read_keys
from desk_buddy.tools.untrusted import wrap
from desk_buddy.tools.urls import plain_line

log = logging.getLogger(__name__)

DRAFTS_DIR = "skill-drafts"
MAX_USER_TURNS = 30  # messages to the model per draft (the user's, and failed Try runs)
MAX_ROUNDS = 6  # API calls per message (save_draft rounds and paused turns)
MAX_EXTRA_RESUMES = 2  # a turn paused at the round cap may still resume this often
MAX_TOKENS = 32000
EFFORT = "medium"
WEB_MAX_USES = 5  # per request, each of web search and web fetch
WEB_FETCH_MAX_CONTENT_TOKENS = 15000  # of each fetched page the model reads
TOKEN_BUDGET = 2_000_000  # input + output tokens (cache reads and writes too) per draft
# Rough prices for the cost estimate on the panel (Sonnet 5.5, USD per token).
PRICE_INPUT, PRICE_OUTPUT = 2e-6, 10e-6
PRICE_CACHE_READ, PRICE_CACHE_WRITE = 0.2e-6, 2.5e-6  # 10 % and 125 % of input
PRICE_SEARCH = 0.01  # each web search
API_TIMEOUT_S = 120.0
API_RETRIES = 1
MAX_TRY_RUNS = 3  # runs per Try it click (the first, and two after fixes)
MAX_MESSAGE = 2000  # characters of a user message
MAX_KEY_VALUE = 200
TRY_DETAIL = 1000  # characters of where a failed run stopped that the model gets
TRY_TEXT = 1000  # characters of a run's result shown and sent to the model
TRY_REPORT = 4000  # characters of a failed run's whole report (detail and outline)
MAX_SUMMARY_SAY = 300  # characters of the card's "Says:" line
MAX_PROBLEMS = 20  # lines of problems save_draft returns
MAX_CHAT_PROBLEM = 300  # characters of the problems shown in the chat
MAX_EXAMPLE_INPUTS_BYTES = 4096

WEB_SEARCH = "web_search"
WEB_FETCH = "web_fetch"
# The versions with dynamic filtering, for the smart model (Sonnet 5.5 and the like).
WEB_TOOLS = {WEB_SEARCH: "web_search_20260209", WEB_FETCH: "web_fetch_20260209"}
WEB_OFF_HINT = (
    "Builder: %s is not enabled for this account or not supported by this model (it can "
    "be turned on in the Anthropic Console); building without it until restart"
)
_NOT_ENABLED = ("not enabled", "not available", "disabled")

DRAFT_FILES = (MANIFEST, RECIPE_FILE, SECRETS_FILE)
# What an older draft (Python, before recipes) may have left; a save removes them.
LEFTOVER_FILES = (ENTRY, "config.json")
DRAFT_FIELDS = frozenset({"slug", "manifest", "recipe", "example_inputs"})
SAVED = "saved"
BUSY = Outcome(409, {"error": "The builder is busy; try again when it's done."})
NO_DRAFT = Outcome(404, {"error": "There's no draft yet: describe a skill first."})
TOO_LONG = "The builder took too long; try again."
CANT_HELP = "Sorry, I can't help with that request."
OVER_BUDGET = "This draft has used its budget. Start over, or install it."
STOPPING = "CARL is shutting down."
UNSAVEABLE = "it has characters that can't be saved (like a lone surrogate); write plain text."

SAVE_DRAFT_TOOL: dict[str, Any] = {
    "name": SAVE_DRAFT,
    "description": (
        "Save the recipe skill's files as the current draft, replacing the previous "
        "version. The server checks them and answers 'saved' or the problems to fix."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "slug": {
                "type": "string",
                "description": "The folder name: 1-40 lowercase letters, digits and -.",
            },
            "manifest": {"type": "object", "description": "skill.json"},
            "recipe": {"type": "object", "description": "recipe.json"},
            "example_inputs": {
                "type": "object",
                "description": "A value for each choice (and text, if any) for Try it.",
            },
        },
        "required": ["slug", "manifest", "recipe", "example_inputs"],
    },
    # Large inputs (the recipe) stream as they're written; every input is checked here.
    "eager_input_streaming": True,
}

ClientFactory = Callable[[Settings], Any]
Progress = Callable[[str], None]
HOST_TEXT = re.compile(r"[A-Za-z0-9.-]{1,253}")
_WRAPPED_RESULT = re.compile(r'<untrusted source="[^"]*">\n(.*)\n</untrusted>', re.DOTALL)


def default_client(settings: Settings) -> Any:
    return anthropic.Anthropic(
        api_key=settings.anthropic_api_key, timeout=API_TIMEOUT_S, max_retries=API_RETRIES
    )


@dataclass
class _Turn:
    """What one conversation run did: the model's text and whether it saved a draft."""

    text: list[str]
    saved: bool = False


class BuilderError(Exception):
    """The model couldn't be reached or answered with an error; the message is for the
    page (never any key)."""

    def __init__(self, message: str, status: int = 502) -> None:
        super().__init__(message)
        self.status = status
        self.saved = False  # whether the message saved a draft before it failed


class _Refused(BuilderError):
    """The model declined (stop_reason "refusal")."""

    def __init__(self) -> None:
        super().__init__(CANT_HELP, 200)


class SkillBuilder:
    """One draft and its chat (see the module docstring). Thread-safe; blocking."""

    def __init__(
        self,
        settings_provider: Callable[[], Settings],
        store: SkillsStore,
        runner: Any,
        client_factory: ClientFactory = default_client,
        app_dir: Path | None = None,
        *,
        other_names: Callable[[], Iterable[str]] = frozenset,
        location: Callable[[], Mapping[str, str]] = dict,
        on_progress: Progress | None = None,
        setup_lock: threading.Lock | None = None,
        approve: Callable[..., Outcome] = approve_skill,
    ) -> None:
        """`runner` is CARL's SkillRunner (None when uv wasn't found). `other_names`: the
        spoken names apps and bookmarks use. `location`: the About-you location.
        `setup_lock`: the dashboard's lock for setting skills up (shared with approve)."""
        if app_dir is None:
            from desk_buddy.config import app_data_dir

            app_dir = app_data_dir()
        self._settings = settings_provider
        self._store = store
        self._runner = runner
        self._client_factory = client_factory
        self.drafts_dir = Path(app_dir) / DRAFTS_DIR
        self._other_names = other_names
        self._location = location
        self.on_progress = on_progress
        self._setup_lock = setup_lock or threading.Lock()
        self._approve = approve
        self._op = threading.Lock()  # one operation at a time
        self._mu = threading.RLock()  # the fields below
        self._slug: str | None = None
        self._changing: str | None = None  # the installed skill a Change started from
        self._messages: list[dict[str, Any]] = []
        self._chat: list[dict[str, str]] = []
        self._turns = 0
        self._tried_fp: str | None = None  # the draft's fingerprint at its last good Try
        self._last_try: dict[str, Any] | None = None
        self._example_inputs: dict[str, Any] = {}
        self._web_off: set[str] = set()  # web tools the API refused for this key
        self._tokens = 0  # this draft's tokens so far (see TOKEN_BUDGET)
        self._cost = 0.0  # and roughly what they cost, in USD
        # Whether the model has been shown the draft's files or watched it being written
        # in this chat (not so for a draft reopened after a restart).
        self._context = False
        self._stopping = False  # CARL is shutting down: no more operations
        self._client: Any = None  # the client of the call in flight, closed by stop()
        self._find_draft()

    # --- availability and state ---

    def availability(self) -> str | None:
        """None when the builder can be used, else why not, in plain words. Recipes
        never run uv, but CARL only makes its skill runner when uv.exe is found (CARL
        runs under uv anyway), so without uv the builder is off like every skill."""
        s = self._settings()
        model = s.active_smart_model
        if not model:
            return "Turn on the smart model (Settings, Thinking): it writes the skills."
        if smart_blocked(model):
            return f"The smart model ({model}) isn't available to this API key."
        if not s.anthropic_api_key:
            return "There's no Anthropic API key in server/.env."
        if not s.skills_dir:
            return NO_FOLDER
        if not s.computer_control:
            return "Turn on computer control (Settings) first: skills only run with it."
        if self._runner is None:
            # No runner at all (CARL makes one only when uv is found): skills are off.
            return NO_UV
        return None

    @property
    def busy(self) -> bool:
        return self._op.locked()

    def stop(self) -> None:
        """At shutdown, from any thread: refuse further operations, and close the client
        of a call in flight so its stream errors out at once (nothing is retried), so no
        worker thread holds up CARL's exit. Never raises."""
        with self._mu:
            self._stopping = True
            client, self._client = self._client, None
        if client is not None:
            _close(client)
        log.debug("Builder: stopped")

    def state(self) -> dict[str, Any]:
        """For the page: availability, busy, the chat (plain text), the card. Never a key's
        value, never the code."""
        reason = self.availability()
        with self._mu:
            chat = [dict(entry) for entry in self._chat]
            slug, turns, changing = self._slug, self._turns, self._changing
            tokens, cost = self._tokens, self._cost
        return {
            "available": reason is None,
            "reason": reason,
            "busy": self.busy,
            "chat": chat,
            "turns_left": max(MAX_USER_TURNS - turns, 0),
            "draft": slug,
            "changing": changing,
            "usage": {"tokens": tokens, "budget": TOKEN_BUDGET, "cost_usd": round(cost, 4)},
            "card": self._card() if slug else None,
        }

    def _card(self) -> dict[str, Any] | None:
        folder = self._folder()
        if folder is None or not folder.is_dir():
            return None
        skill = inspect_skill(folder)
        m = skill.manifest
        if m is None:
            problems = [f"{e.field}: {e.reason}" for e in skill.errors]
            return {"slug": skill.slug, "valid": False, "problems": problems}
        saved = read_keys(folder, m, slug=skill.slug) if m.keys else {}
        with self._mu:
            tried = self._tried_fp is not None and self._tried_fp == skill.fingerprint
            last_try = dict(self._last_try) if self._last_try else None
            examples = self._inputs_for(m, self._example_inputs)
        return {
            "slug": skill.slug,
            "valid": skill.valid,
            "problems": [f"{e.field}: {e.reason}" for e in skill.errors],
            "name": m.name,
            "spoken_names": list(m.spoken_names),
            "description": m.description,
            "sites": list(m.sites),
            "summary": _summary(folder, m),
            "pages": m.pages,
            "keys": [
                {
                    "name": k.name,
                    "where": k.where,
                    "site": k.site,
                    "saved": bool(saved.get(k.name)),
                }
                for k in m.keys
            ],
            "inputs": {
                "choices": [
                    {
                        "name": c.name,
                        "options": list(c.options),
                        "description": c.description,
                        "default": c.default,
                    }
                    for c in m.choices
                ],
                "text": (
                    {
                        "description": m.text.description,
                        "max_length": m.text.max_length,
                        "required": m.text.required,
                    }
                    if m.text
                    else None
                ),
            },
            "example_inputs": examples,
            "text_note": (
                f"What you say is sent to: {', '.join(m.sites)}" if m.text is not None else None
            ),
            "tried": tried,
            "last_try": last_try,
        }

    # --- the chat ---

    def send(self, text: Any) -> Outcome:
        """A message from the user: the model answers (and may save a draft)."""
        if not isinstance(text, str) or not text.strip():
            return Outcome(400, {"error": "Write a message first."})
        text = text.replace("\r\n", "\n").strip()
        if len(text) > MAX_MESSAGE:
            return Outcome(400, {"error": f"A message can be at most {MAX_MESSAGE} characters."})
        if any(_control(c) and c not in "\n\t" for c in text):
            return Outcome(400, {"error": "The message has characters that can't be sent."})
        return self._operation(lambda: self._send(text))

    def _send(self, text: str) -> Outcome:
        with self._mu:
            if self._turns >= MAX_USER_TURNS:
                return Outcome(
                    400,
                    {
                        "error": f"This draft has had {MAX_USER_TURNS} messages. Install it, "
                        "or discard it and start again."
                    },
                )
            if self._tokens >= TOKEN_BUDGET:
                return Outcome(400, {"error": OVER_BUDGET})
        try:
            turn = self._ask(text, chat=text)
        except _Refused:
            return Outcome(200, {"reply": CANT_HELP})
        except BuilderError as exc:
            return Outcome(exc.status, {"error": str(exc)})
        return Outcome(200, {"reply": "\n".join(turn.text)})

    def _ask(self, content: str, *, chat: str | None) -> _Turn:
        """Add a user message and run the conversation. On a failure, a refusal or a turn
        that stays paused, the whole message is rolled back (the files a save in it wrote
        stay, and the next message carries them), the chat says why, and BuilderError is
        raised."""
        snapshot = self._snapshot()
        self._add_user(self._opening() + content, chat=chat)
        try:
            return self._converse()
        except BuilderError as exc:
            self._restore(snapshot)
            with self._mu:
                if exc.saved:
                    self._context = False  # the model no longer knows the current files
                if chat is not None:
                    self._chat.append({"role": "user", "text": chat})
                role = "assistant" if isinstance(exc, _Refused) else "note"
                self._chat.append({"role": role, "text": str(exc)})
            raise

    def _opening(self) -> str:
        """Before the first message of a chat about a draft already on disk (reopened
        after a restart): its current files, so the model knows what it's changing. A
        draft written in this chat needs none."""
        with self._mu:
            known, self._context = self._context, True
            if known or self._slug is None:
                return ""
        folder = self._folder()
        return self._files_message(folder) + "\n\n" if folder is not None else ""

    def _files_message(self, folder: Path) -> str:
        """The draft's skill.json and recipe.json for the model, each in an untrusted
        block: files on disk (a skill being changed, or one edited by hand) are data,
        never instructions (see _file_block)."""
        parts = [f'The current draft (slug "{folder.name}"); keep this slug.']
        for name in (MANIFEST, RECIPE_FILE):  # never .env
            path = folder / name
            try:
                content = path.read_bytes()[: 64 * 1024].decode("utf-8", errors="replace")
            except OSError:
                continue
            parts.append(f"{name}:\n" + _file_block(content))
        return "\n\n".join(parts)

    def _converse(self) -> _Turn:
        """Call the model until it stops (at most MAX_ROUNDS calls), running save_draft.
        Counts one turn. Raises BuilderError."""
        with self._mu:
            self._turns += 1
        settings = self._settings()
        model = settings.active_smart_model
        if not model:
            raise BuilderError("The smart model is off.", 503)
        client = self._client_factory(settings)
        with self._mu:
            stopping = self._stopping
            if not stopping:
                self._client = client  # stop() closes it
        if stopping:
            _close(client)
            raise BuilderError(STOPPING, 503)
        turn = _Turn(text=[])
        self._progress("Thinking…")
        try:
            self._rounds(client, model, turn)
        except BuilderError as exc:
            exc.saved = turn.saved
            raise
        finally:
            # Each message gets its own client: close it once the call is done (unless
            # stop() already took it and closed it), so no connection pool is left open.
            with self._mu:
                mine = self._client is client
                if mine:
                    self._client = None
            if mine:
                _close(client)
        return turn

    def _rounds(self, client: Any, model: str, turn: _Turn) -> None:
        """At most MAX_ROUNDS calls; a turn paused at the cap may resume MAX_EXTRA_RESUMES
        more times, and one still paused then raises BuilderError (TOO_LONG). A refusal
        raises _Refused, so the caller rolls the message back."""
        calls = 0
        while True:
            if self._stopping:
                raise BuilderError(STOPPING, 503)
            message = self._call(client, model)
            calls += 1
            content = list(message.content)
            reason = message.stop_reason
            if reason == "refusal":
                details = getattr(message, "stop_details", None)
                category = _field(details, "category") if details is not None else None
                log.info("Builder: the model declined (category %s)", category or "none")
                raise _Refused
            self._add_assistant(content)
            said = _text_of(content)
            if said:
                turn.text.append(said)
                self._chat_add("assistant", said)
            if reason == "pause_turn":
                if calls < MAX_ROUNDS + MAX_EXTRA_RESUMES:
                    continue  # the server resumes from the content as it is
                log.info("Builder: still paused after %d calls", calls)
                raise BuilderError(TOO_LONG, 504)
            uses = [b for b in content if _field(b, "type") == "tool_use"]
            if reason == "max_tokens":
                # A call cut off here never runs (its input may be partial), but it still
                # gets a result, so the conversation stays valid.
                if uses:
                    self._add_user_blocks(
                        [
                            _result(_field(b, "id"), "Cut off; nothing was saved.", error=True)
                            for b in uses
                        ]
                    )
                self._chat_add("note", "The reply was cut off. Try asking for less at once.")
                return
            if reason != "tool_use" or not uses:
                return
            results = []
            for block in uses:
                result, ok = self._tool(block)
                turn.saved = turn.saved or ok
                results.append(result)
            self._add_user_blocks(results)
            if calls >= MAX_ROUNDS:
                log.info("Builder: stopped after %d rounds", calls)
                return

    def _call(self, client: Any, model: str) -> Any:
        """One API call (streamed, then the final message). A 400 saying a web tool isn't
        enabled drops that tool for the session and repeats the call without it."""
        while True:
            params = self._params(model)
            try:
                with client.messages.stream(**params) as stream:
                    for event in stream:
                        if event.type == "content_block_stop":
                            self._progress_for(getattr(event, "content_block", None))
                        elif event.type == "content_block_start":
                            block = getattr(event, "content_block", None)
                            if _field(block, "type") == "tool_use":
                                self._progress("Writing the skill…")
                    message = stream.get_final_message()
            except Exception as exc:
                if self._stopping:
                    # stop() closed the client under this call: whatever it raised, it's
                    # over, and nothing is retried.
                    raise BuilderError(STOPPING, 503) from None
                if isinstance(exc, anthropic.BadRequestError):
                    off = _web_tools_off(exc) - self._web_off
                    if off:
                        for name in sorted(off):
                            log.warning(WEB_OFF_HINT, name)
                        self._web_off |= off
                        continue
                    raise BuilderError(_api_problem(exc)) from None
                if isinstance(exc, anthropic.APIError):
                    raise BuilderError(_api_problem(exc)) from None
                if isinstance(exc, ValueError):
                    # A tool input that couldn't be parsed at all (eager streaming).
                    raise BuilderError(
                        "The builder's answer couldn't be read; try again."
                    ) from None
                raise
            if self._stopping:  # closed just as it finished: don't act on it
                raise BuilderError(STOPPING, 503)
            self._count(getattr(message, "usage", None))
            return message

    def _params(self, model: str) -> dict[str, Any]:
        # No "thinking" key: the smart model thinks adaptively by default ("disabled" is a
        # 400 on Sonnet 5.5), and no tool_choice (forced tool use is a 400 with thinking).
        tools: list[dict[str, Any]] = [dict(SAVE_DRAFT_TOOL)]
        for name, kind in WEB_TOOLS.items():
            if name in self._web_off:
                continue
            tool: dict[str, Any] = {"type": kind, "name": name, "max_uses": WEB_MAX_USES}
            if name == WEB_FETCH:
                tool["max_content_tokens"] = WEB_FETCH_MAX_CONTENT_TOKENS
            if name == WEB_SEARCH:
                where = self._where()
                if where:
                    tool["user_location"] = {"type": "approximate", **where}
            tools.append(tool)
        with self._mu:
            messages = list(self._messages)
        return {
            "model": model,
            "max_tokens": MAX_TOKENS,
            "output_config": {"effort": EFFORT},
            "system": system_prompt(self._where()),
            "messages": messages,
            "tools": tools,
            "cache_control": {"type": "ephemeral"},
        }

    def _count(self, usage: Any) -> None:
        """Add one response's tokens (cache reads and writes at their real size) and its
        rough cost to the draft's running totals."""
        if usage is None:
            return

        def n(obj: Any, name: str) -> int:
            value = _field(obj, name)
            return value if isinstance(value, int) and value > 0 else 0

        fresh, out = n(usage, "input_tokens"), n(usage, "output_tokens")
        written = n(usage, "cache_creation_input_tokens")
        read = n(usage, "cache_read_input_tokens")
        tools = _field(usage, "server_tool_use")
        searches = n(tools, "web_search_requests") if tools is not None else 0
        cost = (
            fresh * PRICE_INPUT
            + written * PRICE_CACHE_WRITE
            + read * PRICE_CACHE_READ
            + out * PRICE_OUTPUT
            + searches * PRICE_SEARCH
        )
        with self._mu:
            self._tokens += fresh + out + written + read
            self._cost += cost

    def _where(self) -> dict[str, str]:
        try:
            raw = dict(self._location())
        except Exception:
            log.warning("Builder: couldn't read the location", exc_info=True)
            return {}
        return {
            k: v
            for k, v in raw.items()
            if k in ("city", "region", "country") and isinstance(v, str) and v
        }

    def _progress_for(self, block: Any) -> None:
        if _field(block, "type") != "server_tool_use":
            return
        name = _field(block, "name")
        if name == WEB_SEARCH:
            self._progress("Searching the web…")
        elif name == WEB_FETCH:
            raw = _field(block, "input")
            url = raw.get("url") if isinstance(raw, Mapping) else None
            host = _host(url) if isinstance(url, str) else ""
            self._progress(f"Reading {host}…" if host else "Reading a page…")

    def _progress(self, line: str) -> None:
        if self.on_progress is None:
            return
        try:
            self.on_progress(line)
        except Exception:
            log.debug("Builder: a progress report failed", exc_info=True)

    # --- save_draft ---

    def _tool(self, block: Any) -> tuple[dict[str, Any], bool]:
        """The tool_result for one tool call, and whether a draft was saved."""
        tool_id = _field(block, "id")
        name = _field(block, "name")
        if name != SAVE_DRAFT:
            return _result(tool_id, f"There's no tool called {name!r}.", error=True), False
        try:
            problems = self.save_draft(_field(block, "input"))
        except Exception as exc:
            # Every tool_use gets its tool_result, whatever happened, or the chat would
            # be left with a dangling call that no later message could fix.
            log.warning("Builder: save_draft failed unexpectedly (%s)", type(exc).__name__)
            self._chat_add("note", "The draft couldn't be saved.")
            return _result(
                tool_id, "The server couldn't save this draft; try saving it again.", error=True
            ), False
        if not problems:
            self._chat_add("note", "Saved a draft.")
            return _result(tool_id, SAVED), True
        shown = "; ".join(problems)
        if len(shown) > MAX_CHAT_PROBLEM:
            shown = shown[:MAX_CHAT_PROBLEM] + "…"
        self._chat_add("note", f"Problems: {shown}")
        return _result(
            tool_id, "Problems:\n" + "\n".join(f"- {p}" for p in problems), error=True
        ), False

    def save_draft(self, raw: Any) -> list[str]:
        """Check and write a draft (the save_draft tool's input). [] when it was saved,
        else the problems (at most MAX_PROBLEMS lines). Clears "tried"."""
        problems, files, slug, examples = self._check_draft(raw)
        if problems:
            if len(problems) > MAX_PROBLEMS:
                extra = len(problems) - MAX_PROBLEMS + 1
                problems = [*problems[: MAX_PROBLEMS - 1], f"...and {extra} more problems"]
            log.info("Builder: a draft had %d problem(s)", len(problems))
            return problems
        assert slug is not None
        try:
            folder = self._move_draft(slug)
            _clean_temp_files(folder)
            for name, data in files.items():
                _write_atomic(folder / name, data)
            for name in LEFTOVER_FILES:  # an older (Python) draft's, never run again
                if os.path.lexists(folder / name):
                    (folder / name).unlink()
        except OSError as exc:
            log.warning("Builder: the draft couldn't be saved (%s)", type(exc).__name__)
            return [f"The draft couldn't be written ({type(exc).__name__}); try again."]
        with self._mu:
            self._slug = slug
            self._tried_fp = None
            self._last_try = None
            self._example_inputs = examples
        log.info("Builder: draft %s saved", slug)
        return []

    def _check_draft(
        self, raw: Any
    ) -> tuple[list[str], dict[str, bytes], str | None, dict[str, Any]]:
        if not isinstance(raw, Mapping):
            return ["The input must be an object."], {}, None, {}
        problems: list[str] = []
        unknown = set(raw) - DRAFT_FIELDS
        if unknown:
            problems.append(f"Unknown fields: {', '.join(sorted(map(str, unknown)))}.")
        slug = raw.get("slug")
        try:
            check_slug(slug)
        except ValueError as exc:
            problems.append(f"slug: {exc}")
            slug = None
        with self._mu:
            changing = self._changing
        if slug is not None and changing is not None and slug != changing:
            problems.append(f'slug: keep "{changing}": you are changing that skill.')
        if slug is not None:
            problems.extend(self._slug_clash(slug))

        manifest: Manifest | None = None
        manifest_bytes = b""
        raw_manifest = raw.get("manifest")
        if not isinstance(raw_manifest, Mapping):
            problems.append("manifest: it must be an object (skill.json).")
        else:
            # Always a recipe skill; an old "built" from the model is dropped.
            forced = {k: v for k, v in raw_manifest.items() if k != "built"}
            forced["recipe"] = True
            manifest, errors = check_manifest(forced)
            problems.extend(f"manifest.{e.field}: {e.reason}" for e in errors)
            encoded = _json_bytes_or_none(forced)
            if encoded is None:
                problems.append(f"manifest: {UNSAVEABLE}")
                manifest = None
            else:
                manifest_bytes = encoded
                if len(manifest_bytes) > MAX_MANIFEST_BYTES:
                    problems.append(f"manifest: it can be at most {MAX_MANIFEST_BYTES} bytes.")
        if manifest is not None and slug is not None:
            problems.extend(self._name_clashes(slug, manifest))

        recipe_bytes = b""
        raw_recipe = raw.get("recipe")
        if not isinstance(raw_recipe, Mapping):
            problems.append("recipe: it must be an object (recipe.json).")
        else:
            recipe_problems, recipe_bytes = _check_recipe_draft(raw_recipe, manifest)
            problems.extend(recipe_problems)

        examples: dict[str, Any] = {}
        raw_examples = raw.get("example_inputs", {})
        if not isinstance(raw_examples, Mapping):
            problems.append("example_inputs: it must be an object.")
        elif (example_bytes := _json_bytes_or_none(raw_examples)) is None:
            problems.append(f"example_inputs: {UNSAVEABLE}")
        elif len(example_bytes) > MAX_EXAMPLE_INPUTS_BYTES:
            problems.append(f"example_inputs: at most {MAX_EXAMPLE_INPUTS_BYTES} bytes.")
        elif manifest is not None:
            try:
                examples = check_inputs(manifest, raw_examples)
            except ValueError as exc:
                problems.append(f"example_inputs: {exc}")

        if problems:
            return problems, {}, None, {}
        files = {MANIFEST: manifest_bytes, RECIPE_FILE: recipe_bytes}
        return [], files, slug, examples

    def _slug_clash(self, slug: str) -> list[str]:
        skills_dir = self._settings().skills_dir
        if not skills_dir:
            return []
        target = Path(skills_dir) / slug
        if not os.path.lexists(target):
            return []
        if not _is_recipe_folder(target):
            return [
                f'slug: there is already a skill called "{slug}" that isn\'t a recipe skill; '
                "pick another slug."
            ]
        with self._mu:
            changing = self._changing
        if changing != slug:
            return [f'slug: there is already a recipe skill called "{slug}"; pick another slug.']
        return []

    def _name_clashes(self, slug: str, manifest: Manifest) -> list[str]:
        """Spoken names (and tool names) the draft would share with a skill in SKILLS_DIR
        (other than the one it replaces), an app or a bookmark: the store's own rules."""
        skills_dir = self._settings().skills_dir
        others: tuple[Skill, ...] = ()
        if skills_dir:
            others = tuple(
                s
                for s in self._store.scan(skills_dir, self._other_names()).skills
                if s.slug != slug
            )
        draft = Skill(slug, self.drafts_dir / slug, manifest, "0" * 64)
        clashes = find_clashes([*others, draft], self._other_names())
        return [f"manifest.{e.field}: {e.reason}" for e in clashes.get(slug, [])]

    def _move_draft(self, slug: str) -> Path:
        """The draft's folder for `slug`, renamed from the old slug (with its .env) when
        the model picked a new one."""
        self.drafts_dir.mkdir(parents=True, exist_ok=True)
        folder = self.drafts_dir / slug
        with self._mu:
            old = self._slug
        if old is not None and old != slug:
            previous = self.drafts_dir / old
            if previous.is_dir():
                if folder.exists():
                    shutil.rmtree(folder)
                os.replace(previous, folder)
        folder.mkdir(exist_ok=True)
        return folder

    # --- Try it ---

    def try_it(self, inputs: Any = None) -> Outcome:
        """Run the draft's recipe with `inputs` (the card's). A failure goes to the model,
        and a fix it saves is tried again (at most MAX_TRY_RUNS runs)."""
        return self._operation(lambda: self._try(inputs))

    def _try(self, inputs: Any) -> Outcome:
        folder = self._folder()
        if folder is None or not folder.is_dir():
            return NO_DRAFT
        wanted = inputs if isinstance(inputs, Mapping) else {}
        error: str | None = None
        last: dict[str, Any] | None = None  # this click's last run (a fix may follow it)
        for run in range(1, MAX_TRY_RUNS + 1):
            if self._stopping:
                return Outcome(503, {"error": STOPPING})
            folder = self._folder()
            if folder is None:
                return NO_DRAFT
            skill = inspect_skill(folder)
            if skill.manifest is None or not skill.valid:
                reasons = "; ".join(f"{e.field}: {e.reason}" for e in skill.errors)
                return Outcome(400, {"error": f"The draft isn't valid: {reasons}"})
            try:
                checked = check_inputs(skill.manifest, wanted)
            except ValueError as exc:
                if run == 1:
                    return Outcome(400, {"error": str(exc)})
                with self._mu:  # a fix changed the inputs: use its examples
                    checked = self._inputs_for(skill.manifest, self._example_inputs)
            self._progress("Trying it…")
            # The recipe-only entry: a draft that isn't a recipe never runs.
            result = self._runner.run_draft(skill, run_inputs(checked))
            if result.summary == REFUSED_BUSY:
                return Outcome(409, {"error": "A skill is running right now; try again soon."})
            if result.ok:
                self._tried(skill, result)
                return Outcome(200, {"result": self._last_try})
            last = self._failed(result)
            report = (
                "(Try it result: "
                + wrap("skill-try", _failure_text(result), limit=TRY_REPORT)
                + ")"
            )
            with self._mu:
                out_of_room = self._turns >= MAX_USER_TURNS or self._tokens >= TOKEN_BUDGET
            if run == MAX_TRY_RUNS or out_of_room:
                # No fix is asked for: the report rides along with the next message.
                self._add_user(
                    self._opening() + report + "\nThat was the last run for this click.",
                    chat=None,
                )
                break
            note = "Fix it and save the draft; the server will try it again."
            try:
                turn = self._ask(report + f"\n{note}", chat=None)
            except BuilderError as exc:
                error = str(exc)
                break
            if not turn.saved:
                break
            self._progress("Trying the fix…")
        body: dict[str, Any] = {"result": last}
        if error:
            body["error"] = error
        return Outcome(200, body)

    def _tried(self, skill: Skill, result: Any) -> None:
        text = _unwrap(result.text)[:TRY_TEXT]
        titles = [title for title, _site, url in result.pages if url]
        with self._mu:
            self._tried_fp = skill.fingerprint
            self._last_try = {"ok": True, "text": text, "pages": titles, "summary": "ok"}
        self._chat_add("note", "Tried it: it worked.")
        page_note = ("\nPages: " + "; ".join(titles)) if titles else ""
        # So the model knows it worked; no API call (it rides along with the next message).
        self._add_user(
            "(Try it result: "
            + wrap("skill-try", f"ok\n{text}{page_note}", limit=TRY_TEXT + 2000)
            + ")",
            chat=None,
        )
        log.info("Builder: draft %s tried: ok", skill.slug)

    def _failed(self, result: Any) -> dict[str, Any]:
        last = {
            "ok": False,
            "text": f"It didn't work: {result.summary}.",
            "pages": [],
            "summary": result.summary,
        }
        with self._mu:
            self._tried_fp = None
            self._last_try = dict(last)
        self._chat_add("note", f"Tried it: {result.summary}.")
        log.info("Builder: draft tried: %s", result.summary)
        return last

    # --- keys ---

    def save_key(self, name: Any, value: Any) -> Outcome:
        """Write one of the draft's declared keys to its .env. Never logged or echoed."""
        return self._operation(lambda: self._save_key(name, value), available=False)

    def _save_key(self, name: Any, value: Any) -> Outcome:
        folder = self._folder()
        if folder is None or not folder.is_dir():
            return NO_DRAFT
        skill = inspect_skill(folder)
        if skill.manifest is None:
            return Outcome(400, {"error": "Fix the draft first: its card isn't valid."})
        declared = [k.name for k in skill.manifest.keys]
        if not isinstance(name, str) or name not in declared:
            return Outcome(400, {"error": "This skill has no key by that name."})
        if not isinstance(value, str):
            return Outcome(400, {"error": "The key must be text."})
        value = value.strip()
        if not value:
            return Outcome(400, {"error": "Paste the key first."})
        if len(value) < MIN_SCRUBBED_KEY:
            # A run would treat it as no key (read_keys): too short to keep out of text.
            return Outcome(400, {"error": "That key looks too short."})
        if len(value) > MAX_KEY_VALUE:
            return Outcome(400, {"error": f"A key can be at most {MAX_KEY_VALUE} characters."})
        if any(_control(c) or c in LINE_BREAKERS for c in value):
            return Outcome(400, {"error": "The key must be one line of plain characters."})
        env = folder / SECRETS_FILE
        current: dict[str, str] = {}
        if env.is_file() and not is_link(env):
            try:
                current, _bad = parse_env(env.read_bytes().decode("utf-8-sig", "replace"), declared)
            except OSError:
                current = {}
        current[name] = value
        # Quoted: parse_env takes off one pair of matching outer quotes and nothing else,
        # so any value comes back exactly.
        lines = [f'{n}="{current[n]}"' for n in declared if current.get(n)]
        try:
            _write_atomic(env, ("\n".join(lines) + "\n").encode("utf-8"))
        except OSError as exc:
            log.warning("Builder: a key couldn't be saved (%s)", type(exc).__name__)
            return Outcome(500, {"error": "The key couldn't be saved."})
        log.info("Builder: key %s saved for %s", name, skill.slug)
        return Outcome(200, {"message": SAVED})

    # --- install, change, discard ---

    def install(self) -> Outcome:
        """Copy the tried draft into SKILLS_DIR and approve it."""
        return self._operation(self._install)

    def _install(self) -> Outcome:
        folder = self._folder()
        if folder is None or not folder.is_dir():
            return NO_DRAFT
        skill = inspect_skill(folder)
        with self._mu:
            tried_fp = self._tried_fp
        if skill.manifest is None or not skill.valid:
            return Outcome(400, {"error": "The draft isn't valid; ask the builder to fix it."})
        if tried_fp is None or tried_fp != skill.fingerprint:
            return Outcome(
                400, {"error": "Press Try it first: it must work before it's installed."}
            )
        if not skill.manifest.recipe:
            return Outcome(
                400, {"error": "The draft isn't a recipe skill, so it can't be installed."}
            )
        problems = check_folder(folder)
        if problems:
            return Outcome(400, {"error": f"The draft can't be installed: {problems[0]}."})
        slug = skill.slug
        skills_dir = Path(self._settings().skills_dir)
        target = skills_dir / slug
        if os.path.lexists(target):
            if not _is_recipe_folder(target):
                return Outcome(
                    409,
                    {
                        "error": f'There is already a skill called "{slug}" that isn\'t a '
                        "recipe skill."
                    },
                )
            with self._mu:
                changing = self._changing
            if changing != slug:
                # As when it was saved: only the recipe skill being changed is replaced.
                return Outcome(
                    409,
                    {
                        "error": f'There is already a recipe skill called "{slug}". Ask the '
                        "builder to give this one another name."
                    },
                )
        clashes = self._name_clashes(slug, skill.manifest)
        if clashes:
            return Outcome(409, {"error": "; ".join(clashes)})
        try:
            _copy_in(folder, skills_dir, slug)
        except OSError as exc:
            log.warning("Builder: %s couldn't be installed (%s)", slug, type(exc).__name__)
            return Outcome(500, {"error": f"The skill couldn't be copied ({type(exc).__name__})."})
        log.info("Builder: %s copied into SKILLS_DIR", slug)
        with self._mu:
            # Installed now: pressing Install again replaces this copy.
            self._changing = slug
        outcome = self._approve(
            self._store,
            self._runner,
            str(skills_dir),
            slug,
            self._other_names,
            lock=self._setup_lock,
        )
        if outcome.status != 200:
            error = str(outcome.body.get("error", "it couldn't be turned on")).rstrip(".")
            return Outcome(
                outcome.status,
                {
                    "error": f"The new version is installed but off: {error}. Press Install "
                    "again to turn it on."
                },
            )
        if self._store.approvals().get(slug) != tried_fp:
            # What was turned on isn't what was tried (a file changed during the copy).
            self._store.disable(slug)
            log.warning("Builder: %s approved with other files than were tried; off", slug)
            return Outcome(
                409,
                {
                    "error": "The installed files aren't the ones you tried, so the skill was "
                    "left off. Press Try it again, then Install."
                },
            )
        shutil.rmtree(folder, ignore_errors=True)
        self._reset()
        name = skill.manifest.name
        return Outcome(200, {"message": f"Installed {name}. CARL can use it now."})

    def change(self, slug: Any) -> Outcome:
        """Start a draft from an installed recipe skill (with its .env)."""
        return self._operation(lambda: self._change(slug))

    def _change(self, slug: Any) -> Outcome:
        try:
            check_slug(slug)
        except ValueError as exc:
            return Outcome(400, {"error": str(exc)})
        with self._mu:
            if self._slug is not None:
                return Outcome(409, {"error": "Install or discard the current draft first."})
        source = Path(self._settings().skills_dir) / slug
        if not source.is_dir() or is_link(source):
            return Outcome(404, {"error": "There's no such skill."})
        if not _is_recipe_folder(source):
            return Outcome(400, {"error": "Only recipe skills can be changed here."})
        problems = check_folder(source)
        if problems:
            return Outcome(400, {"error": f"That skill can't be changed here: {problems[0]}."})
        folder = self.drafts_dir / slug
        try:
            if folder.exists():
                shutil.rmtree(folder)
            folder.mkdir(parents=True)
            for name in DRAFT_FILES:
                if (source / name).is_file():
                    shutil.copyfile(source / name, folder / name)
        except OSError as exc:
            shutil.rmtree(folder, ignore_errors=True)
            return Outcome(500, {"error": f"The skill couldn't be copied ({type(exc).__name__})."})
        skill = inspect_skill(folder)
        name = skill.manifest.name if skill.manifest else slug
        with self._mu:
            self._reset_locked()
            self._slug = slug
            self._changing = slug
            self._context = True
            self._messages = [
                {
                    "role": "user",
                    "content": f'I want to change my skill "{name}". '
                    + self._files_message(folder)
                    + "\n\nAsk me what I'd like to change.",
                }
            ]
            self._chat = [{"role": "note", "text": f"Changing {name}."}]
            if skill.manifest is not None:
                self._example_inputs = self._inputs_for(skill.manifest, {})
        log.info("Builder: changing %s", slug)
        return Outcome(200, {"message": f"Changing {name}."})

    def discard(self) -> Outcome:
        """Remove the draft's folder and the chat."""
        return self._operation(self._discard, available=False)

    def _discard(self) -> Outcome:
        folder = self._folder()
        if folder is not None:
            shutil.rmtree(folder, ignore_errors=True)
            if folder.exists():
                return Outcome(500, {"error": "The draft couldn't be removed."})
        self._reset()
        log.info("Builder: draft discarded")
        return Outcome(200, {"message": "Discarded."})

    # --- internals ---

    def _operation(self, fn: Callable[[], Outcome], *, available: bool = True) -> Outcome:
        """Run `fn` unless another operation is running (busy) or, with `available`, the
        builder is unavailable. Saving a key and discarding work either way; nothing runs
        once stop() was called."""
        if self._stopping:
            return Outcome(503, {"error": STOPPING})
        if available:
            reason = self.availability()
            if reason is not None:
                return Outcome(503, {"error": reason})
        if not self._op.acquire(blocking=False):
            return BUSY
        try:
            return fn()
        finally:
            self._op.release()

    def _folder(self) -> Path | None:
        with self._mu:
            slug = self._slug
        return None if slug is None else self.drafts_dir / slug

    def _find_draft(self) -> None:
        """A draft left from before a restart (the first one, if there are several)."""
        try:
            folders = sorted(p for p in self.drafts_dir.iterdir() if p.is_dir())
        except OSError:
            return
        for folder in folders:
            try:
                check_slug(folder.name)
            except ValueError:
                continue
            if not is_link(folder):
                self._slug = folder.name
                # A change of an installed recipe skill stays a change after a restart.
                skills_dir = self._settings().skills_dir
                if skills_dir and _is_recipe_folder(Path(skills_dir) / folder.name):
                    self._changing = folder.name
                return

    def _reset(self) -> None:
        with self._mu:
            self._reset_locked()

    def _reset_locked(self) -> None:
        self._tokens = 0
        self._cost = 0.0
        self._context = False
        self._slug = None
        self._changing = None
        self._messages = []
        self._chat = []
        self._turns = 0
        self._tried_fp = None
        self._last_try = None
        self._example_inputs = {}

    def _snapshot(self) -> tuple[Any, ...]:
        with self._mu:
            return (list(self._messages), list(self._chat), self._turns, self._context)

    def _restore(self, snapshot: tuple[Any, ...]) -> None:
        with self._mu:
            self._messages, self._chat = list(snapshot[0]), list(snapshot[1])
            self._turns, self._context = snapshot[2], snapshot[3]

    def _add_user(self, content: str, *, chat: str | None) -> None:
        with self._mu:
            self._messages = merge_consecutive(
                [*self._messages, {"role": "user", "content": content}]
            )
            if chat is not None:
                self._chat.append({"role": "user", "text": chat})

    def _add_user_blocks(self, blocks: list[dict[str, Any]]) -> None:
        with self._mu:
            self._messages = merge_consecutive(
                [*self._messages, {"role": "user", "content": blocks}]
            )

    def _add_assistant(self, content: list[Any]) -> None:
        # Sent back unchanged (thinking and server tool blocks too); a resumed pause_turn
        # joins the paused content.
        with self._mu:
            self._messages = merge_consecutive(
                [*self._messages, {"role": "assistant", "content": content}]
            )

    def _chat_add(self, role: str, text: str) -> None:
        with self._mu:
            self._chat.append({"role": role, "text": text})

    @staticmethod
    def _inputs_for(manifest: Manifest, wanted: Mapping[str, Any]) -> dict[str, Any]:
        """`wanted` if it fits the manifest, else the defaults (or first options)."""
        try:
            return check_inputs(manifest, wanted)
        except ValueError:
            pass
        out: dict[str, Any] = {c.name: c.default or c.options[0] for c in manifest.choices}
        if manifest.text is not None:
            out[TEXT_KEY] = ""
        return out


# --- helpers ---


def check_inputs(manifest: Manifest, raw: Mapping[str, Any]) -> dict[str, Any]:
    """Inputs for a run, checked against the manifest: every choice (its default when
    left out), and the text when the manifest has one (an empty text is left out of a
    run's inputs but kept here as ""). Raises ValueError."""
    if not isinstance(raw, Mapping):
        raise ValueError("The inputs must be an object.")
    known = {c.name for c in manifest.choices} | ({TEXT_KEY} if manifest.text else set())
    unknown = [str(k) for k in raw if k not in known]
    if unknown:
        raise ValueError(f"Unknown inputs: {', '.join(sorted(unknown))}.")
    out: dict[str, Any] = {}
    for choice in manifest.choices:
        value = raw.get(choice.name, choice.default)
        if value is None:
            raise ValueError(f"Pick a value for {choice.name}.")
        if not isinstance(value, str) or value.strip().lower() not in choice.options:
            raise ValueError(f"{choice.name} must be one of: {', '.join(choice.options)}.")
        out[choice.name] = value.strip().lower()
    if manifest.text is not None:
        text = raw.get(TEXT_KEY, "")
        if not isinstance(text, str):
            raise ValueError("The text must be text.")
        text = " ".join(text.split())
        if len(text) > manifest.text.max_length:
            raise ValueError(f"The text can be at most {manifest.text.max_length} characters.")
        if any(_control(c) for c in text):
            raise ValueError("The text has characters that can't be used.")
        if manifest.text.required and not text:
            raise ValueError("This skill needs some text.")
        out[TEXT_KEY] = text
    return out


def run_inputs(checked: Mapping[str, Any]) -> dict[str, Any]:
    """What a run gets: the choices, and the text only when there is some."""
    return {k: v for k, v in checked.items() if not (k == TEXT_KEY and not v)}


def _close(client: Any) -> None:
    """Close an Anthropic client (its connection pool), so a call in flight on another
    thread errors out. Never raises."""
    close = getattr(client, "close", None)
    if close is None:
        return
    try:
        close()
    except Exception:
        log.debug("Builder: closing the client failed", exc_info=True)


def _control(c: str) -> bool:
    return unicodedata.category(c) in ("Cc", "Cf")


def _field(obj: Any, name: str) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name)
    return getattr(obj, name, None)


def _text_of(content: Iterable[Any]) -> str:
    return "".join(
        str(_field(b, "text") or "") for b in content if _field(b, "type") == "text"
    ).strip()


def _result(tool_id: Any, text: str, *, error: bool = False) -> dict[str, Any]:
    block: dict[str, Any] = {"type": "tool_result", "tool_use_id": tool_id, "content": text}
    if error:
        block["is_error"] = True
    return block


def _host(url: str) -> str:
    """A fetched page's host for a progress line: plain ASCII only, else ""."""
    from urllib.parse import urlsplit

    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        return ""
    return host if HOST_TEXT.fullmatch(host) else ""


def _web_tools_off(exc: anthropic.BadRequestError) -> set[str]:
    """The web tools a 400 says aren't enabled for this key (or none)."""
    text = str(exc).lower()
    if not any(phrase in text for phrase in _NOT_ENABLED):
        return set()
    off = set()
    if "web_search" in text or "web search" in text:
        off.add(WEB_SEARCH)
    if "web_fetch" in text or "web fetch" in text:
        off.add(WEB_FETCH)
    return off


def _api_problem(exc: anthropic.APIError) -> str:
    if isinstance(exc, anthropic.RateLimitError):
        return "The builder is rate limited by the API; wait a minute and try again."
    if isinstance(exc, anthropic.AuthenticationError):
        return "The API key was rejected (check ANTHROPIC_API_KEY)."
    if isinstance(exc, (anthropic.NotFoundError, anthropic.PermissionDeniedError)):
        return "The smart model isn't available to this API key."
    if isinstance(exc, anthropic.APIStatusError):
        return f"The API answered with an error ({exc.status_code}); try again."
    if isinstance(exc, anthropic.APIConnectionError):
        return "The builder can't reach the API right now."
    return "The builder couldn't get an answer; try again."


def _failure_text(result: Any) -> str:
    """A failed Try for the model (wrapped as untrusted by the caller): the reason, then
    where it stopped (the detail, cut to TRY_DETAIL), then the outline of the reply that
    lacked a path, when there is one. Both are already scrubbed of the skill's keys."""
    detail = " ".join((getattr(result, "detail", "") or "").split())
    if len(detail) > TRY_DETAIL:
        detail = detail[:TRY_DETAIL].rstrip() + "…"
    text = f"{result.summary}; {detail}" if detail else result.summary
    shape = (getattr(result, "outline", "") or "").strip()
    if shape:
        text += f"\nAn outline of the reply it read:\n{shape}"
    return text


def _check_recipe_draft(
    raw: Mapping[str, Any], manifest: Manifest | None
) -> tuple[list[str], bytes]:
    """The problems with a draft's recipe, and recipe.json's bytes as they'll be written.
    The check runs on those bytes parsed back (load_recipe, as a run reads them), so
    what's checked is exactly what's saved."""
    data = _json_bytes_or_none(raw)
    if data is None:
        return [f"recipe: {UNSAVEABLE}"], b""
    if len(data) > MAX_RECIPE_BYTES:
        return [f"recipe: it can be at most {MAX_RECIPE_BYTES // 1024} KB."], b""
    try:
        parsed = load_recipe(data)
    except RecipeError as exc:
        return [f"recipe: {exc}."], b""
    if manifest is None:
        return [], data  # the manifest's problems come first; the recipe is checked then
    return check_recipe(parsed, manifest), data


def _summary(folder: Path, manifest: Manifest) -> list[str]:
    """The card's plain-words lines about what the draft's recipe does: "Looks up
    <host>" for each fetch in order, "Says: ..." (each placeholder shown as …) and "Lists
    the first N items". Never an address or a value; [] unless the recipe can be read
    and passes check_recipe for the card's manifest (so a draft edited by hand can't
    show a host that isn't on the card)."""
    try:
        with open(folder / RECIPE_FILE, "rb") as f:
            raw = load_recipe(f.read(MAX_RECIPE_BYTES + 1))
    except (OSError, RecipeError):
        return []
    if not isinstance(raw, dict) or check_recipe(raw, manifest):
        return []
    lines: list[str] = []
    fetches = raw.get("fetch")
    for spec in fetches if isinstance(fetches, list) else []:
        url = spec.get("url") if isinstance(spec, dict) else None
        host = _host(url.split("{", 1)[0]) if isinstance(url, str) else ""
        if host:
            lines.append(f"Looks up {host}")
    say = raw.get("say")
    if isinstance(say, str):
        shown = _shown(say)
        if shown:
            lines.append(f"Says: {shown}")
    listed = raw.get("list")
    first = listed.get("first") if isinstance(listed, dict) else None
    if isinstance(first, int) and not isinstance(first, bool) and first > 0:
        lines.append(f"Lists the first {first} item{'s' if first != 1 else ''}")
    return lines


def _shown(template: str) -> str:
    """A template as plain words, with every placeholder (and key) shown as …."""
    try:
        parts = parse_template(template)
    except RecipeError:
        return ""
    text = "".join(p.text if isinstance(p, Literal) else "…" for p in parts)
    text = plain_line(text)
    if len(text) > MAX_SUMMARY_SAY:
        text = text[:MAX_SUMMARY_SAY].rstrip() + "…"
    return text


def _unwrap(text: str) -> str:
    """A skill result's text as the runner wrapped it for Claude, back to plain text."""
    match = _WRAPPED_RESULT.fullmatch(text)
    return html.unescape(match.group(1)) if match else text


def _json_bytes(value: Any) -> bytes:
    return (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


FILE_SOURCE = "skill-file"
_JSON_SAFE = str.maketrans({"&": "\\u0026", "<": "\\u003c", ">": "\\u003e"})


def _file_block(content: str) -> str:
    """One skill file in an untrusted block the model can read and save back as it is.

    A file that is JSON is shown re-dumped with every &, < and > written as the JSON
    escapes \\u0026, \\u003c and \\u003e: still valid JSON with the same meaning (an
    address keeps its real "&longitude=" when the model copies it back), and with no <
    the block can't be closed or a tag faked from inside. These characters only ever
    occur inside JSON strings, so replacing them in the dumped text is safe. A file
    that isn't JSON (broken by hand) is HTML-escaped as any untrusted text is."""
    try:
        parsed = json.loads(content)
        dumped = json.dumps(parsed, indent=2, ensure_ascii=False)
    except (ValueError, RecursionError):
        return wrap(FILE_SOURCE, content.rstrip())
    body = dumped.translate(_JSON_SAFE)
    return f'<untrusted source="{FILE_SOURCE}">\n{body}\n</untrusted>'


def _json_bytes_or_none(value: Any) -> bytes | None:
    """_json_bytes, or None for a value that can't be saved as UTF-8 JSON (a lone
    surrogate, nesting too deep, something that isn't JSON at all)."""
    try:
        return _json_bytes(value)
    except (UnicodeEncodeError, TypeError, ValueError, RecursionError):
        return None


def _is_recipe_folder(folder: Path) -> bool:
    """Whether a skill folder is a recipe skill (built here): its skill.json says
    "recipe": true (read raw, so a broken recipe skill still counts). Links never count."""
    try:
        if not os.path.lexists(folder) or is_link(folder) or not folder.is_dir():
            return False
    except OSError:
        return False
    try:
        raw = json.loads((folder / MANIFEST).read_bytes()[: MAX_MANIFEST_BYTES + 1])
    except (OSError, ValueError, RecursionError):
        return False
    return isinstance(raw, dict) and raw.get("recipe") is True


def _clean_temp_files(folder: Path) -> None:
    """Remove temp files a crashed save left in the draft folder (.<name>.*.tmp)."""
    for stale in folder.glob(".*.tmp"):
        if stale.is_file() and not is_link(stale):
            stale.unlink(missing_ok=True)


def _write_atomic(path: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _copy_in(draft: Path, skills_dir: Path, slug: str) -> None:
    """Copy the draft's files into SKILLS_DIR/<slug>: into a hidden sibling first, then
    swapped in (an existing recipe skill is moved aside and removed after the swap, or
    put back if the swap fails)."""
    target = skills_dir / slug
    staging = skills_dir / f".{slug}.installing"
    old = skills_dir / f".{slug}.replaced"
    for leftover in (staging, old):
        if leftover.exists():
            shutil.rmtree(leftover)
    staging.mkdir()
    try:
        for name in DRAFT_FILES:
            if (draft / name).is_file():
                shutil.copyfile(draft / name, staging / name)
        if os.path.lexists(target):
            os.rename(target, old)
            try:
                os.rename(staging, target)
            except OSError:
                os.rename(old, target)
                raise
            shutil.rmtree(old, ignore_errors=True)
        else:
            os.rename(staging, target)
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
