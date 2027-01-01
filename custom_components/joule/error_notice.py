"""The notice that tells a person about a fault of the Joule."""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from homeassistant.components import persistent_notification
from homeassistant.core import CALLBACK_TYPE, callback
from homeassistant.helpers.event import async_call_later

from .const import EVENT_LOW_WATER

if TYPE_CHECKING:
    from .coordinator import JouleDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

CAUSE_WAIT = 10.0  # seconds; then warn without a cause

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


def format_duration(time_off: timedelta) -> str:
    """Return a duration in hours and minutes."""
    hours, minutes = divmod(max(round(time_off.total_seconds() / 60), 1), 60)
    parts = [f"{hours} h"] if hours else []
    if minutes:
        parts.append(f"{minutes} min")
    return " ".join(parts)


class ErrorNotice:
    """Show, replace and remove the notice about a fault."""

    def __init__(
        self, coordinator: JouleDataUpdateCoordinator, notification_id: str
    ) -> None:
        """Initialize the notice."""
        self._coordinator = coordinator
        self._id = notification_id
        self._text: str | None = None
        self._error_at: float | None = None
        self._wait_cancel: CALLBACK_TYPE | None = None
        self._low_water = False
        self.active = False

    @property
    def finding_cause(self) -> bool:
        """Return True while an error is new and the Joule can still name it."""
        return (
            self._error_at is not None
            and self._coordinator.reports.finding_cause
            and time.monotonic() - self._error_at < CAUSE_WAIT
        )

    @callback
    def refresh(self) -> bool:
        """Show, replace or remove the notice. Return True if low water changed.

        The Joule names the cause only when asked, which takes a few seconds.
        Wait for that, but not longer than CAUSE_WAIT.
        """
        coordinator = self._coordinator
        state = coordinator.data or coordinator.client.state
        if not state.has_error:
            self._error_at = None
        elif self._error_at is None:
            self._start_wait()
        if state.has_error and self.finding_cause:
            return False

        changed = self._note_low_water(bool(coordinator.low_water))
        if not state.has_error or coordinator.stopped_by_button:
            self.dismiss()
        elif text := self._describe(state.error_state.value):
            self._show(text)
        return changed

    @callback
    def dismiss(self) -> None:
        """Remove the notice, if there is one."""
        if self.active:
            self.active = False
            persistent_notification.async_dismiss(self._coordinator.hass, self._id)

    @callback
    def stop_waiting(self) -> None:
        """Cancel the timer that ends the wait for a cause."""
        if self._wait_cancel is not None:
            self._wait_cancel()
            self._wait_cancel = None

    def _start_wait(self) -> None:
        """Give the Joule some time to name the cause of a new error."""
        self._error_at = time.monotonic()
        self.stop_waiting()
        self._wait_cancel = async_call_later(
            self._coordinator.hass, CAUSE_WAIT + 0.1, self._wait_is_over
        )

    @callback
    def _wait_is_over(self, _now: datetime) -> None:
        """Warn without a cause, also when no readings arrive."""
        self._wait_cancel = None
        self.refresh()
        self._coordinator.async_update_listeners()

    def _note_low_water(self, low_water: bool) -> bool:
        """Fire an event if the water became low. Return True if this changed."""
        changed = low_water != self._low_water
        self._low_water = low_water
        if low_water and changed:
            coordinator = self._coordinator
            _LOGGER.warning("Joule (%s) low water level detected", coordinator.address)
            coordinator.hass.bus.async_fire(EVENT_LOW_WATER, coordinator.event_data())
        return changed

    def _describe(self, severity: str) -> str | None:
        """Return the text, or None to keep the notice that is already there."""
        reports = self._coordinator.reports
        reason = reports.stop_reason if reports.stop_is_current else None
        if reason in FAULT_TEXT:
            text = FAULT_TEXT[reason]
            if (time_off := reports.time_without_power) is not None:
                text += f" The power was off for about {format_duration(time_off)}."
            return text
        if self.active:
            return None
        if self._low_water:
            return "The water may be low. Check the water level."
        return (
            f"The Joule reports a problem ({severity.replace('_', ' ')}). "
            "Check the Joule."
        )

    def _show(self, text: str) -> None:
        """Show the notice, or replace its text."""
        if self.active and text == self._text:
            return
        self.active = True
        self._text = text
        coordinator = self._coordinator
        name = coordinator.entry.data.get("name", f"Joule ({coordinator.address})")
        persistent_notification.async_create(
            coordinator.hass,
            message=(
                f"**{name} Error Alert**\n\n{text}\n\n"
                "Dismissing this notification will automatically send a Clear Error "
                "command to the Joule, or you can use the **Clear Error** button."
            ),
            title=f"{name} Alert",
            notification_id=self._id,
        )
