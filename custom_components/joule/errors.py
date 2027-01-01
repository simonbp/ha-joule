"""Turn errors from the Joule into errors that Home Assistant understands.

Only then does Home Assistant show the text, and can a script continue.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from bleak.exc import BleakError
from homeassistant.exceptions import HomeAssistantError
from joule_ble import JouleError, JouleTimeoutError


@contextmanager
def joule_errors(what: str) -> Iterator[None]:
    """Name what failed. Without an answer, nobody knows if it worked."""
    try:
        yield
    except (JouleTimeoutError, TimeoutError) as err:
        raise HomeAssistantError(
            f"{what}: the Joule did not answer. Check the Joule"
        ) from err
    except (JouleError, BleakError) as err:
        raise HomeAssistantError(f"{what}: {err}") from err
