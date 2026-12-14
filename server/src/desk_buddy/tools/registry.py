"""Tools Claude can call: plain functions with a strict JSON schema, run by name."""

from __future__ import annotations

import inspect
import logging
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)

LOG_PREVIEW = 80  # results can hold private notes; log only their start


def _preview(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= LOG_PREVIEW else text[:LOG_PREVIEW] + "..."


class ToolError(Exception):
    """A tool couldn't do what was asked. The message is sent back to Claude."""


class NotDone(str):
    """A tool result for an action that hasn't happened yet (it waits for the user's
    spoken yes): sent to Claude like any result, but not counted as a success."""


@dataclass(frozen=True)
class ToolImage:
    """A picture a tool hands back (the camera's look): sent to Claude as an image block
    in the tool result, never stored in the memory or the log."""

    media_type: str  # "image/jpeg"
    data: bytes

    def __repr__(self) -> str:  # never the bytes
        return f"ToolImage({self.media_type!r}, {len(self.data)} bytes)"


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    input_schema: dict[str, Any]  # strict: additionalProperties false, every property required
    func: Callable[..., Any]  # returns a str, a ToolImage, or (str, ToolImage)
    # False only past the API's strict-schema budget (build_tools); the tool must then
    # check its inputs itself, as the skill tools do.
    strict: bool = True
    # What the "Tool <name> -> ..." log line shows of a result (None: its start). A skill
    # passes its own, so its output never reaches the log.
    log_result: Callable[[str], str] | None = None

    def schema(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
            "strict": self.strict,
        }


@dataclass(frozen=True)
class ToolOutcome:
    text: str
    is_error: bool = False
    done: bool = True  # False: it only waits for a yes (NotDone), so it isn't a success
    image: ToolImage | None = None  # a picture that goes with the text (the camera's look)


def _split(returned: Any) -> tuple[str | None, ToolImage | None]:
    """A tool's return as (text, picture): a str, a ToolImage alone (no text), or
    (str, ToolImage). Any other tuple (text that isn't a str too) is (None, None)."""
    if isinstance(returned, ToolImage):
        return "", returned
    if isinstance(returned, tuple):
        if len(returned) == 2 and isinstance(returned[0], str):
            text, image = returned
            if isinstance(image, ToolImage):
                return text, image
        return None, None
    return (returned if isinstance(returned, str) else str(returned)), None


class ToolRegistry:
    """The one place tools are registered. run() never raises."""

    def __init__(self, tools: Iterable[Tool] = ()) -> None:
        self._tools: dict[str, Tool] = {}
        for tool in tools:
            if tool.name in self._tools:
                raise ValueError(f"duplicate tool name {tool.name!r}")
            self._tools[tool.name] = tool

    def schemas(self) -> list[dict[str, Any]]:
        return [tool.schema() for tool in self._tools.values()]

    def run(self, name: str, args: Mapping[str, Any]) -> ToolOutcome:
        tool = self._tools.get(name)
        if tool is None:
            log.warning("Tool %s: unknown", name)
            return ToolOutcome(f"There is no tool called {name!r}.", is_error=True)
        try:
            # Check the arguments first, so a TypeError inside the tool counts as a crash.
            inspect.signature(tool.func).bind(**args)
        except TypeError as exc:
            # Keys only: values can be private note text.
            log.warning("Tool %s: bad arguments %s (%s)", name, sorted(args), exc)
            return ToolOutcome("The tool was called with the wrong arguments.", is_error=True)
        try:
            returned = tool.func(**args)
        except ToolError as exc:
            log.info("Tool %s failed: %s", name, exc)
            return ToolOutcome(str(exc), is_error=True)
        except Exception:
            log.exception("Tool %s crashed", name)
            return ToolOutcome("The tool failed unexpectedly.", is_error=True)
        text, image = _split(returned)
        if text is None:
            log.error("Tool %s returned something that isn't a result", name)
            return ToolOutcome("The tool failed unexpectedly.", is_error=True)
        shown = tool.log_result(text) if tool.log_result is not None else text
        log.info("Tool %s -> %s%s", name, _preview(shown), " [picture]" if image else "")
        return ToolOutcome(str(text), done=not isinstance(text, NotDone), image=image)

    def names(self) -> list[str]:
        return list(self._tools)

    def tools(self) -> list[Tool]:
        return list(self._tools.values())

    def __len__(self) -> int:
        return len(self._tools)

    def __contains__(self, name: object) -> bool:
        return name in self._tools
