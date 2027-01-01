"""When the original Joule last got power or restarted.

Its clock counts milliseconds since then, and starts again from zero after
49.7 days. So one moment alone is not enough: a saved time shows whether the
Joule restarted, or only its clock went around.
"""

from __future__ import annotations

from datetime import datetime, timedelta

CLOCK_WRAP_MS = 2**32
CLOCK_WRAP = timedelta(milliseconds=CLOCK_WRAP_MS)
MARGIN = timedelta(seconds=60)  # slow readings, and clocks that differ a little


class LastRestart:
    """Keep one steady time, and change it only after a real restart."""

    def __init__(self) -> None:
        """Initialize."""
        self.time: datetime | None = None  # the time to show
        self.latest: datetime | None = None  # the same moment, measured last

    def restore(self, time: datetime, latest: datetime) -> None:
        """Use the times from before a restart of Home Assistant."""
        if self.time is None:
            self.time, self.latest = time, latest
        elif self._same_start(latest, self.latest):
            self.time = time  # readings came first, but it is the same start

    def update(self, now: datetime, clock: int) -> None:
        """Use a reading: the Joule's clock, in milliseconds."""
        start = now - timedelta(milliseconds=clock)
        if self.latest is not None and self._same_start(self.latest, start):
            # Follow slow differences between the clocks, but show one time.
            turns = round((start - self.latest) / CLOCK_WRAP)
            self.latest = start - turns * CLOCK_WRAP
            return
        self.latest = start
        self.time = start.replace(microsecond=0)

    @staticmethod
    def _same_start(old: datetime, new: datetime | None) -> bool:
        """Return True if only the clock went around, or nothing changed."""
        if new is None:
            return False
        turns = round((new - old) / CLOCK_WRAP)
        return turns >= 0 and abs(new - old - turns * CLOCK_WRAP) <= MARGIN
