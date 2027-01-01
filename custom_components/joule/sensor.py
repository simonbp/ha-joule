"""Sensor platform for ChefSteps / Breville Joule."""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from typing import Any

import homeassistant.util.dt as dt_util
from homeassistant.components import bluetooth
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    PERCENTAGE,
    REVOLUTIONS_PER_MINUTE,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    UnitOfPressure,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity
from joule_ble import CookState, ErrorState

from .const import DOMAIN
from .coordinator import JouleDataUpdateCoordinator
from .entity import JouleEntity, is_turbo
from .reports import COOK_TIMES, STOP_OPTIONS, pb

SIGNAL_MAX_AGE = 300.0  # seconds
FINISH_MARGIN = timedelta(seconds=5)

# Wear counters. Off unless you turn them on. Names say what was counted.
COUNTERS: dict[str, int] = {
    "motor_running_time": pb.MOTOR_RUNNING_MINS_LT,
    "motor_revolutions": pb.TOTAL_REVOLUTIONS,
    "motor_stalls": pb.NUM_MOTOR_STALLS,
    "motor_overcurrents": pb.NUM_MOTOR_OVER_CURRENT_ERRORS,
    "low_water_stops": pb.NUM_OOW_ERRORS,
    "overheating_stops": pb.NUM_OVERTEMP_ERRORS,
    "tilt_trips": pb.NUM_ACCELEROMETER_TRIPS,
    "button_presses": pb.NUM_BUTTON_PRESSES,
    "cooks_interrupted": pb.NUM_COOKS_INTERRUPTED,
}

COMMON_SENSOR_DESCRIPTIONS: tuple[SensorEntityDescription, ...] = (
    SensorEntityDescription(
        key="bath_temp",
        translation_key="bath_temp",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
    ),
    SensorEntityDescription(
        key="cook_status",
        translation_key="cook_status",
        device_class=SensorDeviceClass.ENUM,
        options=[
            "idle",
            "pre_heating",
            "waiting_for_food",
            "cooking",
            "waiting_for_remove_food",
            "error",
            "unknown",
        ],
    ),
    SensorEntityDescription(
        key="time_remaining",
        translation_key="time_remaining",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="heater_temp",
        translation_key="heater_temp",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="upper_board_temp",
        translation_key="upper_board_temp",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="lower_board_temp",
        translation_key="lower_board_temp",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="motor_rpm",
        translation_key="motor_rpm",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=REVOLUTIONS_PER_MINUTE,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="heater_power",
        translation_key="heater_power",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="error_severity",
        translation_key="error_severity",
        device_class=SensorDeviceClass.ENUM,
        options=["no_error", "soft_error", "hard_error"],
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)

BREVILLE_TURBO_SENSOR_DESCRIPTIONS: tuple[SensorEntityDescription, ...] = (
    SensorEntityDescription(
        key="turbo_cook_state",
        translation_key="turbo_cook_state",
        device_class=SensorDeviceClass.ENUM,
        options=["no_turbo", "turbo_enabled", "turbo_timed_out"],
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)

SENSOR_DESCRIPTIONS: tuple[SensorEntityDescription, ...] = (
    COMMON_SENSOR_DESCRIPTIONS + BREVILLE_TURBO_SENSOR_DESCRIPTIONS
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Joule sensors from a config entry."""
    coordinator: JouleDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]

    is_breville = is_turbo(coordinator, entry)

    descriptions = list(COMMON_SENSOR_DESCRIPTIONS)
    if is_breville:
        descriptions.extend(BREVILLE_TURBO_SENSOR_DESCRIPTIONS)
    else:
        # Purge any orphaned turbo_cook_state entity from registry for ChefSteps devices
        ent_reg = er.async_get(hass)
        turbo_unique_id = f"{entry.data['address']}_turbo_cook_state"
        if entity_id := ent_reg.async_get_entity_id("sensor", DOMAIN, turbo_unique_id):
            ent_reg.async_remove(entity_id)

    entities: list[SensorEntity] = [
        JouleSensor(coordinator, entry, desc) for desc in descriptions
    ]
    entities.append(JouleCookFinishTimeSensor(coordinator, entry))
    entities.append(JouleSignalSensor(coordinator, entry))
    if not is_breville:
        if not coordinator.has_no_pressure_sensor:
            entities.append(JoulePressureSensor(coordinator, entry))
        entities.append(JouleStopReasonSensor(coordinator, entry))
        entities.append(JouleStopTimeSensor(coordinator, entry))
        entities.append(JouleLastRestartSensor(coordinator, entry))
        entities.append(JouleTimeWithoutPowerSensor(coordinator, entry))
        entities.append(JouleSavedWifiSensor(coordinator, entry))
        entities.extend(
            JouleCookTimeSensor(coordinator, entry, key) for key in COOK_TIMES
        )
        entities.extend(JouleCounterSensor(coordinator, entry, key) for key in COUNTERS)
    async_add_entities(entities)


class JouleSensor(JouleEntity, SensorEntity):
    """Generic telemetry or status sensor for Joule."""

    def __init__(
        self,
        coordinator: JouleDataUpdateCoordinator,
        entry: ConfigEntry,
        description: SensorEntityDescription,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, entry)
        self.entity_description = description
        self._attr_unique_id = f"{entry.data['address']}_{description.key}"

    @property
    def native_value(self) -> Any:
        """Return sensor value from coordinator telemetry."""
        if not self.coordinator.data or self.coordinator.resting:
            return None

        state = self.coordinator.data
        key = self.entity_description.key

        if key == "bath_temp":
            return state.bath_temp_c
        if key == "cook_status":
            if self.coordinator.stopped_by_button:
                return CookState.IDLE.value
            if self.coordinator.timer_done:
                return CookState.WAITING_FOR_REMOVE_FOOD.value
            # A status that is not in the list would break this sensor.
            step = state.program_step.value
            return (
                step
                if step in self.entity_description.options
                else CookState.UNKNOWN.value
            )
        if key == "time_remaining":
            return state.time_remaining_seconds
        if key == "heater_temp":
            return state.heater_temp_c
        if key == "upper_board_temp":
            return state.upper_board_temp_c
        if key == "lower_board_temp":
            return state.lower_board_temp_c
        if key == "motor_rpm":
            return state.motor_rpm
        if key == "heater_power":
            if state.heater_pwm is not None:
                val = (
                    state.heater_pwm
                    if state.heater_pwm > 1.0
                    else state.heater_pwm * 100.0
                )
                return round(val, 1)
            return None
        if key == "error_severity":
            if self.coordinator.stopped_by_button:
                return ErrorState.NO_ERROR.value
            return state.error_state.value
        if key == "turbo_cook_state":
            return state.turbo_cook_state.value

        return None


class JouleCookFinishTimeSensor(JouleEntity, SensorEntity):
    """Timestamp sensor for when cooking finishes, enabling live Lovelace countdowns."""

    _attr_translation_key = "cook_finish_time"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(
        self, coordinator: JouleDataUpdateCoordinator, entry: ConfigEntry
    ) -> None:
        """Initialize the timestamp sensor."""
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.data['address']}_cook_finish_time"
        self._finish: datetime | None = None

    @property
    def native_value(self) -> datetime | None:
        """Return calculated expected cook completion timestamp."""
        if (
            self.coordinator.data
            and self.coordinator.data.program_step == CookState.COOKING
            and self.coordinator.data.time_remaining_seconds
            and self.coordinator.data.time_remaining_seconds > 0
        ):
            finish = dt_util.utcnow() + timedelta(
                seconds=self.coordinator.data.time_remaining_seconds
            )
            # Readings arrive a little early or late. Don't follow each of them.
            if self._finish is None or abs(finish - self._finish) > FINISH_MARGIN:
                self._finish = finish.replace(microsecond=0)
            return self._finish
        self._finish = None
        return None


class JouleReportSensor(JouleEntity, SensorEntity):
    """Something the original Joule remembers. Unknown means: can't tell."""

    def __init__(
        self, coordinator: JouleDataUpdateCoordinator, entry: ConfigEntry, key: str
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, entry)
        self._key = key
        self._attr_translation_key = key
        self._attr_unique_id = f"{entry.data['address']}_{key}"

    @property
    def available(self) -> bool:
        """Keep showing it while disconnected: it is about the past."""
        return True


class JouleStopReasonSensor(JouleReportSensor):
    """Why the Joule last stopped."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = STOP_OPTIONS

    def __init__(
        self, coordinator: JouleDataUpdateCoordinator, entry: ConfigEntry
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, entry, "last_stop_reason")

    @property
    def native_value(self) -> str | None:
        """Return the reason."""
        return self.coordinator.reports.stop_reason


class JouleStopTimeSensor(JouleReportSensor):
    """When the Joule last stopped."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(
        self, coordinator: JouleDataUpdateCoordinator, entry: ConfigEntry
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, entry, "last_stop")

    @property
    def native_value(self) -> datetime | None:
        """Return the time."""
        return self.coordinator.reports.stop_time


class JouleRestartData(ExtraStoredData):
    """The last restart of the Joule, kept across restarts."""

    def __init__(self, time: datetime | None, latest: datetime | None) -> None:
        """Initialize the stored data."""
        self.time = time
        self.latest = latest

    def as_dict(self) -> dict[str, Any]:
        """Return the stored data."""
        return {
            "time": self.time.isoformat() if self.time else None,
            "latest": self.latest.isoformat() if self.latest else None,
        }


class JouleLastRestartSensor(JouleReportSensor, RestoreEntity):
    """When the Joule last got power or restarted."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self, coordinator: JouleDataUpdateCoordinator, entry: ConfigEntry
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, entry, "last_restart")

    async def async_added_to_hass(self) -> None:
        """Restore the last known time."""
        await super().async_added_to_hass()
        if (extra := await self.async_get_last_extra_data()) is None:
            return
        data = extra.as_dict()
        if not data.get("time") or not data.get("latest"):
            return
        times = [dt_util.parse_datetime(data[key]) for key in ("time", "latest")]
        if all(when and when.tzinfo for when in times):
            self.coordinator.reports.last_restart.restore(*times)

    @property
    def extra_restore_state_data(self) -> JouleRestartData:
        """Save the time."""
        known = self.coordinator.reports.last_restart
        return JouleRestartData(known.time, known.latest)

    @property
    def native_value(self) -> datetime | None:
        """Return the time."""
        return self.coordinator.reports.last_restart.time


class JouleTimeWithoutPowerSensor(JouleReportSensor):
    """How long the power was off, if that ended the last cook."""

    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_suggested_display_precision = 0
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self, coordinator: JouleDataUpdateCoordinator, entry: ConfigEntry
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, entry, "time_without_power")

    @property
    def native_value(self) -> float | None:
        """Return the minutes."""
        off = self.coordinator.reports.time_without_power
        return None if off is None else round(off.total_seconds() / 60, 1)


class JouleSignalSensor(JouleEntity, SensorEntity):
    """Bluetooth signal strength. Unknown if the last signal is old."""

    _attr_translation_key = "signal_strength"
    _attr_device_class = SensorDeviceClass.SIGNAL_STRENGTH
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = SIGNAL_STRENGTH_DECIBELS_MILLIWATT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(
        self, coordinator: JouleDataUpdateCoordinator, entry: ConfigEntry
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.data['address']}_signal_strength"

    @property
    def native_value(self) -> int | None:
        """Return the strength of a recent signal."""
        info = bluetooth.async_last_service_info(
            self.hass, self.coordinator.address, connectable=True
        )
        if info is None or time.monotonic() - info.time > SIGNAL_MAX_AGE:
            return None
        return info.rssi


class JoulePressureSensor(JouleEntity, SensorEntity):
    """Air pressure, measured by the Joule. Unknown if it sends none."""

    _attr_translation_key = "air_pressure"
    _attr_device_class = SensorDeviceClass.ATMOSPHERIC_PRESSURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPressure.HPA
    _attr_suggested_display_precision = 0
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(
        self, coordinator: JouleDataUpdateCoordinator, entry: ConfigEntry
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.data['address']}_air_pressure"

    @property
    def native_value(self) -> float | None:
        """Return the pressure, or None while there are no live readings."""
        client = self.coordinator.client
        return client.state.air_pressure_hpa if client.has_live_data else None


class JouleCookTimeSensor(JouleReportSensor):
    """One moment of the current cook, or of the latest one that was seen."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP

    @property
    def native_value(self) -> datetime | None:
        """Return the time."""
        return self.coordinator.reports.cook.get(self._key)


class JouleSavedWifiSensor(JouleReportSensor):
    """How many Wi-Fi networks the Joule remembers."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _unrecorded_attributes = frozenset({"networks"})

    def __init__(
        self, coordinator: JouleDataUpdateCoordinator, entry: ConfigEntry
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, entry, "saved_wifi")

    @property
    def native_value(self) -> int | None:
        """Return the number of saved networks."""
        wifi = self.coordinator.reports.wifi
        return None if wifi is None else len(wifi["saved_networks"])

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the names, and whether the Joule is really local-only."""
        wifi = self.coordinator.reports.wifi
        if wifi is None:
            return None
        return {
            "networks": wifi["saved_networks"],
            "connected_to_wifi": wifi["connected_to_wifi"],
            "cloud_login_saved": wifi["cloud_login_saved"],
            "local_only": wifi["local_only"],
        }


class JouleCounterSensor(JouleReportSensor):
    """A wear counter, read about once a day while this sensor is turned on."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(
        self, coordinator: JouleDataUpdateCoordinator, entry: ConfigEntry, key: str
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, entry, key)
        if key == "motor_running_time":
            self._attr_device_class = SensorDeviceClass.DURATION
            self._attr_native_unit_of_measurement = UnitOfTime.MINUTES
            self._attr_suggested_unit_of_measurement = UnitOfTime.HOURS

    async def async_added_to_hass(self) -> None:
        """Ask for the counters from now on."""
        await super().async_added_to_hass()
        self.coordinator.reports.counters_wanted.add(self._key)

    async def async_will_remove_from_hass(self) -> None:
        """Stop asking for them."""
        self.coordinator.reports.counters_wanted.discard(self._key)
        await super().async_will_remove_from_hass()

    @property
    def native_value(self) -> float | None:
        """Return the count."""
        return self.coordinator.reports.counters.get(COUNTERS[self._key])
