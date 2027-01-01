"""Select platform for ChefSteps / Breville Joule."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, HOLD, KEEP_COOKING
from .coordinator import JouleDataUpdateCoordinator
from .entity import JouleEntity, is_turbo


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up what the original Joule does after its timer."""
    coordinator: JouleDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]
    if not is_turbo(coordinator, entry):
        async_add_entities([JouleAfterTimerSelect(coordinator, entry)])


class JouleAfterTimerSelect(JouleEntity, SelectEntity):
    """Keep cooking after the timer, or hold another temperature.

    It goes back to "keep cooking" when a cook ends.
    """

    _attr_translation_key = "after_timer"
    _attr_options = [KEEP_COOKING, HOLD]

    def __init__(
        self, coordinator: JouleDataUpdateCoordinator, entry: ConfigEntry
    ) -> None:
        """Initialize the choice."""
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.data['address']}_after_timer"

    @property
    def available(self) -> bool:
        """Return True: this setting is kept in Home Assistant."""
        return True

    @property
    def current_option(self) -> str:
        """Return the choice."""
        return self.coordinator.after_timer

    async def async_select_option(self, option: str) -> None:
        """Choose for the next cook."""
        self.coordinator.async_choose_after_timer(after_timer=option)
