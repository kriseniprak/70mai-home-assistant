"""Camera entity: remote live view and latest picture."""

from __future__ import annotations

import logging
import os
import sys

from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import MaiLiveError
from .coordinator import SeventyMaiCoordinator
from .entity import SeventyMaiEntity
from .live import STATE_STREAMING

_LOGGER = logging.getLogger(__name__)

# Callers that ask for the stream source only to choose a WebRTC provider.
_PROVIDER_PROBES = frozenset({"async_get_supported_provider", "async_get_supported_legacy_provider"})


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator: SeventyMaiCoordinator = entry.runtime_data
    async_add_entities(DashcamCamera(coordinator, device_id) for device_id in coordinator.data)


class DashcamCamera(SeventyMaiEntity, Camera):
    """Live view on demand; the latest picture as still image."""

    _attr_translation_key = "dashcam"
    _attr_name = None
    _attr_supported_features = CameraEntityFeature.STREAM

    def __init__(self, coordinator: SeventyMaiCoordinator, device_id: str) -> None:
        SeventyMaiEntity.__init__(self, coordinator, device_id, "camera")
        Camera.__init__(self)
        self._last_image: bytes | None = None
        self._last_source: str | None = None

    @property
    def is_streaming(self) -> bool:
        return self.state_data.live_state == STATE_STREAMING

    @property
    def is_on(self) -> bool:
        status = self.state_data.status
        return bool(status and status.is_reachable)

    async def stream_source(self) -> str | None:
        """Start the live session on demand (wakes the dashcam up)."""
        live = self.coordinator.live
        if live is None:
            return None
        if url := live.stream_url(self.device_id):
            return url
        if _asked_by_provider_probe():
            # Home Assistant only wants the URL scheme to pick a WebRTC provider
            # (at startup, when go2rtc registers): starting a live session here
            # would wake the dashcam and use the daily quota for nothing.
            return live.idle_stream_url
        try:
            return await live.async_start(self.device_id)
        except MaiLiveError as err:
            _LOGGER.warning("Live view of %s unavailable: %s", self.state_data.name, err)
            return None

    @callback
    def _handle_coordinator_update(self) -> None:
        live = self.coordinator.live
        if self.stream is not None and (live is None or live.stream_url(self.device_id) != self.stream.source):
            self.hass.async_create_task(self._async_drop_stream())
        super()._handle_coordinator_update()

    async def async_will_remove_from_hass(self) -> None:
        await self._async_drop_stream()
        await super().async_will_remove_from_hass()

    async def _async_drop_stream(self) -> None:
        """Stop Home Assistant's own stream (HLS) of a live session that has ended.

        Every session has its own URL, so the next one needs a new stream. Home
        Assistant would never stop this one: it counts the idle time from the
        first segment, and HLS gets none from raw H.264.
        """
        stream, self.stream = self.stream, None
        if stream is not None:
            await stream.stop()

    def _image_source(self) -> str | None:
        state = self.state_data
        candidates: list[str | None] = []
        files = state.last_alarm_files
        candidates.extend(p for p in files.values() if p.lower().endswith((".jpg", ".jpeg", ".png")))
        if state.position:
            candidates.append(state.position.park_picture_url)
        if state.last_alarm:
            candidates.extend([state.last_alarm.picture_url, state.last_alarm.cover_url])
        return next((c for c in candidates if c), None)

    async def async_camera_image(self, width: int | None = None, height: int | None = None) -> bytes | None:
        source = self._image_source()
        if source is None:
            return self._last_image
        if source == self._last_source and self._last_image:
            return self._last_image
        if source.startswith("http"):
            try:
                async with async_get_clientsession(self.hass).get(source) as resp:
                    if resp.status != 200:
                        return self._last_image
                    data = await resp.read()
            except Exception:
                return self._last_image
        else:
            data = await self.hass.async_add_executor_job(_read, source)
        if data:
            self._last_image, self._last_source = data, source
        return self._last_image


def _asked_by_provider_probe() -> bool:
    """True when called by ``camera.webrtc.async_get_supported_provider``."""
    frame = sys._getframe(2)
    for _ in range(8):
        if frame is None:
            return False
        if frame.f_code.co_name in _PROVIDER_PROBES:
            return True
        frame = frame.f_back
    return False


def _read(path: str) -> bytes | None:
    if not os.path.isfile(path):
        return None
    with open(path, "rb") as handle:
        return handle.read()
