"""Sensors of the 70mai Dashcam 4G integration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfElectricPotential, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api.const import STATUS_NAMES, VEHICLE_STATES
from .const import ALARM_TYPES
from .coordinator import DeviceState, SeventyMaiCoordinator
from .entity import SeventyMaiEntity
from .live import STATE_CONNECTING, STATE_ERROR, STATE_IDLE, STATE_STREAMING, STATE_WAKING
from .media import media_source_uri


@dataclass(frozen=True, kw_only=True)
class MaiSensorDescription(SensorEntityDescription):
    value_fn: Callable[[DeviceState], Any]
    attrs_fn: Callable[[DeviceState], dict[str, Any]] | None = None
    exists_fn: Callable[[DeviceState], bool] = lambda _: True


def _last_alarm_attrs(state: DeviceState) -> dict[str, Any]:
    alarm = state.last_alarm
    if alarm is None:
        return {}
    return {
        "alarm_id": alarm.alarm_id,
        "type": alarm.alarm_type,
        "type_name": alarm.type_name,
        "status": alarm.status_name,
        "fence_name": alarm.fence_name,
        "latitude": alarm.latitude,
        "longitude": alarm.longitude,
        "picture_url": alarm.picture_url,
        "video_url": alarm.video_url,
        "local_files": dict(state.last_alarm_files),
    }


def _alarm_type_state(state: DeviceState) -> str | None:
    if state.last_alarm is None:
        return None
    return state.last_alarm.type_name if state.last_alarm.alarm_type in ALARM_TYPES else "other"


def _quota_minutes(state: DeviceState) -> float | None:
    if state.live_remaining_ms is None:
        return None
    return round(max(state.live_remaining_ms, 0) / 60000, 1)


READ_ONLY_SETTINGS = ("front_resolution", "rear_resolution", "inside_resolution", "videoencode", "splittime")

SENSORS: tuple[MaiSensorDescription, ...] = (
    MaiSensorDescription(
        key="status",
        translation_key="status",
        device_class=SensorDeviceClass.ENUM,
        options=[*STATUS_NAMES.values(), "unknown"],
        value_fn=lambda s: s.status.state if s.status and s.status.status in STATUS_NAMES else "unknown",
        attrs_fn=lambda s: (
            {"raw_status": s.status.status, "can_wake_up": s.status.allow_pull_alive} if s.status else {}
        ),
    ),
    MaiSensorDescription(
        key="vehicle_state",
        translation_key="vehicle_state",
        device_class=SensorDeviceClass.ENUM,
        options=list(VEHICLE_STATES.values()),
        value_fn=lambda s: (
            s.position.vehicle_state if s.position and s.position.vehicle_state in VEHICLE_STATES.values() else None
        ),
    ),
    MaiSensorDescription(
        key="network_level",
        translation_key="network_level",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda s: s.status.network_level if s.status else None,
    ),
    MaiSensorDescription(
        key="battery_voltage",
        translation_key="battery_voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        suggested_display_precision=2,
        value_fn=lambda s: s.voltage,
        attrs_fn=lambda s: {
            "measured_at": s.voltage_time.isoformat() if s.voltage_time else None,
            "vehicle_state": s.voltage_series,
        },
    ),
    MaiSensorDescription(
        key="last_alarm",
        translation_key="last_alarm",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda s: s.last_alarm.happened if s.last_alarm else None,
        attrs_fn=_last_alarm_attrs,
    ),
    MaiSensorDescription(
        key="last_alarm_type",
        translation_key="last_alarm_type",
        device_class=SensorDeviceClass.ENUM,
        options=[*ALARM_TYPES.values(), "other"],
        value_fn=_alarm_type_state,
        attrs_fn=lambda s: {"code": s.last_alarm.alarm_type} if s.last_alarm else {},
    ),
    MaiSensorDescription(
        key="alarms_today",
        translation_key="alarms_today",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda s: s.alarms_today,
    ),
    MaiSensorDescription(
        key="position_updated",
        translation_key="position_updated",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda s: s.best_position[2] if s.best_position else None,
    ),
    MaiSensorDescription(
        key="parking_photo_updated",
        translation_key="parking_photo_updated",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda s: s.position.park_picture_updated if s.position else None,
    ),
    MaiSensorDescription(
        key="last_report",
        translation_key="last_report",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda s: s.detail.report_time if s.detail else None,
    ),
    MaiSensorDescription(
        key="live_quota",
        translation_key="live_quota",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        suggested_display_precision=1,
        value_fn=_quota_minutes,
    ),
    MaiSensorDescription(
        key="tracking_remaining",
        translation_key="tracking_remaining",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda s: s.lost.remaining_count if s.lost else None,
    ),
    MaiSensorDescription(
        key="live_state",
        translation_key="live_state",
        device_class=SensorDeviceClass.ENUM,
        options=[STATE_IDLE, STATE_WAKING, STATE_CONNECTING, STATE_STREAMING, STATE_ERROR],
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda s: s.live_state,
        attrs_fn=lambda s: {"error": s.live_error, "stream_url": s.live_stream_url},
    ),
    MaiSensorDescription(
        key="settings_read",
        translation_key="settings_read",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda s: s.settings_time,
        # Settings that can only be changed in the app
        attrs_fn=lambda s: {name: (s.settings or {}).get(name) for name in READ_ONLY_SETTINGS},
    ),
    MaiSensorDescription(
        key="firmware",
        translation_key="firmware",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda s: s.firmware.version if s.firmware else None,
        attrs_fn=lambda s: (
            {
                "sub_version": s.firmware.sub_version,
                "release_notes": s.firmware.description,
                "released": s.firmware.release_time.isoformat() if s.firmware.release_time else None,
            }
            if s.firmware
            else {}
        ),
    ),
    MaiSensorDescription(
        key="module_firmware",
        translation_key="module_firmware",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda s: s.detail.sim_plugin.software_version if s.detail and s.detail.sim_plugin else None,
    ),
    MaiSensorDescription(
        key="imei",
        translation_key="imei",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda s: s.detail.sim_plugin.imei if s.detail and s.detail.sim_plugin else None,
    ),
    MaiSensorDescription(
        key="archived_files",
        translation_key="archived_files",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda s: s.saved_files_total,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator: SeventyMaiCoordinator = entry.runtime_data
    async_add_entities(
        MaiSensor(coordinator, device_id, description)
        for device_id, state in coordinator.data.items()
        for description in SENSORS
        if description.exists_fn(state)
    )


class MaiSensor(SeventyMaiEntity, SensorEntity):
    entity_description: MaiSensorDescription

    def __init__(self, coordinator: SeventyMaiCoordinator, device_id: str, description: MaiSensorDescription) -> None:
        super().__init__(coordinator, device_id, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        return self.entity_description.value_fn(self.state_data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self.entity_description.attrs_fn is None:
            return None
        attrs = self.entity_description.attrs_fn(self.state_data)
        if self.entity_description.key == "last_alarm" and attrs.get("local_files"):
            attrs["media_content_ids"] = {
                key: uri for key, path in attrs["local_files"].items() if (uri := media_source_uri(self.hass, path))
            }
        return attrs
