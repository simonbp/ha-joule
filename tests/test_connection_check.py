"""The temporary read-only check, on a fake Joule that answers like firmware 123."""
import asyncio
import logging
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from joule_ble.client import joule_pb2 as pb
import custom_components.joule.ask as ask
import custom_components.joule.connection_check as cc
from custom_components.joule.button import JouleConnectionCheckButton
from tests.test_local_patch import FakeJoule, coord, env, make, ready  # noqa: F401

READ_ONLY = {"identifyCirculatorRequest", "listWifiProfileRequest", "listRecentEventsRequest",
             "getCookEventsRequest", "getUsageDataRequest", "end"}
COUNTERS = 34


@pytest.fixture(autouse=True)
def fast(monkeypatch, caplog):
    for k, v in dict(ASK_TIMEOUT=0.15, COUNTERS_TIMEOUT=0.6, PAUSE=0.01).items():
        monkeypatch.setattr(cc, k, v)
    monkeypatch.setattr(ask, "ASK_TIMEOUT", 0.15)
    caplog.set_level(logging.INFO)
    m = {"sent": [], "open": set(), "most_open": 0, "silent": set(), "unsupported": set(),
         "counters": COUNTERS, "pace": 0.005, "cook": "ok"}
    old = FakeJoule.write_gatt_char

    async def write(self, ch, payload, response=True):
        q = pb.StreamMessage(); q.ParseFromString(bytes(payload))
        names = {f.name for f, _ in q.ListFields()} - {"handle", "senderAddress", "recipientAddress"}
        ours = names & READ_ONLY
        if not ours:
            return await old(self, ch, payload, response)
        m["sent"].append((q.handle, names))
        if q.end:
            m["open"].discard(q.handle); return
        m["open"].add(q.handle); m["most_open"] = max(m["most_open"], len(m["open"]))
        name = next(iter(names))
        if name in m["silent"]:
            return
        r = pb.StreamMessage(); r.handle = q.handle
        if name in m["unsupported"]:
            r.unhandledMessageReply.SetInParent(); return self.push(r)
        if name == "identifyCirculatorRequest":
            r.identifyCirculatorReply.firmwareVersion = "123"
            r.identifyCirculatorReply.serialNumber = "SERIAL99"
        elif name == "listRecentEventsRequest":
            e = r.listRecentEventsReply
            e.eventType, e.eventReason, e.eventTimestamp = pb.STOP_PROGRAM, pb.LOW_WATER_LEVEL, 777000
        elif name == "getCookEventsRequest":
            if m["cook"] == "ok":
                r.getCookEventsReply.result = pb.CS_SUCCESS
                r.getCookEventsReply.cookEvents.programStartedTimestamp = 4242
            else:
                r.getCookEventsReply.result = pb.CS_ERROR_NOT_FOUND
        elif name == "listWifiProfileRequest":
            p = r.listWifiProfileReply; slot = q.listWifiProfileRequest.index
            p.result = pb.CS_SUCCESS if slot == 1 else pb.CS_ERROR_NOT_FOUND
            if slot == 1:
                p.SSID, p.connectionStatus, p.MACADDR = "HomeNet", pb.WIFI_CONNECTING, b"MACMAC"
        else:
            async def counters():
                for k in range(m["counters"]):
                    await asyncio.sleep(m["pace"])
                    c = pb.StreamMessage(); c.handle = q.handle
                    u = c.getUsageDataReply; u.serialNumber = "SERIAL99"
                    u.result = pb.CS_SUCCESS if k == COUNTERS - 1 else pb.CS_ERROR_IO_IN_PROGRESS
                    u.metric.key = k
                    if 17 <= k < 27:
                        u.metric.value.floatValue = k + 0.5
                    else:
                        u.metric.value.intValue = k * 10
                    self.push(c)
            self.counter_task = asyncio.create_task(counters()); return
        self.push(r)

    monkeypatch.setattr(FakeJoule, "write_gatt_char", write)
    return m


async def finish(c, limit=3.0):
    t = time.monotonic()
    while c.check_running and time.monotonic() - t < limit:
        await asyncio.sleep(0.01)
    assert not c.check_running


async def test_reads_everything_and_nothing_else(env, fast, caplog):
    c, j = await ready(env); c.start_check(); await finish(c)
    t = caplog.text
    for want in ("LOW_WATER_LEVEL", "eventTimestamp=777000", "programStartedTimestamp=4242",
                 "saved Wi-Fi 1 | result=CS_SUCCESS, SSID='HomeNet'", "WIFI_CONNECTING",
                 "saved Wi-Fi 4 | result=CS_ERROR_NOT_FOUND", "key=NUM_MOTOR_STALLS, value=(intValue=330)",
                 "key=MOTOR_RPM_MEAN, value=(floatValue=17.5)", "9 of 9 questions answered", "(complete)"):
        assert want in t, want
    assert t.count("| counter |") == COUNTERS
    assert "SERIAL99" not in t and "MACMAC" not in t
    assert set().union(*(n for _, n in fast["sent"])) == READ_ONLY
    await c.disconnect()


async def test_one_stream_at_a_time_and_all_closed(env, fast):
    c, j = await ready(env)
    assert [n for _, n in fast["sent"]] == [{"end"}]  # connecting closes the old stream
    fast["sent"].clear(); c.start_check(); await finish(c)
    assert fast["most_open"] == 1 and not fast["open"]
    assert len({h for h, _ in fast["sent"]}) == 9 and c._stream_handle not in {h for h, _ in fast["sent"]}
    await c.disconnect()


async def test_normal_readings_continue(env, fast):
    c, j = await ready(env); starts = j.feed_starts; c.start_check()
    while c.check_running:
        assert c.has_live_data and time.monotonic() - c._last_point < 0.15
        await asyncio.sleep(0.01)
    assert j.feed_starts == starts and len(env) == 1
    await c.disconnect()


async def test_frozen_readings_are_still_noticed(env, fast, monkeypatch):
    fast["pace"] = 0.03; monkeypatch.setattr(cc, "COUNTERS_TIMEOUT", 2)
    c, j = await ready(env); c.start_check(); j.freeze(); await asyncio.sleep(0.4)
    assert c.check_running and j.feed_starts == 2 and c.has_live_data
    await c.disconnect()


@pytest.mark.parametrize("how", ["silent", "unsupported"])
async def test_unanswered_questions_are_named(env, fast, caplog, how):
    fast[how] = READ_ONLY - {"end", "listWifiProfileRequest"}
    c, j = await ready(env); c.start_check(); await finish(c)
    want = "no answer" if how == "silent" else "not supported by this Joule"
    assert all(f"| {x} | {want}" in caplog.text for x in ("versions", "last stop", "cook times", "counter"))
    assert not fast["open"] and c.is_connected
    assert "5 of 9" in caplog.text
    await c.disconnect()


async def test_counters_that_stop_halfway(env, fast, caplog):
    fast["counters"] = 12
    c, j = await ready(env); c.start_check(); await finish(c)
    assert "counter | stopped after 12 replies" in caplog.text and "8 of 9" in caplog.text
    await c.disconnect()


async def test_no_cook_since_power_up(env, fast, caplog):
    fast["cook"] = "none"
    c, j = await ready(env); c.start_check(); await finish(c)
    assert "cook times | result=CS_ERROR_NOT_FOUND" in caplog.text
    await c.disconnect()


async def test_refused_while_running_or_blind(env, fast):
    c, j = await ready(env); await c.start_cook(46.1); await asyncio.sleep(0.1)
    with pytest.raises(Exception, match="running"):
        c.start_check()
    await c.stop_cook(); c._last_point = None
    with pytest.raises(Exception, match="No live"):
        c.start_check()
    await c.disconnect()


@pytest.mark.parametrize("cmd", ["start", "stop"])
async def test_command_takes_over(env, fast, cmd):
    fast["pace"] = 0.05
    c, j = await ready(env); c.start_check(); await asyncio.sleep(0.25)
    assert c.check_running
    await (c.start_cook(46.1) if cmd == "start" else c.stop_cook())
    assert not c.check_running and j.commands[-1][1] is True
    assert j.step == (pb.PRE_HEAT if cmd == "start" else pb.UNKNOWN)
    await asyncio.sleep(0.1); assert c.has_live_data
    await c.disconnect()


async def test_joule_started_elsewhere_ends_check(env, fast, caplog):
    fast["silent"] = {"listRecentEventsRequest"}
    c, j = await ready(env); c.start_check(); await asyncio.sleep(0.05)
    j.step = pb.PRE_HEAT; await finish(c)
    assert "the Joule started" in caplog.text
    assert not any("getUsageDataRequest" in n for _, n in fast["sent"])
    await c.disconnect()


async def test_dropout_ends_check_and_reconnects(env, fast, caplog):
    fast["pace"] = 0.05
    c = make(); co, _ = coord(c); co.idle_timeout_seconds = 300
    await co.async_setup(); await asyncio.sleep(0.2)
    await co.async_check_connection(); await asyncio.sleep(0.25)
    await env[0].disconnect(); await asyncio.sleep(0.05)
    assert not c.check_running and not co.available and "the connection was lost" in caplog.text
    si = MagicMock(); si.device = c._ble_device; si.manufacturer_data = {}
    co._async_handle_bluetooth_event(si, None); await asyncio.sleep(0.9)
    assert len(env) == 2 and co.available
    await co.async_unload(); assert not env[1].is_connected


async def test_unload_during_check(env, fast):
    fast["pace"] = 0.05
    c = make(); co, _ = coord(c)
    await co.async_setup(); await asyncio.sleep(0.2); await co.async_check_connection()
    await asyncio.sleep(0.1); await co.async_unload()
    assert not c.check_running and not env[0].is_connected


async def test_no_idle_hangup_during_check(env, fast):
    fast["pace"] = 0.01
    c = make(); co, _ = coord(c); timers = []
    with patch("custom_components.joule.coordinator.async_call_later",
               side_effect=lambda h, s, f: timers.append(f) or (lambda: None)):
        await co.async_setup(); await asyncio.sleep(0.2)
        await co.async_check_connection(); await asyncio.sleep(0.05)
        assert timers and c.check_running; timers[0](None); await asyncio.sleep(0.05)
        assert c.is_connected and not co._was_idle_disconnected
        await finish(c); await asyncio.sleep(0.1)
        assert len(timers) > 1  # the normal idle hang-up is back
    await co.async_unload()


async def test_button(env):
    co = MagicMock(); co.async_check_connection = AsyncMock()
    b = JouleConnectionCheckButton(co, MagicMock(data={"address": "a"}))
    await b.async_press(); co.async_check_connection.assert_awaited_once()
