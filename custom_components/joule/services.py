"""Custom services for ChefSteps / Breville Joule."""

from __future__ import annotations

import logging

import voluptuous as vol
from homeassistant.const import ATTR_DEVICE_ID
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from joule_ble import LIGHT_COLORS, LIGHT_PATTERNS

from .const import (
    ATTR_COLOR,
    ATTR_CONFIRM,
    ATTR_COOK_TIME,
    ATTR_DELAYED_START,
    ATTR_DURATION,
    ATTR_HOLDING_TEMP,
    ATTR_PATTERN,
    ATTR_TARGET_TEMP,
    DEFAULT_LIGHT_SECONDS,
    DOMAIN,
    MAX_LIGHT_SECONDS,
    MAX_TEMP_C,
    MIN_TEMP_C,
    SERVICE_CANCEL_LIGHT,
    SERVICE_CLEAR_ERROR,
    SERVICE_DISPLAY_LIGHT,
    SERVICE_DROP_FOOD,
    SERVICE_FORGET_WIFI,
    SERVICE_IDENTIFY,
    SERVICE_PAIR,
    SERVICE_START_COOK,
    SERVICE_STOP_COOK,
)
from .coordinator import JouleDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

START_COOK_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_DEVICE_ID): vol.All(vol.Coerce(str)),
        vol.Required(ATTR_TARGET_TEMP): vol.All(
            vol.Coerce(float), vol.Range(min=MIN_TEMP_C, max=MAX_TEMP_C)
        ),
        vol.Optional(ATTR_COOK_TIME, default=60): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=4320)
        ),
        vol.Optional(ATTR_DELAYED_START, default=0): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=1440)
        ),
        vol.Optional(ATTR_HOLDING_TEMP, default=0.0): vol.All(
            vol.Coerce(float), vol.Range(min=0.0, max=MAX_TEMP_C)
        ),
    }
)

DEVICE_ACTION_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_DEVICE_ID): vol.All(vol.Coerce(str)),
    }
)

FORGET_WIFI_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_DEVICE_ID): vol.All(vol.Coerce(str)),
        vol.Optional(ATTR_CONFIRM, default=False): bool,
    }
)

DISPLAY_LIGHT_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_DEVICE_ID): vol.All(vol.Coerce(str)),
        vol.Required(ATTR_COLOR): vol.In(list(LIGHT_COLORS)),
        vol.Optional(ATTR_PATTERN, default="solid"): vol.In(list(LIGHT_PATTERNS)),
        vol.Optional(ATTR_DURATION, default=DEFAULT_LIGHT_SECONDS): vol.All(
            vol.Coerce(float), vol.Range(min=1, max=MAX_LIGHT_SECONDS)
        ),
    }
)


def _get_coordinator(
    hass: HomeAssistant, call: ServiceCall
) -> JouleDataUpdateCoordinator:
    """Resolve coordinator from device_id or single configured Joule."""
    device_id = call.data.get(ATTR_DEVICE_ID)

    if device_id:
        dev_reg = dr.async_get(hass)
        device = dev_reg.async_get(device_id)
        if device:
            entry_id = getattr(
                device,
                "config_entry_id",
                getattr(device, "primary_config_entry", None),
            )
            if entry_id and entry_id in hass.data.get(DOMAIN, {}):
                return hass.data[DOMAIN][entry_id]
            for eid in getattr(device, "config_entries", []):
                if eid in hass.data.get(DOMAIN, {}):
                    return hass.data[DOMAIN][eid]
        # Never use another Joule than the one that was asked for.
        raise HomeAssistantError("This device is not a Joule that is set up")

    # No device given: use the only Joule, if there is one
    coordinators: dict[str, JouleDataUpdateCoordinator] = hass.data.get(DOMAIN, {})
    if len(coordinators) == 1:
        return next(iter(coordinators.values()))

    raise HomeAssistantError("Could not determine which Joule device to target")


async def async_setup_services(hass: HomeAssistant) -> None:
    """Register custom services for Joule."""

    async def handle_start_cook(call: ServiceCall) -> None:
        coord = _get_coordinator(hass, call)
        await coord.async_start_cook(
            target_temp_c=call.data[ATTR_TARGET_TEMP],
            cook_time_minutes=call.data.get(ATTR_COOK_TIME),
            delayed_start_minutes=call.data.get(ATTR_DELAYED_START, 0),
            holding_temp_c=call.data.get(ATTR_HOLDING_TEMP, 0.0),
        )

    async def handle_stop_cook(call: ServiceCall) -> None:
        coord = _get_coordinator(hass, call)
        await coord.async_stop_cook()

    async def handle_drop_food(call: ServiceCall) -> None:
        coord = _get_coordinator(hass, call)
        await coord.async_drop_food()

    async def handle_clear_error(call: ServiceCall) -> None:
        coord = _get_coordinator(hass, call)
        await coord.async_clear_errors()

    async def handle_identify(call: ServiceCall) -> None:
        coord = _get_coordinator(hass, call)
        await coord.async_identify()

    async def handle_pair(call: ServiceCall) -> None:
        coord = _get_coordinator(hass, call)
        await coord.async_pair_again()

    async def handle_forget_wifi(call: ServiceCall) -> ServiceResponse:
        coord = _get_coordinator(hass, call)
        return await coord.async_saved_wifi(forget=call.data.get(ATTR_CONFIRM) is True)

    async def handle_display_light(call: ServiceCall) -> None:
        coord = _get_coordinator(hass, call)
        await coord.async_display_light(
            call.data[ATTR_COLOR], call.data[ATTR_PATTERN], call.data[ATTR_DURATION]
        )

    async def handle_cancel_light(call: ServiceCall) -> None:
        coord = _get_coordinator(hass, call)
        await coord.async_cancel_light()

    hass.services.async_register(
        DOMAIN, SERVICE_CANCEL_LIGHT, handle_cancel_light, schema=DEVICE_ACTION_SCHEMA
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_DISPLAY_LIGHT,
        handle_display_light,
        schema=DISPLAY_LIGHT_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN, SERVICE_START_COOK, handle_start_cook, schema=START_COOK_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_STOP_COOK, handle_stop_cook, schema=DEVICE_ACTION_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_DROP_FOOD, handle_drop_food, schema=DEVICE_ACTION_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_CLEAR_ERROR, handle_clear_error, schema=DEVICE_ACTION_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_IDENTIFY, handle_identify, schema=DEVICE_ACTION_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_PAIR, handle_pair, schema=DEVICE_ACTION_SCHEMA
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_FORGET_WIFI,
        handle_forget_wifi,
        schema=FORGET_WIFI_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )


async def async_unload_services(hass: HomeAssistant) -> None:
    """Unregister services when last entry is unloaded."""
    if not hass.data.get(DOMAIN):
        hass.services.async_remove(DOMAIN, SERVICE_START_COOK)
        hass.services.async_remove(DOMAIN, SERVICE_STOP_COOK)
        hass.services.async_remove(DOMAIN, SERVICE_DROP_FOOD)
        hass.services.async_remove(DOMAIN, SERVICE_CLEAR_ERROR)
        hass.services.async_remove(DOMAIN, SERVICE_IDENTIFY)
        hass.services.async_remove(DOMAIN, SERVICE_PAIR)
        hass.services.async_remove(DOMAIN, SERVICE_FORGET_WIFI)
        hass.services.async_remove(DOMAIN, SERVICE_DISPLAY_LIGHT)
        hass.services.async_remove(DOMAIN, SERVICE_CANCEL_LIGHT)
