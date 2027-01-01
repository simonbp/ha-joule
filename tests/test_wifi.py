"""Forgetting saved Wi-Fi, on a fake Joule that can misbehave."""
import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import HomeAssistantError
from joule_ble import JouleConnectionError
from joule_ble.client import joule_pb2 as pb
import custom_components.joule.ask as ask
import custom_components.joule.services as sv
import custom_components.joule.wifi as wf
from tests.test_local_patch import FakeJoule, coord, env, make, ready  # noqa: F401

WIFI = {"listWifiProfileRequest", "forgetWifiProfileRequest", "disconnectWifiRequest"}


@pytest.fixture(autouse=True)
def joule(monkeypatch, caplog):
    for k, v in dict(PAUSE=0.005, SETTLE=0.01).items():
        monkeypatch.setattr(wf, k, v)
    monkeypatch.setattr(ask, "ASK_TIMEOUT", 0.1)
    caplog.set_level(logging.INFO)
    m = {"saved": ["OldNet", "HomeNet"], "on": "HomeNet", "token": True, "shift": False, "busy": 0,
         "stubborn": False, "silent": set(), "silent_after_erase": False, "sticky": False, "keep_token": False,
         "bad_slot": None, "slow": 0.0, "sent": [], "open": set(), "most": 0, "links": None, "drop_on_erase": False}
    old = FakeJoule.write_gatt_char

    async def write(self, ch, payload, response=True):
        q = pb.StreamMessage(); q.ParseFromString(bytes(payload))
        if q.end:
            m["open"].discard(q.handle); return
        name = next((n for n in WIFI if q.HasField(n)), None)
        if name is None:
            return await old(self, ch, payload, response)
        m["open"].add(q.handle); m["most"] = max(m["most"], len(m["open"]))
        index = getattr(getattr(q, name), "index", None)
        m["sent"].append((name, index, getattr(q, name).HasField("index") if index is not None else None))
        if m["slow"]:
            await asyncio.sleep(m["slow"])
        erased = any(n == "forgetWifiProfileRequest" for n, *_ in m["sent"][:-1])
        if name in m["silent"] or (m["silent_after_erase"] and erased):
            return
        r = pb.StreamMessage(); r.handle = q.handle
        if name == "listWifiProfileRequest":
            p = r.listWifiProfileReply
            names = m["saved"] + [""] * 5
            p.SSID = names[index]
            here = bool(p.SSID and p.SSID == m["on"]) or (index == 0 and m["on"] and m["on"] not in m["saved"])
            p.result = pb.CS_ERROR_TIMEOUT if index == m["bad_slot"] else pb.CS_SUCCESS if here else pb.CS_ERROR_WIFI_NOT_CONN
            p.connectionStatus = pb.WIFI_GOT_IP if here else pb.WIFI_IDLE
            p.bearerTokenSet = m["token"] if here or not any(m["saved"]) else False
        elif name == "forgetWifiProfileRequest":
            if m["drop_on_erase"]:
                return await self.disconnect()
            if m["busy"]:
                m["busy"] -= 1; r.forgetWifiProfileReply.result = pb.CS_ERROR_WIFI_IN_PROGRESS
            else:
                r.forgetWifiProfileReply.result = pb.CS_SUCCESS
                if not m["stubborn"]:
                    if m["shift"]:
                        m["saved"].pop(index)
                    else:
                        m["saved"][index] = ""
                    if not any(m["saved"]):
                        m["token"] = m["keep_token"]
        else:
            r.disconnectWifiReply.result = pb.CS_SUCCESS
            if not m["sticky"]:
                m["on"] = None
        self.push(r)

    monkeypatch.setattr(FakeJoule, "write_gatt_char", write)
    return m


def erased(m):
    return [i for n, i, _ in m["sent"] if n == "forgetWifiProfileRequest"]


async def test_look_only_erases_nothing(env, joule):
    c, j = await ready(env); got = await c.saved_wifi()
    assert got == {"saved_networks": ["OldNet", "HomeNet"], "connected_to_wifi": True,
                   "cloud_login_saved": True, "local_only": False}
    assert {n for n, *_ in joule["sent"]} == {"listWifiProfileRequest"} and joule["saved"] == ["OldNet", "HomeNet"]
    await c.disconnect()


@pytest.mark.parametrize("shift", [False, True])
async def test_forgets_all_and_goes_offline(env, joule, shift):
    joule["shift"] = shift
    c, j = await ready(env); got = await c.saved_wifi(True)
    assert got["local_only"] and got["saved_networks"] == [] and got["forgotten"] == ["OldNet", "HomeNet"]
    assert erased(joule) == [1, 0] and not any(joule["saved"]) and joule["on"] is None
    # the slot is always named, slot 0 included
    assert all(named for n, _, named in joule["sent"] if n != "disconnectWifiRequest")
    assert joule["most"] == 1 and not joule["open"]
    assert c.has_live_data and len(env) == 1 and j.feed_starts == 1 and not j.commands
    assert (await c.saved_wifi())["local_only"]
    await c.disconnect()


async def test_nothing_saved_is_fine(env, joule):
    joule.update(saved=[], on=None, token=False)
    c, j = await ready(env); got = await c.saved_wifi(True)
    assert got["local_only"] and got["forgotten"] == [] and not erased(joule)
    await c.disconnect()


async def test_busy_is_retried(env, joule):
    joule["busy"] = 2
    c, j = await ready(env); assert (await c.saved_wifi(True))["local_only"]
    await c.disconnect()


@pytest.mark.parametrize("fault", [dict(silent={"listWifiProfileRequest"}), dict(bad_slot=4)])
async def test_erases_nothing_if_it_cannot_read_all(env, joule, fault):
    joule.update(fault)
    c, j = await ready(env)
    with pytest.raises(JouleConnectionError, match="Can't tell.*Nothing was erased"):
        await c.saved_wifi(True)
    assert not erased(joule) and not c.check_running and not joule["open"]
    await c.disconnect()


@pytest.mark.parametrize("fault,text", [
    (dict(stubborn=True), "did not forget all.*may already be erased"),
    (dict(silent={"forgetWifiProfileRequest"}), "did not forget all.*may already be erased"),
    (dict(silent_after_erase=True), "Can't tell.*may already be erased"),
    (dict(sticky=True), "still on Wi-Fi"),
    (dict(keep_token=True), "still has its cloud login"),
    (dict(drop_on_erase=True), "connection was lost.*may already be erased"),
])
async def test_never_claims_success(env, joule, fault, text):
    joule.update(fault)
    c, j = await ready(env)
    with pytest.raises(JouleConnectionError, match=text):
        await asyncio.wait_for(c.saved_wifi(True), 8)
    assert not c.check_running
    await c.disconnect()


async def test_refused_while_running_blind_or_busy(env, joule):
    c, j = await ready(env); await c.start_cook(46.1); await asyncio.sleep(0.1)
    with pytest.raises(JouleConnectionError, match="running"):
        await c.saved_wifi(True)
    await c.stop_cook(); c._last_point = None
    with pytest.raises(JouleConnectionError, match="No live"):
        await c.saved_wifi(True)
    await asyncio.sleep(0.1); joule["slow"] = 0.05
    t = asyncio.create_task(c.saved_wifi(True)); await asyncio.sleep(0.05)
    with pytest.raises(JouleConnectionError, match="still running"):
        await c.saved_wifi(True)
    with pytest.raises(JouleConnectionError, match="still running"):
        c.start_check()
    await c.disconnect()
    with pytest.raises(JouleConnectionError):
        await t


@pytest.mark.parametrize("cmd", ["start", "stop"])
async def test_command_takes_over(env, joule, cmd):
    joule["slow"] = 0.03
    c, j = await ready(env); t = asyncio.create_task(c.saved_wifi(True)); await asyncio.sleep(0.15)
    await (c.start_cook(46.1) if cmd == "start" else c.stop_cook())
    with pytest.raises(JouleConnectionError, match="Stopped early"):
        await t
    assert j.commands[-1][1] is True and not c.check_running
    await c.disconnect()


async def test_started_at_the_joule_ends_it(env, joule):
    joule["slow"] = 0.03
    c, j = await ready(env); t = asyncio.create_task(c.saved_wifi(True)); await asyncio.sleep(0.05)
    j.step = pb.PRE_HEAT
    with pytest.raises(JouleConnectionError, match="the Joule started"):
        await t
    await c.disconnect()


async def test_action_erases_only_when_told(env, joule):
    c = make(); co, entry = coord(c); await co.async_setup(); await asyncio.sleep(0.2)
    hass = MagicMock(); hass.data = {"joule": {"x": co}}; reg = {}
    hass.services.async_register = lambda d, n, h, **k: reg.__setitem__(n, (h, k))
    await sv.async_setup_services(hass); handler = reg["forget_wifi"][0]
    assert reg["forget_wifi"][1]["supports_response"] is sv.SupportsResponse.ONLY
    for data in ({}, {"confirm": False}, {"confirm": "yes"}):
        assert not (await handler(MagicMock(data=data)))["local_only"]
    assert not erased(joule)
    assert (await handler(MagicMock(data={"confirm": True})))["local_only"]
    joule.update(saved=["X"], stubborn=True)
    with pytest.raises(HomeAssistantError, match="Joule Wi-Fi: .*did not forget"):
        await handler(MagicMock(data={"confirm": True}))
    await co.async_unload()
