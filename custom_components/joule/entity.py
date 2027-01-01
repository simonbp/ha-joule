"""Base entity for ChefSteps / Breville Joule integration."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from joule_ble import JouleModel

from .const import DOMAIN
from .coordinator import JouleDataUpdateCoordinator


def is_turbo(coordinator: JouleDataUpdateCoordinator, entry: ConfigEntry) -> bool:
    """Return True for a Breville Joule Turbo, also before the first connection."""
    return bool(
        coordinator.client.is_breville_profile
        or entry.data.get("model") == JouleModel.JOULE_TURBO
        or "turbo" in str(entry.data.get("model", "")).lower()
    )


class JouleEntity(CoordinatorEntity[JouleDataUpdateCoordinator]):
    """Base class for Joule entities."""

    _attr_has_entity_name = True

    def __init__(
        self, coordinator: JouleDataUpdateCoordinator, entry: ConfigEntry
    ) -> None:
        """Initialize base entity."""
        super().__init__(coordinator)
        self.entry = entry
        is_breville = is_turbo(coordinator, entry)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.data["address"])},
            connections={(CONNECTION_BLUETOOTH, entry.data["address"])},
            name=entry.data.get("name", "Joule"),
            manufacturer="Breville" if is_breville else "ChefSteps",
            model=entry.data.get(
                "model", "Joule Turbo" if is_breville else "Original Joule"
            ),
            sw_version=entry.data.get("firmware_version"),
            serial_number=entry.data.get("serial_number"),
            hw_version=entry.data.get("hardware_version"),
        )

    @property
    def available(self) -> bool:
        """Return True if device is available."""
        return self.coordinator.available
