"""GPS position of the dashcam (cloud + real-time tracking in lost mode)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.device_tracker import SourceType, TrackerEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import SeventyMaiCoordinator
from .entity import SeventyMaiEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator: SeventyMaiCoordinator = entry.runtime_data
    async_add_entities(DashcamTracker(coordinator, device_id) for device_id in coordinator.data)


class DashcamTracker(SeventyMaiEntity, TrackerEntity):
    """Last known position of the car."""

    _attr_translation_key = "position"
    _attr_name = None
    # Trackers default to diagnostic; the car position is a primary entity.
    _attr_entity_category = None

    def __init__(self, coordinator: SeventyMaiCoordinator, device_id: str) -> None:
        super().__init__(coordinator, device_id, "position")

    @property
    def source_type(self) -> SourceType:
        return SourceType.GPS

    @property
    def latitude(self) -> float | None:
        pos = self.state_data.best_position
        return pos[0] if pos else None

    @property
    def longitude(self) -> float | None:
        pos = self.state_data.best_position
        return pos[1] if pos else None

    @property
    def location_accuracy(self) -> float:
        return 10

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        state = self.state_data
        pos = state.best_position
        attrs: dict[str, Any] = {
            "last_update": pos[2].isoformat() if pos and pos[2] else None,
            "realtime_tracking": state.realtime_position is not None,
        }
        if state.realtime_position and state.realtime_position.address:
            attrs["address"] = state.realtime_position.address
        return attrs
