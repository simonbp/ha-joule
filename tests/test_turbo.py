"""What a Joule Turbo gets: no clutter, clear errors, honest states, a report to share."""
import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import HomeAssistantError
import joule_ble.client as lib
from custom_components.joule import button
from custom_components.joule.const import DOMAIN
from custom_components.joule.diagnostics import async_get_config_entry_diagnostics
from tests.test_local_patch import FakeJoule, coord, env, make  # noqa: F401


@pytest.fixture
def turbo(monkeypatch, env):
    old = FakeJoule.__init__

    def init(self, cb):
        old(self, cb); self.services.get_service = lambda u: u == lib.UUID_BREVILLE_SERVICE

    async def write(self, ch, payload, response=True):
        pass  # it does not understand us

    monkeypatch.setattr(FakeJoule, "__init__", init); monkeypatch.setattr(FakeJoule, "write_gatt_char", write)
    monkeypatch.setattr(lib.JouleClient, "_start_live_feed", AsyncMock())  # it would wait 5 s for an answer
    return env


async def start(turbo):
    c = make(); co, entry = coord(c); await c.connect(); await asyncio.sleep(0.05)
    assert c.is_breville_profile
    return co, entry, turbo[-1]


async def test_no_readings_is_not_shown_as_off(turbo):
    co, _, _ = await start(turbo); assert co.client.is_connected and not co.client.has_live_data
    co.client._handle_circulator_data_point(lib.joule_pb2.CirculatorDataPoint(bathTemp=40.0)); assert co.client.has_live_data
    await co.client.disconnect()


async def test_clear_errors(turbo, monkeypatch):
    co, _, j = await start(turbo); co._async_wait_for_readings = lambda: asyncio.sleep(0)
    for action in (co.async_display_light("blue", "solid", 5), co.async_cancel_light(), co.async_saved_wifi(False), co.async_check_connection()):
        with pytest.raises(HomeAssistantError, match="only on the original Joule"):
            await action
    await co.client.disconnect()


async def test_buttons(turbo):
    co, entry, _ = await start(turbo); hass = MagicMock(data={DOMAIN: {entry.entry_id: co}}); added = []
    await button.async_setup_entry(hass, entry, added.extend)
    assert len(added) == 4 and not any(isinstance(b, button.JouleConnectionCheckButton) for b in added)
    await co.client.disconnect()


async def test_report_to_share(turbo):
    co, entry, j = await start(turbo); entry.data = {**entry.data, "name": "Private name", "serial_number": "SECRET-1", "auth_key": "c0ffee", "model": "Joule Turbo"}
    j.notify(MagicMock(), bytearray(b'{"type":3}')); await asyncio.sleep(0.02)
    d = await async_get_config_entry_diagnostics(MagicMock(data={DOMAIN: {entry.entry_id: co}}), entry)
    text = json.dumps(d)
    assert d["turbo"] and d["connected"] and not d["readings_ever_received"] and d["paired_with_key"]
    assert d["messages_on_this_connection"]["message that looks like JSON"] == 1
    for private in ("SECRET-1", "c0ffee", "Private name", entry.data["address"]):
        assert private not in text
    await co.client.disconnect()
