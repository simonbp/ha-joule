"""Ask the original Joule questions, one at a time.

The Joule has few streams, and closes all of them when it runs out. So each
question gets its own stream, which is closed before the next question.
Questions give way to a start or stop. Most run only while the Joule is off.
Normal readings continue.
"""

from __future__ import annotations

import asyncio
import logging
import random
from typing import TYPE_CHECKING, Any

from joule_ble import JouleConnectionError
from joule_ble.client import joule_pb2

if TYPE_CHECKING:
    from .patched_client import PatchedJouleClient

_LOGGER = logging.getLogger(__name__)

ASK_TIMEOUT = 8.0
LOST = "the connection was lost"
NOT_SUPPORTED = "not supported by this Joule"


class JouleInterrupted(JouleConnectionError):
    """Questions were stopped because something else came first."""


class Questions:
    """A series of questions. Subclasses implement _run."""

    while_running = False  # may be asked while the Joule heats
    background = False  # nobody waits for it, so it gives way to anything

    def __init__(self, client: PatchedJouleClient) -> None:
        """Initialize the series."""
        self._client = client
        self.task: asyncio.Task[Any] | None = None
        self._link: Any = None
        self._handle: int | None = None
        self._reply_field = ""
        self._replies: list[Any] = []
        self._unsupported = False
        self._done = asyncio.Event()
        self._lost = False

    @property
    def running(self) -> bool:
        """Return True while questions are being asked."""
        return self.task is not None and not self.task.done()

    def start(self) -> None:
        """Start in the background."""
        self._link = self._client._client
        self.task = asyncio.create_task(self._run())

    async def stop(self, reason: str) -> None:
        """Stop, and wait until it has stopped."""
        task = self.task
        if task is None or task.done() or task is asyncio.current_task():
            return
        level = logging.DEBUG if self.background else logging.WARNING
        _LOGGER.log(level, "Joule questions: stopping (%s)", reason)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    def note_drop(self) -> None:
        """Record a lost connection; the series ends."""
        self._lost = True
        self._done.set()

    def handle_message(self, msg: Any) -> None:
        """Keep the reply to the open question."""
        if self._handle is None or msg.handle != self._handle:
            return
        if msg.HasField("unhandledMessageReply"):
            self._unsupported = True
        elif msg.HasField(self._reply_field):
            reply = getattr(msg, self._reply_field)
            self._replies.append(reply)
            if self._more_follows(reply):
                return
        else:
            return
        self._done.set()

    def _more_follows(self, reply: Any) -> bool:
        """Return True if the Joule sends more replies to this question."""
        return False

    def _why_stop(self) -> str | None:
        """Return why the series must end, or None."""
        client = self._client
        if self._lost or client._client is not self._link or not client.is_connected:
            return LOST
        if client.state.is_cooking and not self.while_running:
            return "the Joule started"
        return None

    async def _ask(
        self, request: Any, reply_field: str, timeout: float | None = None
    ) -> tuple[list[Any], str | None]:
        """Ask one question. Return the replies, and what went wrong if anything."""
        self._reply_field = reply_field
        self._replies = []
        self._unsupported = False
        self._done.clear()
        handle = self._handle = random.randint(1, 2**31 - 1)
        request.handle = handle
        problem: str | None = None
        try:
            await self._client._send_message(request, expected_reply=None)
            async with asyncio.timeout(timeout or ASK_TIMEOUT):
                await self._done.wait()
            if self._unsupported:
                problem = NOT_SUPPORTED
        except TimeoutError:
            problem = "no answer"
        except Exception as err:  # noqa: BLE001
            problem = f"request failed: {type(err).__name__}"
        finally:
            self._handle = None
        replies = self._replies
        if self._why_stop() == LOST:
            return replies, LOST
        end = joule_pb2.StreamMessage()
        end.handle = handle
        end.end = True
        try:
            await self._client._send_message(end, expected_reply=None)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Closing a stream failed: %s", type(err).__name__)
        return replies, problem

    async def _run(self) -> Any:
        raise NotImplementedError


class OneQuestion(Questions):
    """A single question. The result is the replies, or an error."""

    def __init__(
        self,
        client: PatchedJouleClient,
        request: Any,
        reply_field: str,
        *,
        timeout: float | None = None,
        while_running: bool = False,
        background: bool = False,
    ) -> None:
        """Initialize the question."""
        super().__init__(client)
        self._request = request
        self._field = reply_field
        self._timeout = timeout
        self.while_running = while_running
        self.background = background

    def _more_follows(self, reply: Any) -> bool:
        """The counters come one by one; the last one says so."""
        return (
            self._reply_field == "getUsageDataReply"
            and reply.result == joule_pb2.CS_ERROR_IO_IN_PROGRESS
        )

    async def _run(self) -> list[Any]:
        """Ask it."""
        replies, problem = await self._ask(self._request, self._field, self._timeout)
        if problem:
            raise JouleConnectionError(problem)
        return replies
