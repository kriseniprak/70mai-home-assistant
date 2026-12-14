"""Numbers: radius of the cloud geofence."""

from __future__ import annotations

from dataclasses import replace
from functools import partial

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfLength
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import MaiError
from .api.const import FENCE_MAX_RADIUS_KM
from .coordinator import SeventyMaiCoordinator
from .entity import SeventyMaiEntity, async_add_when_known


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator: SeventyMaiCoordinator = entry.runtime_data
    async_add_when_known(
        entry,
        async_add_entities,
        lambda device_id, state: (
            {"geofence_radius": partial(GeofenceRadius, coordinator, device_id)} if state.geofence else {}
        ),
    )


class GeofenceRadius(SeventyMaiEntity, NumberEntity):
    """Radius of the geofence kept by the 70mai cloud."""

    _attr_translation_key = "geofence_radius"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_unit_of_measurement = UnitOfLength.KILOMETERS
    _attr_native_min_value = 1
    _attr_native_max_value = FENCE_MAX_RADIUS_KM
    _attr_native_step = 1
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator: SeventyMaiCoordinator, device_id: str) -> None:
        super().__init__(coordinator, device_id, "geofence_radius")

    @property
    def available(self) -> bool:
        return super().available and self.state_data.geofence is not None

    @property
    def native_value(self) -> int | None:
        fence = self.state_data.geofence
        return fence.radius_km if fence else None

    async def async_set_native_value(self, value: float) -> None:
        fence = self.state_data.geofence
        if fence is None:
            raise HomeAssistantError("No geofence: create it with the set_geofence action")
        try:
            await self.coordinator.async_save_geofence(self.device_id, replace(fence, radius_km=int(value)))
        except MaiError as err:
            raise HomeAssistantError(f"Cannot change the geofence: {err}") from err
