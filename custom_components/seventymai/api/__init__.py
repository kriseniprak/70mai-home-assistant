"""Standalone client of the 70mai cloud (no Home Assistant dependency)."""

from .client import MaiClient, new_install_uuid
from .const import Region
from .exceptions import (
    MaiApiError,
    MaiAuthError,
    MaiConnectionError,
    MaiError,
    MaiLiveError,
    MaiTokenInvalidError,
)
from .websocket import MaiWebSocket

__all__ = [
    "MaiApiError",
    "MaiAuthError",
    "MaiClient",
    "MaiConnectionError",
    "MaiError",
    "MaiLiveError",
    "MaiTokenInvalidError",
    "MaiWebSocket",
    "Region",
    "new_install_uuid",
]
