"""Local additions to joule_ble.JouleClient for the original ChefSteps Joule.

The Joule sometimes stops sending live readings while the Bluetooth link stays
up. The library asks for the readings only once, at connect, so it never
notices. This subclass notices, asks again, and drops the link if that fails.
The coordinator then reconnects.

The Joule keeps an old feed open for up to 15 s after the link drops. The
library reuses one stream number for everything, so a login after a quick
reconnect was lost in that old feed, and the Joule hung up 30 s later. Here,
each connection and each new feed gets its own stream number.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections import deque
from typing import Any

from joule_ble import (
    CookState,
    JouleAuthenticationError,
    JouleClient,
    JouleCommandError,
    JouleConnectionError,
    JouleTimeoutError,
)
from joule_ble.client import joule_pb2
from joule_ble.const import UUID_BREVILLE_SERVICE

from .ask import JouleInterrupted, OneQuestion, Questions
from .drop_record import DropRecord
from .light_show import CancelLight, ShowLight
from .restart import RestartJoule
from .wifi import SavedWifi

_LOGGER = logging.getLogger(__name__)

# The Joule normally sends readings every second or two.
FEED_RESTART_AFTER = 10.0
FEED_DROP_AFTER = 25.0
FEED_STALE_AFTER = 30.0
FEED_CHECK_INTERVAL = 2.0
FEED_WAIT_FOR_POINT = 5.0
DROP_TIMEOUT = 10.0

RESULT_NOT_FOUND = 5
LATE_READING = 5.0  # seconds after a start in which "off" may be old news


class PatchedJouleClient(JouleClient):
    """JouleClient that recovers when the live readings stop."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialize the client."""
        super().__init__(*args, **kwargs)
        self._last_point: float | None = None
        self._watch_from: float = 0.0
        self._feed_restarted = False
        self._watchdog_task: asyncio.Task[None] | None = None
        self.check: Questions | None = None  # what we ask now
        self.record = DropRecord()
        self._got_message = False
        self.air_pressure: float | None = None  # hPa
        self._raw_step: int | None = None  # the last one the Joule sent
        self._old_handles: deque[int] = deque(maxlen=16)
        self._handles_to_end: list[int] = []
        self._setting_up = False
        self._login_timed_out = False
        self.joule_clock: int | None = None  # its own idea of the time
        self.joule_clock_at = 0.0  # when we heard that
        self.readings_received = 0
        self.login_refusals = 0  # in a row
        self.timer_in_joule = False  # the Joule has the cook time of this cook
        self._offer_cook_time = False
        self._started_at = float("-inf")
        self._delay_seconds = 0
        self._holding_temp_c = 0.0

    def _use_new_handle(self) -> None:
        """Give what follows its own stream number; close the old one later."""
        old = self._stream_handle
        self._old_handles.append(old)
        self._handles_to_end.append(old)
        while self._stream_handle in self._old_handles:
            self._stream_handle = random.randint(1, 2**31 - 1)

    async def authenticate(self, *args: Any, **kwargs: Any) -> bool:
        """Log in. If the Joule doesn't answer, try once more on a new stream."""
        try:
            return await self._login(*args, **kwargs)
        except JouleTimeoutError:
            if self._is_breville_profile or not self.is_connected:
                raise
        _LOGGER.warning("The Joule did not answer the login; trying once more")
        self._use_new_handle()
        try:
            return await self._login(*args, **kwargs)
        except JouleTimeoutError:
            self._login_timed_out = True
            raise

    async def _login(self, *args: Any, **kwargs: Any) -> bool:
        """Log in, and count how often the Joule refuses our key."""
        try:
            result = await super().authenticate(*args, **kwargs)
        except JouleAuthenticationError:
            self.login_refusals += 1
            raise
        self.login_refusals = 0
        return result

    async def identify(self) -> Any:
        """Identify, unless the login just failed: the link is no use then."""
        if self._setting_up and self._login_timed_out:
            return self._device_info
        return await super().identify()

    async def _start_live_feed(self) -> None:
        """Close streams we no longer use, then ask for readings."""
        if self._setting_up and self._login_timed_out:
            return
        if not self._is_breville_profile:
            handles, self._handles_to_end = self._handles_to_end, []
            for handle in handles:
                msg = joule_pb2.StreamMessage()
                msg.handle = handle
                msg.end = True
                await self._send_message(msg, expected_reply=None)
        await super()._start_live_feed()

    async def _restart_live_feed(self) -> None:
        """Ask for readings again, on a new stream."""
        if not self._is_breville_profile:
            self._use_new_handle()
        await self._start_live_feed()

    async def _send_message(self, msg: Any, *args: Any, **kwargs: Any) -> Any:
        """Send, and remember only what kind of message it was."""
        kinds = [
            f.name
            for f, _ in msg.ListFields()
            if f.name not in ("handle", "senderAddress", "recipientAddress")
        ]
        self.record.note("sent " + "+".join(kinds))
        if not self._is_breville_profile:
            self._add_cook_time(msg)
        return await super()._send_message(msg, *args, **kwargs)

    def _add_cook_time(self, msg: Any) -> None:
        """Give the Joule the cook time where the library leaves it out.

        - At the start, so that the Joule runs the timer itself.
        - With a new target while the timer runs. Without it, the Joule ends
          the timer at once.
        """
        if msg.HasField("startProgramRequest"):
            self.timer_in_joule = False
            program = msg.startProgramRequest.circulatorProgram
            if self._delay_seconds:
                program.delayedStart = self._delay_seconds
            if self._holding_temp_c:
                program.holdingTemperature = self._holding_temp_c
            if self._offer_cook_time and self._pending_cook_time_seconds > 0:
                program.programType = joule_pb2.AUTOMATIC
                program.cookTime = self._pending_cook_time_seconds
                self.timer_in_joule = True
        elif msg.HasField("updateProgramRequest"):
            update = msg.updateProgramRequest
            if update.HasField("cookTime") or not self._state.time_remaining_seconds:
                return
            if not self._state.cook_time_seconds:
                raise JouleCommandError(
                    "The target did not change. Home Assistant does not know the "
                    "cook time, and the change would end the timer"
                )
            update.cookTime = int(self._state.cook_time_seconds)

    def _handle_notification(self, characteristic: Any, data: bytearray) -> None:
        """Note the alert, then handle it as usual."""
        self.record.note_alert()
        if self._is_breville_profile and bytes(data[:1]) in (b"{", b"["):
            # A Turbo can use a format that the library does not read.
            self.record.note("message that looks like JSON")
        super()._handle_notification(characteristic, data)

    async def _read_chefsteps_stream(self) -> None:
        """Collect a message, and remember a read that brought nothing."""
        self._got_message = False
        await super()._read_chefsteps_stream()
        if not self._got_message and self.is_connected:
            self.record.note_read(False)

    @property
    def check_running(self) -> bool:
        """Return True while we ask questions."""
        return self.check is not None and self.check.running

    def _start_questions(self, questions: Questions) -> None:
        """Start asking questions. Only while the Joule is surely off."""
        if self.check_running:
            raise JouleConnectionError("Another request is still running")
        if self.is_breville_profile:
            raise JouleConnectionError("This works only on the original Joule")
        if not self.has_live_data:
            raise JouleConnectionError("No live readings from the Joule")
        if self.state.is_cooking and not questions.while_running:
            raise JouleConnectionError("The Joule is running. Turn it off first")
        self.check = questions
        questions.start()

    async def make_room(self) -> None:
        """Stop a background question, so that something else can be asked."""
        if self.check_running and self.check.background:
            await self.check.stop("something else came first")

    async def run_questions(self, job: Questions) -> Any:
        """Run questions and return their result."""
        if not job.background:
            await self.make_room()
        self._start_questions(job)
        assert job.task is not None
        try:
            await asyncio.wait([job.task])
        except asyncio.CancelledError:
            await job.stop("no longer needed")
            raise
        if job.task.cancelled():
            raise JouleInterrupted("Stopped early because the Joule was needed")
        return job.task.result()

    async def display_light(
        self, color: int, pattern: int, milliseconds: int
    ) -> None:
        """Show a light for a limited time. The Joule then shows its own again."""
        await self.run_questions(ShowLight(self, color, pattern, milliseconds))

    async def cancel_light(self) -> None:
        """End our light now. The Joule then shows its own again."""
        await self.run_questions(CancelLight(self))

    @property
    def waiting_cook_time(self) -> int:
        """Return the cook time that the Joule gets when food is added, or 0."""
        return self._pending_cook_time_seconds

    @property
    def timer_started(self) -> bool:
        """Return True once the Joule has the cook time."""
        return self._timer_started

    def resume_cook(
        self,
        seconds: int,
        target_temp_c: float,
        timer_in_joule: bool,
        waiting: bool,
    ) -> None:
        """Know this cook again, after a restart of Home Assistant."""
        self._state.cook_time_seconds = seconds
        self.timer_in_joule = timer_in_joule
        if waiting:  # the timer has not started
            self._pending_cook_time_seconds = seconds
        if self._state.target_temp_c is None:
            self._state.target_temp_c = target_temp_c

    async def rename(self, name: str) -> None:
        """Save a new name in the Joule."""
        msg = joule_pb2.StreamMessage()
        msg.renameCirculatorRequest.name = name
        reply = (
            await self.run_questions(OneQuestion(self, msg, "renameCirculatorReply"))
        )[-1]
        if reply.result != joule_pb2.CS_SUCCESS:
            raise JouleCommandError(
                f"The Joule refused the name (code {reply.result})", reply.result
            )
        self._device_info.name = reply.name or name

    async def restart(self) -> None:
        """Restart the Joule. Returns when it has dropped the link."""
        await self.run_questions(RestartJoule(self))

    async def saved_wifi(
        self, forget: bool | set[str] = False, background: bool = False
    ) -> dict[str, Any]:
        """Return the saved Wi-Fi networks; forget all or some first if asked."""
        job = SavedWifi(self, forget, background)
        try:
            return await self.run_questions(job)
        except JouleInterrupted as err:
            if background:
                raise
            raise job._fail(str(err)) from err

    async def stop_check(self, reason: str) -> None:
        """Stop asking, if we ask something."""
        if self.check is not None:
            await self.check.stop(reason)

    def _process_stream_message(self, msg: Any) -> None:
        """Let the open question see its reply."""
        if self.check_running:
            self.check.handle_message(msg)
        self._got_message = True
        self.record.note_read(True)
        if (
            msg.HasField("circulatorDataPoint")
            and msg.HasField("handle")
            and msg.handle in self._old_handles
        ):
            # Left over from an earlier feed. Its feed number no longer works
            # for commands, so wait for a reading from the current feed.
            return
        super()._process_stream_message(msg)

    @property
    def has_live_data(self) -> bool:
        """Return True if readings have arrived recently on this connection."""
        if not self.is_connected:
            return False
        if self.is_breville_profile:
            # How often a Turbo sends readings is not known.
            return self._last_point is not None
        return (
            self._last_point is not None
            and time.monotonic() - self._last_point < FEED_STALE_AFTER
        )

    async def _setup_services(self, auto_start_feed: bool = True) -> None:
        """Forget the old feed, set up as usual, then watch the new feed."""
        self._last_point = None
        self.joule_clock = None
        self._latest_feed_id = 0
        self._latest_seq_num = 0
        self._feed_ready_event.clear()
        client = self._client
        if client and not client.services.get_service(UUID_BREVILLE_SERVICE):
            self._use_new_handle()
        self.record.start()
        self._login_timed_out = False
        self._setting_up = True
        try:
            await super()._setup_services(auto_start_feed=auto_start_feed)
        finally:
            self._setting_up = False
        if self._login_timed_out:
            # The Joule would hang up in 30 s anyway. Start again now.
            raise JouleConnectionError("The Joule did not answer the login")
        if auto_start_feed and not self._is_breville_profile:
            self._start_watchdog()

    def _handle_circulator_data_point(self, dp: Any) -> None:
        """Note the time of each reading."""
        self.readings_received += 1
        self._last_point = time.monotonic()
        if dp.timestamp:
            self.joule_clock = dp.timestamp
            self.joule_clock_at = self._last_point
        if self._feed_restarted:
            _LOGGER.warning("Joule readings are back after asking for them again")
            self._feed_restarted = False
        if dp.HasField("pressure") and (
            self.air_pressure is None or abs(dp.pressure - self.air_pressure) >= 1
        ):
            self.air_pressure = dp.pressure  # leave out the small changes
        if dp.programStep != self._raw_step:
            self._raw_step = dp.programStep
            _LOGGER.debug("Joule reading: %s", str(dp).replace("\n", " "))
        if dp.HasField("programStep"):
            if dp.programStep == joule_pb2.WAIT_FOR_FOOD:
                # It waits only if it has the cook time, whoever started it.
                self.timer_in_joule = True
        if not self._is_breville_profile:
            self._fill_in(dp)
        # The library takes any reading with time left as "the new target is
        # accepted". While the timer already runs, that says nothing.
        waiting = None
        if not self._is_breville_profile and self._state.time_remaining_seconds:
            waiting = self._response_futures.pop("updateProgramReply", None)
        try:
            super()._handle_circulator_data_point(dp)
        finally:
            if waiting is not None:
                self._response_futures["updateProgramReply"] = waiting

    def _fill_in(self, dp: Any) -> None:
        """Add what the original Joule leaves out because it is zero.

        It names its step only while it runs or after it stopped with an error,
        and it never says "no error". The library keeps the last value then, so
        a Joule that stopped by itself would still seem to run.
        """
        if not dp.HasField("errorState"):
            dp.errorState = joule_pb2.NO_ERROR
        if not dp.HasField("motorFaultFlag"):
            dp.motorFaultFlag = 0
        if dp.programStep != joule_pb2.UNKNOWN:
            if dp.programStep == joule_pb2.ERROR and not dp.timeRemaining:
                self._state.time_remaining_seconds = None
            return
        dp.ClearField("programStep")
        if time.monotonic() - self._started_at <= LATE_READING:
            return  # may be from before the start
        # Off. Forget the old cook, so that nothing of it is used for a cook
        # that we don't start.
        self._pending_cook_time_seconds = 0
        self._timer_started = False
        self.timer_in_joule = False
        self._state.program_step = CookState.IDLE
        self._state.target_temp_c = None
        self._state.cook_time_seconds = None
        self._state.time_remaining_seconds = None
        dp.ClearField("timeRemaining")

    def _handle_disconnect(self, client: Any) -> None:
        """Stop watching when the link drops."""
        if client is not self._client and self.is_connected:
            _LOGGER.debug("An old connection closed; the current one is fine")
            return
        self.record.report_drop()
        self._stop_watchdog()
        if self.check_running:
            self.check.note_drop()
        super()._handle_disconnect(client)

    async def disconnect(self) -> None:
        """Stop watching, then disconnect."""
        self.record.stop()
        await self.stop_check("disconnecting")
        self._stop_watchdog()
        timer = self._pending_cook_time_seconds, self._timer_started
        await super().disconnect()
        if self._state.is_cooking:
            # Only the link ends, for example when a login fails. The cook goes
            # on, and the Joule may not have the cook time.
            self._pending_cook_time_seconds, self._timer_started = timer

    def _start_watchdog(self) -> None:
        self._stop_watchdog()
        self._watch_from = time.monotonic()
        self._feed_restarted = False
        self._watchdog_task = asyncio.create_task(self._watchdog_loop())

    def _stop_watchdog(self) -> None:
        task, self._watchdog_task = self._watchdog_task, None
        if task and not task.done() and task is not asyncio.current_task():
            task.cancel()

    async def _watchdog_loop(self) -> None:
        """Ask for the readings again if they stop, then drop the link."""
        while self.is_connected:
            await asyncio.sleep(FEED_CHECK_INTERVAL)
            age = time.monotonic() - max(self._last_point or 0.0, self._watch_from)
            if age >= FEED_DROP_AFTER:
                _LOGGER.warning(
                    "No Joule readings for %.0f s; dropping the connection", age
                )
                # Drop only the link. The saved target and cook time survive,
                # and the next advertisement makes the coordinator reconnect.
                client = self._client
                if client:
                    try:
                        async with asyncio.timeout(DROP_TIMEOUT):
                            await client.disconnect()
                    except Exception as err:  # noqa: BLE001
                        # Still connected, without readings: try again.
                        _LOGGER.warning("Dropping the connection failed: %s", err)
                        continue
                return
            if age >= FEED_RESTART_AFTER and not self._feed_restarted:
                _LOGGER.warning("No Joule readings for %.0f s; asking again", age)
                self._feed_restarted = True
                try:
                    await self._restart_live_feed()
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("Asking for readings failed: %s", err)
            elif age < FEED_RESTART_AFTER:
                self._feed_restarted = False

    async def _wait_for_new_point(self) -> bool:
        """Restart the feed and wait for a reading. Return True if one came."""
        before = self._last_point
        await self._restart_live_feed()
        deadline = time.monotonic() + FEED_WAIT_FOR_POINT
        while time.monotonic() < deadline:
            await asyncio.sleep(0.1)
            if self._last_point != before:
                return True
        return False

    async def _retry_if_feed_ended(self, command: Any) -> None:
        """Run a command; if the Joule no longer knows the feed, retry once."""
        try:
            await command()
        except JouleCommandError as err:
            if self._is_breville_profile or err.result_code != RESULT_NOT_FOUND:
                raise
            _LOGGER.warning("Joule refused a command (feed ended); retrying once")
            if not await self._wait_for_new_point():
                client = self._client
                if client:
                    await client.disconnect()
                raise JouleConnectionError(
                    "Joule stopped sending readings; reconnecting"
                ) from err
            await command()

    async def stop_cook(self) -> None:
        """Stop, and retry once if the feed had ended."""
        await self.stop_check("a stop was requested")
        # Pairing waits up to 30 s for the top button, and a stop can't wait.
        pairing = self._response_futures.pop("startKeyExchangeReply", None)
        if pairing is not None and not pairing.done():
            pairing.set_exception(
                JouleInterrupted("Pairing ended because the Joule was stopped")
            )
        await self._retry_if_feed_ended(super().stop_cook)

    async def start_cook(self, *args: Any, **kwargs: Any) -> None:
        """Start, and retry once if the feed had ended."""
        await self.stop_check("a start was requested")
        start = super().start_cook

        async def run() -> None:
            self._started_at = time.monotonic()
            await start(*args, **kwargs)
            self._started_at = time.monotonic()

        self._offer_cook_time = not self._is_breville_profile
        # The library leaves these out for the original Joule.
        self._delay_seconds = int(kwargs.get("delayed_start_seconds", 0))
        self._holding_temp_c = float(kwargs.get("holding_temp_c", 0.0))
        try:
            await self._retry_if_feed_ended(run)
        except JouleCommandError as err:
            if (
                not self.timer_in_joule
                or self._delay_seconds
                or self._holding_temp_c
            ):
                raise
            _LOGGER.warning(
                "The Joule refused to keep the cook time (code %s). "
                "Home Assistant keeps it until food is added",
                err.result_code,
            )
            self._offer_cook_time = False
            await self._retry_if_feed_ended(run)

    async def drop_food(self) -> None:
        """Food is in. If the Joule has the cook time, only tell it that."""
        if self._is_breville_profile or not self.timer_in_joule:
            await super().drop_food()
            return
        # With a cook time here, the library would send it once more.
        seconds, self._pending_cook_time_seconds = self._pending_cook_time_seconds, 0
        try:
            await super().drop_food()
        except BaseException:
            self._pending_cook_time_seconds = seconds
            raise
