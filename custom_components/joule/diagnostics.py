"""Diagnostics: a report that you can share, for example about a Joule Turbo.

It lists only what is named here. So it has no address, serial number, key,
device name or Wi-Fi name.
"""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .entity import is_turbo

READINGS = (
    "program_step",
    "error_state",
    "bath_temp_c",
    "target_temp_c",
    "motor_rpm",
    "low_water",
    "turbo_cook_state",
)


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return what is known about this Joule and its connection."""
    coordinator = hass.data[DOMAIN][entry.entry_id]
    client = coordinator.client
    state = client.state
    return {
        "model": str(entry.data.get("model")),
        "hardware_version": entry.data.get("hardware_version"),
        "firmware_version": entry.data.get("firmware_version"),
        "turbo": is_turbo(coordinator, entry),
        "paired_with_key": bool(entry.data.get("auth_key")),
        "connected": bool(client.is_connected),
        "readings_ever_received": client.readings_received > 0,
        "readings_received": client.readings_received,
        "messages_on_this_connection": client.record.summary(),
        "last_readings": {
            name: str(getattr(state, name)) for name in READINGS if hasattr(state, name)
        },
    }
