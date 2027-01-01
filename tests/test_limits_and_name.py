"""The highest temperature, the name, the air pressure, and what a start can carry."""
import asyncio
from unittest.mock import MagicMock

import pytest
from homeassistant.exceptions import HomeAssistantError
from joule_ble.client import joule_pb2 as pb
import custom_components.joule.ask as ask
from custom_components.joule.climate import JouleClimate
from custom_components.joule.config_flow import JouleOptionsFlowHandler
from custom_components.joule.sensor import JoulePressureSensor
from custom_components.joule.text import JouleNameText
from tests.test_joule_timer import program  # noqa: F401
from tests.test_local_patch import FakeJoule, env  # noqa: F401
from tests.test_reports import mem, start, until  # noqa: F401
from tests.test_restart import Saved, dial, updates  # noqa: F401
from tests.test_wifi import joule as wifi_joule  # noqa: F401

MOUNTAIN = 93.4  # a limit that the Joule can give high above the sea


@pytest.fixture
def high(monkeypatch):
    """A Joule that answers with this limit. None: old firmware. "silent": no answer."""
    old = FakeJoule.__init__

    def use(limit):
        def init(self, *a):
            old(self, *a); self.max_temp = limit
        monkeypatch.setattr(FakeJoule, "__init__", init)
    return use


def fahrenheit(co):
    co.hass.config.units.temperature_unit = "°F"


async def test_the_dial_stops_at_the_limit_of_the_joule(env, mem, high):
    high(MOUNTAIN); co, j = await start(env); d = await dial(co)
    await until(lambda: co.reports.max_temp_c); assert d.max_temp == 93.4
    fahrenheit(co); assert round(d.max_temp * 1.8 + 32, 3) == 200  # 200.1 rounded down
    await co.async_unload()


async def test_at_sea_level_nothing_changes(env, mem):
    co, j = await start(env); d = await dial(co); assert d.max_temp == 98.0
    await until(lambda: co.reports.max_temp_c); assert d.max_temp == 98.0
    fahrenheit(co); assert round(d.max_temp * 1.8 + 32, 3) == 208
    await co.async_unload()


async def test_too_hot_is_refused(env, mem, high, program):
    high(MOUNTAIN); co, j = await start(env); await until(lambda: co.reports.max_temp_c)
    with pytest.raises(HomeAssistantError, match=r"93.4 °C \(200 °F\)"):
        await co.async_start_cook(target_temp_c=95.0, cook_time_minutes=60)
    assert not program["starts"] and not co.is_cooking
    await co.async_start_cook(target_temp_c=(200 - 32) / 1.8, cook_time_minutes=60)
    assert program["starts"]; await until(lambda: co.is_cooking)
    with pytest.raises(HomeAssistantError, match="too high"):
        await co.async_set_temperature(95.0)
    assert not program["updates"]
    await co.async_unload()


async def test_the_limit_is_asked_before_a_hot_start(env, mem, high, program):
    high(MOUNTAIN); co, j = await start(env); co.reports._due.pop("limit", None); co.reports.max_temp_c = None
    with pytest.raises(HomeAssistantError, match="too high"):
        await co.async_start_cook(target_temp_c=95.0, cook_time_minutes=60)
    assert not program["starts"]; await co.async_unload()


async def test_no_answer_stops_only_a_hot_start(env, mem, high, program, monkeypatch):
    monkeypatch.setattr(ask, "ASK_TIMEOUT", 0.1); high("silent"); co, j = await start(env)
    with pytest.raises(HomeAssistantError, match="did not start"):
        await co.async_start_cook(target_temp_c=95.0, cook_time_minutes=60)
    assert not program["starts"]
    await co.async_start_cook(target_temp_c=60.0, cook_time_minutes=60); assert program["starts"]
    await co.async_unload()


async def test_old_firmware_gets_the_lower_limit(env, mem, high):
    high(None); co, j = await start(env); await until(lambda: co.reports.max_temp_c)
    assert co.max_temp_c == 90.0; await co.async_unload()


async def test_a_strange_limit_is_not_used(env, mem, high):
    high(0.0); co, j = await start(env); await asyncio.sleep(0.5)
    assert co.reports.max_temp_c is None and co.max_temp_c == 98.0; await co.async_unload()


async def test_the_limit_is_read_during_a_cook_too(env, mem, high, monkeypatch):
    high(MOUNTAIN); old = FakeJoule.__init__

    def init(self, *a):
        old(self, *a); self.step = pb.COOK
    monkeypatch.setattr(FakeJoule, "__init__", init)
    co, j = await start(env); await until(lambda: co.reports.max_temp_c); assert co.is_cooking
    await co.async_unload()


async def test_the_limit_survives_a_restart(env, mem, high):
    high(MOUNTAIN); co, j = await start(env); d = await dial(co); await until(lambda: co.reports.max_temp_c)
    saved = Saved(d.extra_restore_state_data.as_dict()); await co.async_unload()
    high("silent"); co, j = await start(env); d = await dial(co, saved); assert d.max_temp == 93.4
    await co.async_unload()


async def test_hardware_without_a_pressure_sensor(env, mem):
    co, j = await start(env); await until(lambda: co.reports.max_temp_c)
    co.entry.data = {**co.entry.data, "hardware_version": "JC"}
    assert co.max_temp_c == 92.0
    co.entry.options = {"limit_high_temperatures": False}; assert co.max_temp_c == 98.0
    co.entry.data = {**co.entry.data, "hardware_version": "J5"}; co.entry.options = {}; assert co.max_temp_c == 98.0
    await co.async_unload()


@pytest.mark.parametrize("version,shown", [("JC", True), ("J5", False), (None, False)])
async def test_the_setting_is_only_for_that_hardware(env, mem, version, shown, monkeypatch):
    import custom_components.joule.config_flow as cf
    forms = []; monkeypatch.setattr(cf.vol, "Schema", lambda s, *a, **k: forms.append(s) or s)
    co, j = await start(env); co.entry.data = {**co.entry.data, "hardware_version": version}
    flow = JouleOptionsFlowHandler(co.entry); flow.hass = MagicMock(data={"joule": {co.entry.entry_id: co}})
    await flow.async_step_settings(); assert ("limit_high_temperatures" in forms[-1]) is shown
    await co.async_unload()


# --- name --------------------------------------------------------------------

async def named(env, mem):
    co, j = await start(env); co.entry.title = co.entry.data["name"]
    t = JouleNameText(co, co.entry); return co, j, t


async def test_a_new_name_goes_to_the_joule_and_home_assistant(env, mem):
    co, j, t = await named(env, mem); await t.async_set_value("  Bubbles ")
    assert j.names_sent == ["Bubbles"] and t.native_value == "Bubbles"
    kw = co.hass.config_entries.async_update_entry.call_args.kwargs
    assert kw["title"] == "Bubbles" and kw["data"]["name"] == "Bubbles" and kw["data"]["address"] == co.entry.data["address"]
    await co.async_unload()


@pytest.mark.parametrize("name", ["", "   ", "ElevenChars", "🍖🍖🍖🍖🍖🍖🍖"])
async def test_a_bad_name_is_not_sent(env, mem, name):
    co, j, t = await named(env, mem)
    with pytest.raises(HomeAssistantError):
        await t.async_set_value(name)
    assert not j.names_sent; await co.async_unload()


async def test_a_refused_name_changes_nothing(env, mem):
    co, j, t = await named(env, mem); before = t.native_value; co.hass.config_entries.async_update_entry.reset_mock()
    with pytest.raises(HomeAssistantError, match="name did not change"):
        await t.async_set_value("busy")
    assert t.native_value == before and not co.hass.config_entries.async_update_entry.called
    await co.async_unload()


async def test_no_new_name_during_a_cook(env, mem):
    co, j, t = await named(env, mem); j.step = pb.COOK; await until(lambda: co.is_cooking)
    with pytest.raises(HomeAssistantError, match="running"):
        await t.async_set_value("Bubbles")
    assert not j.names_sent; await co.async_unload()


# --- air pressure ------------------------------------------------------------

async def test_air_pressure(env, mem, monkeypatch):
    co, j = await start(env); s = JoulePressureSensor(co, co.entry); assert s.native_value is None
    sent = [855.0]; old = FakeJoule.push

    def push(self, m):
        if m.HasField("circulatorDataPoint"):
            m.circulatorDataPoint.pressure = sent[0]
        old(self, m)
    monkeypatch.setattr(FakeJoule, "push", push)
    await until(lambda: s.native_value == 855.0)
    sent[0] = 855.5; await asyncio.sleep(0.1); assert s.native_value == 855.0
    sent[0] = 857.0; await until(lambda: s.native_value == 857.0)
    await co.async_unload(); assert s.native_value is None


# --- holding temperature and delayed start -----------------------------------

async def test_a_start_carries_the_holding_temperature(env, mem, program):
    co, j = await start(env)
    await co.async_start_cook(target_temp_c=60.0, cook_time_minutes=90, holding_temp_c=55.0)
    p = program["starts"][-1]
    assert (round(p.holdingTemperature, 1), p.cookTime, p.programType) == (55.0, 5400, pb.AUTOMATIC)
    await co.async_stop_cook(); await co.async_start_cook(target_temp_c=60.0, cook_time_minutes=90)
    p = program["starts"][-1]; assert not p.HasField("delayedStart") and not p.HasField("holdingTemperature")
    await co.async_unload()


async def heating(co):
    await until(lambda: co.is_cooking)
    await asyncio.sleep(0.1)  # some readings


async def test_the_original_joule_refuses_to_wait(env, mem, program):
    co, j = await start(env)
    with pytest.raises(HomeAssistantError, match="can't wait"):
        await co.async_start_cook(target_temp_c=60.0, cook_time_minutes=90, delayed_start_minutes=2)
    assert not program["starts"] and not co.is_cooking; await co.async_unload()


async def test_delay_does_not_stop_a_running_cook(env, mem, program):
    co, j = await start(env); await co.async_start_cook(target_temp_c=60.0, cook_time_minutes=90); await heating(co)
    with pytest.raises(HomeAssistantError, match="can't wait"):
        await co.async_start_cook(target_temp_c=50.0, cook_time_minutes=90, delayed_start_minutes=2)
    assert len(program["starts"]) == 1 and co.is_cooking; await co.async_unload()


@pytest.mark.parametrize("extra", [{"holding_temp_c": 55.0}])
async def test_a_refused_program_is_not_started_without_them(env, mem, program, extra):
    program["refuse"] = pb.CS_ERROR_INVALID_PARAM; co, j = await start(env)
    with pytest.raises(HomeAssistantError, match="did not start"):
        await co.async_start_cook(target_temp_c=60.0, cook_time_minutes=90, **extra)
    assert len(program["starts"]) == 1 and not co.is_cooking; await co.async_unload()


@pytest.mark.parametrize("holding,why", [(10.0, "too low"), (95.0, "too high")])
async def test_a_bad_holding_temperature_is_refused(env, mem, high, program, holding, why):
    high(MOUNTAIN); co, j = await start(env); await until(lambda: co.reports.max_temp_c)
    with pytest.raises(HomeAssistantError, match=why):
        await co.async_start_cook(target_temp_c=60.0, cook_time_minutes=90, holding_temp_c=holding)
    assert not program["starts"]; await co.async_unload()
