"""A temporary check that reads what the original Joule remembers.

It reads the last stop reason, the cook times, the saved Wi-Fi networks and
the usage counters once, and writes them to the Home Assistant log. It sends
only requests to read: nothing here starts, stops, heats, restarts, pairs,
erases or changes settings. It runs only while the Joule is off, takes less
than a minute, and gives way to a start or stop. Normal readings continue.

The Joule has few streams, and closes all of them when it runs out. So each
question gets its own stream, which is closed before the next question.
"""

from __future__ import annotations

import asyncio
import logging
import random
from typing import TYPE_CHECKING, Any

from joule_ble.client import joule_pb2

if TYPE_CHECKING:
    from .patched_client import PatchedJouleClient

_LOGGER = logging.getLogger(__name__)

ASK_TIMEOUT = 8.0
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


class ConnectionCheck:
    """One run of the check."""

    def __init__(self, client: PatchedJouleClient) -> None:
        """Initialize the check."""
        self._client = client
        self._task: asyncio.Task[None] | None = None
        self._link: Any = None
        self._handle: int | None = None
        self._reply_field = ""
        self._label = ""
        self._done = asyncio.Event()
        self._replies = 0
        self._lost = False
        self._clock: int | None = None

    @property
    def running(self) -> bool:
        """Return True while the check runs."""
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        """Start the check in the background."""
        self._link = self._client._client
        self._task = asyncio.create_task(self._run())

    async def stop(self, reason: str) -> None:
        """Stop the check."""
        task = self._task
        if task is None or task.done() or task is asyncio.current_task():
            return
        _LOGGER.warning("Joule check: stopping (%s)", reason)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    def note_drop(self) -> None:
        """Record a lost connection; the check ends."""
        self._lost = True
        self._done.set()

    def handle_message(self, msg: Any) -> None:
        """Record the reply to the open question."""
        if msg.HasField("circulatorDataPoint"):
            self._clock = msg.circulatorDataPoint.timestamp
        if self._handle is None or msg.handle != self._handle:
            return
        if msg.HasField("unhandledMessageReply"):
            self._log("not supported by this Joule")
        elif msg.HasField(self._reply_field):
            reply = getattr(msg, self._reply_field)
            self._log(describe(reply))
            if (
                self._reply_field == "getUsageDataReply"
                and reply.result == joule_pb2.CS_ERROR_IO_IN_PROGRESS
            ):
                self._replies += 1
                return  # more counters follow
        else:
            return
        self._replies += 1
        self._done.set()

    def _log(self, text: str) -> None:
        _LOGGER.info("Joule check | %s | %s", self._label, text)

    def _may_go_on(self) -> str | None:
        """Return why the check must end, or None."""
        client = self._client
        if self._lost or client._client is not self._link or not client.is_connected:
            return "the connection was lost"
        if client.state.is_cooking:
            return "the Joule started"
        return None

    async def _ask(
        self, label: str, request: Any, reply_field: str, timeout: float
    ) -> bool:
        """Ask one question and wait for its answer."""
        self._label, self._reply_field = label, reply_field
        self._done.clear()
        self._replies = 0
        self._handle = random.randint(1, 2**31 - 1)
        request.handle = self._handle
        answered = True
        try:
            await self._client._send_message(request, expected_reply=None)
            async with asyncio.timeout(timeout):
                await self._done.wait()
        except TimeoutError:
            answered = False
            self._log(
                f"stopped after {self._replies} replies" if self._replies else "no answer"
            )
        except Exception as err:  # noqa: BLE001
            answered = False
            self._log(f"request failed: {type(err).__name__}")
        handle, self._handle = self._handle, None
        if self._may_go_on() == "the connection was lost":
            return False
        end = joule_pb2.StreamMessage()
        end.handle = handle
        end.end = True
        try:
            await self._client._send_message(end, expected_reply=None)
        except Exception as err:  # noqa: BLE001
            self._log(f"closing the stream failed: {type(err).__name__}")
        return answered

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
            for question in questions:
                if reason := self._may_go_on():
                    break
                answered += await self._ask(*question)
                await asyncio.sleep(PAUSE)
            reason = reason or self._may_go_on() or "complete"
        except asyncio.CancelledError:
            reason = "stopped early"
            raise
        finally:
            self._handle = None
            _LOGGER.warning(
                "Joule check: finished (%s); %d of %d questions answered; Joule clock %s",
                reason,
                answered,
                len(questions),
                self._clock if self._clock is not None else "unknown",
            )
