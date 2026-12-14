"""Alarm-center events (collisions, geofence, remote capture, ...)."""

from __future__ import annotations

from homeassistant.components.event import EventEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api.models import Alarm
from .const import ALARM_TYPES, alarm_type_name
from .coordinator import SeventyMaiCoordinator, signal_new_alarm
from .entity import SeventyMaiEntity

EVENT_TYPES = sorted({*ALARM_TYPES.values(), "other"})


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator: SeventyMaiCoordinator = entry.runtime_data
    async_add_entities(AlarmEvent(coordinator, device_id) for device_id in coordinator.data)


class AlarmEvent(SeventyMaiEntity, EventEntity):
    """Fires once for every new alarm of the dashcam."""

    _attr_translation_key = "alarm"
    _attr_event_types = EVENT_TYPES

    def __init__(self, coordinator: SeventyMaiCoordinator, device_id: str) -> None:
        super().__init__(coordinator, device_id, "alarm")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                signal_new_alarm(self.coordinator.config_entry.entry_id, self.device_id),
                self._handle_alarm,
            )
        )

    @callback
    def _handle_alarm(self, alarm: Alarm) -> None:
        name = alarm_type_name(alarm.alarm_type)
        self._trigger_event(
            name if name in EVENT_TYPES else "other",
            {
                "alarm_id": alarm.alarm_id,
                "type": alarm.alarm_type,
                "type_name": name,
                "status": alarm.status_name,
                "fence_name": alarm.fence_name,
                "time": alarm.happened.isoformat() if alarm.happened else None,
                "latitude": alarm.latitude,
                "longitude": alarm.longitude,
                "picture_url": alarm.picture_url,
                "video_url": alarm.video_url,
            },
        )
        self.async_write_ha_state()
