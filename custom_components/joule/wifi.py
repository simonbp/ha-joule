"""Show or forget the Wi-Fi networks saved in the original Joule.

Nothing is erased unless every slot could be read first. Each erase names its
slot, because the Joule fills in a default when the slot is missing. The slots
are read again after each erase, because they could move. Success is claimed
only when the Joule itself reports that nothing is left.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from joule_ble import JouleConnectionError
from joule_ble.client import joule_pb2 as pb

from .ask import Questions

if TYPE_CHECKING:
    from .patched_client import PatchedJouleClient

_LOGGER = logging.getLogger(__name__)

SLOTS = 5  # the most its Wi-Fi chip can save
PAUSE = 0.5
SETTLE = 3.0
TRIES_PER_NETWORK = 3
SETTLE_TRIES = 5
ONLINE = {pb.WIFI_CONNECTING, pb.WIFI_GOT_IP}


class SavedWifi(Questions):
    """One look at the saved networks, with or without forgetting them."""

    def __init__(
        self,
        client: PatchedJouleClient,
        forget: bool | set[str] = False,
        background: bool = False,
    ) -> None:
        """Initialize. Forget nothing, everything (True), or the named networks."""
        super().__init__(client)
        self._forget = forget
        self.background = background
        self._erased = False

    def _fail(self, text: str) -> JouleConnectionError:
        """Build an error that never leaves open whether something was erased."""
        if self._erased:
            return JouleConnectionError(
                f"{text}. Some networks may already be erased. Run this again to check."
            )
        return JouleConnectionError(f"{text}. Nothing was erased.")

    def _check(self) -> None:
        if reason := self._why_stop():
            raise self._fail(f"Stopped because {reason}")

    async def _read(self) -> list[Any]:
        """Read every slot, or fail: a missing answer is not an empty slot."""
        slots = []
        for slot in range(SLOTS):
            self._check()
            msg = pb.StreamMessage()
            msg.listWifiProfileRequest.index = slot
            replies, problem = await self._ask(msg, "listWifiProfileReply")
            if problem:
                self._check()
            if problem or replies[-1].result not in (
                pb.CS_SUCCESS,
                pb.CS_ERROR_WIFI_NOT_CONN,
            ):
                raise self._fail(f"Can't tell what is saved in Wi-Fi slot {slot + 1}")
            slots.append(replies[-1])
            await asyncio.sleep(PAUSE)
        return slots

    @staticmethod
    def _describe(slots: list[Any]) -> dict[str, Any]:
        online = any(s.connectionStatus in ONLINE for s in slots)
        login = any(s.bearerTokenSet for s in slots)
        names = [s.SSID for s in slots if s.SSID]
        return {
            "saved_networks": names,
            "connected_to_wifi": online,
            "cloud_login_saved": login,
            "local_only": not (names or online or login),
        }

    def _to_forget(self, slots: list[Any]) -> list[int]:
        """Return the slots that still hold a network to forget."""
        return [
            i
            for i, s in enumerate(slots)
            if s.SSID and (self._forget is True or s.SSID in self._forget)
        ]

    async def _forget_them(self, slots: list[Any]) -> list[Any]:
        """Forget one network at a time, last slot first."""
        for _ in range(SLOTS * TRIES_PER_NETWORK):
            saved = self._to_forget(slots)
            if not saved:
                return slots
            self._check()
            msg = pb.StreamMessage()
            msg.forgetWifiProfileRequest.index = saved[-1]
            self._erased = True  # from here on we can't be sure
            replies, problem = await self._ask(msg, "forgetWifiProfileReply")
            if problem or replies[-1].result != pb.CS_SUCCESS:
                _LOGGER.warning(
                    "Forgetting Wi-Fi slot %d: %s",
                    saved[-1] + 1,
                    problem or f"result {replies[-1].result}",
                )
                await asyncio.sleep(SETTLE)
            await asyncio.sleep(PAUSE)
            slots = await self._read()
        if self._to_forget(slots):
            raise self._fail("The Joule did not forget all the Wi-Fi networks")
        return slots

    async def _go_offline(self, slots: list[Any]) -> list[Any]:
        """Leave the Wi-Fi, if the Joule is still on it."""
        for _ in range(SETTLE_TRIES):
            if not self._describe(slots)["connected_to_wifi"]:
                break
            self._check()
            msg = pb.StreamMessage()
            msg.disconnectWifiRequest.SetInParent()
            await self._ask(msg, "disconnectWifiReply")
            await asyncio.sleep(SETTLE)
            slots = await self._read()
        return slots

    async def _run(self) -> dict[str, Any]:
        before = await self._read()
        if not self._forget:
            return self._describe(before)
        chosen = {before[i].SSID for i in self._to_forget(before)}
        kept = {s.SSID for s in before if s.SSID} - chosen
        slots = await self._forget_them(before)
        if kept:
            # Wi-Fi stays in use, so don't disconnect it.
            return self._describe(slots) | {"forgotten": sorted(chosen)}
        slots = await self._go_offline(slots)
        after = self._describe(slots)
        if after["saved_networks"]:
            raise self._fail("The Joule saved a Wi-Fi network again")
        if after["connected_to_wifi"]:
            raise JouleConnectionError(
                "The saved networks are erased, but the Joule is still on Wi-Fi. "
                "Unplug it for 10 seconds, then run this again to check."
            )
        if after["cloud_login_saved"]:
            raise JouleConnectionError(
                "The saved networks are erased and the Joule is off Wi-Fi, "
                "but it still has its cloud login saved."
            )
        _LOGGER.warning("The Joule has no saved Wi-Fi networks now")
        return after | {"forgotten": self._describe(before)["saved_networks"]}
