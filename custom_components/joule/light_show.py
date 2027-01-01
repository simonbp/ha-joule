"""The Joule's own light: which colors and patterns it knows.

The Joule uses most colors itself, for example orange for heating, green for
ready and red for a problem. Only purple and blue have no meaning of their own,
so the others must be allowed in the options first.
"""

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
FREE_COLORS = ("purple", "blue")
PATTERNS = {
    "solid": pb.LED_PATTERN_SOLID,
    "blink": pb.LED_PATTERN_BLINK,
    "double_blink": pb.LED_PATTERN_DOUBLE_BLINK,
    "breathe": pb.LED_PATTERN_BREATHE,
    "double_pulse": pb.LED_PATTERN_DOUBLE_PULSE,
}

# While our light shows, the Joule's own warning light may be hidden.
MAX_SECONDS = 30
DEFAULT_SECONDS = 10

# The light that helps you find the Joule.
IDENTIFY = (pb.LED_COLOR_WHITE, pb.LED_PATTERN_DOUBLE_BLINK, 7500)
