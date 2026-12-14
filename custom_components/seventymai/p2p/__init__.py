"""Direct connection to a 70mai dashcam over its 4G module: live video and settings.

Nothing here depends on Home Assistant. :class:`DashcamConnection` blocks and is
used from threads; :class:`LiveFeed` brings its video to an event loop.
"""

from .dashcam import DashcamConnection, Frame, settings_once
from .feed import LiveFeed, LiveStopped
from .iotc import DashcamError

__all__ = ["DashcamConnection", "DashcamError", "Frame", "LiveFeed", "LiveStopped", "settings_once"]
