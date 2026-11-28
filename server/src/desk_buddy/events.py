"""Live events for the dashboard: what CARL hears, says and does.

publish() is called from the voice loop and from tool worker threads. It never blocks and
never raises: the dashboard must never be able to stall or break CARL. The last HISTORY
events are kept in memory (nothing is written to disk) for a page that has just opened;
each subscriber has a bounded queue, and a slow page loses events instead.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import itertools
import logging
import threading
from collections import deque
from collections.abc import Callable
from typing import Any

log = logging.getLogger(__name__)

HISTORY = 100
QUEUE_SIZE = 200
MAX_TEXT = 2000  # characters of any one text field
MAX_DEPTH = 4  # levels of nested objects and lists (a look has 3)
MAX_ITEMS = 50  # entries of any one object or list
MAX_KEY = 100  # characters of an object's key
MAX_NODES = 2000  # values in one event, nested ones included; past it, "..."


def _now() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="milliseconds")


def _bounded(value: Any, budget: list[int], depth: int = 0) -> Any:
    """A JSON-safe copy: text cut to MAX_TEXT; objects and lists (a look) kept as such up
    to MAX_DEPTH levels and MAX_ITEMS entries each, keys cut to MAX_KEY; anything else as
    text. `budget` ([nodes left]) is shared by one event: past it, every value is "..."."""
    if budget[0] <= 0:
        return "..."
    budget[0] -= 1
    if isinstance(value, str) and len(value) > MAX_TEXT:
        return value[:MAX_TEXT] + "..."
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if depth < MAX_DEPTH:
        if isinstance(value, dict):
            items = list(value.items())[:MAX_ITEMS]
            return {str(k)[:MAX_KEY]: _bounded(v, budget, depth + 1) for k, v in items}
        if isinstance(value, (list, tuple)):
            return [_bounded(v, budget, depth + 1) for v in value[:MAX_ITEMS]]
    return _bounded(str(value), [1], depth)


class EventBus:
    def __init__(
        self,
        *,
        history: int = HISTORY,
        queue_size: int = QUEUE_SIZE,
        now: Callable[[], str] = _now,
    ) -> None:
        self._ring: deque[dict[str, Any]] = deque(maxlen=history)
        self._subs: set[asyncio.Queue[dict[str, Any]]] = set()
        self._queue_size = queue_size
        self._now = now
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None

    def publish(self, type_: str, *, keep: bool = True, **fields: Any) -> None:
        """Record an event and send it to every subscriber. Safe from any thread. With
        `keep=False` it only goes to the pages open now and is never kept in the history
        (the skill builder's progress must not push out the Live tab's events)."""
        try:
            budget = [MAX_NODES]
            event = {k: _bounded(v, budget) for k, v in fields.items()}
            with self._lock:
                event.update(type=type_, ts=self._now(), id=next(self._ids))
                if keep:
                    self._ring.append(event)
                loop = self._loop
            if loop is None or loop.is_closed():
                return
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                self._deliver(event)
            else:
                loop.call_soon_threadsafe(self._deliver, event)
        except Exception:
            log.debug("Event %s not published", type_, exc_info=True)

    def subscribe(self) -> tuple[asyncio.Queue[dict[str, Any]], list[dict[str, Any]]]:
        """On the event loop: a queue of live events and the recent history (events in
        both share an id, so a page can skip the overlap)."""
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(self._queue_size)
        with self._lock:
            self._loop = asyncio.get_running_loop()
            self._subs.add(queue)
            return queue, list(self._ring)

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        with self._lock:
            self._subs.discard(queue)

    def recent(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._ring)

    def _deliver(self, event: dict[str, Any]) -> None:
        with self._lock:
            subs = list(self._subs)
        for queue in subs:
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                pass  # a slow page loses events; CARL never waits for it


class _NullBus:
    def publish(self, type_: str, *, keep: bool = True, **fields: Any) -> None:
        pass

    def recent(self) -> list[dict[str, Any]]:
        return []


NULL_BUS: Any = _NullBus()
