"""Climate platform for ChefSteps / Breville Joule."""

from __future__ import annotations

import math
from typing import Any

import homeassistant.util.dt as dt_util
from homeassistant.components.climate import (
    ATTR_HVAC_MODE,
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity

from .const import (
    DEFAULT_TARGET_TEMP_C,
    DOMAIN,
    MAX_TEMP_C,
    MIN_TEMP_C,
)
from .coordinator import JouleDataUpdateCoordinator
from .entity import JouleEntity
from .reports import RunningCook


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Joule climate entity from a config entry."""
    coordinator: JouleDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([JouleClimate(coordinator, entry)])


class JouleTargetData(ExtraStoredData):
    """The known facts about the cook, kept across restarts and reloads."""

    def __init__(
        self,
        target_temp_c: float | None,
        cook: RunningCook | None = None,
        max_temp_c: float | None = None,
    ) -> None:
        """Initialize the stored data."""
        self.max_temp_c = max_temp_c
        self.target_temp_c = target_temp_c
        self.cook = cook

    def as_dict(self) -> dict[str, Any]:
        """Return the stored data."""
        data: dict[str, Any] = {"target_temp_c": self.target_temp_c}
        if self.max_temp_c is not None:
            data["max_temp_c"] = self.max_temp_c
        if (cook := self.cook) and cook.started:
            data["running_cook"] = {
                "seconds": cook.seconds,
                "target_temp_c": cook.target_temp_c,
                "started": cook.started.isoformat(),
                "timer_in_joule": cook.timer_in_joule,
            }
        return data


def _saved_cook(data: dict[str, Any]) -> RunningCook | None:
    """Return the saved cook, or None if it is missing or damaged."""
    try:
        saved = data["running_cook"]
        started = dt_util.parse_datetime(saved["started"])
        if started is None or started.tzinfo is None:
            return None
        return RunningCook(
            int(saved["seconds"]),
            float(saved["target_temp_c"]),
            started,
            saved.get("timer_in_joule") is True,
        )
    except (KeyError, TypeError, ValueError):
        return None


class JouleClimate(JouleEntity, ClimateEntity, RestoreEntity):
    """Representation of the Joule Sous Vide immersion circulator as a Climate entity."""

    _attr_translation_key = "circulator"
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_min_temp = MIN_TEMP_C
    _attr_target_temperature_step = 0.1
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF
    )

    def __init__(
        self, coordinator: JouleDataUpdateCoordinator, entry: ConfigEntry
    ) -> None:
        """Initialize the climate entity."""
        super().__init__(coordinator, entry)
        self._attr_hvac_modes = [HVACMode.OFF, HVACMode.HEAT]
        self._attr_unique_id = f"{entry.data['address']}_climate"
        self._attr_native_target_temperature: float = DEFAULT_TARGET_TEMP_C
        self._target_known = False

    async def async_added_to_hass(self) -> None:
        """Restore the last target. The Joule does not report its own."""
        await super().async_added_to_hass()
        if (extra := await self.async_get_last_extra_data()) is None:
            return
        data = extra.as_dict()
        reports = self.coordinator.reports
        if reports.running_cook is None:
            reports.running_cook = _saved_cook(data)
        if reports.max_temp_c is None:
            reports.max_temp_c = data.get("max_temp_c")
        target = data.get("target_temp_c")
        if target is not None and MIN_TEMP_C <= target <= MAX_TEMP_C:
            self._attr_native_target_temperature = target
            self._target_known = True

    @property
    def _running_target(self) -> float | None:
        """Return the target of the cook that runs now.

        After a stop with the top button, the client still has the old target.
        """
        if self.coordinator.data and self.coordinator.is_cooking:
            return self.coordinator.data.target_temp_c
        return None

    @callback
    def _handle_coordinator_update(self) -> None:
        """Keep the target of each cook as the default for the next one."""
        if (running := self._running_target) is not None:
            self._attr_native_target_temperature = running
            self._target_known = True
        super()._handle_coordinator_update()

    @property
    def extra_restore_state_data(self) -> JouleTargetData:
        """Save the target if it is known."""
        cook = self.coordinator.reports.running_cook
        limit = self.coordinator.reports.max_temp_c
        if (running := self._running_target) is not None:
            return JouleTargetData(running, cook, limit)
        return JouleTargetData(
            self._attr_native_target_temperature if self._target_known else None,
            cook,
            limit,
        )

    @property
    def max_temp(self) -> float:
        """Return the highest target, as a round number on the screen."""
        limit = self.coordinator.max_temp_c
        units = self.coordinator.hass.config.units
        if units.temperature_unit == UnitOfTemperature.FAHRENHEIT:
            return (math.floor(limit * 1.8 + 32 + 0.01) - 32) / 1.8 + 1e-6
        return math.floor(limit * 10 + 0.01) / 10

    @property
    def hvac_mode(self) -> HVACMode | None:
        """Return current HVAC mode, or None if nobody can tell."""
        if self.coordinator.resting:
            return None
        if self.coordinator.is_cooking:
            return HVACMode.HEAT
        return HVACMode.OFF

    @property
    def hvac_action(self) -> HVACAction | None:
        """Return the current running HVAC action."""
        if self.coordinator.resting:
            return None
        if not self.coordinator.is_cooking:
            return HVACAction.OFF
        if self.coordinator.is_heating:
            return HVACAction.HEATING
        return HVACAction.IDLE

    @property
    def native_current_temperature(self) -> float | None:
        """Return the current bath water temperature."""
        if self.coordinator.data and not self.coordinator.resting:
            return self.coordinator.data.bath_temp_c
        return None

    @property
    def native_target_temperature(self) -> float | None:
        """Return the target setpoint temperature."""
        if self.coordinator.is_holding:
            return self.coordinator.running_holding_temp_c
        if (running := self._running_target) is not None:
            return running
        if self.coordinator.is_cooking and not self._target_known:
            # Running, but the target was never seen: show nothing, not 56°C.
            return None
        return self._attr_native_target_temperature

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set new target temperature."""
        temp = kwargs.get(ATTR_TEMPERATURE)
        if temp is None:
            return

        target_temp = float(temp)
        hvac_mode = kwargs.get(ATTR_HVAC_MODE)
        if hvac_mode == HVACMode.OFF:
            await self.coordinator.async_stop_cook()

        # Compare with the target that Home Assistant sent to the Joule. After a restart of
        # Home Assistant that is not known, so send the new one. Send it before
        # it is shown: if that fails, the old target stays on the screen.
        cooking = self.coordinator.is_cooking
        if cooking and self._running_target != target_temp:
            await self.coordinator.async_set_temperature(target_temp)
        self._attr_native_target_temperature = target_temp
        self._target_known = True
        if not cooking and hvac_mode == HVACMode.HEAT:
            await self.coordinator.async_start_cook(
                target_temp_c=target_temp,
                cook_time_minutes=self.coordinator.target_cook_time_minutes,
                holding_temp_c=self.coordinator.chosen_holding_temp_c,
            )
        self.async_write_ha_state()

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set new operation mode."""
        if hvac_mode == HVACMode.HEAT:
            if self.coordinator.is_cooking:
                return
            await self.coordinator.async_start_cook(
                target_temp_c=self._attr_native_target_temperature,
                cook_time_minutes=self.coordinator.target_cook_time_minutes,
                holding_temp_c=self.coordinator.chosen_holding_temp_c,
            )
        elif hvac_mode == HVACMode.OFF:
            await self.coordinator.async_stop_cook()

    async def async_turn_on(self) -> None:
        """Turn on circulator."""
        await self.async_set_hvac_mode(HVACMode.HEAT)

    async def async_turn_off(self) -> None:
        """Turn off circulator."""
        await self.async_set_hvac_mode(HVACMode.OFF)
