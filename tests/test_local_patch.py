"""Tests for the local patch, with a fake Joule on a fake link."""
import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from bleak.backends.device import BLEDevice
import joule_ble.client as lib
from joule_ble import CookState, JouleCommandError, JouleConnectionError, JouleState
from joule_ble.client import joule_pb2 as pb
import custom_components.joule.patched_client as pc
from custom_components.joule.climate import JouleClimate, JouleTargetData
from custom_components.joule.coordinator import JouleDataUpdateCoordinator

POINT = 0.02


class FakeJoule:
    """Speaks just enough of the protocol: notify = alert, then read."""

    def __init__(self, on_disconnect):
        self.cb = on_disconnect
        self.is_connected = True
        self.mtu_size = 247
        self.out = []
        self.notify = None
        self.feeding = False
        self.revives = True
        self.feed_starts = 0
        self.feed_id = 100
        self.seq = 0
        self.step = pb.UNKNOWN
        self.commands = []
        self.max_temp = 98.0
        self.name = "Joule"
        self.names_sent = []
        self.task = asyncio.get_running_loop().create_task(self.pump())
        self.services = MagicMock()
        self.services.get_service = lambda u: u == lib.UUID_CHEFSTEP_STREAM_SERVICE
        ch = MagicMock(); ch.properties = ["write"]
        self.services.get_characteristic = lambda u: ch

    async def start_notify(self, _c, cb):
        self.notify = cb

    async def stop_notify(self, _c):
        pass

    async def read_gatt_char(self, _c):
        return self.out.pop(0).SerializeToString() if self.out else b""

    def push(self, m):
        self.out.append(m)
        if self.notify:
            self.notify(MagicMock(), bytearray(b"\x01"))

    def freeze(self):
        """The Joule forgets the feed, as it does for real."""
        self.feeding = False
        self.feed_id += 1

    async def pump(self):
        while self.is_connected:
            await asyncio.sleep(POINT)
            if self.feeding:
                self.seq += 1
                m = pb.StreamMessage()
                d = m.circulatorDataPoint
                d.feedId, d.sequenceNumber = self.feed_id, self.seq
                d.bathTemp, d.motorRPM = 46.0, 2100
                if self.step:  # the real Joule leaves out what is zero
                    d.programStep = self.step
                self.push(m)

    async def write_gatt_char(self, _c, payload, response=True):
        m = pb.StreamMessage(); m.ParseFromString(bytes(payload))
        if m.HasField("beginLiveFeed"):
            self.feed_starts += 1
            self.feeding = self.revives or self.feed_starts == 1
        if m.HasField("getLimitsRequest") and self.max_temp != "silent":
            r = pb.StreamMessage(); r.handle = m.handle
            if self.max_temp is None:  # firmware that does not know the question
                r.unhandledMessageReply.SetInParent()
            else:
                r.getLimitsReply.result, r.getLimitsReply.maxTemp = pb.CS_SUCCESS, self.max_temp
            self.push(r)
        if m.HasField("renameCirculatorRequest"):
            new = m.renameCirculatorRequest.name; self.names_sent.append(new)
            r = pb.StreamMessage(); r.handle = m.handle
            r.renameCirculatorReply.result = pb.CS_ERROR_BUSY if new == "busy" else pb.CS_SUCCESS
            r.renameCirculatorReply.name = new
            self.push(r)
        for req, rep, step in (("stopCirculatorRequest", "stopCirculatorReply", pb.UNKNOWN),
                               ("startProgramRequest", "startProgramReply", pb.PRE_HEAT)):
            if m.HasField(req):
                ok = self.feeding and getattr(m, req).feedId == self.feed_id
                self.commands.append((req, ok))
                r = pb.StreamMessage()
                getattr(r, rep).result = pb.CS_SUCCESS if ok else pb.CS_ERROR_NOT_FOUND
                if ok:
                    self.step = step
                self.push(r)

    async def disconnect(self):
        if self.is_connected:
            self.is_connected = False
            self.cb(self)


@pytest.fixture
def env(monkeypatch):
    for k, v in dict(FEED_RESTART_AFTER=0.2, FEED_DROP_AFTER=0.6, FEED_STALE_AFTER=0.7,
                     FEED_CHECK_INTERVAL=0.03, FEED_WAIT_FOR_POINT=0.3).items():
        monkeypatch.setattr(pc, k, v)
    fakes = []

    async def establish(_cls, _dev, _name, disconnected_callback=None, **_kw):
        await asyncio.sleep(0.05)
        fakes.append(FakeJoule(disconnected_callback))
        return fakes[-1]

    monkeypatch.setattr(lib, "establish_connection", establish)
    monkeypatch.setattr(pc.PatchedJouleClient, "identify", AsyncMock())
    return fakes


def make():
    return pc.PatchedJouleClient(BLEDevice("AA:BB:CC:DD:EE:FF", "Joule", None))


async def ready(env):
    c = make(); await c.connect(); await asyncio.sleep(0.1)
    return c, env[-1]


async def test_not_live_until_first_reading(env):
    c = make(); seen = []
    c.register_callback(lambda s: seen.append(c.has_live_data))
    await c.connect(); await asyncio.sleep(0.1)
    assert seen[0] is False and seen[-1] is True
    await c.disconnect(); assert not c.has_live_data


async def test_freeze_recovers_on_same_link(env):
    c, j = await ready(env); j.freeze()
    await asyncio.sleep(0.4)
    assert j.feed_starts == 2 and c.is_connected and len(env) == 1
    assert c.latest_feed_id == j.feed_id and c.has_live_data
    await c.disconnect()


async def test_no_false_alarm(env):
    c, j = await ready(env); await asyncio.sleep(0.8)
    assert j.feed_starts == 1 and c.is_connected
    await c.disconnect()


async def test_dead_feed_drops_link_and_keeps_target(env):
    c, j = await ready(env); await c.start_cook(46.1, cook_time_seconds=3600)
    j.revives = False; j.freeze(); await asyncio.sleep(1.0)
    assert not c.is_connected and j.feed_starts == 2
    assert c.state.target_temp_c == 46.1 and c._pending_cook_time_seconds == 3600
    assert c._watchdog_task is None or c._watchdog_task.done()
    await c.connect(); await asyncio.sleep(0.1)
    assert c.has_live_data and c.latest_feed_id == env[-1].feed_id
    await c.disconnect()


async def test_stop_refused_then_retried(env):
    c, j = await ready(env); await c.start_cook(46.1); j.freeze()
    await c.stop_cook()
    assert j.commands[-2:] == [("stopCirculatorRequest", False), ("stopCirculatorRequest", True)]
    assert j.step == pb.UNKNOWN and not c.state.is_cooking
    await c.disconnect()


async def test_start_refused_then_retried(env):
    c, j = await ready(env); j.freeze()
    await c.start_cook(46.1, cook_time_seconds=3600)
    assert j.step == pb.PRE_HEAT and c._pending_cook_time_seconds == 3600
    await c.disconnect()


async def test_stop_never_claims_success_when_feed_is_dead(env):
    c, j = await ready(env); await c.start_cook(46.1); j.revives = False; j.freeze()
    with pytest.raises(JouleConnectionError):
        await c.stop_cook()
    assert j.step == pb.PRE_HEAT and c.state.is_cooking
    assert not c.is_connected


async def test_other_errors_are_not_retried(env, monkeypatch):
    c, j = await ready(env)
    cmd = AsyncMock(side_effect=JouleCommandError("x", result_code=3))
    with pytest.raises(JouleCommandError):
        await c._retry_if_feed_ended(cmd)
    assert cmd.await_count == 1
    await c.disconnect()


def coord(client):
    hass = MagicMock()
    hass.async_create_task = lambda co: asyncio.ensure_future(co)
    e = MagicMock(); e.data = {"address": "AA:BB:CC:DD:EE:FF", "name": "J"}; e.options = {}
    return JouleDataUpdateCoordinator(hass, e, client, client._ble_device), e


async def test_one_connection_when_advertisements_arrive(env):
    c = make(); co, _ = coord(c)
    await co.async_setup()
    si = MagicMock(); si.device = c._ble_device; si.manufacturer_data = {}
    for _ in range(4):
        co._async_handle_bluetooth_event(si, None); await asyncio.sleep(0.02)
    await asyncio.sleep(0.8)
    assert len(env) == 1 and co.available
    await co.async_unload(); assert not env[0].is_connected


async def test_unload_while_connecting_leaves_nothing(env):
    c = make(); co, _ = coord(c)
    await co.async_setup(); await asyncio.sleep(0.01); await co.async_unload()
    await asyncio.sleep(0.9)
    assert len(env) == 1 and not env[0].is_connected


async def test_target_survives_reload():
    def ent(extra, step, target=None):
        co = MagicMock(is_holding=False); co.data = JouleState(program_step=step, target_temp_c=target)
        co.is_cooking = step != CookState.IDLE
        x = JouleClimate(co, MagicMock(data={"address": "a"})); x._test_extra = extra
        return x
    a = ent(None, CookState.COOKING, 46.1); saved = a.extra_restore_state_data
    b = ent(saved, CookState.COOKING); await b.async_added_to_hass()
    assert b.native_target_temperature == 46.1
    d = ent(None, CookState.COOKING); await d.async_added_to_hass()
    assert d.native_target_temperature is None and d.extra_restore_state_data.target_temp_c is None
    i = ent(None, CookState.IDLE); assert i.native_target_temperature == 56.0


async def test_new_target_after_a_restart_during_a_cook():
    """After a restart the client has no target. A new one must still be sent."""
    co = MagicMock(is_holding=False); co.data = JouleState(program_step=CookState.COOKING, target_temp_c=None)
    co.is_cooking = True; co.async_set_temperature = AsyncMock()
    d = JouleClimate(co, MagicMock(data={"address": "a"})); d.async_write_ha_state = MagicMock()
    d._test_extra = JouleTargetData(46.1); await d.async_added_to_hass()
    co.async_set_temperature.side_effect = JouleConnectionError("no link")
    with pytest.raises(JouleConnectionError):
        await d.async_set_temperature(temperature=60.0)
    assert d.native_target_temperature == 46.1  # not sent, so not shown
    co.async_set_temperature.side_effect = None; await d.async_set_temperature(temperature=60.0)
    assert co.async_set_temperature.await_args.args == (60.0,) and d.native_target_temperature == 60.0


async def test_same_target_during_a_cook_is_not_sent_again():
    co = MagicMock(); co.data = JouleState(program_step=CookState.COOKING, target_temp_c=46.1)
    co.is_cooking = True; co.async_set_temperature = AsyncMock()
    d = JouleClimate(co, MagicMock(data={"address": "a"})); d.async_write_ha_state = MagicMock()
    await d.async_set_temperature(temperature=46.1); co.async_set_temperature.assert_not_awaited()
