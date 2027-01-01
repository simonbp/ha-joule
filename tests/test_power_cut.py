"""The Joule loses power during a cook, and gets it back."""
import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

import homeassistant.util.dt as dt_util
import pytest
from joule_ble.client import joule_pb2 as pb
import custom_components.joule.coordinator as coo
from custom_components.joule.error_notice import format_duration
from custom_components.joule.reports import RunningCook
from custom_components.joule.sensor import JouleTimeWithoutPowerSensor
from tests.test_connection import env  # noqa: F401
from tests.test_reports import mem, settled, start, until  # noqa: F401
from tests.test_wifi import joule as wifi_joule  # noqa: F401

CUT = (pb.STOP_PROGRAM, pb.POWER_LOSS, 1_200_000)  # the cook ran for 20 minutes


@pytest.fixture
def shown(monkeypatch):
    create = MagicMock(); monkeypatch.setattr(coo.persistent_notification, "async_create", create)
    return create


def after_cut(co, j, mem):
    """The Joule is back: off, a soft error, and no cook times."""
    mem["cook"] = {}; mem["event"] = CUT
    j.step = pb.UNKNOWN; j.error = pb.SOFT_ERROR; j.rpm = 0


def remember(co, started_ago, back_ago, seen_ago=None):
    """What was known before: the cook's start, and when the power came back."""
    now = dt_util.utcnow()
    co.reports._cook_start = now - timedelta(minutes=started_ago) if started_ago else None
    co.reports._seen_running = now - timedelta(minutes=seen_ago) if seen_ago else None
    lr = co.reports.last_restart
    lr.update = MagicMock(); lr.time = now - timedelta(minutes=back_ago) if back_ago is not None else None


async def test_a_power_cut_is_named_and_the_cook_does_not_start_again(env, mem, shown):
    co, j = await start(env); await settled(co)
    mem["cook"] = {"programStartedTimestamp": mem["now"]() - 600_000}
    j.step = pb.PRE_HEAT; await until(lambda: co.reports.cook.get("cook_started")); await asyncio.sleep(0.1)
    assert co.reports._cook_start == co.reports.cook["cook_started"]
    co.client.start_cook = AsyncMock()
    await j.disconnect(); await co.async_ensure_connected(); after_cut(co, env[-1], mem)
    await until(lambda: co.reports.stop_reason == "power_loss"); await asyncio.sleep(0.2)
    text = shown.call_args.kwargs["message"]
    assert "lost power" in text and "does not start again" in text
    assert co.low_water is False and not co.is_cooking
    co.client.start_cook.assert_not_called()
    await co.async_unload()


@pytest.mark.parametrize("started,back,seen,minutes", [
    (300, 10, None, 270),     # ran 20 min, then 4 h 30 min without power
    (300, 10, 275, 265),      # it was seen running later than it saved
    (20.5, 0.2, None, 0.3),   # a short cut
    (None, 10, None, None),   # start unknown
    (300, None, None, None),  # return unknown
    (25, 10, None, None),     # does not fit: it would stop after the power came back
])
async def test_time_without_power(env, mem, shown, started, back, seen, minutes):
    co, j = await start(env); remember(co, started, back, seen); after_cut(co, j, mem)
    await until(lambda: co.reports.stop_reason == "power_loss"); await asyncio.sleep(0.1)
    value = JouleTimeWithoutPowerSensor(co, MagicMock(data={"address": "a"})).native_value
    text = shown.call_args.kwargs["message"]
    if minutes is None:
        assert value is None and co.reports.stop_time is None and "power was off" not in text
    else:
        assert abs(value - minutes) < 0.2
        want = {270: "4 h 30 min", 265: "4 h 25 min"}.get(minutes, "1 min")
        assert f"The power was off for about {want}." in text
    await co.async_unload()


async def test_start_time_from_before_a_home_assistant_restart(env, mem, shown):
    co, j = await start(env)
    began = dt_util.utcnow() - timedelta(minutes=100)
    co.reports.running_cook = RunningCook(5400, 55.0, began, True)
    after_cut(co, j, mem)
    lr = co.reports.last_restart; lr.update = MagicMock(); lr.time = dt_util.utcnow() - timedelta(minutes=5)
    await until(lambda: co.reports.stop_reason == "power_loss")
    assert co.reports.running_cook is None
    assert abs((co.reports.stop_time - began).total_seconds() - 1200) < 2
    assert abs(co.reports.time_without_power.total_seconds() - 75 * 60) < 5
    await co.async_unload()


async def test_a_new_cook_ends_it(env, mem, shown):
    co, j = await start(env); remember(co, 300, 10); after_cut(co, j, mem)
    await until(lambda: co.reports.time_without_power)
    j.error = pb.NO_ERROR; j.step = pb.PRE_HEAT
    await until(lambda: co.is_cooking); await asyncio.sleep(0.1)
    assert co.reports.time_without_power is None
    await co.async_unload()


@pytest.mark.parametrize("minutes,text", [(0.2, "1 min"), (59.6, "1 h"), (60, "1 h"), (61, "1 h 1 min"), (1500, "25 h")])
def test_duration(minutes, text):
    assert format_duration(timedelta(minutes=minutes)) == text
