"""Restarts of Home Assistant during a cook, and the restart of the Joule."""
import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import HomeAssistantError
from joule_ble import CookState
from joule_ble.client import joule_pb2 as pb
import custom_components.joule.ask as ask
import custom_components.joule.coordinator as coo
import custom_components.joule.restart as rs
from custom_components.joule.climate import JouleClimate, JouleTargetData, _saved_cook
from custom_components.joule.reports import WaitingCook
from tests.test_local_patch import FakeJoule, env  # noqa: F401
from tests.test_reports import mem, settled, start, until  # noqa: F401
from tests.test_wifi import joule as wifi_joule  # noqa: F401


@pytest.fixture
def updates(monkeypatch):
    """Record what we tell the Joule about a running cook, and accept it."""
    sent, old = [], FakeJoule.write_gatt_char

    async def write(self, ch, payload, response=True):
        m = pb.StreamMessage(); m.ParseFromString(bytes(payload))
        await old(self, ch, payload, response)
        if m.HasField("updateProgramRequest"):
            sent.append(m.updateProgramRequest)
            r = pb.StreamMessage(); r.updateProgramReply.result = pb.CS_SUCCESS; self.push(r)

    monkeypatch.setattr(FakeJoule, "write_gatt_char", write)
    return sent


async def dial(co, saved=None):
    d = JouleClimate(co, MagicMock(data={"address": "a"})); d.async_write_ha_state = MagicMock()
    if saved:
        d._test_extra = saved
    await d.async_added_to_hass()
    return d


class Saved:
    def __init__(self, data): self.data = data
    def as_dict(self): return self.data


async def first_part(env, mem):
    """Start a 90 minute cook and restart before food is added."""
    mem["cook"] = {"programStartedTimestamp": mem["now"]() - 400_000}; mem["left"] = 0
    co, j = await start(env); d = await dial(co)
    await co.async_start_cook(target_temp_c=46.1, cook_time_minutes=90)
    await until(lambda: co.reports.waiting_cook and co.reports.waiting_cook.started)
    saved = Saved(d.extra_restore_state_data.as_dict()); await co.async_unload()
    assert saved.data["waiting_cook"]["seconds"] == 5400
    return saved


async def test_cook_time_survives_a_restart(env, mem, updates):
    saved = await first_part(env, mem)
    co, j = await start(env); j.step = pb.COOK; await dial(co, saved)
    await until(lambda: co.data.program_step == CookState.WAITING_FOR_FOOD)
    await co.async_drop_food()
    assert updates[-1].cookTime == 5400 and round(updates[-1].setPoint, 1) == 46.1
    await until(lambda: co.reports.waiting_cook is None); assert co.client.waiting_cook_time == 0
    await co.async_unload()


@pytest.mark.parametrize("why", ["another cook", "timer runs", "finished", "stopped"])
async def test_saved_cook_time_is_not_used(env, mem, updates, why):
    saved = await first_part(env, mem)
    if why == "another cook":
        mem["cook"] = {"programStartedTimestamp": mem["now"]() - 60_000}
    elif why == "timer runs":
        mem["left"] = 1000
    elif why == "finished":
        mem["cook"]["cookFinishedTimestamp"] = mem["now"]() - 10_000
    co, j = await start(env); j.step = pb.UNKNOWN if why == "stopped" else pb.COOK
    await dial(co, saved); await until(lambda: co.reports.waiting_cook is None)
    await asyncio.sleep(0.1)
    assert co.client.waiting_cook_time == 0 and not updates
    assert co.data.program_step != CookState.WAITING_FOR_FOOD
    await co.async_unload()


async def test_second_restart_before_contact_keeps_it(env, mem):
    saved = await first_part(env, mem)
    co = MagicMock(data=None, is_cooking=False); co.reports.waiting_cook = None
    d = await dial(co, saved); assert d.extra_restore_state_data.as_dict()["waiting_cook"] == saved.data["waiting_cook"]


def test_damaged_data_is_ignored():
    good = {"seconds": 60, "target_temp_c": 50, "started": "2027-01-01T10:00:00+00:00"}
    assert isinstance(_saved_cook({"waiting_cook": good}), WaitingCook)
    for bad in ({}, {"waiting_cook": None}, {"waiting_cook": {**good, "started": "x"}},
                {"waiting_cook": {**good, "seconds": None}}, {"waiting_cook": {**good, "started": "2027-01-01T10:00:00"}}):
        assert _saved_cook(bad) is None


# --- the restart button ------------------------------------------------------

@pytest.fixture
def power(monkeypatch):
    """Let the fake Joule answer a restart request, or misbehave."""
    monkeypatch.setattr(ask, "ASK_TIMEOUT", 0.15); monkeypatch.setattr(rs, "HANG_UP_TIME", 0.4)
    monkeypatch.setattr(coo, "RESTART_PAUSE", 0.05); monkeypatch.setattr(coo, "RESTART_WAIT", 1.5)
    m = {"how": "good", "asked": 0}; old = FakeJoule.write_gatt_char

    async def write(self, ch, payload, response=True):
        q = pb.StreamMessage(); q.ParseFromString(bytes(payload))
        if not q.HasField("deviceRestartRequest"):
            return await old(self, ch, payload, response)
        m["asked"] += 1
        if m["how"] == "silent":
            return
        if m["how"] == "drop":
            return await self.disconnect()
        r = pb.StreamMessage(); r.handle = q.handle
        r.deviceRestartReply.result = pb.CS_ERROR_INTERNAL if m["how"] == "refuse" else pb.CS_SUCCESS
        self.push(r)
        if m["how"] in ("good", "gone"):
            asyncio.get_running_loop().call_later(0.1, lambda: asyncio.ensure_future(self.disconnect()))

    monkeypatch.setattr(FakeJoule, "write_gatt_char", write)
    return m


async def test_restart_and_back(env, mem, power, caplog):
    co, j = await start(env); await settled(co); await co.async_restart()
    assert power["asked"] == 1 and len(env) == 2 and not j.is_connected and co.available
    assert "link lost" not in caplog.text  # it was expected
    await co.async_unload()


async def test_restart_is_refused_during_a_cook(env, mem, power):
    co, j = await start(env); await settled(co); await co.async_start_cook(46.1); await until(lambda: co.is_cooking)
    with pytest.raises(HomeAssistantError, match="Turn it off first"):
        await co.async_restart()
    assert power["asked"] == 0 and j.is_connected and co.is_cooking
    await co.async_unload()


@pytest.mark.parametrize("how,text", [("silent", "no answer"), ("refuse", "refused"), ("stays", "it did not"), ("drop", "can't tell")])
async def test_restart_never_claims_success(env, mem, power, how, text):
    co, j = await start(env); await settled(co); power["how"] = how
    with pytest.raises(HomeAssistantError, match=text):
        await co.async_restart()
    await co.async_unload()


async def test_joule_that_does_not_come_back(env, mem, power, monkeypatch):
    co, j = await start(env); await settled(co); power["how"] = "gone"
    monkeypatch.setattr(co, "async_ensure_connected", AsyncMock())
    with pytest.raises(HomeAssistantError, match="Unplug it"):
        await co.async_restart()
    await co.async_unload()
