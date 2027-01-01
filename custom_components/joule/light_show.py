"""The Joule's own light: what it can show, and how to show and cancel it.

The Joule has two commands for a light. displayLedRequest can't be ended early.
buttonPressRequest shows the same light, but a short press of the top button or
cancelButtonPressRequest ends it. So this uses the second one.
"""

from __future__ import annotations

import random
from typing import TYPE_CHECKING, Any

from joule_ble import JouleConnectionError
from joule_ble.client import joule_pb2 as pb

from .ask import Questions

if TYPE_CHECKING:
    from .patched_client import PatchedJouleClient

COLORS = {
    "purple": pb.LED_COLOR_PURPLE,
    "blue": pb.LED_COLOR_BLUE,
    "white": pb.LED_COLOR_WHITE,
    "green": pb.LED_COLOR_GREEN,
    "yellow": pb.LED_COLOR_YELLOW,
    "orange": pb.LED_COLOR_ORANGE,
    "red": pb.LED_COLOR_RED,
    "off": pb.LED_COLOR_BLACK,
}
PATTERNS = {
    "solid": pb.LED_PATTERN_SOLID,
    "blink": pb.LED_PATTERN_BLINK,
    "double_blink": pb.LED_PATTERN_DOUBLE_BLINK,
    "breathe": pb.LED_PATTERN_BREATHE,
    "double_pulse": pb.LED_PATTERN_DOUBLE_PULSE,
}

# The Joule shows its own light again after the requested time. This is not a
# safety limit: it is the longest time that fits in the message (about 49 days).
MAX_SECONDS = (2**32 - 1) // 1000
DEFAULT_SECONDS = 10

# The light that helps you find the Joule.
IDENTIFY = (pb.LED_COLOR_WHITE, pb.LED_PATTERN_DOUBLE_BLINK, 7500)


class CancelLight(Questions):
    """End the light that this integration shows. Fine if there is none."""

    while_running = True

    async def _cancel(self) -> None:
        msg = pb.StreamMessage()
        msg.cancelButtonPressRequest.SetInParent()
        replies, problem = await self._ask(msg, "cancelButtonPressReply")
        if problem:
            raise JouleConnectionError(problem)
        # INVALID_STATE means that there was nothing to cancel.
        if (code := replies[-1].result) not in (pb.CS_SUCCESS, pb.CS_ERROR_INVALID_STATE):
            raise JouleConnectionError(f"The Joule did not cancel the light (code {code})")

    async def _run(self) -> None:
        await self._cancel()


class ShowLight(CancelLight):
    """Show a light. It replaces a light that this integration already shows."""

    def __init__(
        self, client: PatchedJouleClient, color: int, pattern: int, milliseconds: int
    ) -> None:
        """Initialize the light."""
        super().__init__(client)
        self._light = (color, pattern, milliseconds)
        self._light_handle: int | None = None
        self._refusal: int | None = None
        self._light_unsupported = False

    def handle_message(self, msg: Any) -> None:
        """Notice a refusal. The Joule says nothing when it accepts the light."""
        if self._light_handle is not None and msg.handle == self._light_handle:
            if msg.HasField("unhandledMessageReply"):
                self._light_unsupported = True
            elif msg.HasField("buttonPressReply"):
                self._refusal = msg.buttonPressReply.result
            return
        super().handle_message(msg)

    async def _try(self) -> int:
        """Ask for the light. Return CS_SUCCESS only if the Joule shows a light."""
        msg = pb.StreamMessage()
        light = msg.buttonPressRequest
        light.ledColor, light.ledPattern, light.durationMilliseconds = self._light
        msg.handle = self._light_handle = random.randint(1, 2**31 - 1)
        self._refusal = None
        try:
            await self._client._send_message(msg, expected_reply=None)
        except Exception as err:
            raise JouleConnectionError(
                f"request failed: {type(err).__name__}"
            ) from err
        # Silence could also be a lost message. So ask for a second light: the
        # Joule is busy if the first one shows. Otherwise this is a 1 ms blink.
        probe = pb.StreamMessage()
        probe.displayLedRequest.ledColor = pb.LED_COLOR_BLACK
        probe.displayLedRequest.ledPattern = pb.LED_PATTERN_SOLID
        probe.displayLedRequest.durationMilliseconds = 1
        try:
            replies, problem = await self._ask(probe, "displayLedReply")
        finally:
            handle, self._light_handle = self._light_handle, None
        if problem:
            raise JouleConnectionError(problem)
        end = pb.StreamMessage()
        end.handle = handle
        end.end = True
        await self._client._send_message(end, expected_reply=None)
        if self._light_unsupported:
            raise JouleConnectionError("This Joule does not support it")
        if self._refusal is not None:
            return self._refusal
        if replies[-1].result != pb.CS_ERROR_BUSY:
            raise JouleConnectionError("The Joule did not show the light")
        return pb.CS_SUCCESS

    async def _run(self) -> None:
        result = await self._try()
        if result == pb.CS_ERROR_BUSY:
            await self._cancel()
            result = await self._try()
        if result == pb.CS_ERROR_BUSY:
            raise JouleConnectionError("The Joule shows a light that we cannot cancel")
        if result != pb.CS_SUCCESS:
            raise JouleConnectionError(f"The Joule refused the light (code {result})")
