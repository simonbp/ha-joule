"""Text platform for ChefSteps / Breville Joule."""

from __future__ import annotations

from homeassistant.components.text import TextEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import JouleDataUpdateCoordinator
from .entity import JouleEntity, is_turbo

MAX_NAME_LENGTH = 10
MAX_NAME_BYTES = 26  # the Joule cuts off the rest; one emoji is 4 or more


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the name of the original Joule."""
    coordinator: JouleDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]
    if not is_turbo(coordinator, entry):
        async_add_entities([JouleNameText(coordinator, entry)])


class JouleNameText(JouleEntity, TextEntity):
    """The name that is saved in the Joule. Bluetooth shows it too."""

    _attr_translation_key = "joule_name"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min = 1
    _attr_native_max = 255  # an existing name can be longer

    def __init__(
        self, coordinator: JouleDataUpdateCoordinator, entry: ConfigEntry
    ) -> None:
        """Initialize the name."""
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.data['address']}_joule_name"

    @property
    def native_value(self) -> str | None:
        """Return the name."""
        return self.coordinator.client.device_info.name or None

    async def async_set_value(self, value: str) -> None:
        """Save another name in the Joule."""
        name = value.strip()
        if not name:
            raise HomeAssistantError("Type a name")
        if len(name) > MAX_NAME_LENGTH or len(name.encode()) > MAX_NAME_BYTES:
            raise HomeAssistantError(
                f"The name is too long. Use {MAX_NAME_LENGTH} characters or less. "
                "An emoji counts as more than one"
            )
        await self.coordinator.async_rename(name)
        self.async_write_ha_state()
