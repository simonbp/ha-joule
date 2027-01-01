"""Restarts of Home Assistant during a cook, and the restart of the Joule."""
import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from joule_ble import CookState
from joule_ble.client import joule_pb2 as pb
from custom_components.joule.climate import JouleClimate, JouleTargetData, _saved_cook
from custom_components.joule.reports import WaitingCook
from tests.test_local_patch import FakeJoule, env  # noqa: F401
from tests.test_reports import mem, start, until  # noqa: F401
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
