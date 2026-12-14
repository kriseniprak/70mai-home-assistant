"""Typed views over the JSON returned by the 70mai cloud.

Parsing is deliberately tolerant: unknown fields are kept in ``raw`` and
missing fields become ``None``, because the API differs between models and
firmware versions.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
import json
from typing import Any

from .const import (
    ALARM_TYPES,
    COLLISION_STATUS,
    FENCE_UNIT_KM,
    FENCE_UNIT_MILES,
    STATUS_LOW_POWER_STANDBY,
    STATUS_NAMES,
    STATUS_ONLINE,
    STATUS_ONLINE_PARKING,
    STATUS_SLEEP,
    UPLOAD_CAMERAS,
    UPLOAD_EVENTS,
    VEHICLE_STATES,
)


def _int(value: Any) -> int | None:
    try:
        return int(value) if value is not None and value != "" else None
    except (TypeError, ValueError):
        return None


def _float(value: Any) -> float | None:
    try:
        return float(value) if value is not None and value != "" else None
    except (TypeError, ValueError):
        return None


def ms_to_datetime(value: Any) -> datetime | None:
    """Convert an epoch-milliseconds value to an aware UTC datetime."""
    ms = _int(value)
    if not ms or ms <= 0:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=UTC)


def _json_list(value: Any) -> list[Any]:
    """Some fields are JSON documents encoded as strings."""
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value:
        try:
            parsed = json.loads(value)
        except ValueError:
            return []
        return parsed if isinstance(parsed, list) else []
    return []


@dataclass(slots=True)
class Device:
    """A device bound to the account (getAllDeviceForUser / getDashcamDetail)."""

    device_id: str
    nickname: str | None
    type: int | None
    module: int | None
    channel: int | None
    ssid: str | None
    wifi_mac: str | None
    bt_mac: str | None
    wifi_public_key: str | None
    bind_time: int | None
    raw: dict[str, Any] = field(repr=False, default_factory=dict)

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Device:
        return cls(
            device_id=str(data.get("deviceId") or data.get("id")),
            nickname=data.get("nickName"),
            type=_int(data.get("type")),
            module=_int(data.get("module")),
            channel=_int(data.get("channel")),
            ssid=data.get("ssid"),
            wifi_mac=data.get("wifiMac"),
            bt_mac=data.get("btMac"),
            wifi_public_key=data.get("wifiPublicKey"),
            bind_time=_int(data.get("bindTime")),
            raw=data,
        )

    @property
    def name(self) -> str:
        return self.nickname or self.ssid or self.device_id

    @property
    def is_cloud_device(self) -> bool:
        """Cloud (4G) dashcams have an opaque id; Wi-Fi-only ones use a MAC."""
        return ":" not in self.device_id


@dataclass(slots=True)
class SimPlugin:
    """4G module (SIM plugin) attached to the dashcam."""

    plugin_device_id: str | None
    imei: str | None
    software_version: str | None
    sub_software_version: str | None
    module: int | None
    raw: dict[str, Any] = field(repr=False, default_factory=dict)

    @classmethod
    def from_json(cls, data: dict[str, Any] | None) -> SimPlugin | None:
        if not data:
            return None
        return cls(
            plugin_device_id=data.get("pluginDeviceId"),
            imei=data.get("imei"),
            # The app model spells it "SoftWare", real traffic "Software".
            software_version=data.get("pluginSoftwareVersion") or data.get("pluginSoftWareVersion"),
            sub_software_version=data.get("pluginSubSoftwareVersion") or data.get("pluginSubSoftWareVersion"),
            module=_int(data.get("pluginDeviceModule")),
            raw=data,
        )


@dataclass(slots=True)
class DashcamDetail:
    """getDashcamDetail."""

    device_status: int | None
    sim_plugin_active: bool
    geofence_active: bool
    report_time: datetime | None
    device: Device | None
    sim_plugin: SimPlugin | None
    raw: dict[str, Any] = field(repr=False, default_factory=dict)

    @classmethod
    def from_json(cls, data: dict[str, Any] | None) -> DashcamDetail:
        data = data or {}
        device = data.get("device") or {}
        return cls(
            device_status=_int(data.get("deviceStatus")),
            sim_plugin_active=_int(data.get("simPluginActiveStatus")) == 1,
            geofence_active=_int(data.get("geofenceActiveStatus")) == 1,
            report_time=ms_to_datetime(device.get("reportTime")),
            device=Device.from_json(device) if device else None,
            sim_plugin=SimPlugin.from_json(data.get("simPlugin")),
            raw=data,
        )


@dataclass(slots=True)
class DashcamStatus:
    """getDashcamStatus (model ``DashcamStatus`` in the app)."""

    status: int | None
    allow_pull_alive: bool
    network_level: int | None

    @classmethod
    def from_json(cls, data: dict[str, Any] | None) -> DashcamStatus:
        data = data or {}
        level = _int(data.get("deviceNetworkLevel"))
        return cls(
            status=_int(data.get("status")),
            allow_pull_alive=_int(data.get("allowPullAlive")) == 1,
            network_level=None if level is None or level < 0 else level,
        )

    @property
    def state(self) -> str:
        if self.status is None:
            return "unknown"
        return STATUS_NAMES.get(self.status, f"status_{self.status}")

    @property
    def is_awake(self) -> bool:
        return self.status in (STATUS_ONLINE, STATUS_ONLINE_PARKING)

    @property
    def needs_wake_up(self) -> bool:
        return self.status in (STATUS_SLEEP, STATUS_LOW_POWER_STANDBY)

    @property
    def is_reachable(self) -> bool:
        return self.is_awake or self.needs_wake_up


@dataclass(slots=True)
class Position:
    """getPosition."""

    status: int | None
    latitude: float | None
    longitude: float | None
    updated: datetime | None
    park_picture_url: str | None
    park_picture_updated: datetime | None
    parking_photo_switch: bool | None
    raw: dict[str, Any] = field(repr=False, default_factory=dict)

    @classmethod
    def from_json(cls, data: dict[str, Any] | None) -> Position:
        data = data or {}
        pos = data.get("position") or {}
        switch = _int(pos.get("parkingPhotoSwitch"))
        return cls(
            status=_int(data.get("status")),
            latitude=_float(pos.get("coordinatesLat")),
            longitude=_float(pos.get("coordinatesLng")),
            updated=ms_to_datetime(pos.get("lastUpdateTime")),
            park_picture_url=pos.get("parkPicUrl"),
            park_picture_updated=ms_to_datetime(pos.get("parkPicLastUpdateTime")),
            parking_photo_switch=None if switch is None else switch == 1,
            raw=data,
        )

    @property
    def vehicle_state(self) -> str | None:
        """never_connected / running / parked / offline."""
        if self.status is None:
            return None
        return VEHICLE_STATES.get(self.status, f"status_{self.status}")

    @property
    def has_fix(self) -> bool:
        return (
            self.latitude is not None
            and self.longitude is not None
            and not (self.latitude == 0 and self.longitude == 0)
        )


@dataclass(slots=True)
class AlarmAttachment:
    """One entry of the alarm ``attachment`` list (cloud file reference)."""

    key: str
    file_id: str


@dataclass(slots=True)
class Alarm:
    """An event of the "alarm center" (getDeviceAlarmList)."""

    alarm_id: str
    alarm_type: int | None
    event_status: int | None
    happened: datetime | None
    latitude: float | None
    longitude: float | None
    picture_url: str | None
    video_url: str | None
    cover_url: str | None
    fence_name: str | None
    attachments: list[AlarmAttachment]
    raw: dict[str, Any] = field(repr=False, default_factory=dict)

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Alarm:
        attachments = [
            AlarmAttachment(key=str(item.get("key")), file_id=str(item.get("userspaceFileId")))
            for item in _json_list(data.get("attachment"))
            if isinstance(item, dict) and item.get("userspaceFileId")
        ]
        return cls(
            alarm_id=str(data.get("id")),
            # "alramType" is the server's own spelling.
            alarm_type=_int(data.get("alramType", data.get("alarmType"))),
            event_status=_int(data.get("eventStatus")),
            happened=ms_to_datetime(data.get("createTimestamp") or data.get("createTime") or data.get("happenTime")),
            latitude=_float(data.get("coordinatesLat")),
            longitude=_float(data.get("coordinatesLng")),
            picture_url=data.get("pictureUrl"),
            video_url=data.get("videoUrl"),
            cover_url=data.get("coverUrl"),
            fence_name=data.get("fenceName"),
            attachments=attachments,
            raw=data,
        )

    @property
    def type_name(self) -> str:
        """Stable snake_case name of the alarm type."""
        if self.alarm_type is None:
            return "unknown"
        return ALARM_TYPES.get(self.alarm_type, f"type_{self.alarm_type}")

    @property
    def status_name(self) -> str | None:
        """State of a collision alarm (suspected / cancelled / confirmed)."""
        if self.event_status is None or self.alarm_type != 101:
            return None
        return COLLISION_STATUS.get(self.event_status, f"status_{self.event_status}")

    @property
    def created_ms(self) -> int:
        """Creation time in ms: the paging cursor of getDeviceAlarmListV2."""
        return _int(self.raw.get("createTimestamp")) or _int(self.raw.get("createTime")) or 0

    @property
    def upload_state(self) -> int | None:
        """Cloud upload state (``sychronized``, sic): >=1 done, -1 stopped."""
        return _int(self.raw.get("sychronized", self.raw.get("qiniuSychronized")))

    @property
    def has_media(self) -> bool:
        return bool(self.picture_url or self.video_url or self.cover_url or self.attachments)

    @property
    def updated_ms(self) -> int:
        return _int(self.raw.get("updateTimestamp")) or _int(self.raw.get("updateTime")) or 0


@dataclass(slots=True)
class CloudFile:
    """getFileDetails entry: pre-signed download URLs of a cloud file."""

    file_id: str
    file_name: str | None
    file_type: int | None
    main_url: str | None
    main_size: int | None
    cover_url: str | None
    video_codec: str | None
    start: datetime | None
    raw: dict[str, Any] = field(repr=False, default_factory=dict)

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> CloudFile:
        return cls(
            file_id=str(data.get("fileId")),
            file_name=data.get("fileOrigName") or data.get("fileName"),
            file_type=_int(data.get("fileType")),
            main_url=data.get("mainUrl"),
            main_size=_int(data.get("mainSize")),
            cover_url=data.get("videoCoverUrl"),
            video_codec=data.get("videoCodec"),
            start=ms_to_datetime(data.get("fileStartTs")),
            raw=data,
        )


@dataclass(slots=True)
class LostStatus:
    """getLostStatus (anti-theft tracking mode)."""

    lost: bool
    session_id: str | None
    remaining_count: int | None  # tracking sessions left this month

    @classmethod
    def from_json(cls, data: dict[str, Any] | None) -> LostStatus:
        data = data or {}
        return cls(
            lost=bool(data.get("lost")),
            session_id=data.get("lostSessionId"),
            remaining_count=_int(data.get("remainingCount")),
        )


@dataclass(slots=True)
class DeviceSwitch:
    """getDeviceSwitch: cloud upload settings of parking events."""

    monitor_video_upload: bool | None
    details: list[dict[str, Any]]

    @classmethod
    def from_json(cls, data: dict[str, Any] | None) -> DeviceSwitch:
        data = data or {}
        value = data.get("monitorVedioUpload")  # sic
        return cls(
            monitor_video_upload=None if value is None else bool(value),
            details=[d for d in data.get("details") or [] if isinstance(d, dict)],
        )

    def cameras(self, event: int) -> list[str]:
        """Videos uploaded for an event; like in the app, all of them when never chosen."""
        for detail in self.details:
            if detail.get("eventType") == event:
                return list(detail.get("resourceKeys") or [])
        return list(UPLOAD_CAMERAS.values())

    def details_with(self, event: int, key: str, enabled: bool) -> list[dict[str, Any]]:
        """Details to send to change one camera of one event."""
        wanted = {code: self.cameras(code) for code in UPLOAD_EVENTS.values()}
        wanted[event] = [k for k in wanted[event] if k != key] + ([key] if enabled else [])
        others = [d for d in self.details if d.get("eventType") not in wanted]
        return [{"eventType": code, "resourceKeys": keys} for code, keys in wanted.items()] + others


@dataclass(slots=True)
class Geofence:
    """getFence: area whose boundary raises an alarm in the cloud."""

    latitude: float
    longitude: float
    radius_km: int
    enabled: bool = True
    address: str = ""
    name: str = ""

    @classmethod
    def from_json(cls, data: dict[str, Any] | None) -> Geofence | None:
        data = data or {}
        latitude, longitude = _float(data.get("coordinatesLat")), _float(data.get("coordinatesLng"))
        if latitude is None or longitude is None:
            return None
        radius = _float(data.get("radius")) or 1
        if _int(data.get("radiusUnit")) == FENCE_UNIT_MILES:
            radius /= 0.621371
        return cls(
            latitude=latitude,
            longitude=longitude,
            radius_km=max(1, round(radius)),
            enabled=bool(data.get("status")),
            address=data.get("address") or "",
            name=data.get("poi") or "",
        )

    def to_json(self, device_id: str) -> dict[str, Any]:
        return {
            "deviceId": device_id,
            "coordinatesLat": self.latitude,
            "coordinatesLng": self.longitude,
            "radius": self.radius_km,
            "radiusUnit": FENCE_UNIT_KM,
            "address": self.address,
            "poi": self.name,
        }


@dataclass(slots=True)
class TutkToken:
    """getTutkToken: credentials of a live-view P2P session."""

    uid: str
    token: str
    region: str | None
    remaining_ms: int | None

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> TutkToken:
        return cls(
            uid=str(data.get("tutkUID") or ""),
            token=str(data.get("tutkToken") or ""),
            region=data.get("region"),
            remaining_ms=_int(data.get("remainingTs")),
        )


@dataclass(slots=True)
class WebsocketInfo:
    """getWebsocketAddressForApp."""

    address: str
    token: str
    aes_key: str

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> WebsocketInfo:
        return cls(
            address=str(data.get("websocketAddress") or ""),
            token=str(data.get("websocketToken") or ""),
            aes_key=str(data.get("websocketAesKey") or ""),
        )


@dataclass(slots=True)
class Firmware:
    """checkNewRomFromApp."""

    new_version: bool
    version: str | None
    sub_version: str | None
    description: str | None
    release_time: datetime | None
    forced: bool

    @classmethod
    def from_json(cls, data: dict[str, Any] | None) -> Firmware | None:
        if not data:
            return None
        return cls(
            new_version=bool(data.get("newVersion")),
            version=data.get("version"),
            sub_version=data.get("subVersion"),
            description=data.get("desc"),
            release_time=ms_to_datetime(data.get("releaseTime")),
            forced=bool(data.get("forced")),
        )


@dataclass(slots=True)
class NotifyMessage:
    """A message of the account message center (model ``NotifyMsg`` in the app).

    ``body`` is a JSON document in a string; its ``triggerType`` tells the kind
    of message within ``notify_type``.
    """

    message_id: str
    notify_type: int | None
    trigger_type: int | None
    device_id: str | None
    created: datetime | None
    body: dict[str, Any]
    raw: dict[str, Any] = field(repr=False, default_factory=dict)

    @classmethod
    def from_json(cls, data: Any) -> NotifyMessage | None:
        if not isinstance(data, dict) or data.get("id") is None:
            return None
        body = data.get("body")
        if isinstance(body, str):
            try:
                body = json.loads(body)
            except ValueError:
                body = None
        if not isinstance(body, dict):
            body = {}
        device = body.get("offlineDeviceDTO")
        device_id = data.get("deviceId") or body.get("deviceId")
        if not device_id and isinstance(device, dict):
            device_id = device.get("deviceId")
        return cls(
            message_id=str(data["id"]),
            notify_type=_int(data.get("type")),
            trigger_type=_int(body.get("triggerType")),
            device_id=str(device_id) if device_id else None,
            created=ms_to_datetime(data.get("createTimeStamp")),
            body=body,
            raw=data,
        )
