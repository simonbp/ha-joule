"""Number platform for ChefSteps / Breville Joule."""

from __future__ import annotations

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntity,
    NumberMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTemperature, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_TARGET_COOK_TIME, DOMAIN, MIN_TEMP_C
from .coordinator import JouleDataUpdateCoordinator
from .entity import JouleEntity, is_turbo


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Joule number entities from a config entry."""
    coordinator: JouleDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities: list[NumberEntity] = [JouleCookTimeNumber(coordinator, entry)]
    if not is_turbo(coordinator, entry):
        entities.append(JouleHoldingTemperatureNumber(coordinator, entry))
    async_add_entities(entities)


class JouleCookTimeNumber(JouleEntity, NumberEntity):
    """Input number entity for target cook time in minutes."""

    _attr_translation_key = "target_cook_time"
    _attr_native_min_value = 1
    _attr_native_max_value = 4320  # 72 hours
    _attr_native_step = 1
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_mode = NumberMode.BOX

    def __init__(
        self, coordinator: JouleDataUpdateCoordinator, entry: ConfigEntry
    ) -> None:
        """Initialize number entity."""
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.data['address']}_target_cook_time"

    @property
    def available(self) -> bool:
        """Cook time configuration is always available in software."""
        return True

    @property
    def native_value(self) -> float:
        """Return configured cook time in minutes."""
        return float(self.coordinator.target_cook_time_minutes)

    async def async_set_native_value(self, value: float) -> None:
        """Set new cook time in minutes."""
        minutes = int(value)
        self.coordinator.async_set_target_cook_time(minutes)
        new_options = dict(self.coordinator.entry.options)
        new_options[CONF_TARGET_COOK_TIME] = minutes
        self.coordinator.hass.config_entries.async_update_entry(
            self.coordinator.entry, options=new_options
        )
        if hasattr(self, "hass") and self.hass is not None:
            self.async_write_ha_state()


class JouleHoldingTemperatureNumber(JouleEntity, NumberEntity):
    """The temperature to hold after the timer, if that is chosen."""

    _attr_translation_key = "holding_temperature"
    _attr_device_class = NumberDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_native_min_value = MIN_TEMP_C
    _attr_native_step = 0.1
    _attr_mode = NumberMode.BOX

    def __init__(
        self, coordinator: JouleDataUpdateCoordinator, entry: ConfigEntry
    ) -> None:
        """Initialize the holding temperature."""
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.data['address']}_holding_temperature"

    @property
    def available(self) -> bool:
        """Return True: this setting is kept in Home Assistant."""
        return True

    @property
    def native_max_value(self) -> float:
        """Return the highest temperature for this Joule at this place."""
        return self.coordinator.max_temp_c

    @property
    def native_value(self) -> float:
        """Return the chosen temperature."""
        return self.coordinator.holding_temp_c

    async def async_set_native_value(self, value: float) -> None:
        """Choose another temperature for the next cook."""
        self.coordinator.async_choose_after_timer(holding_temp_c=value)
