"""In-memory stand-in for MaiClient used by the Home Assistant tests."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

from custom_components.seventymai.api import MaiConnectionError
from custom_components.seventymai.api.client import VoltageReading
from custom_components.seventymai.api.models import (
    Alarm,
    CloudFile,
    DashcamDetail,
    DashcamStatus,
    Device,
    DeviceSwitch,
    Firmware,
    Geofence,
    LostStatus,
    NotifyMessage,
    Position,
    TutkToken,
)

DEVICE_ID = "c0ffee0000000000000000000000beef"
NOW_MS = 1_765_000_000_000  # 2025-12-06


def alarm_json(alarm_id: str, created_ms: int, alarm_type: int = 101, **extra: Any) -> dict[str, Any]:
    return {
        "id": alarm_id,
        "alramType": alarm_type,
        "eventStatus": 3,
        "createTimestamp": created_ms,
        "coordinatesLat": "45.46",
        "coordinatesLng": "9.19",
        "pictureUrl": f"https://cos.example/{alarm_id}.jpg?sign=x",
        "attachment": f'[{{"key": "front_video", "userspaceFileId": "file-{alarm_id}"}}]',
        **extra,
    }


class FakeMaiClient:
    """Mimics the public surface of MaiClient used by the integration."""

    instances: list[FakeMaiClient] = []
    alarms: list[dict[str, Any]] = []
    messages: list[dict[str, Any]] = []  # message center of the account
    messages_error: Exception | None = None
    status_code = 3  # sleeping

    def __init__(self, session: Any, email: str, password: str, **kwargs: Any) -> None:
        self.token = kwargs.get("token")
        self.user_id: int | None = 4242
        self.base_url = kwargs.get("base_url")
        self.relogin_backoff = 0.0
        self.lost = False
        self.fence: Geofence | None = None
        self.upload = {"monitorVedioUpload": True, "details": [{"eventType": 3, "resourceKeys": ["front_video"]}]}
        self.downloads: list[tuple[str, str]] = []
        self.calls: list[str] = []
        FakeMaiClient.instances.append(self)

    async def get_devices(self) -> list[Device]:
        return [
            Device.from_json(
                {"deviceId": DEVICE_ID, "nickName": "My car", "type": 65, "module": 65001, "wifiPublicKey": "PUBKEY"}
            ),
            Device.from_json({"deviceId": "AA:BB:CC:DD:EE:FF", "nickName": "Wi-Fi only"}),
        ]

    async def get_dashcam_status(self, device_id: str) -> DashcamStatus:
        return DashcamStatus.from_json({"status": self.status_code, "allowPullAlive": 1, "deviceNetworkLevel": 3})

    async def get_position(self, device_id: str) -> Position:
        return Position.from_json(
            {
                "status": 2,
                "position": {
                    "coordinatesLat": "45.4642",
                    "coordinatesLng": "9.1900",
                    "lastUpdateTime": NOW_MS,
                    "parkPicUrl": "https://cos.example/park.jpg",
                    "parkPicLastUpdateTime": NOW_MS,
                    "parkingPhotoSwitch": 1,
                },
            }
        )

    async def get_lost_status(self, device_id: str) -> LostStatus:
        return LostStatus.from_json({"lost": self.lost, "remainingCount": 5})

    async def set_lost_mode(self, device_id: str, enabled: bool) -> LostStatus:
        self.lost = enabled
        return LostStatus.from_json({"lost": enabled, "remainingCount": 4})

    async def get_alarms(self, device_id: str, **kwargs: Any) -> list[Alarm]:
        self.calls.append("get_alarms")
        return [Alarm.from_json(item) for item in self.alarms]

    async def get_notify_messages(self, notify_type: int, *, count: int = 20) -> list[NotifyMessage]:
        self.calls.append(f"get_notify_messages:{notify_type}")
        if self.messages_error:
            raise self.messages_error
        return [message for item in self.messages if (message := NotifyMessage.from_json(item))]

    async def get_dashcam_detail(self, device_id: str) -> DashcamDetail:
        return DashcamDetail.from_json(
            {
                "simPluginActiveStatus": 1,
                "geofenceActiveStatus": 0,
                "device": {"deviceId": device_id, "nickName": "My car", "reportTime": NOW_MS},
                "simPlugin": {"imei": "000000000000000", "pluginSoftwareVersion": "1.4.82.ww"},
            }
        )

    async def get_device_switch(self, device_id: str) -> DeviceSwitch:
        return DeviceSwitch.from_json(self.upload)

    async def set_device_switch(self, device_id: str, upload: bool, details: list[dict[str, Any]]) -> None:
        self.upload = {"monitorVedioUpload": upload, "details": details}

    async def get_fence(self, device_id: str) -> Geofence | None:
        return self.fence

    async def create_fence(self, device_id: str, fence: Geofence) -> None:
        assert self.fence is None
        self.fence = fence

    async def update_fence(self, device_id: str, fence: Geofence) -> None:
        assert self.fence is not None
        self.fence = fence

    async def set_fence_status(self, device_id: str, enabled: bool) -> None:
        assert self.fence is not None
        self.fence = replace(self.fence, enabled=enabled)

    async def delete_fence(self, device_id: str) -> None:
        self.fence = None

    async def supports_out_power(self, device_id: str) -> bool:
        return True

    async def get_battery_voltage(self, device_id: str, when: Any = None) -> VoltageReading:
        return VoltageReading(12.48, NOW_MS, "parked")

    async def check_firmware(self, device: Device) -> Firmware | None:
        return Firmware.from_json({"newVersion": True, "version": "1.0.7", "subVersion": "a"})

    async def get_file_details(self, file_ids: list[str]) -> list[CloudFile]:
        return [
            CloudFile.from_json(
                {
                    "fileId": fid,
                    "fileType": 1,
                    "mainUrl": f"https://cos.example/{fid}.mp4?s=1",
                    "videoCoverUrl": f"https://cos.example/{fid}_cover.jpg",
                }
            )
            for fid in file_ids
        ]

    async def download(self, url: str, dest: str) -> int:
        self.downloads.append((url, dest))
        data = b"fake-media:" + url.encode()
        Path(dest).write_bytes(data)
        return len(data)

    async def get_user_id(self) -> int | None:
        return self.user_id

    async def get_tutk_token(self, device_id: str) -> TutkToken:
        return TutkToken.from_json({"tutkUID": "UID123", "tutkToken": "tok", "region": "eu", "remainingTs": 600000})

    async def living(self, device_id: str, elapsed_ms: int) -> int:
        self.calls.append(f"living:{elapsed_ms}")
        return 590000

    async def get_websocket_info(self, device_id: str) -> Any:
        raise MaiConnectionError("no websocket in tests")

    async def logout(self) -> None:
        self.token = None
