"""The Joule's own light: which colors and patterns it knows."""

from __future__ import annotations

from joule_ble.client import joule_pb2 as pb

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
