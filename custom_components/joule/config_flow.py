"""Config flow for ChefSteps / Breville Joule integration."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_discovered_service_info,
)
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from joule_ble import (
    JouleAuthData,
    JouleAuthenticationError,
    JouleBluetoothDeviceData,
    JouleClient,
    JouleConnectionError,
    JouleDeviceInfo,
    JouleModel,
    JouleTimeoutError,
)

from .const import (
    CONF_AUTO_START_TIMER,
    CONF_IDLE_TIMEOUT,
    CONF_LIMIT_HIGH_TEMP,
    DEFAULT_AUTO_START_TIMER,
    DEFAULT_IDLE_TIMEOUT,
    DEFAULT_NAME,
    DOMAIN,
    TURBO_URL,
    UUID_BREVILLE_SERVICE,
    UUID_CHEFSTEP_STREAM_SERVICE,
)

if TYPE_CHECKING:
    from .coordinator import JouleDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

CONF_NETWORKS = "networks"


class JouleConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Joule."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize flow."""
        self._discovery_info: BluetoothServiceInfoBleak | None = None
        self._discovered_devices: dict[str, BluetoothServiceInfoBleak] = {}
        self._client: JouleClient | None = None
        self._name: str = DEFAULT_NAME
        self._turbo_accepted = False
        self._failures = 0
        self._stage = "connect"  # how far pairing got

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> FlowResult:
        """Handle Bluetooth discovery."""
        await self.async_set_unique_id(discovery_info.address)
        self._abort_if_unique_id_configured()

        self._discovery_info = discovery_info
        self._name = discovery_info.name or DEFAULT_NAME

        self.context["title_placeholders"] = {"name": self._name}
        return await self.async_step_bluetooth_confirm()

    async def async_step_bluetooth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Confirm discovery before pairing."""
        if user_input is not None:
            return await self.async_step_pair()

        return self.async_show_form(
            step_id="bluetooth_confirm",
            description_placeholders={"name": self._name},
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle manual user initiation."""
        errors: dict[str, str] = {}

        if user_input is not None:
            address = user_input[CONF_ADDRESS]
            await self.async_set_unique_id(address, raise_on_progress=False)
            self._abort_if_unique_id_configured()

            self._discovery_info = self._discovered_devices[address]
            self._name = self._discovery_info.name or DEFAULT_NAME
            return await self.async_step_pair()

        current_addresses = self._async_current_ids()
        for disc in async_discovered_service_info(self.hass, connectable=True):
            if disc.address in current_addresses:
                continue

            service_uuids = set(disc.service_uuids)
            if (
                UUID_CHEFSTEP_STREAM_SERVICE in service_uuids
                or UUID_BREVILLE_SERVICE in service_uuids
                or (disc.name and "joule" in disc.name.lower())
            ):
                self._discovered_devices[disc.address] = disc

        if not self._discovered_devices:
            return self.async_abort(reason="no_devices_found")

        device_options = {
            addr: f"{disc.name or DEFAULT_NAME} ({addr})"
            for addr, disc in self._discovered_devices.items()
        }

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {vol.Required(CONF_ADDRESS): vol.In(device_options)}
            ),
            errors=errors,
        )

    def _looks_like_turbo(self) -> bool:
        """Return True if the advertisement is from a Joule Turbo."""
        assert self._discovery_info is not None
        info = JouleBluetoothDeviceData().update(
            self._discovery_info.device, self._discovery_info.advertisement
        )
        return info is not None and info.model == JouleModel.JOULE_TURBO

    async def async_step_turbo(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Say that the Turbo is untested. The person decides."""
        if user_input is None:
            return self.async_show_form(
                step_id="turbo",
                description_placeholders={"name": self._name, "url": TURBO_URL},
            )
        self._turbo_accepted = True
        return await self.async_step_pair()

    async def async_step_pair(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Perform BLE connection and authenticated pairing."""
        errors: dict[str, str] = {}
        assert self._discovery_info is not None

        if not self._turbo_accepted and self._looks_like_turbo():
            return await self.async_step_turbo()

        if user_input is None:
            return self.async_show_form(
                step_id="pair",
                description_placeholders={"name": self._name},
            )

        client = self._create_client()
        try:
            # Connect without auto-starting cook feed so pairing is not blocked
            self._stage = "connect"
            await client.connect(timeout=15.0, auto_start_feed=False)

            if client.is_breville_profile is True and not self._turbo_accepted:
                await client.disconnect()
                return await self.async_step_turbo()

            dev_info, auth_data = await self._async_exchange_key(client)
            await client.disconnect()
            entry_data = self._entry_data(dev_info, auth_data)
            return self.async_create_entry(title=entry_data["name"], data=entry_data)
        except JouleTimeoutError:
            errors["base"] = "pairing_timeout"
        except (JouleConnectionError, TimeoutError):
            errors["base"] = "cannot_connect"
        except JouleAuthenticationError:
            errors["base"] = "pairing_timeout"
        except Exception:
            _LOGGER.exception("Unexpected error during Joule pairing")
            errors["base"] = "unknown"
        finally:
            if client.is_connected:
                await client.disconnect()

        self._failures += 1
        if self._turbo_accepted and self._failures > 1:
            # Say how far it got, so that it can be reported.
            _LOGGER.warning(
                "Joule Turbo setup stopped at: %s (%s)", self._stage, errors["base"]
            )
            return self.async_abort(
                reason="turbo_failed",
                description_placeholders={
                    "stage": f"{self._stage} ({errors['base']})",
                    "url": TURBO_URL,
                },
            )

        return self.async_show_form(
            step_id="pair",
            description_placeholders={"name": self._name},
            errors=errors,
        )

    def _create_client(self) -> JouleClient:
        """Create a client for the discovered Joule."""
        assert self._discovery_info is not None
        ble_device = self._discovery_info.device
        info = JouleBluetoothDeviceData().update(
            ble_device, self._discovery_info.advertisement
        )
        return JouleClient(
            ble_device,
            recipient_address=(info.recipient_address or None) if info else None,
        )

    async def _async_exchange_key(
        self, client: JouleClient
    ) -> tuple[JouleDeviceInfo, JouleAuthData]:
        """Pair with the top button. Return the device information and the key."""
        # Identify circulator to read device info
        self._stage = "identify"
        dev_info = None
        try:
            dev_info = await client.identify()
        except (JouleTimeoutError, TimeoutError) as err:
            _LOGGER.debug(
                "Initial identify query timed out (%s); attempting key exchange / pairing first...",
                err,
            )

        # Perform pairing / key exchange: prompts user with flashing LED to press top button
        self._stage = "pair, identified" if dev_info else "pair, not identified"
        auth_data = await client.start_key_exchange(timeout=30.0)

        # If initial identify query was gated behind pairing, re-try identify now
        if dev_info is None or not dev_info.serial_number:
            try:
                dev_info = await client.identify()
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "Post-auth identify query skipped or timed out: %s", err
                )
                dev_info = client.device_info
        return dev_info, auth_data

    def _entry_data(
        self, dev_info: JouleDeviceInfo, auth_data: JouleAuthData | None
    ) -> dict[str, Any]:
        """Return what Home Assistant saves about the Joule."""
        assert self._discovery_info is not None
        entry_data: dict[str, Any] = {
            CONF_ADDRESS: self._discovery_info.address,
            "name": dev_info.name or self._name,
            "model": dev_info.model,
            "serial_number": dev_info.serial_number,
            "hardware_version": dev_info.hardware_version,
            "firmware_version": dev_info.firmware_version,
        }
        if dev_info.recipient_address:
            try:
                entry_data["recipient_address"] = dev_info.recipient_address.decode(
                    "utf-8"
                )
            except UnicodeDecodeError:
                entry_data["recipient_address"] = dev_info.recipient_address.hex()
        if auth_data and auth_data.secret_key:
            entry_data["auth_key"] = (
                auth_data.secret_key.hex()
                if isinstance(auth_data.secret_key, bytes)
                else str(auth_data.secret_key)
            )
        return entry_data

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> FlowResult:
        """Ask to pair again, because the Joule refuses the saved key."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Pair again. All entities and settings stay."""
        entry_id = self.context["entry_id"]
        entry = self.hass.config_entries.async_get_entry(entry_id)
        errors: dict[str, str] = {}
        if user_input is not None:
            coordinator = self.hass.data.get(DOMAIN, {}).get(entry_id)
            try:
                if coordinator is None:
                    errors["base"] = "cannot_connect"
                elif await coordinator.async_pair():
                    return self.async_abort(reason="reauth_successful")
                else:
                    errors["base"] = "pairing_timeout"
            except (JouleTimeoutError, JouleAuthenticationError):
                errors["base"] = "pairing_timeout"
            except (JouleConnectionError, TimeoutError):
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error while pairing again")
                errors["base"] = "unknown"
        return self.async_show_form(
            step_id="reauth_confirm",
            description_placeholders={
                "name": entry.data.get("name", DEFAULT_NAME) if entry else DEFAULT_NAME
            },
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Get options flow."""
        return JouleOptionsFlowHandler(config_entry)


class JouleOptionsFlowHandler(config_entries.OptionsFlow):
    """Handle Joule options."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        """Initialize options flow."""
        self._config_entry = config_entry

    @property
    def _entry(self) -> config_entries.ConfigEntry:
        """Return config entry safely across HA core versions."""
        if hasattr(self, "config_entry") and self.config_entry:
            return self.config_entry
        return self._config_entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Offer the settings, and the saved Wi-Fi if this Joule has any."""
        if self._coordinator is None or self._coordinator.client.is_breville_profile:
            return await self.async_step_settings()
        return self.async_show_menu(step_id="init", menu_options=["settings", "wifi"])

    @property
    def _coordinator(self) -> JouleDataUpdateCoordinator | None:
        """Return the running Joule, or None."""
        return self.hass.data.get(DOMAIN, {}).get(self._entry.entry_id)

    async def async_step_wifi(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Show the saved Wi-Fi networks, and forget the chosen ones."""
        coordinator = self._coordinator
        errors: dict[str, str] = {}
        try:
            if coordinator is None:
                raise HomeAssistantError("The Joule is not loaded. Reload it first")
            if user_input is not None:
                if chosen := set(user_input[CONF_NETWORKS]):
                    await coordinator.async_saved_wifi(forget=chosen)
                    return self.async_abort(reason="wifi_forgotten")
                errors["base"] = "choose_network"
            wifi = await coordinator.async_saved_wifi(forget=False)
        except HomeAssistantError as err:
            return self.async_abort(
                reason="wifi_failed", description_placeholders={"error": str(err)}
            )
        if not wifi["saved_networks"]:
            return self.async_abort(
                reason="wifi_none" if wifi["local_only"] else "wifi_leftover"
            )
        names = {name: name for name in wifi["saved_networks"]}
        return self.async_show_form(
            step_id="wifi",
            data_schema=vol.Schema(
                {vol.Required(CONF_NETWORKS, default=[]): cv.multi_select(names)}
            ),
            errors=errors,
        )

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Manage Joule options."""
        if user_input is not None:
            # Keep the options that are not on this form, such as the cook time.
            return self.async_create_entry(
                title="", data={**self._entry.options, **user_input}
            )

        extra: dict[Any, Any] = {}
        if self._coordinator and self._coordinator.has_no_pressure_sensor:
            limited = self._entry.options.get(CONF_LIMIT_HIGH_TEMP, True)
            extra[vol.Optional(CONF_LIMIT_HIGH_TEMP, default=limited)] = bool
        return self.async_show_form(
            step_id="settings",
            data_schema=vol.Schema(
                {
                    **extra,
                    vol.Optional(
                        CONF_AUTO_START_TIMER,
                        default=self._entry.options.get(
                            CONF_AUTO_START_TIMER, DEFAULT_AUTO_START_TIMER
                        ),
                    ): bool,
                    vol.Optional(
                        CONF_IDLE_TIMEOUT,
                        default=self._entry.options.get(
                            CONF_IDLE_TIMEOUT, DEFAULT_IDLE_TIMEOUT
                        ),
                    ): vol.All(vol.Coerce(int), vol.Range(min=0, max=3600)),
                }
            ),
        )
