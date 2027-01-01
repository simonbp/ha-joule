"""A temporary check that reads what the original Joule remembers.

It reads the last stop reason, the cook times, the saved Wi-Fi networks and
the usage counters once, and writes them to the Home Assistant log. It sends
only requests to read: nothing here starts, stops, heats, restarts, pairs,
erases or changes settings. It runs only while the Joule is off, takes less
than a minute, and gives way to a start or stop. Normal readings continue.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from joule_ble.client import joule_pb2

from .ask import ASK_TIMEOUT, Questions

if TYPE_CHECKING:
    from .patched_client import PatchedJouleClient

_LOGGER = logging.getLogger(__name__)

COUNTERS_TIMEOUT = 25.0  # the Joule sends 34 counters, one every 0.25 s
PAUSE = 0.5
WIFI_SLOTS = 5  # how many saved networks to ask about

# Never written to the log.
_PRIVATE = {"serialNumber", "MACADDR", "name", "handle"}


def describe(msg: Any) -> str:
    """List the fields the Joule filled in, without the private ones."""
    parts = []
    for field, value in msg.ListFields():
        if field.name in _PRIVATE or isinstance(value, bytes):
            continue
        if field.message_type is not None:
            text = f"({describe(value)})"
        elif field.enum_type is not None:
            known = field.enum_type.values_by_number.get(value)
            text = known.name if known else str(value)
        elif isinstance(value, str):
            text = repr(value)
        else:
            text = str(value)
        parts.append(f"{field.name}={text}")
    return ", ".join(parts) or "empty"


class ConnectionCheck(Questions):
    """One run of the check."""

    def __init__(self, client: PatchedJouleClient) -> None:
        """Initialize the check."""
        super().__init__(client)
        self._label = ""
        self._clock: int | None = None

    def handle_message(self, msg: Any) -> None:
        """Note the Joule's clock, then keep replies."""
        if msg.HasField("circulatorDataPoint"):
            self._clock = msg.circulatorDataPoint.timestamp
        super().handle_message(msg)

    def _more_follows(self, reply: Any) -> bool:
        """Log each reply as it comes. The counters come one by one."""
        self._log(describe(reply))
        return (
            self._reply_field == "getUsageDataReply"
            and reply.result == joule_pb2.CS_ERROR_IO_IN_PROGRESS
        )

    def _log(self, text: str) -> None:
        _LOGGER.info("Joule check | %s | %s", self._label, text)

    def _questions(self) -> list[tuple[str, Any, str, float]]:
        """Return label, request, reply field and time limit."""

        def request(name: str) -> Any:
            msg = joule_pb2.StreamMessage()
            getattr(msg, name).SetInParent()
            return msg

        questions = [
            ("versions", request("identifyCirculatorRequest"), "identifyCirculatorReply", ASK_TIMEOUT),
            ("last stop", request("listRecentEventsRequest"), "listRecentEventsReply", ASK_TIMEOUT),
            ("cook times", request("getCookEventsRequest"), "getCookEventsReply", ASK_TIMEOUT),
        ]
        for slot in range(WIFI_SLOTS):
            msg = request("listWifiProfileRequest")
            msg.listWifiProfileRequest.index = slot
            questions.append(
                (f"saved Wi-Fi {slot}", msg, "listWifiProfileReply", ASK_TIMEOUT)
            )
        questions.append(
            ("counter", request("getUsageDataRequest"), "getUsageDataReply", COUNTERS_TIMEOUT)
        )
        return questions

    async def _run(self) -> None:
        """Ask every question once."""
        questions = self._questions()
        answered = 0
        reason: str | None = None
        _LOGGER.warning("Joule check: started; it only reads")
        try:
            for self._label, request, field, timeout in questions:
                if reason := self._why_stop():
                    break
                replies, problem = await self._ask(request, field, timeout)
                if problem and replies:
                    self._log(f"stopped after {len(replies)} replies")
                elif problem:
                    self._log(problem)
                answered += problem is None
                await asyncio.sleep(PAUSE)
            reason = reason or self._why_stop() or "complete"
        except asyncio.CancelledError:
            reason = "stopped early"
            raise
        finally:
            _LOGGER.warning(
                "Joule check: finished (%s); %d of %d questions answered; Joule clock %s",
                reason,
                answered,
                len(questions),
                self._clock if self._clock is not None else "unknown",
            )
