"""Restart the original Joule, as if somebody unplugged it for a moment."""

from __future__ import annotations

import asyncio

from joule_ble import JouleConnectionError
from joule_ble.client import joule_pb2 as pb

from .ask import LOST, Questions

HANG_UP_TIME = 30.0  # after it agrees, the Joule must drop the link by then


class RestartJoule(Questions):
    """Ask the Joule to restart. Only while it is off: a restart ends a cook."""

    async def _run(self) -> None:
        if reason := self._why_stop():
            raise JouleConnectionError(f"Stopped because {reason}")
        msg = pb.StreamMessage()
        msg.deviceRestartRequest.SetInParent()
        replies, problem = await self._ask(msg, "deviceRestartReply")
        if not replies:
            if problem == LOST:
                problem = "The connection was lost. We can't tell if it restarted"
            raise JouleConnectionError(problem)
        if (code := replies[-1].result) != pb.CS_SUCCESS:
            raise JouleConnectionError(f"The Joule refused to restart (code {code})")
        self._client.record.stop()  # this drop is expected, so don't report it
        try:
            async with asyncio.timeout(HANG_UP_TIME):
                while self._why_stop() != LOST:
                    await asyncio.sleep(0.1)
        except TimeoutError:
            raise JouleConnectionError(
                "The Joule agreed to restart, but it did not"
            ) from None
