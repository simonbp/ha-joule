"""Reads what the original Joule remembers, a little at a time.

- Why it last stopped: soon after each stop, because it keeps only the latest.
- The times of the current cook: while it runs, because it forgets them after.
- Its highest temperature: after each connection.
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
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import homeassistant.util.dt as dt_util
from joule_ble import CookState, JouleConnectionError, JouleState
from joule_ble.client import joule_pb2 as pb

from .ask import NOT_SUPPORTED, JouleInterrupted, OneQuestion
from .const import MAX_TEMP_NOT_TOLD_C, MIN_TEMP_C
from .last_restart import LastRestart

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
SAME_COOK = 30.0  # seconds between two readings of the same start time
POWER_LOSS = "power_loss"
CLOCK_WRAP = 2**32  # its clock counts milliseconds since power-up

STOPPED_BY_HA = "home_assistant"
NOT_RECORDED = "not_recorded"
OTHER_REASON = "other"
REASONS = {
    pb.BUTTON_PRESSED: "button_pressed",
    pb.LOW_WATER_LEVEL: "low_water",
    pb.TIPPED_OVER: "tipped_over",
    pb.OVERHEATING: "overheating",
    pb.POWER_LOSS: POWER_LOSS,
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


@dataclass
class RunningCook:
    """The cook that runs now. The Joule does not tell its target or cook time."""

    seconds: int
    target_temp_c: float
    started: datetime | None
    timer_in_joule: bool = False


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
        self.max_temp_c: float | None = None  # it depends on the air pressure
        self.last_restart = LastRestart()

        self._link: Any = None
        self._link_at = 0.0
        self._running: bool | None = None
        self._had_error = False
        self._step: CookState | None = None
        self._last_running: float | None = None
        self._remaining: int | None = None
        self._asking: str | None = None
        self._stop_seen = False  # we know that a cook ended
        self._stop_looks = 0
        self._last_event: tuple[int, ...] | None = None
        self.stop_is_current = False  # nothing has started since that stop
        self._stopped_by_us = False
        self.running_cook: RunningCook | None = None  # saved across restarts
        self._cook_start: datetime | None = None  # of the latest cook
        self._seen_running: datetime | None = None

        self._due: dict[str, float] = {"wifi": 0.0, "counters": 0.0}
        self._tries: dict[str, int] = {}
        self._task: asyncio.Task[None] | None = None

    @property
    def finding_cause(self) -> bool:
        """Return True while we still have to ask why it stopped."""
        return "stop" in self._due or self._asking == "stop"

    @property
    def time_without_power(self) -> timedelta | None:
        """Return how long the power was off, if that ended the last cook."""
        back = self.last_restart.time
        if (
            self.stop_reason != POWER_LOSS
            or not self.stop_is_current
            or self.stop_time is None
            or back is None
        ):
            return None
        return max(back - self.stop_time, timedelta(0))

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
        if client.joule_clock:
            self.last_restart.update(dt_util.utcnow(), client.joule_clock)
        running = state.is_cooking
        new_link = client._client is not self._link
        if new_link:
            self._link = client._client
            self._link_at = now
            self._plan("cook" if running else "stop", now)
            self._plan("limit", now)

        if running:
            self._due.pop("stop", None)
            self._stop_seen = False
            self.stop_is_current = False
            self._seen_running = dt_util.utcnow()
            if not self._running:
                self.cook = {}
                self._cook_start = None
                self._stopped_by_us = False
                self._remaining = None
            elif not new_link:
                self._note_moments(state, now)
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
        self._remaining = state.time_remaining_seconds
        self._step = state.program_step
        self._had_error = state.has_error
        self._keep_cook(state)

        if now - self._link_at < SETTLE or client.check_running:
            return
        if self._task and not self._task.done():
            return
        for name in ("stop", "cook", "limit", "wifi", "counters"):
            if self._due.get(name, now + 1) > now:
                continue
            if name != "limit" and running != (name == "cook"):
                continue
            if name == "counters" and not self.counters_wanted:
                continue
            self._task = asyncio.create_task(self._ask(name))
            return

    def _keep_cook(self, state: JouleState) -> None:
        """Keep the target and the cook time, also through a restart.

        After a restart, use them only if the Joule says it is the same cook.
        """
        client, kept = self._client, self.running_cook
        started = self.cook.get("cook_started")
        if started is not None and state.is_cooking:
            self._cook_start = started
        elif kept is not None and kept.started is not None and self._cook_start is None:
            self._cook_start = kept.started  # from before a restart
        if not state.is_cooking or self.cook.get("cook_finished"):
            self.running_cook = None
        elif state.cook_time_seconds:
            if state.target_temp_c is not None:
                self.running_cook = RunningCook(
                    state.cook_time_seconds,
                    state.target_temp_c,
                    started,
                    client.timer_in_joule,
                )
        elif kept is not None and started is not None:
            if (
                kept.started is None
                or abs((started - kept.started).total_seconds()) > SAME_COOK
            ):
                _LOGGER.warning(
                    "Another cook runs now, so the saved cook time is not used"
                )
                self.running_cook = None
                return
            _LOGGER.info("The cook time is known again after a restart")
            waiting = not (
                client.timer_started
                or state.time_remaining_seconds
                or self.cook.get("food_added")
            )
            client.resume_cook(
                kept.seconds, kept.target_temp_c, kept.timer_in_joule, waiting
            )

    def _note_moments(self, state: JouleState, now: float) -> None:
        """Note what we see happen. The Joule never tells when food was added."""
        if state.program_step != CookState.COOKING:
            return
        if self._step == CookState.WAITING_FOR_FOOD:
            self.cook = {**self.cook, "food_added": self._at(0.0)}
        elif self._step == CookState.COOKING and (
            self._remaining and not state.time_remaining_seconds
        ):
            # The timer ended. The Joule holds the temperature and keeps
            # saying "cooking", so nothing else shows this.
            self.cook = {**self.cook, "cook_finished": self._at(0.0)}
            self._plan("cook", now + COOK_DELAY)

    def _plan(self, name: str, when: float) -> None:
        self._due[name] = when
        self._tries[name] = 0

    async def _ask(self, name: str) -> None:
        """Ask one thing; try again later if that fails, but not for ever."""
        planned = self._due.pop(name, None)
        self._asking = name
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
        finally:
            self._asking = None
        self._on_change()

    async def _one(self, request: str, reply: str, **kwargs: Any) -> list[Any]:
        return await self._client.run_questions(
            OneQuestion(
                self._client, _request(request), reply, background=True, **kwargs
            )
        )

    async def _read_limit(self) -> None:
        """Read the highest temperature, without getting in the way."""
        await self.read_limit(background=True)

    async def read_limit(self, background: bool = False) -> None:
        """Ask the Joule for its highest temperature.

        It is lower high above the sea, because water boils sooner there.
        """
        question = OneQuestion(
            self._client,
            _request("getLimitsRequest"),
            "getLimitsReply",
            while_running=True,
            background=background,
        )
        try:
            reply = (await self._client.run_questions(question))[-1]
        except JouleConnectionError as err:
            if str(err) != NOT_SUPPORTED:
                raise
            self.max_temp_c = MAX_TEMP_NOT_TOLD_C  # old firmware
            return
        if reply.result != pb.CS_SUCCESS or not MIN_TEMP_C < reply.maxTemp <= 100.0:
            raise JouleConnectionError(
                f"The Joule gave no usable limit (code {reply.result})"
            )
        self.max_temp_c = reply.maxTemp

    # Times. The Joule's clock counts milliseconds since it got power, so only
    # differences are used: how long ago something happened.

    def _age(self, stamp: int) -> float | None:
        """Return how many seconds ago this was, or None if we can't tell."""
        clock = self._client.joule_clock
        if not stamp or not clock:
            return None
        since = (clock - stamp) % CLOCK_WRAP
        if since > CLOCK_WRAP - CLOCK_MARGIN * 1000:
            since = 0  # a moment newer than the latest reading
        return since / 1000 + time.monotonic() - self._client.joule_clock_at

    @staticmethod
    def _at(age: float | None) -> datetime | None:
        if age is None:
            return None
        return (dt_util.utcnow() - timedelta(seconds=age)).replace(microsecond=0)

    async def _read_stop(self) -> None:
        """Read why the Joule stopped.

        The Joule keeps one stop, and wipes it when a cook starts or when Home
        Assistant stops it. So a stop that we have not seen before is the latest.
        """
        reply = (await self._one("listRecentEventsRequest", "listRecentEventsReply"))[-1]
        _LOGGER.debug("Joule last stop: %s", str(reply).replace("\n", " "))
        event = None
        if reply.eventType != pb.NO_EVENT:
            event = (
                reply.eventType,
                reply.eventReason,
                reply.eventTimestamp,
                reply.feedId,
                reply.sequenceNumber,
            )
        if event is not None and event != self._last_event:
            self._last_event = event
            self.stop_is_current = True
            self.stop_reason = REASONS.get(reply.eventReason, OTHER_REASON)
            if self.stop_reason == POWER_LOSS:
                self.stop_time = self._power_loss_moment(reply.eventTimestamp)
            elif not self._stop_seen or self.stop_time is None:
                self.stop_time = await self._stop_moment(reply.eventTimestamp)
            self._stop_seen = False
            return
        if not self._stop_seen:
            return
        self._stop_looks += 1
        if self._stop_looks < 2:
            self._due["stop"] = time.monotonic() + STOP_SECOND_LOOK
            return
        self._stop_seen = False
        self.stop_reason = STOPPED_BY_HA if self._stopped_by_us else NOT_RECORDED

    async def _stop_moment(self, after_start: int) -> datetime | None:
        """Return when it stopped. The Joule counts that from the cook's start."""
        try:
            times = await self._ask_cook_times()
        except JouleConnectionError:
            return None
        age = self._age(times.programStartedTimestamp) if times else None
        if age is None or age < after_start / 1000 - CLOCK_MARGIN:
            return None
        return self._at(max(age - after_start / 1000, 0.0))

    def _power_loss_moment(self, after_start: int) -> datetime | None:
        """Return about when the power went off, or None if we can't tell.

        The Joule forgets when the cook started, but we may know it. It saves
        how long the cook ran about once a minute, so this can be a little early.
        """
        start, back = self._cook_start, self.last_restart.time
        if start is None or back is None:
            return None
        when = start + timedelta(milliseconds=after_start)
        if self._seen_running is not None:
            when = max(when, self._seen_running)
        if when > back + timedelta(seconds=CLOCK_MARGIN):
            return None  # this does not fit together
        return min(when, back).replace(microsecond=0)

    async def _ask_cook_times(self, **kwargs: Any) -> Any:
        """Return the Joule's times for this cook, or None if it has none."""
        reply = (await self._one("getCookEventsRequest", "getCookEventsReply", **kwargs))[-1]
        _LOGGER.debug("Joule cook times: %s", str(reply).replace("\n", " "))
        return reply.cookEvents if reply.result == pb.CS_SUCCESS else None

    async def _read_cook(self) -> None:
        """Read when this cook started, got hot, and so on."""
        times = await self._ask_cook_times(while_running=True)
        if times is None:
            raise JouleConnectionError("no cook times")
        new = {
            key: self._at(self._age(getattr(times, field)))
            for key, field in COOK_TIMES.items()
        }
        old, started = self.cook, self.cook.get("cook_started")
        if started and _same(started, new["cook_started"]) != started:
            old = {}  # another cook started while we were out of contact
        self.cook = {
            key: _same(old.get(key), when) or old.get(key) for key, when in new.items()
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
