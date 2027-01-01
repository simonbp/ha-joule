"""Reads what the original Joule remembers, a little at a time.

- Why it last stopped: soon after each stop, because it keeps only the latest.
- The times of the current cook: while it runs, because it forgets them after.
- The saved Wi-Fi networks: once a day, while it is off.
- The wear counters: once a day, while it is off, and only if somebody has
  turned on one of those sensors. This is the only reading that depends on
  which sensors are in use.

Everything here only reads, and gives way to any command.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import homeassistant.util.dt as dt_util
from joule_ble import CookState, JouleConnectionError, JouleState
from joule_ble.client import joule_pb2 as pb

from .ask import JouleInterrupted, OneQuestion

if TYPE_CHECKING:
    from .patched_client import PatchedJouleClient

_LOGGER = logging.getLogger(__name__)

SETTLE = 3.0  # after connecting, let the readings settle
STOP_DELAY = 1.0
STOP_SECOND_LOOK = 5.0  # the Joule may note the reason a little later
COOK_DELAY = 3.0
RETRY = 30.0
AFTER_INTERRUPTION = 10.0
TRIES = 3
DAY = 86400.0
HOUR = 3600.0
COUNTERS_TIMEOUT = 25.0  # 34 counters, one every 0.25 s
CLOCK_MARGIN = 5.0  # seconds

STOPPED_BY_HA = "home_assistant"
NOT_RECORDED = "not_recorded"
OTHER_REASON = "other"
REASONS = {
    pb.BUTTON_PRESSED: "button_pressed",
    pb.LOW_WATER_LEVEL: "low_water",
    pb.TIPPED_OVER: "tipped_over",
    pb.OVERHEATING: "overheating",
    pb.POWER_LOSS: "power_loss",
    pb.STUCK_MOTOR: "stuck_motor",
    pb.BAD_MOTOR: "bad_motor",
    pb.BAD_HEATER: "bad_heater",
    pb.HEATER_THERMISTOR: "heater_thermistor",
    pb.BATH_THERMISTOR: "bath_thermistor",
    pb.PRESSURE_SENSOR: "pressure_sensor",
    pb.ACCELEROMETER: "accelerometer",
    pb.FIRMWARE_CRASH: "firmware_crash",
    pb.HARDWARE_FAILURE: "hardware_failure",
}
STOP_OPTIONS = [STOPPED_BY_HA, *REASONS.values(), OTHER_REASON, NOT_RECORDED]

COOK_TIMES = {
    "cook_started": "programStartedTimestamp",
    "water_ready": "setPointReachedTimestamp",
    "food_added": "dropFoodTimestamp",
    "cook_finished": "cookFinishedTimestamp",
}


def _request(name: str) -> Any:
    msg = pb.StreamMessage()
    getattr(msg, name).SetInParent()
    return msg


def _same(old: datetime | None, new: datetime | None) -> datetime | None:
    """Keep the old time if the new one differs only by rounding."""
    if old and new and abs((new - old).total_seconds()) <= CLOCK_MARGIN:
        return old
    return new


class Reports:
    """What the Joule told us, and when to ask again. None means: can't tell."""

    def __init__(
        self, client: PatchedJouleClient, on_change: Callable[[], None]
    ) -> None:
        """Initialize."""
        self._client = client
        self._on_change = on_change
        self.stop_reason: str | None = None
        self.stop_time: datetime | None = None
        self.cook: dict[str, datetime | None] = {}
        self.wifi: dict[str, Any] | None = None
        self.counters: dict[int, float] = {}
        self.counters_wanted: set[str] = set()

        self._link: Any = None
        self._link_at = 0.0
        self._running: bool | None = None
        self._had_error = False
        self._step: CookState | None = None
        self._last_running: float | None = None
        self._stop_seen = False  # we know that a cook ended
        self._stop_looks = 0
        self._last_event: tuple[int, int, int] | None = None
        self.stop_is_current = False  # nothing has started since that stop
        self._stopped_by_us = False

        self._due: dict[str, float] = {"wifi": 0.0, "counters": 0.0}
        self._tries: dict[str, int] = {}
        self._task: asyncio.Task[None] | None = None

    def note_stop_command(self) -> None:
        """Home Assistant stopped the Joule. The Joule doesn't record that."""
        self._stopped_by_us = True

    def set_wifi(self, wifi: dict[str, Any] | None) -> None:
        """Keep a fresh answer, or ask again if there is none."""
        self.wifi = wifi
        self._tries.pop("wifi", None)
        self._due["wifi"] = time.monotonic() + DAY if wifi else 0.0
        self._on_change()

    async def unload(self) -> None:
        """Stop."""
        if self._task and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    def update(self, state: JouleState) -> None:
        """Look at a reading. Decide what to ask, and ask one thing."""
        client = self._client
        if client.is_breville_profile or not client.has_live_data:
            return
        now = time.monotonic()
        running = state.is_cooking
        new_link = client._client is not self._link
        if new_link:
            self._link = client._client
            self._link_at = now
            self._plan("cook" if running else "stop", now)

        if running:
            self._due.pop("stop", None)
            self._stop_seen = False
            self.stop_is_current = False
            if not self._running:
                self.cook = {}
                self._stopped_by_us = False
            if not self._running or state.program_step != self._step:
                self._plan("cook", now + COOK_DELAY)
            self._last_running = now
        else:
            self._due.pop("cook", None)
            if self._running:
                # Until we know the new reason, don't show the old one.
                self._stop_seen = True
                self.stop_reason = None
                seen_live = now - (self._last_running or 0.0) < 10.0
                self.stop_time = self._at(0.0) if seen_live else None
            if self._running or (state.has_error and not self._had_error):
                self._stop_looks = 0
                self._plan("stop", now + STOP_DELAY)
        self._running = running
        self._step = state.program_step
        self._had_error = state.has_error

        if now - self._link_at < SETTLE or client.check_running:
            return
        if self._task and not self._task.done():
            return
        for name in ("stop", "cook", "wifi", "counters"):
            if self._due.get(name, now + 1) > now:
                continue
            if running != (name == "cook"):
                continue
            if name == "counters" and not self.counters_wanted:
                continue
            self._task = asyncio.create_task(self._ask(name))
            return

    def _plan(self, name: str, when: float) -> None:
        self._due[name] = when
        self._tries[name] = 0

    async def _ask(self, name: str) -> None:
        """Ask one thing; try again later if that fails, but not for ever."""
        planned = self._due.pop(name, None)
        try:
            await getattr(self, f"_read_{name}")()
        except JouleConnectionError as err:
            if name in self._due:
                return  # planned again meanwhile
            now = time.monotonic()
            if isinstance(err, JouleInterrupted):
                self._due[name] = now + AFTER_INTERRUPTION
                return
            tries = self._tries[name] = self._tries.get(name, 0) + 1
            if tries < TRIES:
                self._due[name] = now + RETRY * tries
                return
            self._tries[name] = 0
            _LOGGER.warning("Can't read from the Joule (%s): %s", name, err)
            if name in ("wifi", "counters"):
                self._due[name] = now + HOUR
            if name == "wifi":
                self.wifi = None
        except Exception:
            _LOGGER.exception("Reading from the Joule failed (%s, %s)", name, planned)
            if name in ("wifi", "counters"):
                self._due[name] = time.monotonic() + DAY
        else:
            self._tries[name] = 0
        self._on_change()

    async def _one(self, request: str, reply: str, **kwargs: Any) -> list[Any]:
        return await self._client.run_questions(
            OneQuestion(
                self._client, _request(request), reply, background=True, **kwargs
            )
        )

    # Times. The Joule's own clock can be weeks off, so only its differences
    # are used: how long ago something happened.

    def _age(self, stamp: int) -> float | None:
        """Return how many seconds ago this was, or None if we can't tell."""
        clock = self._client.joule_clock
        if not stamp or not clock:
            return None
        age = clock + (time.monotonic() - self._client.joule_clock_at) - stamp
        return max(age, 0.0) if age >= -CLOCK_MARGIN else None

    @staticmethod
    def _at(age: float | None) -> datetime | None:
        if age is None:
            return None
        return (dt_util.utcnow() - timedelta(seconds=age)).replace(microsecond=0)

    async def _read_stop(self) -> None:
        """Read why the Joule stopped, and check that it is about this stop."""
        reply = (await self._one("listRecentEventsRequest", "listRecentEventsReply"))[-1]
        known, event = self._last_event, None
        age = self._age(reply.eventTimestamp)
        if reply.eventType != pb.NO_EVENT:
            event = (reply.eventType, reply.eventReason, reply.eventTimestamp)
        if event is None or not self._stop_seen:
            is_new = event is not None and event != known
        elif age is not None and self._last_running is not None:
            is_new = age <= time.monotonic() - self._last_running + CLOCK_MARGIN
        else:
            is_new = known is not None and event != known

        if is_new:
            self._last_event = event
            self.stop_is_current = self._stop_seen or known is not None
            self.stop_reason = REASONS.get(reply.eventReason, OTHER_REASON)
            self.stop_time = self._at(age) or (
                self.stop_time if self._stop_seen else None
            )
            self._stop_seen = False
            return
        if not self._stop_seen:
            return
        self._stop_looks += 1
        if self._stop_looks < 2:
            self._due["stop"] = time.monotonic() + STOP_SECOND_LOOK
            return
        self._last_event = event
        self._stop_seen = False
        if self._stopped_by_us:
            self.stop_reason = STOPPED_BY_HA
        elif event is None or age is not None:
            self.stop_reason = NOT_RECORDED
        # Otherwise there is an event, but we can't tell if it is this one.

    async def _read_cook(self) -> None:
        """Read when this cook started, got hot, and so on."""
        reply = (
            await self._one(
                "getCookEventsRequest", "getCookEventsReply", while_running=True
            )
        )[-1]
        if reply.result != pb.CS_SUCCESS:
            raise JouleConnectionError(f"no cook times (code {reply.result})")
        self.cook = {
            key: _same(
                self.cook.get(key), self._at(self._age(getattr(reply.cookEvents, field)))
            )
            for key, field in COOK_TIMES.items()
        }

    async def _read_wifi(self) -> None:
        """Read which Wi-Fi networks are saved."""
        self.wifi = await self._client.saved_wifi(background=True)
        self._due["wifi"] = time.monotonic() + DAY

    async def _read_counters(self) -> None:
        """Read the wear counters. All of them, or none."""
        replies = await self._one(
            "getUsageDataRequest", "getUsageDataReply", timeout=COUNTERS_TIMEOUT
        )
        if replies[-1].result != pb.CS_SUCCESS:
            raise JouleConnectionError(f"no counters (code {replies[-1].result})")
        self.counters = {
            r.metric.key: (
                r.metric.value.floatValue
                if r.metric.value.HasField("floatValue")
                else r.metric.value.intValue
            )
            for r in replies
            if r.HasField("metric")
        }
        self._due["counters"] = time.monotonic() + DAY
