"""Selects: dashcam settings with a list of choices."""

from __future__ import annotations

from functools import partial

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import SeventyMaiCoordinator
from .entity import SettingEntity, async_add_when_known
from .settings import SETTING_SELECTS, SettingSelect, select_options


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator: SeventyMaiCoordinator = entry.runtime_data
    async_add_when_known(
        entry,
        async_add_entities,
        lambda device_id, state: {
            setting.key: partial(DashcamSettingSelect, coordinator, device_id, setting)
            for setting in SETTING_SELECTS
            if setting.name in (state.settings or {})
        },
    )


class DashcamSettingSelect(SettingEntity, SelectEntity):
    """One setting of the dashcam."""

    def __init__(self, coordinator: SeventyMaiCoordinator, device_id: str, setting: SettingSelect) -> None:
        super().__init__(coordinator, device_id, setting.key)
        self.setting = setting

    @property
    def _choices(self) -> dict[str, str]:
        return select_options(self.setting, self.state_data.settings or {})

    @property
    def options(self) -> list[str]:
        return list(self._choices)

    @property
    def current_option(self) -> str | None:
        value = self.state_data.setting(self.setting.name)
        return next((option for option, code in self._choices.items() if code == value), None)

    async def async_select_option(self, option: str) -> None:
        await self.async_change({self.setting.name: self._choices[option]})
