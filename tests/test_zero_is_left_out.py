"""The original Joule leaves out its step when it is off, and never says "no error"."""
import asyncio
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import HomeAssistantError
from joule_ble import CookState, ErrorState
from joule_ble.client import joule_pb2 as pb
import custom_components.joule as integration
import custom_components.joule.sensor as se
from custom_components.joule.services import _get_coordinator
from tests.test_joule_timer import begin, program  # noqa: F401
from tests.test_connection import FakeJoule, env, make, ready  # noqa: F401
from tests.test_reports import mem, start, until  # noqa: F401
from tests.test_restart import dial  # noqa: F401
from tests.test_wifi import joule as wifi_joule  # noqa: F401


def reading(c, **k):
    c._process_stream_message(pb.StreamMessage(circulatorDataPoint=pb.CirculatorDataPoint(
        feedId=1, sequenceNumber=2, bathTemp=46.0, motorRPM=0, **k)))


def test_off_without_a_step_ends_the_cook():
    c = make(); s = c.state
    reading(c, programStep=pb.COOK, timeRemaining=600); s.target_temp_c, s.cook_time_seconds = 46.1, 900
    c._joule_has_cook_time = True; assert s.is_cooking
    reading(c)
    assert s.program_step == CookState.IDLE and s.time_remaining_seconds is None
    assert s.target_temp_c is None and s.cook_time_seconds is None
    assert not (c._joule_has_cook_time or c.timer_started or c.pending_cook_time_seconds)


@pytest.mark.parametrize("ago,runs", [(1, True), (6, False)])
def test_an_off_reading_just_after_a_start_is_old_news(ago, runs):
    c = make(); c._state.program_step = CookState.PRE_HEATING; c._ignore_idle_until = time.monotonic() + 5 - ago
    reading(c); assert c.state.is_cooking is runs


def test_an_error_ends_when_the_joule_no_longer_names_it():
    c = make(); s = c.state
    s.time_remaining_seconds = 300
    reading(c, programStep=pb.ERROR, errorState=pb.SOFT_ERROR, motorFaultFlag=1); assert s.time_remaining_seconds is None
    assert s.low_water and s.motor_fault
    reading(c, programStep=pb.PRE_HEAT)  # somebody started it again with its own button
    assert s.error_state == ErrorState.NO_ERROR and not s.low_water and not s.motor_fault and s.is_cooking
    reading(c, errorState=pb.SOFT_ERROR); assert s.error_state == ErrorState.SOFT_ERROR and not s.is_cooking


def test_a_turbo_reading_is_not_changed():
    c = make(); c._is_breville_profile = True
    reading(c, programStep=pb.COOK, errorState=pb.SOFT_ERROR); reading(c)
    assert c.state.program_step == CookState.COOKING and c.state.error_state == ErrorState.SOFT_ERROR


async def test_a_failed_login_keeps_the_cook_time(env):
    c, j = await ready(env); c._state.program_step = CookState.WAITING_FOR_FOOD; c._pending_cook_time_seconds = 900
    await c.disconnect(); assert c.pending_cook_time_seconds == 900
    c._state.program_step = CookState.IDLE; await c.disconnect(); assert c.pending_cook_time_seconds == 0


async def test_stop_does_not_wait_for_pairing(env, mem, program):
    co, j, d = await begin(env, mem)
    pair = asyncio.create_task(co.async_pair_again()); await asyncio.sleep(0.05); assert not pair.done()
    async with asyncio.timeout(1):
        await co.async_stop_cook()
    assert not co.is_cooking
    with pytest.raises(HomeAssistantError, match="was stopped"):
        await pair
    await co.async_unload()


async def test_a_new_idle_timeout_works_at_once(env, mem):
    co, j = await start(env, {"idle_timeout": 60}); old = co._idle_timer_cancel; assert old
    co.async_set_idle_timeout(0); assert co._idle_timer_cancel is None
    await asyncio.sleep(0.1); assert co._idle_timer_cancel is None
    co._was_idle_disconnected = True; co.async_set_idle_timeout(30); co.async_set_idle_timeout(0)
    assert not co._was_idle_disconnected; await co.async_unload()


@pytest.mark.parametrize("active,data,clears", [
    (True, {"service": "dismiss_all"}, True), (False, {"service": "dismiss_all"}, False),
    (True, {"service": "dismiss", "service_data": {"notification_id": "other"}}, False)])
async def test_dismiss_all_also_clears(env, mem, active, data, clears):
    co, j = await start(env); heard = co.hass.bus.async_listen.call_args.args[1]
    co._notification_active = active; co._async_clear_dismissed = AsyncMock()
    heard(MagicMock(data={"domain": "persistent_notification", **data})); await asyncio.sleep(0)
    assert co._async_clear_dismissed.called is clears; await co.async_unload()


def test_an_action_never_uses_another_joule(monkeypatch):
    hass = MagicMock(); hass.data = {"joule": {"entry": "the only Joule"}}; reg = MagicMock(); reg.async_get.return_value = None
    monkeypatch.setattr("custom_components.joule.services.dr.async_get", lambda _h: reg)
    assert _get_coordinator(hass, MagicMock(data={})) == "the only Joule"
    with pytest.raises(HomeAssistantError, match="not a Joule"):
        _get_coordinator(hass, MagicMock(data={"device_id": "a lamp"}))


@pytest.mark.parametrize("ok", [True, False])
async def test_a_failed_unload_keeps_the_controls(ok):
    co = MagicMock(async_unload=AsyncMock()); entry = MagicMock(entry_id="e"); hass = MagicMock()
    hass.data = {"joule": {"e": co}}; hass.config_entries.async_unload_platforms = AsyncMock(return_value=ok)
    assert await integration.async_unload_entry(hass, entry) is ok
    assert co.async_unload.called is ok and ("e" in hass.data["joule"]) is not ok


def test_a_rare_status_does_not_break_the_sensor():
    co = MagicMock(resting=False, stopped_by_button=False, timer_done=False); co.data.program_step = CookState.WAIT_FOR_UPDATE
    status = se.JouleSensor(co, MagicMock(), next(x for x in se.SENSOR_DESCRIPTIONS if x.key == "cook_status"))
    assert status.native_value == "unknown"
