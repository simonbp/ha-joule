"""The Joule keeps the cook time itself, and a new target must not end the timer."""
import asyncio
from datetime import timedelta
from unittest.mock import MagicMock

import homeassistant.util.dt as dt_util
import pytest
from homeassistant.exceptions import HomeAssistantError
from joule_ble import CookState
from joule_ble.client import joule_pb2 as pb
import custom_components.joule.patched_client as pc
from custom_components.joule.last_restart import CLOCK_WRAP, LastRestart
from custom_components.joule.sensor import JouleLastRestartSensor
from tests.test_local_patch import FakeJoule, env, ready  # noqa: F401
from tests.test_reports import mem, start, until  # noqa: F401
from tests.test_restart import Saved, dial  # noqa: F401
from tests.test_wifi import joule as wifi_joule  # noqa: F401


@pytest.fixture
def program(monkeypatch, mem):
    """A Joule that runs programs like the real one: one second is one reading."""
    p = {"starts": [], "drops": 0, "updates": [], "refuse": None, "refuse_drop": False, "total": 0, "auto": False}
    old = FakeJoule.write_gatt_char
    mem["left"] = 0

    async def write(self, ch, payload, response=True):
        m = pb.StreamMessage(); m.ParseFromString(bytes(payload)); r = pb.StreamMessage()
        if m.HasField("startProgramRequest"):
            prog = m.startProgramRequest.circulatorProgram; p["starts"].append(prog)
            if p["refuse"] and prog.programType == pb.AUTOMATIC:
                r.startProgramReply.result = p["refuse"]; self.push(r); return
            p["auto"], p["total"] = prog.programType == pb.AUTOMATIC, prog.cookTime
        elif m.HasField("dropFoodRequest"):
            ok = p["auto"] and not p["refuse_drop"]; p["drops"] += ok
            r.dropFoodReply.result = pb.CS_SUCCESS if ok else pb.CS_ERROR_FORBIDDEN
            if ok and self.step == pb.WAIT_FOR_FOOD:
                self.step = pb.COOK; mem["left"] = p["total"]
            self.push(r); return
        elif m.HasField("updateProgramRequest"):
            u = m.updateProgramRequest; p["updates"].append(u)
            if self.step == pb.COOK:
                mem["left"] = u.cookTime - p["total"] + mem["left"] if u.cookTime else 0
                p["total"] = u.cookTime or p["total"]
            r.updateProgramReply.result = pb.CS_SUCCESS; self.push(r); return
        await old(self, ch, payload, response)

    monkeypatch.setattr(FakeJoule, "write_gatt_char", write)
    return p


async def begin(env, mem, **kw):
    mem["cook"] = {"programStartedTimestamp": mem["now"]() - 400_000}
    co, j = await start(env); d = await dial(co)
    await co.async_start_cook(target_temp_c=46.1, cook_time_minutes=90)
    await until(lambda: co.reports.running_cook and co.reports.running_cook.started)
    return co, j, d


async def test_the_joule_gets_the_cook_time_at_the_start(env, mem, program):
    co, j, d = await begin(env, mem)
    assert program["starts"][-1].programType == pb.AUTOMATIC and program["starts"][-1].cookTime == 5400
    assert co.data.program_step == CookState.PRE_HEATING
    j.step = pb.WAIT_FOR_FOOD; await until(lambda: co.data.program_step == CookState.WAITING_FOR_FOOD)
    await co.async_drop_food(); await until(lambda: co.data.time_remaining_seconds == 5400)
    assert program["drops"] == 1 and not program["updates"]  # no second timer
    assert co.data.program_step == CookState.COOKING
    await co.async_unload()


async def test_food_early(env, mem, program):
    co, j, d = await begin(env, mem); await co.async_drop_food()
    assert program["drops"] == 1 and not program["updates"]
    await asyncio.sleep(0.1); assert co.data.program_step == CookState.PRE_HEATING
    await co.async_unload()


async def test_refused_drop_can_be_tried_again(env, mem, program):
    co, j, d = await begin(env, mem); j.step = pb.WAIT_FOR_FOOD; program["refuse_drop"] = True
    await until(lambda: co.data.program_step == CookState.WAITING_FOR_FOOD)
    with pytest.raises(HomeAssistantError, match="timer did not start"):
        await co.async_drop_food()
    assert co.data.program_step == CookState.WAITING_FOR_FOOD
    program["refuse_drop"] = False; await co.async_drop_food(); assert program["drops"] == 1
    await co.async_unload()


async def test_old_way_if_the_joule_refuses_the_cook_time(env, mem, program, caplog):
    program["refuse"] = pb.CS_ERROR_TIMEOUT
    co, j, d = await begin(env, mem)
    assert [s.programType for s in program["starts"]] == [pb.AUTOMATIC, pb.MANUAL]
    assert not program["starts"][-1].cookTime and "refused to keep the cook time" in caplog.text
    j.step = pb.COOK; await until(lambda: co.data.program_step == CookState.WAITING_FOR_FOOD)
    await co.async_drop_food()
    assert program["updates"][-1].cookTime == 5400 and not program["drops"]
    await co.async_unload()


@pytest.mark.parametrize("phase", ["before food", "timer runs"])
@pytest.mark.parametrize("saved", [True, False])
async def test_restart_of_home_assistant(env, mem, program, phase, saved):
    co, j, d = await begin(env, mem); j.step = pb.WAIT_FOR_FOOD
    await until(lambda: co.data.program_step == CookState.WAITING_FOR_FOOD)
    if phase == "timer runs":
        await co.async_drop_food(); await until(lambda: mem["left"]); mem["left"] = 5000
        await asyncio.sleep(0.1)
    data = Saved(d.extra_restore_state_data.as_dict()); step = j.step; await co.async_unload()
    co, j = await start(env); j.step = step; d = await dial(co, data if saved else None)
    if phase == "before food":  # works even if nothing was saved: the Joule has the time
        await until(lambda: co.data.program_step == CookState.WAITING_FOR_FOOD)
        await co.async_drop_food(); assert program["drops"] == 1 and mem["left"] == 5400
    elif saved:
        await until(lambda: co.data.cook_time_seconds == 5400)
        assert co.data.program_step == CookState.COOKING
        await d.async_set_temperature(temperature=50.0)
        assert program["updates"][-1].cookTime == 5400 and mem["left"] == 5000
    else:
        await until(lambda: co.data.time_remaining_seconds == 5000 and co.is_cooking)
        with pytest.raises(HomeAssistantError, match="would end the timer"):
            await d.async_set_temperature(temperature=50.0)
        assert not program["updates"] and mem["left"] == 5000
    await co.async_unload()


async def test_new_target_keeps_the_timer(env, mem, program):
    co, j, d = await begin(env, mem); await d.async_set_temperature(temperature=47.0)
    assert not program["updates"][-1].cookTime  # still heating: nothing to keep
    j.step = pb.WAIT_FOR_FOOD; await until(lambda: co.data.program_step == CookState.WAITING_FOR_FOOD)
    await co.async_drop_food(); mem["left"] = 5385; await until(lambda: co.data.time_remaining_seconds == 5385)
    await d.async_set_temperature(temperature=48.0)
    assert round(program["updates"][-1].setPoint, 1) == 48.0 and mem["left"] == 5385
    await asyncio.sleep(0.1); assert not co.reports.cook.get("cook_finished")
    await co.async_unload()


async def test_old_cook_time_is_forgotten_when_off(env, mem, program, monkeypatch):
    monkeypatch.setattr(pc, "LATE_READING", 0.1)
    co, j, d = await begin(env, mem); j.step = pb.UNKNOWN  # top button
    await until(lambda: co.client.waiting_cook_time == 0)
    assert co.data.cook_time_seconds is None and not co.client.timer_in_joule
    j.step = pb.COOK; await asyncio.sleep(0.1)  # somebody else starts one
    assert co.data.program_step == CookState.COOKING
    await co.async_unload()


# Last restart


def test_last_restart_is_steady_and_survives_the_clock_wrap():
    now = dt_util.utcnow(); k = LastRestart(); k.update(now, 1_000_000); first = k.time
    for s in range(1, 50):
        k.update(now + timedelta(seconds=s * 60 + s % 3), 1_000_000 + s * 60_000)
    assert k.time == first
    later = now + CLOCK_WRAP - timedelta(milliseconds=1_000_000) + timedelta(minutes=5)
    k.update(later, 300_000); assert k.time == first  # the clock went around
    k.update(later + timedelta(hours=1), 120_000); assert k.time > later  # a real restart


def test_last_restart_follows_slow_clocks():
    now = dt_util.utcnow(); k = LastRestart(); k.update(now, 0); first = k.time
    for h in range(1, 24 * 30):  # 50 parts per million, for a month: over 2 minutes
        k.update(now + timedelta(hours=h), int(h * 3_600_000 * 0.99995))
    assert k.time == first


async def test_last_restart_sensor_restores(env, mem):
    co, j = await start(env); await until(lambda: co.reports.last_restart.time)
    s = JouleLastRestartSensor(co, MagicMock(data={"address": "a"})); shown = s.native_value
    saved = Saved(s.extra_restore_state_data.as_dict())
    co.reports.last_restart = LastRestart()
    s._test_extra = saved; await s.async_added_to_hass(); assert s.native_value == shown
    for bad in ({}, {"time": None, "latest": None}):
        co.reports.last_restart = LastRestart(); s._test_extra = Saved(bad)
        await s.async_added_to_hass(); assert s.native_value is None
    await co.async_unload()


# Login refused


@pytest.mark.parametrize("result,count", [(pb.CS_ERROR_FORBIDDEN, 1), (pb.CS_SUCCESS, 0), (None, 0)])
async def test_refused_key_is_counted(env, result, count, monkeypatch):
    c, j = await ready(env)

    async def send(msg, **kw):
        if result is None:
            raise pc.JouleTimeoutError("silent")
        r = pb.StreamMessage(); r.submitKeyReply.result = result; return r

    monkeypatch.setattr(c, "_send_message", send)
    try:
        await c.authenticate(secret_key=b"x")
    except Exception:  # noqa: BLE001
        pass
    assert c.login_refusals == count
    await c.disconnect()


async def test_pair_prompt_after_two_refusals(env, mem):
    co, j = await start(env); reauth = co.entry.async_start_reauth = MagicMock()
    for refusals in (0, 1, 2):
        co.client.login_refusals = refusals; await co.client._client.disconnect()
        await co.async_ensure_connected()
        assert reauth.called == (refusals == 2)
    await co.async_unload()
