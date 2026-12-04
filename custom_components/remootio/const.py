"""Constants for the Remootio integration."""
from __future__ import annotations

from typing import Any

DOMAIN = "remootio"

CONF_API_SECRET_KEY = "api_secret_key"
CONF_API_AUTH_KEY = "api_auth_key"
CONF_TRAVEL_TIME = "travel_time"
CONF_PARTY_DURATION = "party_duration"

DEFAULT_NAME = "Remootio Garage Door"
DEFAULT_PORT = 8080

# Seconds the cover shows opening or closing. The device only reports
# open, closed, or no sensor, so this is local inference.
DEFAULT_TRAVEL_TIME = 25
MIN_TRAVEL_TIME = 5
MAX_TRAVEL_TIME = 180

# Minutes an OPEN duration holds the output. 1440 is the longest hold
# other Remootio clients send.
DEFAULT_PARTY_DURATION = 1440
MIN_PARTY_DURATION = 1
MAX_PARTY_DURATION = 1440

MANUFACTURER = "Remootio"
MODEL = "Garage Door Controller"

SIGNAL_REMOOTIO_STATE_CHANGED = "remootio_state_changed"


def bounded_int(value: Any, default: int, low: int, high: int) -> int:
    """Return value clamped to low..high, or default when it is not an int."""
    if isinstance(value, bool):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return min(max(number, low), high)
