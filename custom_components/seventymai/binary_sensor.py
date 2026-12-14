"""Binary sensors of the 70mai Dashcam 4G integration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api.const import POSITION_VEHICLE_RUNNING
from .coordinator import DeviceState, SeventyMaiCoordinator
from .entity import SeventyMaiEntity


@dataclass(frozen=True, kw_only=True)
class MaiBinarySensorDescription(BinarySensorEntityDescription):
    value_fn: Callable[[DeviceState], bool | None]


BINARY_SENSORS: tuple[MaiBinarySensorDescription, ...] = (
    MaiBinarySensorDescription(
        key="connected",
        translation_key="connected",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        value_fn=lambda s: s.status.is_reachable if s.status else None,
    ),
    MaiBinarySensorDescription(
        key="awake",
        translation_key="awake",
        device_class=BinarySensorDeviceClass.RUNNING,
        value_fn=lambda s: s.status.is_awake if s.status else None,
    ),
    MaiBinarySensorDescription(
        key="sim_active",
        translation_key="sim_active",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda s: s.detail.sim_plugin_active if s.detail else None,
    ),
    MaiBinarySensorDescription(
        key="geofence_active",
        translation_key="geofence_active",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda s: s.detail.geofence_active if s.detail else None,
    ),
    MaiBinarySensorDescription(
        key="external_power",
        translation_key="external_power",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda s: s.out_power,
    ),
    MaiBinarySensorDescription(
        key="vehicle_running",
        translation_key="vehicle_running",
        device_class=BinarySensorDeviceClass.RUNNING,
        value_fn=lambda s: (
            s.position.status == POSITION_VEHICLE_RUNNING if s.position and s.position.status is not None else None
        ),
    ),
    MaiBinarySensorDescription(
        key="tracking",
        translation_key="tracking",
        value_fn=lambda s: s.lost.lost if s.lost else None,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator: SeventyMaiCoordinator = entry.runtime_data
    async_add_entities(
        MaiBinarySensor(coordinator, device_id, description)
        for device_id in coordinator.data
        for description in BINARY_SENSORS
    )


class MaiBinarySensor(SeventyMaiEntity, BinarySensorEntity):
    entity_description: MaiBinarySensorDescription

    def __init__(
        self, coordinator: SeventyMaiCoordinator, device_id: str, description: MaiBinarySensorDescription
    ) -> None:
        super().__init__(coordinator, device_id, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool | None:
        return self.entity_description.value_fn(self.state_data)
