"""Parsing of the cloud JSON."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from custom_components.seventymai.api.client import time_offset
from custom_components.seventymai.api.models import (
    Alarm,
    DashcamDetail,
    DashcamStatus,
    Device,
    NotifyMessage,
    Position,
)

ALARM_JSON = {
    "id": "a1",
    "alramType": 101,
    "eventStatus": 3,
    "createTimestamp": 1700000000000,
    "updateTimestamp": 1700000060000,
    "coordinatesLat": "45.1",
    "coordinatesLng": "9.2",
    "pictureUrl": "https://cdn.example/p.jpg?sig=1",
    "sychronized": 1,
    "attachment": '[{"key": "front_video", "userspaceFileId": "f1"}, {"key": "bad"}]',
}


def test_alarm() -> None:
    alarm = Alarm.from_json(ALARM_JSON)
    assert alarm.alarm_type == 101
    assert alarm.type_name == "collision"
    assert alarm.status_name == "confirmed"
    assert alarm.happened == datetime.fromtimestamp(1700000000, tz=UTC)
    assert alarm.created_ms == 1700000000000
    assert alarm.updated_ms == 1700000060000
    assert alarm.latitude == 45.1
    assert [(a.key, a.file_id) for a in alarm.attachments] == [("front_video", "f1")]
    assert alarm.upload_state == 1
    assert alarm.has_media


def test_alarm_unknown_type() -> None:
    alarm = Alarm.from_json({"id": "x", "alramType": 999})
    assert alarm.type_name == "type_999"
    assert alarm.status_name is None
    assert not alarm.has_media
    assert alarm.happened is None


def test_status() -> None:
    sleeping = DashcamStatus.from_json({"status": 3, "allowPullAlive": 1, "deviceNetworkLevel": -1})
    assert sleeping.state == "sleep"
    assert sleeping.needs_wake_up and sleeping.is_reachable and not sleeping.is_awake
    assert sleeping.allow_pull_alive
    assert sleeping.network_level is None
    offline = DashcamStatus.from_json({"status": 0})
    assert not offline.is_reachable
    assert DashcamStatus.from_json(None).state == "unknown"


def test_position() -> None:
    position = Position.from_json(
        {
            "status": 2,
            "position": {
                "coordinatesLat": "45.000000",
                "coordinatesLng": "9.000000",
                "lastUpdateTime": 1700000000000,
                "parkPicUrl": None,
                "parkingPhotoSwitch": 0,
            },
        }
    )
    assert position.has_fix
    assert position.vehicle_state == "parked"
    assert position.parking_photo_switch is False
    assert not Position.from_json({"status": 0, "position": {"coordinatesLat": "0", "coordinatesLng": "0"}}).has_fix


def test_detail_and_device() -> None:
    detail = DashcamDetail.from_json(
        {
            "deviceStatus": 1,
            "simPluginActiveStatus": 1,
            "geofenceActiveStatus": 0,
            "device": {"deviceId": "abc", "nickName": "Car", "type": 65, "reportTime": 1700000000000},
            "simPlugin": {"imei": "1", "pluginSoftWareVersion": "1.4.82.ww"},
        }
    )
    assert detail.sim_plugin_active and not detail.geofence_active
    assert detail.sim_plugin is not None and detail.sim_plugin.software_version == "1.4.82.ww"
    assert detail.device is not None and detail.device.name == "Car"
    assert Device.from_json({"deviceId": "AA:BB:CC:DD:EE:FF"}).is_cloud_device is False


def test_time_offset() -> None:
    rome = ZoneInfo("Europe/Rome")
    assert time_offset(datetime(2026, 7, 1, 12, tzinfo=rome)) == {"dstOffset": 4, "timezoneOffset": 4}
    assert time_offset(datetime(2026, 1, 1, 12, tzinfo=rome)) == {"dstOffset": 0, "timezoneOffset": 4}
    fixed = timezone(timedelta(hours=5, minutes=30))
    assert time_offset(datetime(2026, 1, 1, tzinfo=fixed)) == {"dstOffset": 0, "timezoneOffset": 22}


def test_notify_message() -> None:
    sim = NotifyMessage.from_json(
        {
            "id": 77,
            "type": 16,
            "status": 1,
            "createTimeStamp": 1700000000000,
            "body": '{"triggerType": 103, "remindDays": 7, "offlineDeviceDTO": {"deviceId": "dev9"}}',
        }
    )
    assert sim is not None
    assert (sim.message_id, sim.notify_type, sim.trigger_type, sim.device_id) == ("77", 16, 103, "dev9")
    assert sim.created == datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC)
    assert sim.body["remindDays"] == 7
    broken = NotifyMessage.from_json({"id": "x", "deviceId": "dev1", "body": "{not json"})
    assert broken is not None and broken.body == {} and broken.trigger_type is None and broken.device_id == "dev1"
    assert NotifyMessage.from_json({"type": 16}) is None
    assert NotifyMessage.from_json("nope") is None
