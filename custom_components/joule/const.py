"""Constants for the ChefSteps / Breville Joule integration."""

from __future__ import annotations

from homeassistant.const import Platform

DOMAIN = "joule"

DEFAULT_NAME = "Joule"

# Platforms
PLATFORMS: list[Platform] = [
    Platform.CLIMATE,
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SWITCH,
    Platform.TEXT,
]

# Configuration and options
CONF_AUTO_START_TIMER = "auto_start_timer"
CONF_TARGET_COOK_TIME = "target_cook_time"
CONF_IDLE_TIMEOUT = "idle_timeout"
CONF_AFTER_TIMER = "after_timer"
CONF_HOLDING_TEMP = "holding_temperature"
CONF_HOLD_SENT = "hold_sent"  # the cook that runs now got it
CONF_AUTH_SECRET = "auth_secret"
CONF_AUTH_TOKEN = "auth_token"
CONF_MODEL = "model"

# Defaults
DEFAULT_AUTO_START_TIMER = False
DEFAULT_IDLE_TIMEOUT = 300  # 5 minutes idle before BLE disconnect
DEFAULT_COOK_TIME_MINUTES = 60
DEFAULT_TARGET_TEMP_C = 56.0
DEFAULT_HOLDING_TEMP_C = 60.0
MIN_TEMP_C = 20.0
MAX_TEMP_C = 98.0
# Use this until the Joule has told its own highest temperature
MAX_TEMP_NOT_TOLD_C = 90.0
# For hardware that can't measure the air pressure: water can boil above this
MAX_TEMP_NO_PRESSURE_SENSOR_C = 92.0
NO_PRESSURE_SENSOR = "JC"  # how those hardware versions start
CONF_LIMIT_HIGH_TEMP = "limit_high_temperatures"

# What the original Joule does when its timer ends
KEEP_COOKING = "keep_cooking"
HOLD = "hold"

# The Joule shows its own light again after this time. The longest time is not a
# safety limit: it is what fits in the message (about 49 days).
DEFAULT_LIGHT_SECONDS = 10
MAX_LIGHT_SECONDS = (2**32 - 1) // 1000

# Bluetooth GATT Service UUIDs
UUID_CHEFSTEP_STREAM_SERVICE = "700b4321-9836-4383-a2b2-31a9098d1473"
UUID_BREVILLE_SERVICE = "c6f2d9e3-49e7-4125-9014-bfc6d669ff00"

# Where to read and report what works on a Joule Turbo
TURBO_URL = "https://github.com/simonbp/ha-joule/blob/patched/README.md#joule-turbo-testers-wanted"

# Custom Events
EVENT_WATER_AT_TEMPERATURE = f"{DOMAIN}_water_at_temperature"
EVENT_COOK_COMPLETED = f"{DOMAIN}_cook_completed"
EVENT_LOW_WATER = f"{DOMAIN}_low_water"

# Services
SERVICE_START_COOK = "start_cook"
SERVICE_STOP_COOK = "stop_cook"
SERVICE_DROP_FOOD = "drop_food"
SERVICE_CLEAR_ERROR = "clear_error"
SERVICE_IDENTIFY = "identify"
SERVICE_PAIR = "pair"
SERVICE_FORGET_WIFI = "forget_wifi"
SERVICE_DISPLAY_LIGHT = "display_light"
SERVICE_CANCEL_LIGHT = "cancel_light"

ATTR_TARGET_TEMP = "target_temperature"
ATTR_CONFIRM = "confirm"
ATTR_COLOR = "color"
ATTR_PATTERN = "pattern"
ATTR_DURATION = "duration"
ATTR_COOK_TIME = "cook_time"
ATTR_DELAYED_START = "delayed_start"
ATTR_HOLDING_TEMP = "holding_temperature"

# Device Trigger Types
TRIGGER_TYPE_WATER_AT_TEMPERATURE = "water_at_temperature"
TRIGGER_TYPE_COOK_COMPLETED = "cook_completed"
TRIGGER_TYPE_LOW_WATER = "low_water_detected"
