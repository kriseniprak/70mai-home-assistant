"""Switches: anti-theft tracking, video upload, geofence, live view, dashcam settings."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import MaiError, MaiLiveError
from .api.const import SWITCH_EVENT_TYPES, UPLOAD_CAMERAS, UPLOAD_EVENTS
from .coordinator import DeviceState, SeventyMaiCoordinator
from .entity import SettingEntity, SeventyMaiEntity, async_add_when_known
from .live import STATE_CONNECTING, STATE_STREAMING, STATE_WAKING
from .settings import PARKING_MODES, SETTING_SWITCHES, SettingSwitch


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator: SeventyMaiCoordinator = entry.runtime_data
    entities: list[SwitchEntity] = []
    for device_id in coordinator.data:
        entities.append(LostModeSwitch(coordinator, device_id))
        entities.append(ParkingUploadSwitch(coordinator, device_id))
        entities.extend(
            UploadCameraSwitch(coordinator, device_id, event, camera)
            for event in UPLOAD_EVENTS
            for camera in UPLOAD_CAMERAS
        )
        entities.append(LiveViewSwitch(coordinator, device_id))
    async_add_entities(entities)

    def known(device_id: str, state: DeviceState) -> dict[str, Callable[[], SwitchEntity]]:
        values = state.settings or {}
        found: dict[str, Callable[[], SwitchEntity]] = {
            setting.key: partial(DashcamSettingSwitch, coordinator, device_id, setting)
            for setting in SETTING_SWITCHES
            if setting.name in values
        }
        if any(name in values for name in PARKING_MODES):
            found["parking_monitor"] = partial(ParkingMonitorSwitch, coordinator, device_id)
        if state.geofence:
            found["geofence"] = partial(GeofenceSwitch, coordinator, device_id)
        return found

    async_add_when_known(entry, async_add_entities, known)


class LostModeSwitch(SeventyMaiEntity, SwitchEntity):
    """Anti-theft "lost mode": the dashcam reports its position in real time."""

    _attr_translation_key = "lost_mode"

    def __init__(self, coordinator: SeventyMaiCoordinator, device_id: str) -> None:
        super().__init__(coordinator, device_id, "lost_mode")

    @property
    def is_on(self) -> bool | None:
        lost = self.state_data.lost
        return lost.lost if lost else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        lost = self.state_data.lost
        return {"remaining_count": lost.remaining_count if lost else None}

    async def _set(self, enabled: bool) -> None:
        try:
            await self.coordinator.async_set_lost_mode(self.device_id, enabled)
        except MaiError as err:
            raise HomeAssistantError(f"Cannot change lost mode: {err}") from err

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set(False)


class ParkingUploadSwitch(SeventyMaiEntity, SwitchEntity):
    """Upload of the parking-surveillance videos to the cloud."""

    _attr_translation_key = "parking_video_upload"

    def __init__(self, coordinator: SeventyMaiCoordinator, device_id: str) -> None:
        super().__init__(coordinator, device_id, "parking_video_upload")

    @property
    def available(self) -> bool:
        switch = self.state_data.switch if super().available else None
        return switch is not None and switch.monitor_video_upload is not None

    @property
    def is_on(self) -> bool | None:
        switch = self.state_data.switch
        return switch.monitor_video_upload if switch else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        switch = self.state_data.switch
        if not switch:
            return {}
        events = {
            SWITCH_EVENT_TYPES.get(detail.get("eventType"), f"type_{detail.get('eventType')}"): detail.get(
                "resourceKeys"
            )
            for detail in switch.details
        }
        return {"events": events}

    async def _set(self, enabled: bool) -> None:
        switch = self.state_data.switch
        if switch is None:
            raise HomeAssistantError("Switch state not loaded yet")
        try:
            await self.coordinator.client.set_device_switch(self.device_id, enabled, switch.details)
            self.state_data.switch = await self.coordinator.client.get_device_switch(self.device_id)
        except MaiError as err:
            raise HomeAssistantError(f"Cannot change the upload setting: {err}") from err
        self.coordinator.async_update_listeners()

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set(False)


class LiveViewSwitch(SeventyMaiEntity, SwitchEntity):
    """Starts/stops the remote live view (consumes the 4G live quota)."""

    _attr_translation_key = "live_view"

    def __init__(self, coordinator: SeventyMaiCoordinator, device_id: str) -> None:
        super().__init__(coordinator, device_id, "live_view")

    @property
    def is_on(self) -> bool:
        return self.state_data.live_state in (STATE_WAKING, STATE_CONNECTING, STATE_STREAMING)

    async def async_turn_on(self, **kwargs: Any) -> None:
        assert self.coordinator.live is not None
        try:
            await self.coordinator.live.async_start(self.device_id)
        except MaiLiveError as err:
            raise HomeAssistantError(f"Cannot start the live view: {err}") from err

    async def async_turn_off(self, **kwargs: Any) -> None:
        assert self.coordinator.live is not None
        await self.coordinator.live.async_stop(self.device_id)


class UploadCameraSwitch(SeventyMaiEntity, SwitchEntity):
    """Upload of one camera's videos for one kind of parking event."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: SeventyMaiCoordinator, device_id: str, event: str, camera: str) -> None:
        super().__init__(coordinator, device_id, f"upload_{event}_{camera}")
        self._attr_translation_key = f"upload_{event}_{camera}"
        self._event = UPLOAD_EVENTS[event]
        self._key = UPLOAD_CAMERAS[camera]

    @property
    def available(self) -> bool:
        return super().available and self.state_data.switch is not None

    @property
    def is_on(self) -> bool | None:
        switch = self.state_data.switch
        return self._key in switch.cameras(self._event) if switch else None

    async def _set(self, enabled: bool) -> None:
        switch = self.state_data.switch
        if not enabled and switch and switch.cameras(self._event) == [self._key]:
            raise HomeAssistantError("At least one camera must stay on: turn off the parking video upload instead")
        try:
            await self.coordinator.async_set_upload_camera(self.device_id, self._event, self._key, enabled)
        except MaiError as err:
            raise HomeAssistantError(f"Cannot change the upload setting: {err}") from err

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set(False)


class GeofenceSwitch(SeventyMaiEntity, SwitchEntity):
    """Geofence kept by the 70mai cloud (created with the set_geofence action)."""

    _attr_translation_key = "geofence"

    def __init__(self, coordinator: SeventyMaiCoordinator, device_id: str) -> None:
        super().__init__(coordinator, device_id, "geofence")

    @property
    def available(self) -> bool:
        return super().available and self.state_data.geofence is not None

    @property
    def is_on(self) -> bool | None:
        fence = self.state_data.geofence
        return fence.enabled if fence else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        fence = self.state_data.geofence
        if not fence:
            return {}
        return {"latitude": fence.latitude, "longitude": fence.longitude, "radius_km": fence.radius_km}

    async def _set(self, enabled: bool) -> None:
        try:
            await self.coordinator.client.set_fence_status(self.device_id, enabled)
            await self.coordinator.async_refresh_geofence(self.device_id)
        except MaiError as err:
            raise HomeAssistantError(f"Cannot change the geofence: {err}") from err

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set(False)


class DashcamSettingSwitch(SettingEntity, SwitchEntity):
    """One on/off setting of the dashcam."""

    def __init__(self, coordinator: SeventyMaiCoordinator, device_id: str, setting: SettingSwitch) -> None:
        super().__init__(coordinator, device_id, setting.key)
        self.setting = setting

    @property
    def is_on(self) -> bool | None:
        value = self.state_data.setting(self.setting.name)
        return None if value is None else value == self.setting.on

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.async_change({self.setting.name: self.setting.on})

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.async_change({self.setting.name: self.setting.off})


class ParkingMonitorSwitch(SettingEntity, SwitchEntity):
    """Whole parking surveillance: collision, motion and time-lapse together."""

    def __init__(self, coordinator: SeventyMaiCoordinator, device_id: str) -> None:
        super().__init__(coordinator, device_id, "parking_monitor")

    @property
    def is_on(self) -> bool:
        return any(self.state_data.setting(name) == "1" for name in PARKING_MODES)

    async def _set(self, enabled: bool) -> None:
        assert self.coordinator.settings is not None
        try:
            await self.coordinator.settings.async_set_parking_monitor(self.device_id, enabled)
        except MaiError as err:
            raise HomeAssistantError(f"Cannot change the parking surveillance: {err}") from err

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set(False)
