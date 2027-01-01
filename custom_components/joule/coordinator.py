"""DataUpdateCoordinator for ChefSteps / Breville Joule."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta
from typing import Any

from bleak.backends.device import BLEDevice
from homeassistant.components import bluetooth, persistent_notification
from homeassistant.components.bluetooth import BluetoothChange
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS, EVENT_CALL_SERVICE
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from joule_ble import (
    LIGHT_COLORS,
    LIGHT_PATTERNS,
    CookState,
    ErrorState,
    JouleClient,
    JouleConnectionError,
    JouleState,
)

from .const import (
    CONF_AFTER_TIMER,
    CONF_AUTO_START_TIMER,
    CONF_HOLD_SENT,
    CONF_HOLDING_TEMP,
    CONF_IDLE_TIMEOUT,
    CONF_LIMIT_HIGH_TEMP,
    CONF_TARGET_COOK_TIME,
    DEFAULT_AUTO_START_TIMER,
    DEFAULT_COOK_TIME_MINUTES,
    DEFAULT_HOLDING_TEMP_C,
    DEFAULT_IDLE_TIMEOUT,
    DOMAIN,
    EVENT_COOK_COMPLETED,
    EVENT_LOW_WATER,
    EVENT_WATER_AT_TEMPERATURE,
    HOLD,
    KEEP_COOKING,
    MAX_TEMP_C,
    MAX_TEMP_NO_PRESSURE_SENSOR_C,
    MAX_TEMP_NOT_TOLD_C,
    MIN_TEMP_C,
    NO_PRESSURE_SENSOR,
)
from .errors import joule_errors
from .reports import REASONS, Reports

# What to do about each fault. Short sentences, one instruction each.
FAULT_TEXT = {
    "low_water": "The Joule stopped because the water is low. Add water.",
    "tipped_over": "The Joule stopped because it tipped over. Stand it up in the water.",
    "overheating": (
        "The Joule stopped because it got too hot. It can start again by itself "
        "when it cools. To keep it off, unplug it. Let it cool for 10 minutes."
    ),
    "power_loss": (
        "The Joule stopped because it lost power. It does not start again by "
        "itself. Check the food and the plug."
    ),
    "stuck_motor": (
        "The Joule stopped because its motor turned too slowly. Unplug it. "
        "Clean the impeller. Then try again."
    ),
    "bad_motor": (
        "The Joule stopped because its motor drew too little power. "
        "Unplug it. If this happens again, stop using it."
    ),
}

CAUSE_WAIT = 10.0  # seconds; then warn without a cause
RESTART_WAIT = 60.0  # seconds for the Joule to come back after a restart
RESTART_PAUSE = 2.0
RETRY_INTERVAL = timedelta(seconds=30)
AUTO_START_PAUSES = (5, 15, 30)  # seconds after each failed try
REFUSALS_BEFORE_PAIRING = 2  # one could be a mistake

_LOGGER = logging.getLogger(__name__)


def _duration(time_off: timedelta) -> str:
    """Return a duration in hours and minutes."""
    hours, minutes = divmod(max(round(time_off.total_seconds() / 60), 1), 60)
    parts = [f"{hours} h"] if hours else []
    if minutes:
        parts.append(f"{minutes} min")
    return " ".join(parts)


def _degrees(temp_c: float) -> str:
    """Return a temperature in both units, rounded down."""
    fahrenheit = int(temp_c * 1.8 + 32 + 0.01)
    return f"{int(temp_c * 10 + 0.01) / 10:g} °C ({fahrenheit} °F)"


class JouleDataUpdateCoordinator(DataUpdateCoordinator[JouleState]):
    """Class to manage fetching Joule telemetry and managing BLE connection."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: JouleClient,
        ble_device: BLEDevice,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{entry.data.get(CONF_ADDRESS, 'joule')}",
            update_interval=None,  # Push updates via BLE notifications
        )
        self.entry = entry
        self.client = client
        self._ble_device = ble_device
        self.address = entry.data[CONF_ADDRESS]
        self._connect_lock = asyncio.Lock()
        self._unloaded = False

        self.target_cook_time_minutes: int = int(
            entry.options.get(CONF_TARGET_COOK_TIME, DEFAULT_COOK_TIME_MINUTES)
        )
        self.after_timer: str = entry.options.get(CONF_AFTER_TIMER, KEEP_COOKING)
        self.holding_temp_c: float = entry.options.get(
            CONF_HOLDING_TEMP, DEFAULT_HOLDING_TEMP_C
        )
        self.auto_start_timer: bool = entry.options.get(
            CONF_AUTO_START_TIMER, DEFAULT_AUTO_START_TIMER
        )
        self.idle_timeout_seconds: int = entry.options.get(
            CONF_IDLE_TIMEOUT, DEFAULT_IDLE_TIMEOUT
        )

        self._previous_step: CookState = CookState.IDLE
        self._previous_low_water: bool = False
        self._was_idle_disconnected: bool = False
        self._idle_timer_cancel: CALLBACK_TYPE | None = None
        self._unsubscribe_client_callbacks: CALLBACK_TYPE | None = None
        self._unsubscribe_bluetooth: CALLBACK_TYPE | None = None
        self._unsubscribe_unavailable: CALLBACK_TYPE | None = None
        self._unsubscribe_service_call: CALLBACK_TYPE | None = None
        self._unsubscribe_retry: CALLBACK_TYPE | None = None
        self._notification_id: str = f"joule_error_{self.address.replace(':', '_')}"
        self._notification_active: bool = False
        self._notification_text: str | None = None
        self.reports = Reports(client, self._handle_reports)
        self._reports_failed = False
        self._error_at: float | None = None
        self._error_wait_cancel: CALLBACK_TYPE | None = None
        self._remaining_before = False
        self._auto_start_task: asyncio.Task[None] | None = None
        self._timer_notice_id = f"joule_timer_{self.address.replace(':', '_')}"
        self._timer_notice = False

        # Register client callback
        self._unsubscribe_client_callbacks = self.client.register_callback(
            self._handle_client_update
        )

    @property
    def available(self) -> bool:
        """Return True if the Joule device is currently available."""
        if self.client.is_connected:
            # Connected without recent readings means that its state is not known.
            return self.client.has_live_data
        return bool(
            self._was_idle_disconnected
            and bluetooth.async_address_present(
                self.hass, self.address, connectable=True
            )
        )

    @property
    def resting(self) -> bool:
        """Return True after the idle disconnect.

        Commands still work, but nobody can tell what the Joule does now.
        """
        return self._was_idle_disconnected and not self.client.is_connected

    @property
    def is_cooking(self) -> bool:
        """Return True if device is actively cooking."""
        if self.data and hasattr(self.data, "is_cooking"):
            return bool(self.data.is_cooking)
        if hasattr(self.client, "state") and hasattr(self.client.state, "is_cooking"):
            return bool(self.client.state.is_cooking)
        return False

    @property
    def is_holding(self) -> bool:
        """Return True if the original Joule holds another temperature now.

        Without a holding temperature it stays in "cooking" after the timer.
        """
        return bool(
            self.data
            and self.data.program_step == CookState.WAITING_FOR_REMOVE_FOOD
            and not self.client.is_breville_profile
        )

    @property
    def is_heating(self) -> bool:
        """Return True while the Joule warms the water or keeps it warm."""
        return bool(self.data and (self.data.is_heating or self.is_holding))

    @property
    def chosen_holding_temp_c(self) -> float:
        """Return what to hold after the timer, or 0 to keep cooking."""
        if self.after_timer != HOLD or self.client.is_breville_profile:
            return 0.0
        return self.holding_temp_c

    @property
    def running_holding_temp_c(self) -> float | None:
        """Return what the Joule holds now, or None if it was not chosen here."""
        if self.entry.options.get(CONF_HOLD_SENT):
            return self.holding_temp_c
        return None

    @property
    def has_error(self) -> bool:
        """Return True if device is in an error condition."""
        if self.data and hasattr(self.data, "has_error"):
            return bool(self.data.has_error)
        if hasattr(self.client, "state") and hasattr(self.client.state, "has_error"):
            return bool(self.client.state.has_error)
        return False

    @property
    def max_temp_c(self) -> float:
        """Return the highest target. It can depend on the height above the sea."""
        limit = MAX_TEMP_C
        if self.client.is_breville_profile:
            return limit
        if self.reports.max_temp_c is not None:
            limit = min(limit, self.reports.max_temp_c)
        if self.has_no_pressure_sensor and self.entry.options.get(
            CONF_LIMIT_HIGH_TEMP, True
        ):
            limit = min(limit, MAX_TEMP_NO_PRESSURE_SENSOR_C)
        return limit

    @property
    def has_no_pressure_sensor(self) -> bool:
        """Return True for hardware that can't tell how high it is."""
        version = self.entry.data.get("hardware_version")
        return str(version or "").startswith(NO_PRESSURE_SENSOR)

    async def _async_check_target(self, target_temp_c: float) -> None:
        """Refuse a target that is too high for this Joule at this place."""
        if self.client.is_breville_profile:
            return
        if self.reports.max_temp_c is None and target_temp_c > MAX_TEMP_NOT_TOLD_C:
            await self._async_wait_for_readings()
            await self.reports.read_limit()
        if target_temp_c > self.max_temp_c + 0.05:
            raise HomeAssistantError(
                f"{_degrees(target_temp_c)} is too high. The highest temperature "
                f"for this Joule here is {_degrees(self.max_temp_c)}"
            )

    @property
    def stopped_by_button(self) -> bool:
        """Return True after somebody stopped the Joule with its own button.

        The Joule calls that a soft error, but nothing is wrong.
        """
        state = self.data
        return bool(
            state
            and state.error_state != ErrorState.HARD_ERROR
            and not state.motor_fault
            and not state.is_cooking
            and self.reports.stop_is_current
            and self.reports.stop_reason == "button_pressed"
        )

    @property
    def timer_done(self) -> bool:
        """Return True if the timer ended and the Joule holds the temperature.

        The original Joule keeps saying "cooking" then.
        """
        state = self.data
        return bool(
            state
            and state.program_step == CookState.COOKING
            and not state.time_remaining_seconds
            and self.reports.cook.get("cook_finished")
        )

    @property
    def _finding_cause(self) -> bool:
        """Return True while an error is new and the Joule can still name it."""
        return (
            self._error_at is not None
            and self.reports.finding_cause
            and time.monotonic() - self._error_at < CAUSE_WAIT
        )

    @property
    def low_water(self) -> bool | None:
        """Return True if the water is low, None while the cause is not known.

        The library assumes low water for any error with the motor stopped.
        Once the Joule has named another cause, believe the Joule.
        """
        if not self.data or not self.data.low_water:
            return False
        if self._finding_cause:
            return None
        reports = self.reports
        other_cause = (
            reports.stop_is_current
            and reports.stop_reason in REASONS.values()
            and reports.stop_reason != "low_water"
        )
        return not other_cause

    async def async_setup(self) -> None:
        """Set up Bluetooth callbacks and initial connection."""
        self._unsubscribe_bluetooth = bluetooth.async_register_callback(
            self.hass,
            self._async_handle_bluetooth_event,
            {"address": self.address, "connectable": True},
            bluetooth.BluetoothScanningMode.ACTIVE,
        )

        if hasattr(bluetooth, "async_track_unavailable"):
            self._unsubscribe_unavailable = bluetooth.async_track_unavailable(
                self.hass,
                self._async_handle_bluetooth_unavailable,
                self.address,
                connectable=True,
            )

        @callback
        def _async_handle_service_call(event: Any) -> None:
            data = getattr(event, "data", {})
            if data.get("domain") != "persistent_notification":
                return
            service = data.get("service")
            if (
                service == "dismiss"
                and data.get("service_data", {}).get("notification_id")
                == self._notification_id
            ) or (service == "dismiss_all" and self._notification_active):
                _LOGGER.info(
                    "Persistent notification dismissed for Joule (%s); clearing errors on device",
                    self.address,
                )
                self.hass.async_create_task(self._async_clear_dismissed())

        self._unsubscribe_service_call = self.hass.bus.async_listen(
            EVENT_CALL_SERVICE, _async_handle_service_call
        )

        self._unsubscribe_retry = async_track_time_interval(
            self.hass, self._async_retry, RETRY_INTERVAL
        )

        # Establish initial connection in background to stream telemetry immediately
        self.hass.async_create_task(self._async_try_to_connect())

    async def _async_try_to_connect(self) -> None:
        """Connect in the background. If that fails, try again later."""
        try:
            await self.async_ensure_connected()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("The Joule did not connect; trying again later: %s", err)

    async def _async_clear_dismissed(self) -> None:
        """Clear the error after somebody dismissed the notice."""
        try:
            await self.async_clear_errors()
        except HomeAssistantError as err:
            _LOGGER.warning("The error was not cleared. %s", err)
            self._notification_active = False  # show it again if it is still there

    async def _async_retry(self, _now: datetime) -> None:
        """Connect again if the link is lost and the Joule is in range.

        Home Assistant does not report a signal that is the same as the last
        one, so waiting for the next signal can take minutes.
        """
        if (
            self._unloaded
            or self.client.is_connected
            or self._connect_lock.locked()
            or self._was_idle_disconnected
            or not bluetooth.async_address_present(
                self.hass, self.address, connectable=True
            )
        ):
            return
        await self._async_try_to_connect()

    @callback
    def _async_handle_bluetooth_event(
        self,
        service_info: bluetooth.BluetoothServiceInfoBleak,
        change: BluetoothChange,
    ) -> None:
        """Handle updated BLEDevice from Home Assistant Bluetooth scanner."""
        self._ble_device = service_info.device
        self.client._ble_device = service_info.device
        if service_info.manufacturer_data and 345 in service_info.manufacturer_data:
            mfg = service_info.manufacturer_data[345]
            if len(mfg) > 1:
                self.client._recipient_address = mfg[1:]

        # If not connected and we have never received data or were disconnected unexpectedly,
        # connect now to begin streaming telemetry
        if not self.client.is_connected and not self._connect_lock.locked() and (
            self.data is None or not self._was_idle_disconnected
        ):
            _LOGGER.debug(
                "Joule (%s) advertisement detected; connecting in background",
                self.address,
            )
            self.hass.async_create_task(self._async_try_to_connect())

        self.async_update_listeners()

    @callback
    def _async_handle_bluetooth_unavailable(
        self,
        service_info: bluetooth.BluetoothServiceInfoBleak,
    ) -> None:
        """Handle device no longer being seen by Bluetooth scanner."""
        _LOGGER.debug("Joule (%s) is no longer seen by Bluetooth scanner", self.address)
        self.async_update_listeners()

    def _event_data(self) -> dict[str, Any]:
        """Return what each event has. Device triggers look for the device ID."""
        device = dr.async_get(self.hass).async_get_device(
            identifiers={(DOMAIN, self.address)}
        )
        return {
            "device_id": device.id if device else None,
            "address": self.address,
        }

    @callback
    def _start_timer_by_itself(self) -> None:
        """Start the timer, unless a try already runs."""
        if self._auto_start_task is None or self._auto_start_task.done():
            self._auto_start_task = self.hass.async_create_task(
                self._async_auto_start()
            )

    async def _async_auto_start(self) -> None:
        """Start the timer. If that keeps failing, tell somebody."""
        for pause in AUTO_START_PAUSES:
            try:
                await self.async_drop_food()
                return
            except HomeAssistantError as err:
                _LOGGER.warning("The timer did not start by itself. %s", err)
            await asyncio.sleep(pause)
            if (
                not self.auto_start_timer
                or self.client.state.program_step != CookState.WAITING_FOR_FOOD
            ):
                return
        self._timer_notice = True
        name = self.entry.data.get("name", "Joule")
        persistent_notification.async_create(
            self.hass,
            message=(
                "The water is ready, but the timer did not start by itself. "
                "Press **Food Added** to start it."
            ),
            title=f"{name}: timer not started",
            notification_id=self._timer_notice_id,
        )

    @callback
    def _handle_client_update(self, state: JouleState) -> None:
        """Handle live telemetry dispatched by JouleClient."""
        old_step = self._previous_step
        new_step = state.program_step
        self._previous_step = new_step

        # 1. Check for Water At Temperature ("Waiting for food")
        if (
            old_step != CookState.WAITING_FOR_FOOD
            and new_step == CookState.WAITING_FOR_FOOD
        ):
            _LOGGER.info(
                "Joule (%s) reached target temperature! Add food now", self.address
            )
            self.hass.bus.async_fire(
                EVENT_WATER_AT_TEMPERATURE,
                {
                    **self._event_data(),
                    "target_temp_c": state.target_temp_c,
                    "bath_temp_c": state.bath_temp_c,
                },
            )
            # Auto-start timer if enabled
            if self.auto_start_timer:
                _LOGGER.info("Auto-start timer enabled; advancing cook to active timer")
                self._start_timer_by_itself()

        if new_step != CookState.WAITING_FOR_FOOD and self._timer_notice:
            self._timer_notice = False
            persistent_notification.async_dismiss(self.hass, self._timer_notice_id)

        # 2. Check for Cook Completed. The original Joule stays in "cooking"
        # when its timer ends; only the time left shows it.
        timer_ended = (
            old_step == new_step == CookState.COOKING
            and self._remaining_before
            and not state.time_remaining_seconds
        )
        if timer_ended or (
            old_step == CookState.COOKING
            and new_step == CookState.WAITING_FOR_REMOVE_FOOD
            and (self._remaining_before or self.client.is_breville_profile)
        ):
            _LOGGER.info(
                "Joule (%s) cook timer completed! Ready to remove food", self.address
            )
            self.hass.bus.async_fire(
                EVENT_COOK_COMPLETED,
                {**self._event_data(), "bath_temp_c": state.bath_temp_c},
            )

        self._remaining_before = bool(state.time_remaining_seconds)

        if (
            self.entry.options.get(CONF_HOLD_SENT)
            and self.client.has_live_data
            and not state.is_cooking
        ):
            # That cook is over. The next one must not cool down by surprise.
            self._save_holding(0.0)

        # 3. Manage idle disconnect timeout
        if not state.is_cooking:
            self._schedule_idle_disconnect()
        else:
            self._cancel_idle_disconnect()

        try:
            self.reports.update(state)
        except Exception:
            # The extras must never stop the readings, alerts or controls.
            if not self._reports_failed:
                _LOGGER.exception("Joule reports failed; readings continue")
            self._reports_failed = True
        self.async_set_updated_data(state)

        # 4. Warn about errors. Last, so that it can use what is known by now.
        if self._refresh_error():
            self.async_update_listeners()

    @callback
    def _refresh_error(self, _now: datetime | None = None) -> bool:
        """Show, replace or remove the error notice. Return True if it changed.

        The Joule names the cause only when asked, which takes a few seconds.
        Wait for that, but not longer than CAUSE_WAIT.
        """
        state = self.data or self.client.state
        raw_error = (
            state.error_state != ErrorState.NO_ERROR
            or state.low_water
            or state.motor_fault
            or state.program_step == CookState.ERROR
        )
        if not raw_error:
            self._error_at = None
        elif self._error_at is None:
            self._error_at = time.monotonic()
            self._cancel_error_wait()
            self._error_wait_cancel = async_call_later(
                self.hass, CAUSE_WAIT + 0.1, self._error_wait_over
            )
        if raw_error and self._finding_cause:
            return False

        low_water = bool(self.low_water)
        changed = low_water != self._previous_low_water
        if low_water and changed:
            _LOGGER.warning("Joule (%s) low water level detected", self.address)
            self.hass.bus.async_fire(EVENT_LOW_WATER, self._event_data())
        self._previous_low_water = low_water

        if raw_error and not self.stopped_by_button:
            reason = self.reports.stop_reason if self.reports.stop_is_current else None
            if reason in FAULT_TEXT:
                text = FAULT_TEXT[reason]
                if (off := self.reports.time_without_power) is not None:
                    text += f" The power was off for about {_duration(off)}."
            elif self._notification_active:
                return changed
            elif low_water:
                text = "The water may be low. Check the water level."
            else:
                text = (
                    "The Joule reports a problem "
                    f"({state.error_state.value.replace('_', ' ')}). Check the Joule."
                )
            if not self._notification_active or text != self._notification_text:
                self._notification_active = True
                self._show_error(
                    self.entry.data.get("name", f"Joule ({self.address})"), text
                )
        elif self._notification_active:
            self._notification_active = False
            persistent_notification.async_dismiss(self.hass, self._notification_id)
        return changed

    @callback
    def _error_wait_over(self, _now: datetime) -> None:
        """Stop waiting for the cause, also when no readings arrive."""
        self._error_wait_cancel = None
        if not self._unloaded:
            self._refresh_error()
            self.async_update_listeners()

    def _cancel_error_wait(self) -> None:
        """Cancel the timer that ends the wait for a cause."""
        if self._error_wait_cancel is not None:
            self._error_wait_cancel()
            self._error_wait_cancel = None

    def _show_error(self, dev_name: str, err_msg: str) -> None:
        """Show the error, or replace its text."""
        self._notification_text = err_msg
        persistent_notification.async_create(
            self.hass,
            message=(
                f"**{dev_name} Error Alert**\n\n{err_msg}\n\n"
                "Dismissing this notification will automatically send a Clear Error "
                "command to the Joule, or you can use the **Clear Error** button."
            ),
            title=f"{dev_name} Alert",
            notification_id=self._notification_id,
        )

    @callback
    def _handle_reports(self) -> None:
        """Show new answers from the Joule. Name the cause of an open error."""
        self._refresh_error()
        self.async_update_listeners()

    def _schedule_idle_disconnect(self) -> None:
        """Schedule a clean BLE disconnect after idle timeout."""
        if self._idle_timer_cancel is not None:
            return
        if self.idle_timeout_seconds <= 0 or self.client.requests_running:
            return
        if not self.client.is_connected:
            return

        @callback
        def _execute_disconnect(_now: datetime) -> None:
            self._idle_timer_cancel = None
            if self.client.requests_running:
                return
            if not self.client.state.is_cooking and self.client.is_connected:
                _LOGGER.debug(
                    "Joule (%s) has been idle for %ds, disconnecting BLE to conserve slots",
                    self.address,
                    self.idle_timeout_seconds,
                )
                self._was_idle_disconnected = True
                self.hass.async_create_task(self.client.disconnect())

        self._idle_timer_cancel = async_call_later(
            self.hass, self.idle_timeout_seconds, _execute_disconnect
        )

    def _cancel_idle_disconnect(self) -> None:
        """Cancel pending idle disconnect timer."""
        if self._idle_timer_cancel is not None:
            self._idle_timer_cancel()
            self._idle_timer_cancel = None

    @callback
    def async_set_idle_timeout(self, seconds: int) -> None:
        """Use a new idle timeout now, also if the old one already runs."""
        if seconds == self.idle_timeout_seconds:
            return
        self.idle_timeout_seconds = seconds
        self._cancel_idle_disconnect()  # the next reading starts the new one
        if seconds <= 0:
            self._was_idle_disconnected = False  # stay connected from now on

    async def async_ensure_connected(self) -> None:
        """Ensure active connection to the Joule exists before issuing commands."""
        # One connection at a time. Advertisements arrive while a connection is
        # being made; without this lock each one opened another connection.
        async with self._connect_lock:
            await self._async_connect_if_needed()

    async def _async_connect_if_needed(self) -> None:
        """Connect if there is no connection. Call with the lock held."""
        self._cancel_idle_disconnect()
        self._was_idle_disconnected = False
        if not self.client.is_connected:
            _LOGGER.debug("Connecting to Joule (%s)...", self.address)
            # Fetch latest BLEDevice from HA Bluetooth
            ble_dev = bluetooth.async_ble_device_from_address(
                self.hass, self.address, connectable=True
            )
            if ble_dev:
                self._ble_device = ble_dev
                self.client._ble_device = ble_dev
            elif not bluetooth.async_address_present(
                self.hass, self.address, connectable=True
            ):
                raise JouleConnectionError(
                    f"Joule circulator ({self.address}) is not currently advertising or in range"
                )

            await self.client.connect()
            if self._unloaded:
                # Unloaded while connecting: don't leave a connection behind.
                await self.client.disconnect()
                return
            if (
                not self.client.is_breville_profile
                and self.client.login_refusals >= REFUSALS_BEFORE_PAIRING
            ):
                if self.client.login_refusals == REFUSALS_BEFORE_PAIRING:
                    _LOGGER.warning("The Joule refuses the saved key. Pair it again")
                self.entry.async_start_reauth(self.hass)

    async def async_start_cook(
        self,
        target_temp_c: float,
        cook_time_minutes: int | None = None,
        delayed_start_minutes: int = 0,
        holding_temp_c: float = 0.0,
    ) -> None:
        """Start cooking program."""
        with joule_errors("The cook did not start"):
            await self._async_start_cook(
                target_temp_c, cook_time_minutes, delayed_start_minutes, holding_temp_c
            )

    async def _async_start_cook(
        self,
        target_temp_c: float,
        cook_time_minutes: int | None,
        delayed_start_minutes: int,
        holding_temp_c: float,
    ) -> None:
        """Start, or refuse what this Joule can't do."""
        await self.async_ensure_connected()
        if delayed_start_minutes and not self.client.is_breville_profile:
            raise HomeAssistantError(
                "The cook did not start. An original Joule can't wait: it heats "
                "at once. Start it when you want it to heat"
            )
        await self._async_check_target(target_temp_c)
        if holding_temp_c:
            if holding_temp_c < MIN_TEMP_C:
                raise HomeAssistantError("The holding temperature is too low")
            await self._async_check_target(holding_temp_c)
        if self.client.state.has_error or self.is_cooking:
            _LOGGER.info(
                "Joule (%s) in step %s (error=%s); resetting circulator before starting cook",
                self.address,
                self.client.state.program_step.value,
                self.client.state.error_state.value,
            )
            try:
                await self.client.stop_cook()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Pre-start stop_cook skipped/failed: %s", err)
            try:
                await self.client.clear_errors()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Pre-start clear_errors skipped/failed: %s", err)

        if cook_time_minutes is not None:
            cook_time_sec = cook_time_minutes * 60
        else:
            cook_time_sec = self.target_cook_time_minutes * 60
        await self.client.start_cook(
            target_temp_c=target_temp_c,
            cook_time_seconds=cook_time_sec,
            delayed_start_seconds=delayed_start_minutes * 60,
            holding_temp_c=holding_temp_c,
        )
        if not self.client.is_breville_profile:
            self._save_holding(holding_temp_c)
        self.async_set_updated_data(self.client.state)

    async def async_set_temperature(self, target_temp_c: float) -> None:
        """Update target temperature setpoint."""
        with joule_errors("The target did not change"):
            await self.async_ensure_connected()
            if not self.client.state.is_cooking:
                # The library would start the Joule.
                raise HomeAssistantError("The target did not change: the Joule is off")
            if self.is_holding:
                raise HomeAssistantError(
                    "The target did not change: the timer has ended, and the Joule "
                    "holds the temperature from the start of the cook"
                )
            await self._async_check_target(target_temp_c)
            await self.client.set_temperature(target_temp_c)
        self.async_set_updated_data(self.client.state)

    async def async_stop_cook(self) -> None:
        """Stop heating and circulating."""
        with joule_errors("Can't tell if the Joule stopped"):
            await self.async_ensure_connected()
            await self.client.stop_cook()
        self.reports.note_stop_command()
        self.async_set_updated_data(self.client.state)

    async def async_drop_food(self) -> None:
        """Confirm food added and transition to active timer."""
        with joule_errors("The timer did not start"):
            await self.async_ensure_connected()
            await self.client.drop_food()
        self.async_set_updated_data(self.client.state)

    async def async_clear_errors(self) -> None:
        """Clear software error condition and reset circulator."""
        with joule_errors("The error was not cleared"):
            await self.async_ensure_connected()
            await self.client.clear_errors()
        if self._notification_active:
            self._notification_active = False
            persistent_notification.async_dismiss(self.hass, self._notification_id)
        self.async_set_updated_data(self.client.state)

    async def async_identify(self) -> None:
        """Identify device."""
        with joule_errors("The Joule did not identify itself"):
            await self.async_ensure_connected()
            await self.client.identify()

    async def _async_wait_for_readings(self) -> None:
        """Connect, and wait up to 10 s for the first reading."""
        await self.async_ensure_connected()
        for _ in range(20):
            if self.client.has_live_data:
                break
            await asyncio.sleep(0.5)

    async def async_identify_light(self) -> None:
        """Blink the light, so that you can find the Joule."""
        if self.client.is_breville_profile:
            await self.async_identify()
            return
        await self.async_display_light("white", "double_blink", 7.5)

    async def async_display_light(
        self, color: str, pattern: str, seconds: float
    ) -> None:
        """Show a color for a short time."""
        await self._async_light(
            LIGHT_COLORS[color], LIGHT_PATTERNS[pattern], int(seconds * 1000)
        )

    async def async_cancel_light(self) -> None:
        """End the light from async_display_light now."""
        await self._async_light()

    async def _async_light(self, *light: int) -> None:
        """Show a light, or cancel it if none is given."""
        with joule_errors("Joule light"):
            await self._async_wait_for_readings()
            if light:
                await self.client.show_light(*light)
            else:
                await self.client.cancel_light()

    async def async_saved_wifi(self, forget: bool | set[str]) -> dict[str, Any]:
        """Return the Wi-Fi networks saved in the Joule; forget all or some first."""
        try:
            with joule_errors("Joule Wi-Fi"):
                await self._async_wait_for_readings()
                result = await self.client.get_saved_wifi(forget)
        except HomeAssistantError:
            if forget:
                self.reports.set_wifi(None)  # nobody can tell what is left
            raise
        self.reports.set_wifi(result)
        return result

    async def async_rename(self, name: str) -> None:
        """Give the Joule another name, here and in the Joule."""
        with joule_errors("The name did not change"):
            await self._async_wait_for_readings()
            await self.client.rename(name)
        old = self.entry.data.get("name")
        self.hass.config_entries.async_update_entry(
            self.entry,
            data={**self.entry.data, "name": name},
            title=name if self.entry.title == old else self.entry.title,
        )
        devices = dr.async_get(self.hass)
        if device := devices.async_get_device(identifiers={(DOMAIN, self.address)}):
            # A name that somebody gave it in Home Assistant still comes first.
            devices.async_update_device(device.id, name=name)

    async def async_restart(self) -> None:
        """Restart the Joule, and wait until it sends readings again."""
        with joule_errors("Joule restart"):
            await self._async_wait_for_readings()
            await self.client.restart()
        end = time.monotonic() + RESTART_WAIT
        while time.monotonic() < end:
            await asyncio.sleep(RESTART_PAUSE)
            if self.client.has_live_data:
                return
            try:
                await self.async_ensure_connected()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("The Joule is not back yet: %s", err)
        raise HomeAssistantError(
            "The Joule restarted, but it did not connect again. "
            "Unplug it for 10 seconds, then plug it in."
        )

    async def async_pair(self, timeout: float = 30.0) -> bool:
        """Pair with the top button. Return True if the Joule gave a key."""
        await self.async_ensure_connected()
        _LOGGER.info(
            "Starting key exchange with Joule (%s). Please press the top button on Joule within %ds to confirm proximity.",
            self.address,
            int(timeout),
        )
        auth_data = await self.client.start_key_exchange(timeout=timeout)
        if auth_data and auth_data.secret_key:
            secret_hex = (
                auth_data.secret_key.hex()
                if isinstance(auth_data.secret_key, bytes)
                else str(auth_data.secret_key)
            )
            new_data = {**self.entry.data, "auth_key": secret_hex}
            self.hass.config_entries.async_update_entry(self.entry, data=new_data)
            _LOGGER.info(
                "Successfully paired with Joule (%s) and saved authentication key to config entry",
                self.address,
            )
            return True
        return False

    async def async_pair_again(self) -> None:
        """Pair, and say so if it failed."""
        with joule_errors("The Joule is not paired"):
            if not await self.async_pair():
                raise HomeAssistantError("The Joule is not paired: it gave no key")

    @callback
    def async_set_auto_start_timer(self, enabled: bool) -> None:
        """Update auto-start timer setting."""
        self.auto_start_timer = enabled
        if (
            enabled
            and self.data is not None
            and self.data.program_step == CookState.WAITING_FOR_FOOD
        ):
            _LOGGER.info(
                "Auto-start timer enabled while waiting for food; advancing cook to active timer"
            )
            self._start_timer_by_itself()

    @callback
    def async_set_target_cook_time(self, minutes: int) -> None:
        """Update target cook time setting."""
        self.target_cook_time_minutes = minutes

    @callback
    def async_choose_after_timer(
        self, after_timer: str | None = None, holding_temp_c: float | None = None
    ) -> None:
        """Choose what the next cook does when its timer ends."""
        if self.is_cooking:
            raise HomeAssistantError(
                "Choose this before the start. The Joule can't change it while it cooks"
            )
        if after_timer is not None:
            self.after_timer = after_timer
        if holding_temp_c is not None:
            self.holding_temp_c = holding_temp_c
        self._save_after_timer(sent=False)

    @callback
    def _save_holding(self, holding_temp_c: float) -> None:
        """Make the choice show what the Joule got with the start."""
        self.after_timer = HOLD if holding_temp_c else KEEP_COOKING
        if holding_temp_c:
            self.holding_temp_c = holding_temp_c
        self._save_after_timer(sent=bool(holding_temp_c))

    @callback
    def _save_after_timer(self, *, sent: bool) -> None:
        """Save the choice, so that a restart of Home Assistant keeps it."""
        self.hass.config_entries.async_update_entry(
            self.entry,
            options={
                **self.entry.options,
                CONF_AFTER_TIMER: self.after_timer,
                CONF_HOLDING_TEMP: self.holding_temp_c,
                CONF_HOLD_SENT: sent,
            },
        )
        self.async_update_listeners()

    async def async_unload(self) -> None:
        """Clean up coordinator on integration unload."""
        self._unloaded = True
        if self._auto_start_task:
            self._auto_start_task.cancel()
        if self._timer_notice:
            persistent_notification.async_dismiss(self.hass, self._timer_notice_id)
        await self.reports.unload()
        await self.client.stop_requests("unloading")
        self._cancel_idle_disconnect()
        self._cancel_error_wait()
        if self._unsubscribe_service_call:
            self._unsubscribe_service_call()
            self._unsubscribe_service_call = None
        if self._notification_active:
            persistent_notification.async_dismiss(self.hass, self._notification_id)
            self._notification_active = False
        if self._unsubscribe_client_callbacks:
            self._unsubscribe_client_callbacks()
            self._unsubscribe_client_callbacks = None
        if self._unsubscribe_retry:
            self._unsubscribe_retry()
            self._unsubscribe_retry = None
        if self._unsubscribe_bluetooth:
            self._unsubscribe_bluetooth()
            self._unsubscribe_bluetooth = None
        if self._unsubscribe_unavailable:
            self._unsubscribe_unavailable()
            self._unsubscribe_unavailable = None
        if self.client.is_connected:
            await self.client.disconnect()
