"""The Joule keeps the cook time itself, and a new target must not end the timer."""
import asyncio

import pytest
from homeassistant.exceptions import HomeAssistantError
from joule_ble import CookState, JouleCommandError
from joule_ble.client import joule_pb2 as pb
import custom_components.joule.patched_client as pc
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
    with pytest.raises(JouleCommandError):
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

