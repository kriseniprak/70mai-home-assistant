"""Base entity of the 70mai Dashcam 4G integration."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC, DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import MaiError
from .api.const import MODEL_NAMES
from .const import DOMAIN, MANUFACTURER
from .coordinator import DeviceState, SeventyMaiCoordinator


class SeventyMaiEntity(CoordinatorEntity[SeventyMaiCoordinator]):
    """Entity bound to one dashcam."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: SeventyMaiCoordinator, device_id: str, key: str) -> None:
        super().__init__(coordinator)
        self.device_id = device_id
        self._attr_unique_id = f"{device_id}_{key}"
        state = coordinator.data[device_id]
        device = state.device
        sim = state.detail.sim_plugin if state.detail else None
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device_id)},
            manufacturer=MANUFACTURER,
            name=state.name,
            model=MODEL_NAMES.get(device.type or -1) or (f"Type {device.type}" if device.type else None),
            model_id=str(device.module) if device.module else None,
            sw_version=state.firmware.version if state.firmware else None,
            hw_version=sim.software_version if sim else None,
            connections={(CONNECTION_NETWORK_MAC, device.wifi_mac.lower())} if device.wifi_mac else set(),
        )

    @property
    def state_data(self) -> DeviceState:
        return self.coordinator.data[self.device_id]

    @property
    def available(self) -> bool:
        return super().available and self.device_id in (self.coordinator.data or {})


class SettingEntity(SeventyMaiEntity):
    """A setting kept by the dashcam, changed over a direct connection."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: SeventyMaiCoordinator, device_id: str, key: str) -> None:
        super().__init__(coordinator, device_id, key)
        self._attr_translation_key = key

    @property
    def available(self) -> bool:
        return super().available and self.state_data.settings is not None

    async def async_change(self, changes: dict[str, str]) -> None:
        assert self.coordinator.settings is not None
        try:
            await self.coordinator.settings.async_change(self.device_id, changes)
        except MaiError as err:
            raise HomeAssistantError(f"Cannot change the dashcam setting: {err}") from err


@callback
def async_add_when_known(
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
    factories: Callable[[str, DeviceState], Mapping[str, Callable[[], Entity]]],
) -> None:
    """Add entities as soon as the data they need shows up (key -> factory)."""
    coordinator: SeventyMaiCoordinator = entry.runtime_data
    added: set[tuple[str, str]] = set()

    @callback
    def add() -> None:
        new: list[Entity] = []
        for device_id, state in (coordinator.data or {}).items():
            for key, factory in factories(device_id, state).items():
                if (device_id, key) not in added:
                    added.add((device_id, key))
                    new.append(factory())
        if new:
            async_add_entities(new)

    add()
    entry.async_on_unload(coordinator.async_add_listener(add))
