"""Constants of the 70mai Dashcam 4G integration."""

from __future__ import annotations

from datetime import timedelta
from typing import Final

from homeassistant.const import Platform

from .api.const import ALARM_TYPES as API_ALARM_TYPES

DOMAIN: Final = "seventymai"
MANUFACTURER: Final = "70mai"

PLATFORMS: Final = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CAMERA,
    Platform.DEVICE_TRACKER,
    Platform.EVENT,
    Platform.IMAGE,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
]

# Config entry data
CONF_REGION: Final = "region"
CONF_UUID: Final = "install_uuid"
CONF_BASE_URL: Final = "base_url"
REGION_AUTO: Final = "auto"

# Options
CONF_SCAN_INTERVAL: Final = "scan_interval"
CONF_DOWNLOAD_MEDIA: Final = "download_media"
CONF_DOWNLOAD_VIDEOS: Final = "download_videos"
CONF_MEDIA_DIR: Final = "media_dir"
CONF_IMAGE_DIR: Final = "image_dir"
CONF_REQUIRE_MOUNT: Final = "require_mount"
CONF_RETENTION_DAYS: Final = "retention_days"
CONF_LIVE_MAX_MINUTES: Final = "live_max_minutes"
CONF_LIVE_CAMERA: Final = "live_camera"
CONF_NOTIFY_TARGETS: Final = "notify_targets"
CONF_NOTIFY_EVENTS: Final = "notify_events"
CONF_NOTIFY_LOW_VOLTAGE: Final = "notify_low_voltage"
CONF_NOTIFY_OFFLINE_MINUTES: Final = "notify_offline_minutes"
CONF_NOTIFY_ICON_URL: Final = "notify_icon_url"
CONF_NOTIFY_CLICK_URL: Final = "notify_click_url"

DEFAULT_SCAN_INTERVAL: Final = 120  # seconds
MIN_SCAN_INTERVAL: Final = 30
DEFAULT_DOWNLOAD_MEDIA: Final = True
DEFAULT_DOWNLOAD_VIDEOS: Final = True
DEFAULT_MEDIA_SUBDIR: Final = "70mai"
DEFAULT_REQUIRE_MOUNT: Final = False
DEFAULT_RETENTION_DAYS: Final = 30  # 0 = keep forever
DEFAULT_LIVE_MAX_MINUTES: Final = 3
LIVE_CAMERAS: Final = ["front", "rear", "cabin"]
DEFAULT_NOTIFY_LOW_VOLTAGE: Final = 12.2  # volts, doubled on 24 V vehicles
DEFAULT_NOTIFY_OFFLINE_MINUTES: Final = 30

# What can be notified: the alarms of the alarm center and the messages about
# the data of the 4G SIM (as in the 70mai app), a vehicle battery getting low
# while parked, and a dashcam that stays offline.
NOTIFY_LOW_VOLTAGE: Final = "low_voltage"
NOTIFY_OFFLINE: Final = "offline"
NOTIFY_SIM: Final = "sim_data"
NOTIFY_EVENTS: Final = [
    "collision",
    "suspicious_person",
    "emergency_video",
    "geofence_exit",
    "geofence_enter",
    NOTIFY_LOW_VOLTAGE,
    "low_battery",
    "overheat",
    "parking_timeout",
    NOTIFY_OFFLINE,
    NOTIFY_SIM,
    "remote_photo",
    "remote_video",
    "other",
]

# Refresh cadence of the "slow" data, relative to the main poll
SLOW_REFRESH: Final = timedelta(minutes=15)
FIRMWARE_REFRESH: Final = timedelta(hours=12)
# Pause after the message center of the account could not be read
MESSAGES_RETRY: Final = timedelta(hours=6)
# How long an alarm is re-checked for media that is still being uploaded
MEDIA_PENDING_WINDOW: Final = timedelta(hours=6)
# How far back alarms are fetched on the first refresh
INITIAL_ALARM_LOOKBACK: Final = timedelta(days=7)

STORAGE_VERSION: Final = 1

EVENT_ALARM: Final = f"{DOMAIN}_alarm"
EVENT_MEDIA_SAVED: Final = f"{DOMAIN}_media_saved"

SERVICE_WAKE_UP: Final = "wake_up"
SERVICE_DOWNLOAD_ALARMS: Final = "download_alarm_media"
SERVICE_START_LIVE: Final = "start_live"
SERVICE_STOP_LIVE: Final = "stop_live"
SERVICE_SET_GEOFENCE: Final = "set_geofence"
SERVICE_DELETE_GEOFENCE: Final = "delete_geofence"
SERVICE_TEST_NOTIFICATION: Final = "send_test_notification"

ATTR_DEVICE_ID: Final = "device_id"
ATTR_DAYS: Final = "days"
ATTR_CAMERA: Final = "camera"
ATTR_RADIUS: Final = "radius"
ATTR_NAME: Final = "name"

# Alarm types (``alramType``) of the alarm center; unknown codes are reported
# as ``type_<code>`` by alarm_type_name() and as "other" by the event entity.
ALARM_TYPES: Final[dict[int, str]] = API_ALARM_TYPES


def alarm_type_name(code: int | None) -> str:
    """Return a stable snake_case name for an alarm type code."""
    if code is None:
        return "unknown"
    return ALARM_TYPES.get(code, f"type_{code}")
