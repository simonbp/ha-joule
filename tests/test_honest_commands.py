"""A command that did not work must say so, and unknown must not look like off."""
import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import HomeAssistantError
from joule_ble import CookState, JouleConnectionError, JouleTimeoutError
from joule_ble.client import joule_pb2 as pb
import custom_components.joule.coordinator as coo
import custom_components.joule.patched_client as pc
import custom_components.joule.sensor as se
from custom_components.joule.binary_sensor import BINARY_SENSOR_DESCRIPTIONS, JouleBinarySensor
from tests.test_joule_timer import begin, program  # noqa: F401
from tests.test_local_patch import FakeJoule, env, ready  # noqa: F401
from tests.test_reports import mem, start, until  # noqa: F401
from tests.test_restart import dial  # noqa: F401
from tests.test_wifi import joule as wifi_joule  # noqa: F401


@pytest.mark.parametrize("extra", [{"delayed_start_minutes": 60}, {"holding_temp_c": 50.0}])
async def test_original_joule_refuses_what_it_cannot_do(env, mem, program, extra):
    co, j = await start(env)
    with pytest.raises(HomeAssistantError, match="Nothing was started"):
        await co.async_start_cook(target_temp_c=46.1, cook_time_minutes=90, **extra)
    assert not program["starts"] and not co.is_cooking
    await co.async_unload()


async def test_a_reading_is_not_an_answer_to_a_new_target(env, mem, program, monkeypatch):
    co, j, d = await begin(env, mem)
    j.step = pb.WAIT_FOR_FOOD; await until(lambda: co.data.program_step == CookState.WAITING_FOR_FOOD)
    await co.async_drop_food(); await until(lambda: co.data.time_remaining_seconds)
    old = FakeJoule.write_gatt_char

    async def refuse(self, ch, payload, response=True):
        m = pb.StreamMessage(); m.ParseFromString(bytes(payload))
        if not m.HasField("updateProgramRequest"):
            return await old(self, ch, payload, response)
        await asyncio.sleep(0.1)  # readings arrive first
        r = pb.StreamMessage(); r.updateProgramReply.result = pb.CS_ERROR_INVALID_STATE; self.push(r)

    monkeypatch.setattr(FakeJoule, "write_gatt_char", refuse)
    with pytest.raises(HomeAssistantError, match="target did not change"):
        await d.async_set_temperature(temperature=50.0)
    assert d.native_target_temperature == 46.1
    monkeypatch.setattr(FakeJoule, "write_gatt_char", old)
    await d.async_set_temperature(temperature=50.0)
    assert d.native_target_temperature == 50.0 and co.client.state.target_temp_c == 50.0
    await co.async_unload()


async def test_off_with_a_temperature_stops(env, mem, program):
    co, j, d = await begin(env, mem)
    await d.async_set_temperature(temperature=50.0, hvac_mode="off")
    assert not co.is_cooking and not program["updates"] and d.native_target_temperature == 50.0
    await co.async_unload()


async def test_a_new_target_never_starts_the_joule(env, mem, program):
    co, j = await start(env)
    with pytest.raises(HomeAssistantError, match="is off"):
        await co.async_set_temperature(50.0)
    assert not program["starts"]; await co.async_unload()


async def test_resting_is_unknown_and_not_off(env, mem):
    co, j = await start(env); d = await dial(co); await until(lambda: co.data is not None and co.available)
    status = se.JouleSensor(co, co.entry, next(x for x in se.SENSOR_DESCRIPTIONS if x.key == "cook_status"))
    heating = JouleBinarySensor(co, co.entry, next(x for x in BINARY_SENSOR_DESCRIPTIONS if x.key == "heating"))
    assert d.hvac_mode == "off" and status.native_value == "idle" and heating.is_on is False
    co._was_idle_disconnected = True; await co.client.disconnect()
    assert co.resting and co.available
    assert d.hvac_mode is None and d.hvac_action is None and d.native_current_temperature is None
    assert status.native_value is None and heating.is_on is None
    await co.async_stop_cook(); await until(lambda: co.client.has_live_data)
    assert not co.resting and d.hvac_mode == "off"; await co.async_unload()


@pytest.fixture
def notices(monkeypatch):
    n = MagicMock(); monkeypatch.setattr(coo, "persistent_notification", n)
    monkeypatch.setattr(coo, "AUTO_START_PAUSES", (0.02, 0.02, 0.02)); return n


@pytest.mark.parametrize("fails", [0, 1, 99])
async def test_automatic_timer_tries_again_and_then_says_so(env, mem, program, notices, fails):
    co, j, d = await begin(env, mem); co.auto_start_timer = True
    co.hass.async_create_task = asyncio.create_task
    real, tries = co.client.drop_food, []

    async def drop():
        tries.append(1)
        if len(tries) <= fails:
            raise JouleTimeoutError("silent")
        await real()

    co.client.drop_food = drop; j.step = pb.WAIT_FOR_FOOD
    if fails < 99:
        await until(lambda: co.data.time_remaining_seconds); await co._auto_start_task
        assert len(tries) == fails + 1 and not notices.async_create.called
    else:
        await until(lambda: notices.async_create.called); assert len(tries) == 3
        assert "Food Added" in notices.async_create.call_args.kwargs["message"]
        await real(); await until(lambda: notices.async_dismiss.called)
    await co.async_unload()


async def test_drops_a_frozen_link_again_if_the_first_try_fails(env, mem, monkeypatch):
    co, j = await start(env); c = co.client
    for k, v in dict(FEED_CHECK_INTERVAL=0.01, FEED_RESTART_AFTER=0.02, FEED_DROP_AFTER=0.04).items():
        monkeypatch.setattr(pc, k, v)
    c._client.disconnect = AsyncMock(side_effect=TimeoutError()); link = c._client
    monkeypatch.setattr(pc.PatchedJouleClient, "_handle_circulator_data_point", lambda self, dp: None)
    c._start_watchdog(); await until(lambda: link.disconnect.await_count >= 3)
    await co.async_unload()


@pytest.mark.parametrize("error,text", [(JouleTimeoutError("x"), "did not answer"), (JouleConnectionError("no link"), "no link")])
async def test_errors_are_readable_home_assistant_errors(env, mem, error, text):
    co, j = await start(env)
    for name, command in (("stop_cook", co.async_stop_cook), ("drop_food", co.async_drop_food),
                          ("clear_errors", co.async_clear_errors), ("identify", co.async_identify),
                          ("start_key_exchange", co.async_pair_again)):
        setattr(co.client, name, AsyncMock(side_effect=error))
        with pytest.raises(HomeAssistantError, match=text):
            await command()
    co.client.start_key_exchange = AsyncMock(return_value=None)
    with pytest.raises(HomeAssistantError, match="no key"):
        await co.async_pair_again()
    await co.async_unload()


async def test_a_dismissed_error_comes_back_if_it_was_not_cleared(env, mem):
    co, j = await start(env); co._notification_active = True
    co.client.clear_errors = AsyncMock(side_effect=JouleTimeoutError("x"))
    await co._async_clear_dismissed(); assert not co._notification_active
    await co.async_unload()


def test_finish_time_is_steady(monkeypatch):
    now = se.dt_util.utcnow(); co = MagicMock(); co.data.program_step = CookState.COOKING
    s = se.JouleCookFinishTimeSensor(co, MagicMock()); shown = set()
    for i in range(20):
        monkeypatch.setattr(se.dt_util, "utcnow", lambda i=i: now + timedelta(seconds=i * 1.13))
        co.data.time_remaining_seconds = 600 - int(i * 1.13); shown.add(s.native_value)
    assert len(shown) == 1
    co.data.time_remaining_seconds = 1200; assert s.native_value not in shown
