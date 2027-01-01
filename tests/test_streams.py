"""The second drop, on a fake Joule."""
import asyncio
import logging
import time
from unittest.mock import MagicMock

import pytest
from bleak.backends.device import BLEDevice
import joule_ble.client as lib
from joule_ble import JouleConnectionError
from joule_ble.client import joule_pb2 as pb
from joule_ble.models import JouleAuthData
import joule_ble.connection_log as cl
from tests.test_connection import FakeJoule

LOGIN_LIMIT = 1.2


class Device:
    """What stays in the Joule when a link drops."""

    def __init__(self):
        self.feed_handle = None
        self.links, self.log = [], []
        self.answer_login = 99  # how many logins to ignore counts down from here
        self.ignore_logins = 0
        self.reject = False


class StrictJoule(FakeJoule):
    def __init__(self, cb, dev):
        super().__init__(cb)
        self.dev, self.logged_in, self.born = dev, False, time.monotonic()
        dev.links.append(self)

    async def pump(self):
        await asyncio.sleep(0)
        while self.is_connected:
            await asyncio.sleep(0.02)
            if self.dev.feed_handle is not None and self.notify:
                self.seq += 1
                m = pb.StreamMessage(); m.handle = self.dev.feed_handle
                d = m.circulatorDataPoint
                d.feedId, d.sequenceNumber, d.bathTemp = self.dev.feed_handle % 1000 + 1, self.seq, 46.0
                self.push(m)
            if not self.logged_in and time.monotonic() - self.born > LOGIN_LIMIT:
                await self.disconnect()

    async def write_gatt_char(self, _c, payload, response=True):
        m = pb.StreamMessage(); m.ParseFromString(bytes(payload)); d = self.dev
        d.log.append((m.handle, {f.name for f, _ in m.ListFields()} - {"handle", "senderAddress", "recipientAddress"}))
        if m.end:
            if m.handle == d.feed_handle:
                d.feed_handle = None
            return
        r = pb.StreamMessage(); r.handle = m.handle
        if m.HasField("submitKeyRequest"):
            if m.handle == d.feed_handle:
                return  # lost in the old feed
            if d.ignore_logins:
                d.ignore_logins -= 1
                return
            self.logged_in = not d.reject
            r.submitKeyReply.result = pb.CS_ERROR_NOT_FOUND if d.reject else pb.CS_SUCCESS
            self.push(r)
        elif m.HasField("identifyCirculatorRequest"):
            if m.handle == d.feed_handle:
                return
            r.identifyCirculatorReply.name = "J"; self.push(r)
        elif m.HasField("beginLiveFeed"):
            d.feed_handle = m.handle


@pytest.fixture
def dev(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    d = Device()
    for k, v in dict(CHEFSTEPS_FEED_RESTART_AFTER=0.3, CHEFSTEPS_FEED_DROP_AFTER=0.9, CHEFSTEPS_FEED_STALE_AFTER=1.0,
                     CHEFSTEPS_FEED_CHECK_INTERVAL=0.03, CHEFSTEPS_FEED_WAIT=0.3).items():
        monkeypatch.setattr(lib, k, v)
    for k, v in dict(CHECK_INTERVAL=0.02, FREEZE_TIME=0.1).items():
        monkeypatch.setattr(cl, k, v)

    async def establish(_cls, _dev, _name, disconnected_callback=None, **_kw):
        return StrictJoule(disconnected_callback, d)

    monkeypatch.setattr(lib, "establish_connection", establish)
    real = lib.JouleClient.authenticate
    monkeypatch.setattr(lib.JouleClient, "authenticate", lambda s, k=None, timeout=5: real(s, k, 0.15))
    send = lib.JouleClient._send_message
    monkeypatch.setattr(lib.JouleClient, "_send_message",
                        lambda s, m, expected_reply=None, timeout=5: send(s, m, expected_reply, min(timeout, 0.05) if expected_reply == "identifyCirculatorReply" else timeout))
    return d


def make(cls=lib.JouleClient):
    return cls(BLEDevice("AA:BB:CC:DD:EE:FF", "Joule", None), auth_data=JouleAuthData(secret_key=b"SECRETKEY1"))


async def drop_and_return(c, d):
    await c.connect(); await asyncio.sleep(0.1)
    assert d.links[0].logged_in
    await d.links[0].disconnect()
    await c.connect()


async def test_logs_in_after_a_quick_reconnect(dev):
    c = make(); await drop_and_return(c, dev); first = dev.log[0][0]
    await asyncio.sleep(LOGIN_LIMIT + 0.2)
    assert dev.links[1].logged_in and c.is_connected and len(dev.links) == 2
    assert c.has_live_data and dev.feed_handle == c._stream_handle != first
    assert (first, {"end"}) in dev.log
    await c.disconnect()


async def test_old_feed_does_not_count_as_live(dev):
    c = make(); c._old_stream_handles.append(77)
    m = pb.StreamMessage(); m.handle = 77; m.circulatorDataPoint.feedId = 5
    c._process_stream_message(m)
    assert c._last_data_point_at is None and c.latest_feed_id == 0
    m.handle = c._stream_handle; c._process_stream_message(m)
    assert c._last_data_point_at is not None and c.latest_feed_id == 5


async def test_one_lost_login_is_retried(dev):
    dev.ignore_logins = 1; c = make(); await c.connect(); await asyncio.sleep(0.1)
    assert dev.links[0].logged_in and c.has_live_data
    assert len({h for h, k in dev.log if k == {"submitKeyRequest"}}) == 2
    await c.disconnect()


async def test_no_answer_to_login_gives_up_fast_and_says_so(dev):
    dev.ignore_logins = 9; c = make(); t = time.monotonic()
    with pytest.raises(JouleConnectionError, match="did not answer the login"):
        await c.connect()
    assert time.monotonic() - t < LOGIN_LIMIT and not c.is_connected and not c.has_live_data
    assert c._feed_watch_task is None and not c._connection_log.running
    dev.ignore_logins = 0; await c.connect(); await asyncio.sleep(0.1)
    assert c.has_live_data
    await c.disconnect()


async def test_refused_key_keeps_the_link_for_pairing(dev):
    dev.reject = True; c = make(); await c.connect()
    assert c.is_connected
    await c.disconnect()


async def test_frozen_feed_gets_a_new_stream(dev):
    c = make(); await c.connect(); await asyncio.sleep(0.1); old = c._stream_handle
    dev.feed_handle = None; await asyncio.sleep(0.5)
    assert c.has_live_data and c._stream_handle != old and (old, {"end"}) in dev.log
    assert len(dev.links) == 1
    await c.disconnect()


async def test_old_link_closing_late_is_ignored(dev):
    c = make(); await c.connect(); await asyncio.sleep(0.1)
    c._handle_disconnect(MagicMock())
    assert c.state.connected and c._feed_watch_task and not c._feed_watch_task.done() and c._connection_log.running
    assert c._keepalive_task and not c._keepalive_task.done()
    await dev.links[0].disconnect()
    assert not c.state.connected and not c._connection_log.running
    await c.disconnect()


async def test_record_blames_a_freeze(dev, caplog):
    c = make(); await c.connect(); await asyncio.sleep(0.1)
    time.sleep(0.5)  # Home Assistant stuck, as on the real system
    await dev.links[0].disconnect()
    line = [r.getMessage() for r in caplog.records if "Joule connection lost" in r.getMessage()]
    assert len(line) == 1 and "yes, 0.5 s" in line[0] and "WAS STUCK" in line[0]
    assert "SECRETKEY1" not in line[0] and b"SECRETKEY1".hex() not in line[0]
    await c.disconnect()


async def test_record_without_a_freeze_and_planned_hangup(dev, caplog):
    c = make(); await c.connect(); await asyncio.sleep(0.15)
    await dev.links[0].disconnect()
    line = [r.getMessage() for r in caplog.records if "Joule connection lost" in r.getMessage()]
    assert len(line) == 1 and ": no. Oldest" in line[0]
    await c.connect(); await asyncio.sleep(0.05); await c.disconnect()
    assert sum("Joule connection lost" in r.getMessage() for r in caplog.records) == 1


async def test_empty_read_is_not_an_unread_message(dev):
    c = make(); await c.connect(); await asyncio.sleep(0.1)
    dev.feed_handle = None; await asyncio.sleep(0.05)
    c._connection_log.note_alert(); await c._read_chefsteps_stream()
    assert c._connection_log._unread_since is None
    assert c._connection_log._events[-1][1] == "read (empty)"
    await c.disconnect()
