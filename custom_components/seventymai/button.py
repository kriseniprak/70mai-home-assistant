"""Buttons: wake up the dashcam, refresh, archive recent alarm media, test notification."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import MaiError
from .coordinator import SeventyMaiCoordinator
from .entity import SeventyMaiEntity


@dataclass(frozen=True, kw_only=True)
class MaiButtonDescription(ButtonEntityDescription):
    press_fn: Callable[[SeventyMaiCoordinator, str], Awaitable[object]]


async def _refresh(coordinator: SeventyMaiCoordinator, device_id: str) -> None:
    await coordinator.async_request_refresh()


async def _archive(coordinator: SeventyMaiCoordinator, device_id: str) -> None:
    await coordinator.async_download_alarm_media(days=1, device_id=device_id)


async def _read_settings(coordinator: SeventyMaiCoordinator, device_id: str) -> None:
    assert coordinator.settings is not None
    await coordinator.settings.async_refresh(device_id)


async def _test_notification(coordinator: SeventyMaiCoordinator, device_id: str) -> None:
    assert coordinator.notifier is not None
    await coordinator.notifier.async_send_test(coordinator.data[device_id])


BUTTONS: tuple[MaiButtonDescription, ...] = (
    MaiButtonDescription(
        key="wake_up",
        translation_key="wake_up",
        press_fn=lambda c, d: c.async_wake_up(d),
    ),
    MaiButtonDescription(
        key="refresh",
        translation_key="refresh",
        entity_category=EntityCategory.DIAGNOSTIC,
        press_fn=_refresh,
    ),
    MaiButtonDescription(
        key="archive_media",
        translation_key="archive_media",
        entity_category=EntityCategory.CONFIG,
        press_fn=_archive,
    ),
    MaiButtonDescription(
        key="read_settings",
        translation_key="read_settings",
        entity_category=EntityCategory.CONFIG,
        press_fn=_read_settings,
    ),
    MaiButtonDescription(
        key="test_notification",
        translation_key="test_notification",
        entity_category=EntityCategory.CONFIG,
        press_fn=_test_notification,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator: SeventyMaiCoordinator = entry.runtime_data
    async_add_entities(
        MaiButton(coordinator, device_id, description) for device_id in coordinator.data for description in BUTTONS
    )


class MaiButton(SeventyMaiEntity, ButtonEntity):
    entity_description: MaiButtonDescription

    def __init__(self, coordinator: SeventyMaiCoordinator, device_id: str, description: MaiButtonDescription) -> None:
        super().__init__(coordinator, device_id, description.key)
        self.entity_description = description

    async def async_press(self) -> None:
        try:
            await self.entity_description.press_fn(self.coordinator, self.device_id)
        except MaiError as err:
            raise HomeAssistantError(str(err)) from err
