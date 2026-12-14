"""Images: parking photo and picture of the last alarm."""

from __future__ import annotations

from datetime import datetime
import logging
import os

import aiohttp
from homeassistant.components.image import ImageEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .coordinator import SeventyMaiCoordinator
from .entity import SeventyMaiEntity

_LOGGER = logging.getLogger(__name__)

_PICTURE_KEYS = ("picture", "cover", "front_video_cover", "backend_video_cover")
_DOWNLOAD_TIMEOUT = aiohttp.ClientTimeout(total=30)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator: SeventyMaiCoordinator = entry.runtime_data
    entities: list[ImageEntity] = []
    for device_id in coordinator.data:
        entities.append(ParkingPhotoImage(hass, coordinator, device_id))
        entities.append(LastAlarmImage(hass, coordinator, device_id))
    async_add_entities(entities)


class _MaiImage(SeventyMaiEntity, ImageEntity):
    # The cloud serves its JPEGs as application/octet-stream, which the image
    # platform rejects: the pictures are fetched here instead.
    _attr_content_type = "image/jpeg"

    def __init__(self, hass: HomeAssistant, coordinator: SeventyMaiCoordinator, device_id: str, key: str) -> None:
        SeventyMaiEntity.__init__(self, coordinator, device_id, key)
        ImageEntity.__init__(self, hass)
        self._current: tuple[str | None, datetime | None] = (None, None)
        self._remote: tuple[str, bytes] | None = None

    def _source(self) -> tuple[str | None, datetime | None]:
        raise NotImplementedError

    @callback
    def _refresh_source(self) -> None:
        source = self._source()
        if source[0] and source != self._current:
            self._current = source
            self._cached_image = None
            # The state is the update time: never leave it empty when the picture changes.
            self._attr_image_last_updated = source[1] or dt_util.utcnow()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._refresh_source()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._refresh_source()
        super()._handle_coordinator_update()

    async def async_image(self) -> bytes | None:
        source = self._current[0]
        if not source:
            return None
        if not source.startswith("http"):
            return await self.hass.async_add_executor_job(_read_file, source)
        if self._remote and self._remote[0] == source:
            return self._remote[1]
        try:
            async with async_get_clientsession(self.hass).get(source, timeout=_DOWNLOAD_TIMEOUT) as resp:
                if resp.status != 200:
                    _LOGGER.debug("%s: picture download failed with HTTP %s", self.entity_id, resp.status)
                    return None
                content = await resp.read()
        except (aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.debug("%s: picture download failed: %s", self.entity_id, err)
            return None
        self._remote = (source, content)
        return content


class ParkingPhotoImage(_MaiImage):
    """Photo taken by the dashcam when the car is parked."""

    _attr_translation_key = "parking_photo"

    def __init__(self, hass: HomeAssistant, coordinator: SeventyMaiCoordinator, device_id: str) -> None:
        super().__init__(hass, coordinator, device_id, "parking_photo")

    def _source(self) -> tuple[str | None, datetime | None]:
        pos = self.state_data.position
        if pos is None or not pos.park_picture_url:
            return None, None
        return pos.park_picture_url, pos.park_picture_updated


class LastAlarmImage(_MaiImage):
    """Picture of the most recent alarm (local archive first, cloud otherwise)."""

    _attr_translation_key = "last_alarm_picture"

    def __init__(self, hass: HomeAssistant, coordinator: SeventyMaiCoordinator, device_id: str) -> None:
        super().__init__(hass, coordinator, device_id, "last_alarm_picture")

    def _local_file(self) -> str | None:
        files = self.state_data.last_alarm_files
        for key in _PICTURE_KEYS:
            if key in files:
                return files[key]
        for path in files.values():
            if path.lower().endswith((".jpg", ".jpeg", ".png")):
                return path
        return None

    def _source(self) -> tuple[str | None, datetime | None]:
        alarm = self.state_data.last_alarm
        if alarm is None:
            return None, None
        local = self._local_file()
        return local or alarm.picture_url or alarm.cover_url, alarm.happened


def _read_file(path: str) -> bytes | None:
    if not os.path.isfile(path):
        return None
    with open(path, "rb") as handle:
        return handle.read()
