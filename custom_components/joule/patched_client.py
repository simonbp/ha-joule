"""Local additions to joule_ble.JouleClient for the original ChefSteps Joule.

The Joule sometimes stops sending live readings while the Bluetooth link stays
up. The library asks for the readings only once, at connect, so it never
notices. This subclass notices, asks again, and drops the link if that fails.
The coordinator then reconnects.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from joule_ble import JouleClient, JouleCommandError, JouleConnectionError

_LOGGER = logging.getLogger(__name__)

# The Joule normally sends readings every second or two.
FEED_RESTART_AFTER = 10.0
FEED_DROP_AFTER = 25.0
FEED_STALE_AFTER = 30.0
FEED_CHECK_INTERVAL = 2.0
FEED_WAIT_FOR_POINT = 5.0

RESULT_NOT_FOUND = 5


class PatchedJouleClient(JouleClient):
    """JouleClient that recovers when the live readings stop."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialize the client."""
        super().__init__(*args, **kwargs)
        self._last_point: float | None = None
        self._watch_from: float = 0.0
        self._feed_restarted = False
        self._watchdog_task: asyncio.Task[None] | None = None

    @property
    def has_live_data(self) -> bool:
        """Return True if readings have arrived recently on this connection."""
        if not self.is_connected:
            return False
        if self.is_breville_profile:
            return True
        return (
            self._last_point is not None
            and time.monotonic() - self._last_point < FEED_STALE_AFTER
        )

    async def _setup_services(self, auto_start_feed: bool = True) -> None:
        """Forget the old feed, set up as usual, then watch the new feed."""
        self._last_point = None
        self._latest_feed_id = 0
        self._latest_seq_num = 0
        self._feed_ready_event.clear()
        await super()._setup_services(auto_start_feed=auto_start_feed)
        if auto_start_feed and not self._is_breville_profile:
            self._start_watchdog()

    def _handle_circulator_data_point(self, dp: Any) -> None:
        """Note the time of each reading."""
        self._last_point = time.monotonic()
        if self._feed_restarted:
            _LOGGER.warning("Joule readings are back after asking for them again")
            self._feed_restarted = False
        super()._handle_circulator_data_point(dp)

    def _handle_disconnect(self, client: Any) -> None:
        """Stop watching when the link drops."""
        self._stop_watchdog()
        super()._handle_disconnect(client)

    async def disconnect(self) -> None:
        """Stop watching, then disconnect."""
        self._stop_watchdog()
        await super().disconnect()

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
                        await client.disconnect()
                    except Exception as err:  # noqa: BLE001
                        _LOGGER.debug("Dropping the connection failed: %s", err)
                return
            if age >= FEED_RESTART_AFTER and not self._feed_restarted:
                _LOGGER.warning("No Joule readings for %.0f s; asking again", age)
                self._feed_restarted = True
                try:
                    await self._start_live_feed()
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("Asking for readings failed: %s", err)
            elif age < FEED_RESTART_AFTER:
                self._feed_restarted = False

    async def _wait_for_new_point(self) -> bool:
        """Restart the feed and wait for a reading. Return True if one came."""
        before = self._last_point
        await self._start_live_feed()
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
        await self._retry_if_feed_ended(super().stop_cook)

    async def start_cook(self, *args: Any, **kwargs: Any) -> None:
        """Start, and retry once if the feed had ended."""
        start = super().start_cook
        await self._retry_if_feed_ended(lambda: start(*args, **kwargs))
