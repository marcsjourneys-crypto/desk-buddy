"""The camera's look tool: one snapshot, handed to Claude as a picture.

A plain tool, like the timers: it changes nothing on the computer, so it runs outside the
ActionGuard, with no yes and no limits. It runs on the tool thread and asks the hub on the
event loop (`snapshot_threadsafe`). The picture goes to Claude only; the Live tab gets a
`look` action line (ok, refused with the switch off, or failed) and, for a picture, a
`snapshot {snapshot_id}` event (never the bytes), and fetches the picture from the hub by its id.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from desk_buddy.camera import CameraTimeout, CameraUnavailable
from desk_buddy.tools.actions import publish_action
from desk_buddy.tools.registry import Tool, ToolImage

if TYPE_CHECKING:
    from desk_buddy.camera import CameraHub

log = logging.getLogger(__name__)

LOOK = "look"  # the tool's name
LOOK_TIMEOUT = 3.0  # seconds the camera has to answer
OFF = "The camera is off."
NO_ANSWER = "The camera didn't answer."
TAKEN = "Here is the picture."


class CameraTools:
    """`look()` for Claude. `enabled` reads the camera switch at call time."""

    def __init__(
        self,
        hub: CameraHub,
        loop: asyncio.AbstractEventLoop,
        bus: Any,
        enabled: Callable[[], bool],
    ) -> None:
        self._hub = hub
        self._loop = loop
        self._bus = bus
        self._enabled = enabled

    @property
    def connected(self) -> bool:
        """Whether a camera is connected now (build_tools offers look only then)."""
        try:
            return bool(self._hub.connected)
        except Exception:
            log.debug("Camera: couldn't read whether a camera is connected", exc_info=True)
            return False

    def tools(self) -> list[Tool]:
        return [
            Tool(
                name=LOOK,
                description=(
                    "Take one picture with your camera, of what is in front of you (the "
                    "user, or something they hold up), and see it. Only when the user's "
                    "question needs seeing."
                ),
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                func=self.look,
            )
        ]

    def look(self) -> str | tuple[str, ToolImage]:
        """Never raises: the switch off, no camera or no answer is a plain sentence."""
        try:
            on = bool(self._enabled())
        except Exception:
            log.warning("Camera: couldn't read the camera switch", exc_info=True)
            on = False
        if not on:
            publish_action(self._bus, LOOK, "", OFF, "refused")
            return OFF
        try:
            snap = self._hub.snapshot_threadsafe(self._loop, LOOK_TIMEOUT)
        except (CameraUnavailable, CameraTimeout) as exc:
            log.info("Camera: no snapshot (%s)", type(exc).__name__)
            publish_action(self._bus, LOOK, "", NO_ANSWER, "failed")
            return NO_ANSWER
        except Exception:
            log.exception("Camera: snapshot failed unexpectedly")
            publish_action(self._bus, LOOK, "", NO_ANSWER, "failed")
            return NO_ANSWER
        publish_action(self._bus, LOOK, "", "ok", "ok", snapshot_id=snap.id)
        if self._bus is not None:
            try:
                # Not `id`: the bus gives every event its own `id`, which would replace it.
                self._bus.publish("snapshot", keep=True, snapshot_id=snap.id)
            except Exception:
                log.debug("Dashboard snapshot event failed", exc_info=True)
        return TAKEN, ToolImage("image/jpeg", snap.jpeg)
