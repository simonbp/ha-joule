"""A short memory of the Joule link, written to the log when the link drops.

It keeps only the kind and time of recent events. It never stores message
contents, so no keys or passwords can end up in the log.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter, deque

_LOGGER = logging.getLogger(__name__)

TICK = 0.25
FREEZE_OVER = 0.75  # a tick this late means Home Assistant itself was stuck
KEEP_SECONDS = 60.0
MAX_EVENTS = 600
SHOW_EVENTS = 25
RECENT = 10.0


class DropRecord:
    """Remembers the last minute of one connection."""

    def __init__(self) -> None:
        """Initialize the record."""
        self._events: deque[tuple[float, str]] = deque(maxlen=MAX_EVENTS)
        self._freezes: deque[tuple[float, float]] = deque(maxlen=50)
        self._task: asyncio.Task[None] | None = None
        self._last_tick = 0.0
        self._started = 0.0
        self._unread_since: float | None = None

    def start(self) -> None:
        """Start a new record for a new connection."""
        self.stop()
        self._events.clear()
        self._freezes.clear()
        self._unread_since = None
        self._started = self._last_tick = time.monotonic()
        self._task = asyncio.create_task(self._watch_for_freezes())

    def stop(self) -> None:
        """Stop recording."""
        task, self._task = self._task, None
        if task and not task.done():
            task.cancel()

    @property
    def running(self) -> bool:
        """Return True while recording."""
        return self._task is not None

    def note(self, text: str) -> None:
        """Remember one event."""
        if self.running:
            self._events.append((time.monotonic(), text))

    def note_alert(self) -> None:
        """The Joule said a message is waiting."""
        self.note("alert")
        if self._unread_since is None:
            self._unread_since = time.monotonic()

    def note_read(self, got_data: bool) -> None:
        """We collected a message."""
        self.note("read" if got_data else "read (empty)")
        self._unread_since = None

    def summary(self) -> dict[str, int]:
        """Count what happened on this connection, by kind. For diagnostics."""
        return dict(Counter(text for _, text in self._events))

    def _note_freeze(self, now: float) -> None:
        late = now - self._last_tick - TICK
        if late >= FREEZE_OVER:
            self._freezes.append((now, late))
            self._events.append((now, f"HOME ASSISTANT WAS FROZEN for {late:.1f} s"))
        self._last_tick = now

    async def _watch_for_freezes(self) -> None:
        while True:
            await asyncio.sleep(TICK)
            self._note_freeze(time.monotonic())

    def report_drop(self) -> None:
        """Write what led up to a lost connection, then stop."""
        if not self.running:
            return
        now = time.monotonic()
        self._note_freeze(now)
        freeze = max((d for t, d in self._freezes if now - t <= RECENT), default=0.0)
        unread = now - self._unread_since if self._unread_since is not None else 0.0
        recent = [(t, e) for t, e in self._events if now - t <= KEEP_SECONDS]
        _LOGGER.warning(
            "Joule link lost after %.0f s. Home Assistant frozen in the last %.0f s: %s. "
            "Oldest unread message: %s. Freezes in this connection: %d. Lead-up: %s",
            now - self._started,
            RECENT,
            f"yes, {freeze:.1f} s" if freeze else "no",
            f"{unread:.1f} s" if unread else "none",
            len(self._freezes),
            "; ".join(f"-{now - t:.1f} {e}" for t, e in recent[-SHOW_EVENTS:]),
        )
        self.stop()
