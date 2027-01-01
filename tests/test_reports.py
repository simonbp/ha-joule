"""What the Joule remembers, and its light, on a fake Joule like firmware 123."""
import asyncio
import json
import logging
import time
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import HomeAssistantError
from joule_ble.client import joule_pb2 as pb
import custom_components.joule.ask as ask
import custom_components.joule.coordinator as coo
import custom_components.joule.reports as rp
import custom_components.joule.sensor as se
import custom_components.joule.wifi as wf
from custom_components.joule.button import JouleIdentifyButton
from custom_components.joule.climate import JouleClimate
from custom_components.joule.config_flow import JouleOptionsFlowHandler
from custom_components.joule.light_show import COLORS, MAX_SECONDS
from tests.test_local_patch import FakeJoule, coord, env, make, ready  # noqa: F401
from tests.test_wifi import joule as wifi_joule  # noqa: F401

NEW = {"listRecentEventsRequest", "getCookEventsRequest", "getUsageDataRequest", "displayLedRequest",
       "buttonPressRequest", "cancelButtonPressRequest"}
CLOCK = 25_000_000  # milliseconds since it got power, as read on 2027-01-01


@pytest.fixture
def mem(monkeypatch, wifi_joule):
    for k, v in dict(SETTLE=0.05, STOP_DELAY=0.03, STOP_SECOND_LOOK=0.1, COOK_DELAY=0.03, RETRY=0.05,
                     AFTER_INTERRUPTION=0.05, COUNTERS_TIMEOUT=0.5).items():
        monkeypatch.setattr(rp, k, v)
    m = {"event": None, "late": 0, "cook": None, "silent": set(), "sent": [], "led": [], "light": None, "clock": True,
         "t0": time.monotonic(), "counters": 34, "slow": 0.0, "left": None, "wifi": wifi_joule}
    m["now"] = lambda: int(CLOCK + (time.monotonic() - m["t0"]) * 1000) % 2**32
    old, push = FakeJoule.write_gatt_char, FakeJoule.push

    def stamped(self, msg):
        if msg.HasField("circulatorDataPoint"):
            if m["clock"]:
                msg.circulatorDataPoint.timestamp = m["now"]()
            msg.circulatorDataPoint.errorState = getattr(self, "error", pb.NO_ERROR)
            msg.circulatorDataPoint.motorRPM = getattr(self, "rpm", 2100)
            if m["left"] is not None:
                msg.circulatorDataPoint.timeRemaining = m["left"]
        push(self, msg)

    async def write(self, ch, payload, response=True):
        q = pb.StreamMessage(); q.ParseFromString(bytes(payload))
        name = next((n for n in NEW if q.HasField(n)), None)
        if name is None:
            if q.HasField("startProgramRequest") or q.HasField("stopCirculatorRequest"):
                m["event"] = None  # seen on the real Joule: this wipes the record
            return await old(self, ch, payload, response)
        m["sent"].append(name)
        if m["slow"]:
            await asyncio.sleep(m["slow"])
        if name in m["silent"]:
            return
        r = pb.StreamMessage(); r.handle = q.handle
        if name == "listRecentEventsRequest":
            e = r.listRecentEventsReply; e.eventType = pb.NO_EVENT
            if m["late"]:
                m["late"] -= 1
            elif m["event"]:
                e.eventType, e.eventReason, e.eventTimestamp = m["event"]
        elif name == "getCookEventsRequest":
            c = r.getCookEventsReply
            c.result = pb.CS_SUCCESS if m["cook"] else pb.CS_ERROR_NOT_FOUND
            for k, v in (m["cook"] or {}).items():
                setattr(c.cookEvents, k, v)
        elif name in ("displayLedRequest", "buttonPressRequest"):
            # Like firmware 123: one light at a time, and "press" is silent when it accepts.
            d = getattr(q, name); kind = "led" if name == "displayLedRequest" else "press"
            if m["light"] and m["light"][1] > time.monotonic():
                result = pb.CS_ERROR_BUSY
            else:
                m["light"] = (kind, time.monotonic() + d.durationMilliseconds / 1000); result = pb.CS_SUCCESS
                if kind == "press":
                    m["led"].append((d.ledColor, d.ledPattern, d.durationMilliseconds)); return
            getattr(r, name.replace("Request", "Reply")).result = result
        elif name == "cancelButtonPressRequest":
            ours = m["light"] and m["light"][0] == "press" and m["light"][1] > time.monotonic()
            r.cancelButtonPressReply.result = pb.CS_SUCCESS if ours else pb.CS_ERROR_INVALID_STATE
            if ours:
                m["light"] = None
        else:
            for k in range(m["counters"]):
                u = pb.StreamMessage(); u.handle = q.handle; g = u.getUsageDataReply
                g.result = pb.CS_SUCCESS if k == 33 else pb.CS_ERROR_IO_IN_PROGRESS
                g.metric.key = k; g.metric.value.intValue = k * 10
                self.push(u)
            return
        self.push(r)

    monkeypatch.setattr(FakeJoule, "push", stamped)
    monkeypatch.setattr(FakeJoule, "write_gatt_char", write)
    return m


async def until(test, limit=3.0):
    end = time.monotonic() + limit
    while not test():
        assert time.monotonic() < end, "never happened"
        await asyncio.sleep(0.01)


async def start(env, options=None):
    c = make(); co, entry = coord(c); entry.options = options or {}
    await co.async_setup(); await until(lambda: env and c.has_live_data)
    return co, env[-1]


def ago(when):
    return (datetime.now(UTC) - when).total_seconds()


async def settled(co):
    await until(lambda: co.reports.wifi is not None and not co.client.check_running)


async def cook_then(co, j, mem, event, step=pb.UNKNOWN):
    j.step = pb.PRE_HEAT; await until(lambda: co.is_cooking); await asyncio.sleep(0.1)
    mem["event"] = event() if event else mem["event"]; j.step = step
    await until(lambda: not co.is_cooking)


# --- stop reason -----------------------------------------------------------

@pytest.mark.parametrize("code,name", [(pb.BUTTON_PRESSED, "button_pressed"), (pb.LOW_WATER_LEVEL, "low_water"),
                                       (pb.STUCK_MOTOR, "stuck_motor"), (pb.BAD_MOTOR, "bad_motor")])
async def test_stop_reason(env, mem, code, name):
    co, j = await start(env); await settled(co); assert co.reports.stop_reason is None
    await cook_then(co, j, mem, lambda: (pb.STOP_PROGRAM, code, mem["now"]()))
    await until(lambda: co.reports.stop_reason); assert co.reports.stop_reason == name
    assert abs(ago(co.reports.stop_time)) < 4
    await co.async_unload()


async def test_reason_noted_late_is_still_found(env, mem):
    co, j = await start(env); await settled(co)
    mem["late"] = 1
    await cook_then(co, j, mem, lambda: (pb.STOP_PROGRAM, pb.BUTTON_PRESSED, mem["now"]()))
    await until(lambda: co.reports.stop_reason); assert co.reports.stop_reason == "button_pressed"
    await co.async_unload()


async def test_old_event_is_not_blamed(env, mem):
    mem["event"] = (pb.STOP_PROGRAM, pb.LOW_WATER_LEVEL, 90000)
    mem["cook"] = {"programStartedTimestamp": mem["now"]() - 100000}
    co, j = await start(env); await settled(co)
    assert co.reports.stop_reason == "low_water" and abs(ago(co.reports.stop_time) - 10) < 3
    await cook_then(co, j, mem, None)  # the same old record is still there
    assert co.reports.stop_reason is None
    await until(lambda: co.reports.stop_reason); assert co.reports.stop_reason == "not_recorded"
    await co.async_start_cook(46.1); await until(lambda: co.is_cooking); await asyncio.sleep(0.1)
    await co.async_stop_cook(); await until(lambda: co.reports.stop_reason == "home_assistant")
    await co.async_unload()


async def test_stop_during_a_dropout(env, mem):
    co, j = await start(env); await settled(co)
    j.step = pb.PRE_HEAT; await until(lambda: co.is_cooking); await asyncio.sleep(0.1)
    await j.disconnect(); mem["event"] = (pb.STOP_PROGRAM, pb.POWER_LOSS, mem["now"]())
    await co.async_ensure_connected(); await until(lambda: co.reports.stop_reason)
    assert co.reports.stop_reason == "power_loss"
    await co.async_unload()


async def test_no_answer_means_cant_tell_and_it_gives_up(env, mem, caplog):
    co, j = await start(env); await settled(co); co.reports.stop_reason = "low_water"
    mem["silent"].add("listRecentEventsRequest"); mem["sent"].clear()
    await cook_then(co, j, mem, None)
    await until(lambda: "Can't read from the Joule (stop)" in caplog.text)
    await asyncio.sleep(0.4)
    assert co.reports.stop_reason is None and mem["sent"].count("listRecentEventsRequest") == 3
    assert len(env) == 1 and co.client.has_live_data
    await co.async_unload()


async def test_without_a_clock_it_does_not_guess_the_time(env, mem):
    mem["clock"] = False; mem["event"] = (pb.STOP_PROGRAM, pb.LOW_WATER_LEVEL, 5)
    mem["cook"] = {"programStartedTimestamp": 5}
    co, j = await start(env); await settled(co)
    await until(lambda: co.reports.stop_reason); assert co.reports.stop_time is None
    await co.async_unload()


async def test_error_notice_names_the_cause(env, mem, monkeypatch):
    shown = MagicMock(); monkeypatch.setattr(coo.persistent_notification, "async_create", shown)
    co, j = await start(env); await settled(co)
    j.step = pb.PRE_HEAT; await until(lambda: co.is_cooking); await asyncio.sleep(0.1)
    mem["event"] = (pb.STOP_PROGRAM, pb.STUCK_MOTOR, mem["now"]()); j.error = pb.SOFT_ERROR; j.step = pb.ERROR
    await until(lambda: shown.call_count == 1)
    assert "turned too slowly" in shown.call_args.kwargs["message"]
    await asyncio.sleep(0.2); assert shown.call_count == 1
    await co.async_unload()


@pytest.mark.parametrize("code,low", [(pb.TIPPED_OVER, False), (pb.LOW_WATER_LEVEL, True), (None, True)])
async def test_low_water_sensor_believes_the_joule(env, mem, code, low):
    from custom_components.joule.binary_sensor import BINARY_SENSOR_DESCRIPTIONS, JouleBinarySensor
    co, j = await start(env); await settled(co)
    s = JouleBinarySensor(co, co.entry, next(d for d in BINARY_SENSOR_DESCRIPTIONS if d.key == "low_water"))
    j.step = pb.PRE_HEAT; await until(lambda: co.is_cooking); await asyncio.sleep(0.1)
    if code:
        mem["event"] = (pb.STOP_PROGRAM, code, mem["now"]())
    j.error = pb.SOFT_ERROR; j.rpm = 0; j.step = pb.ERROR
    await until(lambda: co.data.low_water); assert s.is_on is None or co.reports.stop_reason
    await until(lambda: co.reports.stop_reason); assert s.is_on is low
    j.error = pb.NO_ERROR; await until(lambda: not co.data.low_water); assert s.is_on is False
    await co.async_unload()


async def test_past_facts_stay_visible_while_disconnected(env, mem):
    co, j = await start(env); await settled(co)
    await cook_then(co, j, mem, lambda: (pb.STOP_PROGRAM, pb.POWER_LOSS, mem["now"]()))
    await until(lambda: co.reports.stop_reason); await co.async_unload()
    s = se.JouleStopReasonSensor(co, co.entry)
    assert not co.available and s.available and s.native_value == "power_loss"


# --- cook times ------------------------------------------------------------

async def test_cook_times_and_catching_up(env, mem):
    co, j = await start(env); await settled(co); assert co.reports.cook == {}
    mem["cook"] = {"programStartedTimestamp": mem["now"]() - 600_000}
    j.step = pb.PRE_HEAT; await until(lambda: co.reports.cook)
    first = co.reports.cook["cook_started"]; assert abs(ago(first) - 600) < 4
    assert co.reports.cook["water_ready"] is None
    await j.disconnect(); mem["cook"]["setPointReachedTimestamp"] = mem["now"]() - 30_000
    await co.async_ensure_connected(); env[-1].step = pb.PRE_HEAT
    await until(lambda: co.reports.cook.get("water_ready"))
    assert abs(ago(co.reports.cook["water_ready"]) - 30) < 4 and co.reports.cook["cook_started"] == first
    await until(lambda: co.client.has_live_data and co.is_cooking)
    await co.async_stop_cook(); await until(lambda: co.reports.stop_reason)
    assert co.reports.cook["cook_started"] == first  # the latest cook stays visible
    mem["cook"] = None; env[-1].step = pb.PRE_HEAT; await until(lambda: co.reports.cook == {})
    await co.async_unload()


async def test_real_cook_of_2027_01_01(env, mem, monkeypatch):
    """Start, ready, food, timer ends, holds, button: as the real Joule did it."""
    shown, gone = MagicMock(), MagicMock()
    monkeypatch.setattr(coo.persistent_notification, "async_create", shown)
    monkeypatch.setattr(coo.persistent_notification, "async_dismiss", gone)
    co, j = await start(env); await settled(co)
    status = se.JouleSensor(co, co.entry, next(d for d in se.COMMON_SENSOR_DESCRIPTIONS if d.key == "cook_status"))
    error = se.JouleSensor(co, co.entry, next(d for d in se.COMMON_SENSOR_DESCRIPTIONS if d.key == "error_severity"))
    events = lambda: [c.args[0] for c in co.hass.bus.async_fire.call_args_list]
    now = mem["now"]()
    mem["cook"] = {"programStartedTimestamp": now - 156_269, "setPointReachedTimestamp": now - 99_022}
    await co.async_start_cook(25.6, 1); await until(lambda: co.reports.cook.get("water_ready"))
    assert abs(ago(co.reports.cook["cook_started"]) - 156) < 3 and abs(ago(co.reports.cook["water_ready"]) - 99) < 3
    j.step = pb.COOK; await until(lambda: status.native_value == "waiting_for_food")
    assert co.reports.cook.get("food_added") is None
    mem["left"] = 60; await until(lambda: status.native_value == "cooking")
    await until(lambda: co.reports.cook.get("food_added")); assert ago(co.reports.cook["food_added"]) < 2
    assert "joule_cook_completed" not in events()
    mem["cook"]["cookFinishedTimestamp"] = mem["now"](); mem["left"] = 0
    await until(lambda: status.native_value == "waiting_for_remove_food")
    assert co.is_cooking and ago(co.reports.cook["cook_finished"]) < 2
    await asyncio.sleep(0.2); assert co.reports.cook["food_added"] and events().count("joule_cook_completed") == 1
    mem["event"] = (pb.STOP_PROGRAM, pb.BUTTON_PRESSED, 352_681); j.rpm = 0; j.error = pb.SOFT_ERROR; j.step = pb.ERROR
    await until(lambda: co.reports.stop_reason); assert co.reports.stop_reason == "button_pressed"
    assert ago(co.reports.stop_time) < 2 and co.has_error
    await asyncio.sleep(0.1)
    assert status.native_value == "idle" and error.native_value == "no_error" and co.low_water is False
    assert not shown.called and "joule_low_water" not in events()
    await co.async_display_light("purple", "solid", 5); assert mem["led"]
    j.error = pb.HARD_ERROR; await until(lambda: shown.called); assert error.native_value == "hard_error"
    await co.async_unload()


@pytest.mark.parametrize("how", ["button", "home_assistant"])
async def test_target_after_a_cook(env, mem, how):
    """The last cook sets the default, and a target set after it wins."""
    co, j = await start(env); await settled(co)
    dial = JouleClimate(co, MagicMock(data={"address": "a"})); dial.async_write_ha_state = MagicMock()
    co.listeners.append(dial._handle_coordinator_update)
    await dial.async_set_temperature(temperature=46.1)
    await co.async_start_cook(target_temp_c=35.0)
    if how == "button":
        await cook_then(co, j, mem, lambda: (pb.STOP_PROGRAM, pb.BUTTON_PRESSED, mem["now"]()))
    else:
        j.step = pb.PRE_HEAT; await until(lambda: co.is_cooking and dial.native_target_temperature == 35.0)
        await co.async_stop_cook(); j.step = pb.UNKNOWN; await until(lambda: not co.is_cooking)
    assert dial.native_target_temperature == 35.0
    await dial.async_set_temperature(temperature=50.0); await asyncio.sleep(0.1)
    assert dial.native_target_temperature == 50.0
    assert dial.extra_restore_state_data.as_dict() == {"target_temp_c": 50.0}
    co.async_start_cook = AsyncMock(); await dial.async_turn_on()
    assert co.async_start_cook.await_args.kwargs["target_temp_c"] == 50.0
    await co.async_unload()


async def test_button_stop_while_out_of_contact(env, mem):
    """The stop time comes from the Joule: start of the cook plus 352.7 s."""
    now = mem["now"]()
    mem["cook"] = {"programStartedTimestamp": now - 400_000}; mem["event"] = (pb.STOP_PROGRAM, pb.BUTTON_PRESSED, 352_681)
    co, j = await start(env); j.error = pb.SOFT_ERROR; j.rpm = 0; j.step = pb.ERROR
    await until(lambda: co.reports.stop_time); assert abs(ago(co.reports.stop_time) - 47.3) < 3
    await until(lambda: co.data.low_water); await asyncio.sleep(0.1)
    assert co.stopped_by_button and co.low_water is False and not co._notification_active
    await co.async_unload()


async def test_finished_timer_is_found_after_a_restart(env, mem):
    mem["cook"] = {"programStartedTimestamp": mem["now"]() - 400_000, "cookFinishedTimestamp": mem["now"]() - 100_000}
    mem["left"] = 0; co, j = await start(env); j.step = pb.COOK
    await until(lambda: co.timer_done); assert abs(ago(co.reports.cook["cook_finished"]) - 100) < 3
    assert co.reports.cook["food_added"] is None  # not seen, so we can't tell
    await co.async_unload()


async def test_holding_without_a_timer_is_not_done(env, mem):
    mem["cook"] = {"programStartedTimestamp": mem["now"]() - 400_000}
    mem["left"] = 0; co, j = await start(env); j.step = pb.COOK
    await until(lambda: co.reports.cook); assert not co.timer_done
    await co.async_unload()


async def test_silent_joule_still_warns(env, mem, monkeypatch):
    shown = MagicMock(); monkeypatch.setattr(coo.persistent_notification, "async_create", shown)
    monkeypatch.setattr(coo, "CAUSE_WAIT", 0.3); monkeypatch.setattr(rp, "RETRY", 30.0); co, j = await start(env); await settled(co)
    mem["silent"].add("listRecentEventsRequest"); j.step = pb.PRE_HEAT; await until(lambda: co.is_cooking)
    j.error = pb.SOFT_ERROR; j.rpm = 0; j.step = pb.ERROR
    await until(lambda: co._error_at); assert not shown.called and co.low_water is None
    await until(lambda: shown.called); assert "may be low" in shown.call_args.kwargs["message"] and co.low_water is True
    assert "joule_low_water" in [c.args[0] for c in co.hass.bus.async_fire.call_args_list]
    await co.async_unload()


async def test_clock_wraps_after_49_days(env, mem):
    co, j = await start(env); await settled(co); c = co.client
    c.joule_clock, c.joule_clock_at = 1000, time.monotonic()
    assert abs(co.reports._age(2**32 - 2000) - 3) < 0.5 and co.reports._age(1500) < 0.5 and co.reports._age(0) is None
    await co.async_unload()


# --- counters, Wi-Fi -------------------------------------------------------

async def test_counters_only_when_wanted(env, mem):
    co, j = await start(env); await settled(co); await asyncio.sleep(0.2)
    assert "getUsageDataRequest" not in mem["sent"]
    co.reports.counters_wanted.add("motor_stalls"); await until(lambda: co.reports.counters)
    await asyncio.sleep(0.2); assert mem["sent"].count("getUsageDataRequest") == 1
    s = se.JouleCounterSensor(co, co.entry, "motor_stalls"); assert s.native_value == 330
    assert s._attr_entity_registry_enabled_default is False
    await co.async_unload()


async def test_half_the_counters_is_none(env, mem):
    mem["counters"] = 10; co, j = await start(env); co.reports.counters_wanted.add("x")
    await until(lambda: mem["sent"].count("getUsageDataRequest") == 2, 6); assert co.reports.counters == {}
    await co.async_unload()


async def test_everything_works_with_no_sensor_in_use(env, mem):
    """Turning off sensors must never hide faults or stop reasons."""
    co, j = await start(env); await settled(co); assert not co.listeners
    mem["cook"] = {"programStartedTimestamp": mem["now"]()}
    await cook_then(co, j, mem, lambda: (pb.STOP_PROGRAM, pb.LOW_WATER_LEVEL, mem["now"]()))
    await until(lambda: co.reports.stop_reason == "low_water"); assert co.reports.cook
    await co.async_unload()


async def test_wifi_sensor(env, mem):
    co, j = await start(env); s = se.JouleSavedWifiSensor(co, co.entry)
    assert s.native_value is None and s.extra_state_attributes is None
    await settled(co); assert s.native_value == 2 and s.extra_state_attributes["local_only"] is False
    got = await co.async_saved_wifi(forget={"OldNet"})
    assert got["saved_networks"] == ["HomeNet"] and got["forgotten"] == ["OldNet"] and got["connected_to_wifi"]
    assert s.native_value == 1 and mem["wifi"]["on"] == "HomeNet"
    await co.async_saved_wifi(forget=True); assert s.native_value == 0 and s.extra_state_attributes["local_only"]
    assert co.reports._due["wifi"] > time.monotonic() + 80000
    await co.async_unload()


async def test_failed_erase_shows_cant_tell(env, mem):
    co, j = await start(env); await settled(co); mem["wifi"]["silent_after_erase"] = True
    with pytest.raises(HomeAssistantError, match="may already be erased"):
        await co.async_saved_wifi(forget=True)
    assert co.reports.wifi is None
    await co.async_unload()


async def test_forget_screen(env, mem):
    co, j = await start(env); await settled(co)
    f = JouleOptionsFlowHandler(co.entry); f.hass = MagicMock(data={"joule": {co.entry.entry_id: co}})
    assert (await f.async_step_init())["menu_options"] == ["settings", "wifi"]
    assert (await f.async_step_wifi())["step_id"] == "wifi" and mem["wifi"]["saved"] == ["OldNet", "HomeNet"]
    r = await f.async_step_wifi({"networks": []}); assert r["errors"] and mem["wifi"]["saved"] == ["OldNet", "HomeNet"]
    r = await f.async_step_wifi({"networks": ["OldNet", "HomeNet"]}); assert r["reason"] == "wifi_forgotten"
    assert (await f.async_step_wifi())["reason"] == "wifi_none"
    j.step = pb.PRE_HEAT; await until(lambda: co.is_cooking)
    r = await f.async_step_wifi(); assert r["reason"] == "wifi_failed" and "Turn it off" in r["description_placeholders"]["error"]
    co.entry.options = {"target_cook_time": 90}
    assert (await f.async_step_settings({"idle_timeout": 0}))["data"] == {"target_cook_time": 90, "idle_timeout": 0}
    await co.async_unload()


async def test_broken_extras_never_stop_readings_or_stop(env, mem, caplog):
    co, j = await start(env); await settled(co)
    co.reports.update = MagicMock(side_effect=ValueError("bug")); j.step = pb.PRE_HEAT
    await until(lambda: co.is_cooking); j.error = pb.SOFT_ERROR; await until(lambda: co._notification_active)
    await co.async_stop_cook(); await until(lambda: not co.is_cooking)
    assert caplog.text.count("Joule reports failed") == 1
    await co.async_unload()


# --- light -----------------------------------------------------------------

async def test_light(env, mem):
    co, j = await start(env); await settled(co)
    await JouleIdentifyButton(co, co.entry).async_press()
    assert mem["led"] == [(pb.LED_COLOR_WHITE, pb.LED_PATTERN_DOUBLE_BLINK, 7500)]
    await co.async_display_light("purple", "breathe", 10)
    assert mem["led"][-1] == (pb.LED_COLOR_PURPLE, pb.LED_PATTERN_BREATHE, 10000)
    for color, number in COLORS.items():
        await co.async_display_light(color, "solid", 5); assert mem["led"][-1][0] == number
    j.step = pb.PRE_HEAT; await until(lambda: co.is_cooking); await co.async_display_light("blue", "solid", 5)
    assert co.is_cooking and j.commands == []
    j.error = pb.SOFT_ERROR; await until(lambda: co.has_error)
    await co.async_display_light("green", "solid", 5); assert mem["led"][-1][0] == pb.LED_COLOR_GREEN
    await JouleIdentifyButton(co, co.entry).async_press(); assert mem["led"][-1][0] == pb.LED_COLOR_WHITE
    await co.async_display_light("blue", "solid", MAX_SECONDS); assert mem["led"][-1][2] == MAX_SECONDS * 1000
    assert co.has_error; n = len(mem["led"])  # the light never hides the fault in Home Assistant
    j.error = pb.NO_ERROR; await until(lambda: not co.has_error); co.client._last_point = None; j.feeding = False
    co._async_wait_for_readings = MagicMock(side_effect=lambda: asyncio.sleep(0))
    with pytest.raises(HomeAssistantError, match="No live readings"):
        await co.async_display_light("blue", "solid", 5)
    assert len(mem["led"]) == n
    await co.async_unload()


async def test_cancel_light(env, mem):
    co, j = await start(env); await settled(co)
    await co.async_cancel_light()  # nothing to cancel: fine
    await co.async_display_light("purple", "solid", 3600); assert mem["light"][0] == "press"
    await co.async_cancel_light(); assert mem["light"] is None
    await co.async_display_light("purple", "solid", 3600); mem["light"] = None  # someone pressed the button
    await co.async_cancel_light(); assert co.client.is_connected
    j.step = pb.PRE_HEAT; await until(lambda: co.is_cooking)
    await co.async_display_light("blue", "solid", 3600); await co.async_cancel_light()
    assert mem["light"] is None and co.is_cooking and j.commands == []
    await co.async_unload()


async def test_start_and_stop_during_a_light(env, mem):
    co, j = await start(env); await settled(co); await co.async_display_light("purple", "solid", 3600)
    await co.async_start_cook(46.1); await until(lambda: co.is_cooking)
    await co.async_stop_cook(); await until(lambda: not co.is_cooking)
    assert mem["light"][0] == "press" and all(ok for _, ok in j.commands)
    await co.async_unload()


async def test_light_that_is_not_ours(env, mem):
    """It can't be cancelled, and we must say that our light does not show."""
    co, j = await start(env); await settled(co); mem["light"] = ("led", time.monotonic() + 60)
    with pytest.raises(HomeAssistantError, match="cannot cancel"):
        await co.async_display_light("blue", "solid", 5)
    assert mem["led"] == []; await co.async_unload()


@pytest.mark.parametrize("how,text", [("lost", "did not show"), ("old", "does not support"), ("refused", "code 15"), ("mute", "no answer")])
async def test_light_that_does_not_show(env, mem, monkeypatch, how, text):
    """Silence means "accepted", so a lost message must not look like success."""
    co, j = await start(env); await settled(co); monkeypatch.setattr(ask, "ASK_TIMEOUT", 0.3); write = FakeJoule.write_gatt_char

    async def bad(self, ch, payload, response=True):
        q = pb.StreamMessage(); q.ParseFromString(bytes(payload))
        if q.HasField("buttonPressRequest") or (how == "mute" and q.HasField("displayLedRequest")):
            r = pb.StreamMessage(); r.handle = q.handle
            if how == "old":
                r.unhandledMessageReply.SetInParent(); self.push(r)
            if how == "refused":
                r.buttonPressReply.result = pb.CS_ERROR_FORBIDDEN; self.push(r)
            return
        await write(self, ch, payload, response)

    monkeypatch.setattr(FakeJoule, "write_gatt_char", bad)
    with pytest.raises(HomeAssistantError, match=text):
        await co.async_display_light("blue", "solid", 5)
    assert not co.client.check_running; await co.async_unload()


# --- giving way ------------------------------------------------------------

@pytest.mark.parametrize("cmd", ["start", "stop"])
async def test_commands_come_first(env, mem, cmd):
    co, j = await start(env); await settled(co); mem["slow"] = 0.2
    co.reports.counters_wanted.add("x"); await until(lambda: co.client.check_running)
    t = time.monotonic(); await (co.async_start_cook(46.1) if cmd == "start" else co.async_stop_cook())
    assert time.monotonic() - t < 0.5 and j.commands[-1][1] is True
    await co.async_unload()


async def test_a_person_comes_before_background_reading(env, mem):
    co, j = await start(env); await settled(co); mem["slow"] = 0.1
    co.reports.counters_wanted.add("x"); await until(lambda: co.client.check_running)
    await co.async_display_light("blue", "solid", 3); assert mem["led"]
    await until(lambda: co.reports.counters)  # and the reading is done later
    await co.async_unload()


async def test_stop_works_during_a_cook_time_reading(env, mem):
    co, j = await start(env); await settled(co); mem["silent"].add("getCookEventsRequest")
    j.step = pb.PRE_HEAT; await until(lambda: co.client.check_running)
    await co.async_stop_cook(); await until(lambda: not co.is_cooking)
    assert j.commands[-1] == ("stopCirculatorRequest", True)
    await co.async_unload()


async def test_one_question_at_a_time_and_quiet_log(env, mem, caplog):
    co, j = await start(env); co.reports.counters_wanted.add("x")
    await until(lambda: co.reports.counters and co.reports.wifi)
    assert mem["wifi"]["most"] == 1
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING and "custom_components" in r.name]
    await co.async_unload(); assert not co.client.check_running


async def test_dropout_during_a_question_then_reconnect(env, mem):
    co, j = await start(env); await settled(co); mem["slow"] = 0.2
    co.reports.counters_wanted.add("x"); await until(lambda: co.client.check_running)
    await j.disconnect(); await until(lambda: not co.client.check_running); assert not co.available
    si = MagicMock(); si.device = co.client._ble_device; si.manufacturer_data = {}
    co._async_handle_bluetooth_event(si, None); await until(lambda: co.available); assert len(env) == 2
    await co.async_unload(); assert not env[1].is_connected


async def test_unload_during_a_question(env, mem):
    co, j = await start(env); await settled(co); mem["slow"] = 0.2
    co.reports.counters_wanted.add("x"); await until(lambda: co.client.check_running)
    await co.async_unload(); assert not co.client.check_running and not j.is_connected


async def test_old_check_button_is_removed(monkeypatch):
    from custom_components.joule import button
    reg = MagicMock(); reg.async_get_entity_id.return_value = "button.old"
    monkeypatch.setattr(button.er, "async_get", lambda _h: reg); added = []
    entry = MagicMock(entry_id="e", data={"address": "a"})
    await button.async_setup_entry(MagicMock(data={"joule": {"e": MagicMock()}}), entry, added.extend)
    assert reg.async_get_entity_id.call_args.args == ("button", "joule", "a_connection_check")
    reg.async_remove.assert_called_once_with("button.old")


def test_overheating_notice_warns_that_it_can_start_again():
    from custom_components.joule.coordinator import FAULT_TEXT
    text = FAULT_TEXT["overheating"]
    assert "start again by itself" in text and "unplug it" in text


def test_texts_cover_everything():
    from pathlib import Path
    d = json.loads((Path(rp.__file__).parent / "strings.json").read_text())["entity"]["sensor"]
    assert set(d["last_stop_reason"]["state"]) == set(rp.STOP_OPTIONS)
    assert set(rp.COOK_TIMES) | set(se.COUNTERS) | {"last_stop", "saved_wifi"} <= set(d)
    assert set(rp.REASONS) == {v.number for v in pb.EventReason.DESCRIPTOR.values} - {pb.NO_REASON}
