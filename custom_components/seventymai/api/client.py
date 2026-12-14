"""Asynchronous client of the 70mai cloud (4G dashcams)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
import json
import logging
import time
from typing import Any
import uuid as uuid_lib

import aiohttp

from . import const
from .const import Region
from .exceptions import MaiApiError, MaiAuthError, MaiConnectionError, MaiTokenInvalidError
from .models import (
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
    WebsocketInfo,
)
from .signing import hash_password, sign_login, sign_request

_LOGGER = logging.getLogger(__name__)

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=20)
DOWNLOAD_TIMEOUT = aiohttp.ClientTimeout(total=300, sock_read=60)

# Errors whose message mentions the signature: try the alternative secret.
_SIGN_ERROR_HINTS = ("sig", "签名")
# A token rejected less than this after it last worked was taken over by
# another login (usually the mobile app); an older one has simply expired.
TAKEOVER_WINDOW_SECONDS = 900.0


_REDACT_HINTS = ("token", "pwd", "password", "secret", "sig", "license", "authkey", "aeskey", "publickey", "imei")
_DEBUG_BODY_LIMIT = 4000


def redact(value: Any) -> Any:
    """Copy of a response with credentials blanked, for debug logs."""
    if isinstance(value, dict):
        return {
            key: "**" if any(hint in str(key).lower() for hint in _REDACT_HINTS) else redact(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value


def new_install_uuid() -> str:
    """UUID identifying this "phone" towards the cloud (stable per entry)."""
    return str(uuid_lib.uuid4()).upper()


def time_offset(when: datetime | None = None) -> dict[str, int]:
    """``timeOffset`` of the status-history calls, in quarter hours.

    The app sends Calendar.ZONE_OFFSET and DST_OFFSET separately. ``when``
    should carry a real time zone (zoneinfo) for the DST part to be known.
    """
    when = when or datetime.now().astimezone()
    if when.tzinfo is None:
        when = when.astimezone()
    total = when.utcoffset() or timedelta(0)
    dst = when.dst() or timedelta(0)
    return {
        "dstOffset": int(dst.total_seconds() // 900),
        "timezoneOffset": int((total - dst).total_seconds() // 900),
    }


@dataclass(slots=True)
class VoltageReading:
    """Latest supply voltage reported by the 4G module."""

    volts: float
    timestamp_ms: int
    series: str | None  # running / parked / off (see const.VOLTAGE_SERIES)


class MaiClient:
    """Client of the 70mai cloud API.

    All requests are serialized with a lock: the cloud allows a single
    session per account and two concurrent logins would invalidate each
    other.
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        email: str,
        password: str,
        *,
        region: Region = Region.EU,
        install_uuid: str | None = None,
        base_url: str | None = None,
        channel: int | None = None,
        token: str | None = None,
        on_token_change: Callable[[str | None], None] | None = None,
    ) -> None:
        self._session = session
        self._email = email.strip()
        self._password = password
        self.region = region
        self.base_url = (base_url or const.REGION_HOSTS[region]).rstrip("/")
        self.channel = channel or const.REGION_CHANNELS[region]
        self.uuid = install_uuid or new_install_uuid()
        self.token: str | None = token
        self.user_id: int | None = None
        self._secret_index = 0
        self._time_offset_ms = 0
        self._lock = asyncio.Lock()
        self._last_ts = 0
        self._on_token_change = on_token_change
        self.conf_file_url: str | None = None
        self._alarm_list_v2: bool | None = None
        self._voltage_key_list: bool | None = None
        self.relogin_backoff = 0.0
        self._relogin_blocked_until = 0.0
        self._last_ok = -TAKEOVER_WINDOW_SECONDS

    # ------------------------------------------------------------------ #
    # transport
    # ------------------------------------------------------------------ #

    @property
    def _secret(self) -> str:
        return const.SIGN_SECRETS[self._secret_index]

    def _now_ms(self) -> int:
        """Server-aligned, strictly increasing millisecond timestamp."""
        ts = int(time.time() * 1000) + self._time_offset_ms
        if ts <= self._last_ts:
            ts = self._last_ts + 1
        self._last_ts = ts
        return ts

    async def _raw_post(self, path: str, body: dict[str, Any] | None) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        try:
            async with self._session.post(
                url,
                data=json.dumps(body) if body is not None else None,
                headers=const.DEFAULT_HEADERS,
                timeout=REQUEST_TIMEOUT,
            ) as resp:
                text = await resp.text()
                if resp.status >= 500:
                    raise MaiConnectionError(f"{path}: HTTP {resp.status}")
                if resp.status >= 400:
                    raise MaiApiError(path, resp.status, text[:200])
        except (aiohttp.ClientError, TimeoutError) as err:
            raise MaiConnectionError(f"{path}: {err}") from err
        try:
            data = json.loads(text)
        except ValueError as err:
            raise MaiConnectionError(f"{path}: invalid JSON response") from err
        if not isinstance(data, dict):
            raise MaiConnectionError(f"{path}: unexpected response")
        return data

    def _signed_body(self, extra: dict[str, Any] | None, with_token: bool = True) -> dict[str, Any]:
        ts = self._now_ms()
        token = self.token if with_token else None
        body: dict[str, Any] = {"uuid": self.uuid, "channel": self.channel, "ts": ts}
        if with_token:
            body["token"] = token
        if extra:
            body.update(extra)
        body["sig"] = sign_request(token, self.uuid, self.channel, ts, self._secret)
        return body

    @staticmethod
    def _is_token_error(data: dict[str, Any]) -> bool:
        if data.get("errorCode") == const.ERR_TOKEN_INVALID:
            return True
        return "token" in str(data.get("errorMessage") or "").lower()

    @staticmethod
    def _is_sign_error(data: dict[str, Any]) -> bool:
        message = str(data.get("errorMessage") or "").lower()
        return any(hint in message for hint in _SIGN_ERROR_HINTS)

    @property
    def relogin_blocked_until(self) -> float:
        """Monotonic time before which no automatic login is attempted."""
        return self._relogin_blocked_until

    async def _call(self, path: str, extra: dict[str, Any] | None = None) -> Any:
        """Signed, authenticated call returning ``resultBodyObject``.

        Logs in when there is no token. The cloud allows one session per
        account: when a token that worked moments ago is rejected, someone
        logged in elsewhere (usually the mobile app), so the client stays out
        for ``relogin_backoff`` seconds to leave the session to the app. A
        stale token (e.g. the one saved before a restart) is replaced at once.
        """
        async with self._lock:
            if not self.token:
                if time.monotonic() < self._relogin_blocked_until:
                    raise MaiTokenInvalidError("session in use elsewhere, waiting before logging in again")
                await self._login_locked()
            data = await self._raw_post(path, self._signed_body(extra))
            if data.get("error") and self._is_token_error(data):
                self._set_token(None)
                now = time.monotonic()
                if now - self._last_ok < TAKEOVER_WINDOW_SECONDS and self.relogin_backoff > 0:
                    self._relogin_blocked_until = now + self.relogin_backoff
                    _LOGGER.info(
                        "70mai session taken over by another login (the app?): logging in again in %d s",
                        self.relogin_backoff,
                    )
                    raise MaiTokenInvalidError(str(data.get("errorMessage")))
                _LOGGER.debug("Token rejected on %s, logging in again", path)
                await self._login_locked()
                data = await self._raw_post(path, self._signed_body(extra))
                if data.get("error") and self._is_token_error(data):
                    self._set_token(None)
                    raise MaiTokenInvalidError(str(data.get("errorMessage")))
            if not data.get("error"):
                self._last_ok = time.monotonic()
        if data.get("error"):
            _LOGGER.debug("%s failed: %s %s", path, data.get("errorCode"), data.get("errorMessage"))
            raise MaiApiError(path, data.get("errorCode"), data.get("errorMessage"))
        result = data.get("resultBodyObject")
        if _LOGGER.isEnabledFor(logging.DEBUG):
            text = json.dumps(redact(result), ensure_ascii=False, default=str)
            _LOGGER.debug("%s -> %s", path, text[:_DEBUG_BODY_LIMIT])
        return result

    def _set_token(self, token: str | None) -> None:
        if token != self.token:
            self.token = token
            if self._on_token_change:
                self._on_token_change(token)

    # ------------------------------------------------------------------ #
    # authentication
    # ------------------------------------------------------------------ #

    async def sync_time(self) -> None:
        """Align request timestamps with the server clock (getTs)."""
        try:
            data = await self._raw_post(const.EP_GET_TS, None)
        except MaiConnectionError:
            return
        server_ms = data.get("resultBodyObject")
        if isinstance(server_ms, int) and server_ms > 0:
            self._time_offset_ms = server_ms - int(time.time() * 1000)

    async def login(self) -> None:
        """Log in with email and password."""
        async with self._lock:
            await self._login_locked()

    async def _login_locked(self) -> None:
        if not self._time_offset_ms:
            await self.sync_time()
        last_error: dict[str, Any] = {}
        for index in range(len(const.SIGN_SECRETS)):
            self._secret_index = index
            ts = self._now_ms()
            password_hash = hash_password(self._password, self._secret)
            body = {
                "email": self._email,
                "ts": ts,
                "passWord": password_hash,
                "channel": self.channel,
                "uuid": self.uuid,
                "deviceType": const.LOGIN_DEVICE_TYPE,
                "sig": sign_login(const.LOGIN_DEVICE_TYPE, self._email, password_hash, ts, self._secret),
            }
            data = await self._raw_post(const.EP_LOGIN, body)
            result = data.get("resultBodyObject")
            if not data.get("error") and isinstance(result, dict) and result.get("token"):
                self.user_id = result.get("userID")
                self._set_token(str(result["token"]))
                if result.get("confFileUrl"):
                    self.conf_file_url = str(result["confFileUrl"])
                return
            last_error = data
            if not self._is_sign_error(data):
                break
        self._secret_index = 0
        raise MaiAuthError(f"Login failed: [{last_error.get('errorCode')}] {last_error.get('errorMessage')}")

    async def logout(self) -> None:
        if not self.token:
            return
        try:
            await self._raw_post(const.EP_LOGOUT, self._signed_body(None))
        finally:
            self._set_token(None)

    # ------------------------------------------------------------------ #
    # account
    # ------------------------------------------------------------------ #

    async def get_devices(self) -> list[Device]:
        """All devices bound to the account (paginated on bindTime)."""
        devices: dict[str, Device] = {}
        last_bind: int | None = None
        for _ in range(20):
            page = await self._call(const.EP_DEVICES, {"lastBindTime": last_bind, "pageCount": 50})
            if not isinstance(page, list) or not page:
                break
            new = 0
            for item in page:
                if isinstance(item, dict) and item.get("deviceId"):
                    device = Device.from_json(item)
                    if device.device_id not in devices:
                        devices[device.device_id] = device
                        new += 1
            binds = [d.bind_time for d in devices.values() if d.bind_time]
            if not new or len(page) < 50 or not binds:
                break
            next_bind = min(binds)
            if next_bind == last_bind:
                break
            last_bind = next_bind
        return list(devices.values())

    async def get_server_host(self) -> str | None:
        """API host assigned to the account by the cloud configuration file.

        The app downloads a file whose first 32 characters are a signature
        followed by a JSON document ``{"server": {"host": ...}}``. The URL
        comes with the login answer or from getDeviceConfFileUrl.
        """
        url = self.conf_file_url
        if not url:
            result = await self._call(const.EP_CONF_FILE_URL)
            if isinstance(result, dict):
                result = result.get("url") or result.get("confFileUrl")
            url = result if isinstance(result, str) else None
        if not url or not url.startswith("https://"):
            return None
        try:
            async with self._session.get(url, timeout=REQUEST_TIMEOUT) as resp:
                if resp.status != 200:
                    return None
                text = await resp.text()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise MaiConnectionError(f"configuration file: {err}") from err
        for candidate in (text[32:], text):
            try:
                conf = json.loads(candidate)
            except ValueError:
                continue
            host = (conf.get("server") or {}).get("host") if isinstance(conf, dict) else None
            if isinstance(host, str) and host.startswith("https://"):
                return host.rstrip("/")
        return None

    async def get_country_code(self) -> str | None:
        result = await self._call(const.EP_COUNTRY_CODE)
        return result.get("countryCode") if isinstance(result, dict) else None

    async def get_websocket_info(self, device_id: str) -> WebsocketInfo:
        result = await self._call(const.EP_WEBSOCKET_ADDRESS, {"deviceId": device_id})
        if not isinstance(result, dict) or not result.get("websocketAddress"):
            raise MaiApiError(const.EP_WEBSOCKET_ADDRESS, None, "no websocket address")
        return WebsocketInfo.from_json(result)

    # ------------------------------------------------------------------ #
    # dashcam
    # ------------------------------------------------------------------ #

    async def get_dashcam_detail(self, device_id: str) -> DashcamDetail:
        return DashcamDetail.from_json(await self._call(const.EP_DASHCAM_DETAIL, {"deviceId": device_id}))

    async def get_dashcam_status(self, device_id: str) -> DashcamStatus:
        return DashcamStatus.from_json(await self._call(const.EP_DASHCAM_STATUS, {"deviceId": device_id}))

    async def get_position(self, device_id: str) -> Position:
        return Position.from_json(await self._call(const.EP_POSITION, {"deviceId": device_id}))

    async def get_supported_features(self, device_id: str) -> dict[str, Any]:
        result = await self._call(const.EP_SUPPORTED_FEATURES, {"deviceId": device_id})
        features = result.get("supportedFeatures") if isinstance(result, dict) else None
        return features if isinstance(features, dict) else {}

    async def get_lost_status(self, device_id: str) -> LostStatus:
        return LostStatus.from_json(await self._call(const.EP_LOST_STATUS, {"deviceId": device_id}))

    async def set_lost_mode(self, device_id: str, enabled: bool) -> LostStatus:
        """Turn the anti-theft tracking mode on or off.

        Turning it on fails with ``remainingCount`` null or negative when the
        monthly tracking quota is used up.
        """
        result = await self._call(const.EP_LOST_ON if enabled else const.EP_LOST_OFF, {"deviceId": device_id})
        status = LostStatus.from_json(result if isinstance(result, dict) else None)
        if enabled and isinstance(result, dict) and (status.remaining_count is None or status.remaining_count < 0):
            raise MaiApiError(const.EP_LOST_ON, None, "monthly vehicle tracking limit reached")
        return status

    async def get_device_switch(self, device_id: str) -> DeviceSwitch:
        return DeviceSwitch.from_json(await self._call(const.EP_SWITCH_GET, {"deviceId": device_id}))

    async def set_device_switch(
        self, device_id: str, monitor_video_upload: bool, details: list[dict[str, Any]]
    ) -> None:
        await self._call(
            const.EP_SWITCH_SET,
            {"deviceId": device_id, "monitorVedioUpload": monitor_video_upload, "details": details},
        )

    async def get_fence(self, device_id: str) -> Geofence | None:
        result = await self._call(const.EP_FENCE_GET, {"deviceId": device_id})
        return Geofence.from_json(result) if isinstance(result, dict) else None

    async def _fence_command(self, path: str, body: dict[str, Any]) -> None:
        if await self._call(path, body) is False:
            raise MaiApiError(path, None, "refused by the 70mai cloud")

    async def create_fence(self, device_id: str, fence: Geofence) -> None:
        await self._fence_command(const.EP_FENCE_CREATE, fence.to_json(device_id))

    async def update_fence(self, device_id: str, fence: Geofence) -> None:
        await self._fence_command(const.EP_FENCE_UPDATE, {**fence.to_json(device_id), "status": fence.enabled})

    async def set_fence_status(self, device_id: str, enabled: bool) -> None:
        await self._fence_command(const.EP_FENCE_STATUS, {"deviceId": device_id, "status": enabled})

    async def delete_fence(self, device_id: str) -> None:
        await self._fence_command(const.EP_FENCE_DELETE, {"deviceId": device_id})

    async def supports_out_power(self, device_id: str) -> bool:
        return bool(await self._call(const.EP_OUT_POWER, {"deviceId": device_id}))

    async def get_battery_voltage(self, device_id: str, when: datetime | None = None) -> VoltageReading | None:
        """Latest supply voltage of a day (vehicle battery seen by the 4G module).

        The history is split in series by vehicle state (1.2 running, 1.3
        parked, 1.4 dashcam off); the most recent sample of any series wins.
        """
        when = when or datetime.now().astimezone()
        base = {
            "deviceId": device_id,
            "year": when.year,
            "month": when.month,
            "day": when.day,
            "smartType": 51,
            "timeOffset": time_offset(when),
        }
        buckets: list[Any] = []
        if self._voltage_key_list is not False:
            try:
                result = await self._call(
                    const.EP_STATUS_HISTORY_KEYS, {**base, "keyIndexList": list(const.VOLTAGE_SERIES)}
                )
            except MaiApiError as err:
                _LOGGER.debug("Status history by key list unavailable: %s", err)
                self._voltage_key_list = False
            else:
                self._voltage_key_list = True
                buckets = result if isinstance(result, list) else []
        if self._voltage_key_list is False:
            for key in const.VOLTAGE_SERIES:
                try:
                    result = await self._call(const.EP_STATUS_HISTORY, {**base, "keyIndex": key})
                except MaiApiError as err:
                    _LOGGER.debug("Status history %s unavailable: %s", key, err)
                    continue
                if isinstance(result, list):
                    buckets.extend({"keyIndex": key, **b} for b in result if isinstance(b, dict))
        best: VoltageReading | None = None
        for bucket in buckets:
            if not isinstance(bucket, dict) or bucket.get("latest") is None:
                continue
            try:
                volts = float(bucket["latest"]) / 1000
                ts = int(bucket.get("latestTs") or bucket.get("maxTs") or 0)
            except (TypeError, ValueError):
                continue
            if volts <= 0:
                continue
            if best is None or ts > best.timestamp_ms:
                best = VoltageReading(volts, ts, const.VOLTAGE_SERIES.get(str(bucket.get("keyIndex"))))
        return best

    async def check_firmware(self, device: Device) -> Firmware | None:
        result = await self._call(
            const.EP_CHECK_ROM,
            {
                "deviceId": device.device_id,
                "deviceModule": device.module,
                "deviceCategory": device.type,
                "baseVersion": "0.0.0",
                "deviceType": device.type,
                "deviceChannel": device.channel,
                "baseSubversion": "0",
                "masterDeviceId": None,
                "masterDeviceCategory": None,
                "lang": "en",
            },
        )
        return Firmware.from_json(result if isinstance(result, dict) else None)

    # ------------------------------------------------------------------ #
    # message center
    # ------------------------------------------------------------------ #

    async def get_notify_messages(self, notify_type: int, *, count: int = 20) -> list[NotifyMessage]:
        """Newest messages of one type in the message center of the account.

        getAccountNotifyList pages backwards from ``lastTime``; without it the
        server returns the newest ``count`` messages.
        """
        result = await self._call(const.EP_NOTIFY_LIST, {"notifyType": notify_type, "count": count})
        items = result.get("list") if isinstance(result, dict) else result
        if not isinstance(items, list):
            return []
        return [message for item in items if (message := NotifyMessage.from_json(item)) is not None]

    # ------------------------------------------------------------------ #
    # alarm center
    # ------------------------------------------------------------------ #

    async def get_alarms(
        self,
        device_id: str,
        *,
        begin_ms: int | None = None,
        end_ms: int | None = None,
        alarm_types: list[int] | None = None,
        page_count: int = 100,
        max_pages: int = 5,
    ) -> list[Alarm]:
        """Alarms between ``begin_ms`` and ``end_ms``, newest first.

        getDeviceAlarmListV2 pages backwards: ``createTime`` is a cursor and
        the server returns the alarms created before it. The app stops on a
        short page, when it passes the start of the range or after 5 pages.
        """
        if self._alarm_list_v2 is not False:
            try:
                alarms = await self._get_alarms_v2(device_id, begin_ms, end_ms, alarm_types, page_count, max_pages)
            except MaiApiError as err:
                if self._alarm_list_v2:
                    raise
                _LOGGER.debug("getDeviceAlarmListV2 unavailable, using getDeviceAlarmList: %s", err)
                self._alarm_list_v2 = False
            else:
                self._alarm_list_v2 = True
                return alarms
        extra: dict[str, Any] = {"deviceId": device_id, "pageCount": page_count}
        if begin_ms is not None:
            extra["beginTime"] = begin_ms
        if end_ms is not None:
            extra["createTime"] = end_ms
        if alarm_types:
            extra["alramTypes"] = alarm_types  # sic
        result = await self._call(const.EP_ALARM_LIST, extra)
        return self._parse_alarms(result, begin_ms, alarm_types)

    async def _get_alarms_v2(
        self,
        device_id: str,
        begin_ms: int | None,
        end_ms: int | None,
        alarm_types: list[int] | None,
        page_count: int,
        max_pages: int,
    ) -> list[Alarm]:
        # A little in the future, so that nothing created "now" is missed.
        cursor = end_ms if end_ms is not None else self._now_ms() + 60_000
        found: dict[str, Alarm] = {}
        for _ in range(max(1, max_pages)):
            extra: dict[str, Any] = {"deviceId": device_id, "pageCount": page_count, "createTime": cursor}
            if alarm_types:
                extra["alramTypes"] = alarm_types  # sic
            page = self._parse_alarms(await self._call(const.EP_ALARM_LIST_V2, extra), None, None)
            for alarm in page:
                found.setdefault(alarm.alarm_id, alarm)
            oldest = min((a.created_ms for a in page if a.created_ms), default=0)
            if len(page) < page_count or not oldest or oldest >= cursor:
                break
            if begin_ms is not None and oldest < begin_ms:
                break
            cursor = oldest
        alarms = [
            a
            for a in found.values()
            if (begin_ms is None or not a.created_ms or a.created_ms >= begin_ms)
            and (not alarm_types or a.alarm_type in alarm_types)
        ]
        alarms.sort(key=lambda a: a.created_ms, reverse=True)
        return alarms

    @staticmethod
    def _parse_alarms(result: Any, begin_ms: int | None, alarm_types: list[int] | None) -> list[Alarm]:
        if not isinstance(result, list):
            return []
        alarms = [Alarm.from_json(item) for item in result if isinstance(item, dict) and item.get("id")]
        return [
            a
            for a in alarms
            if (begin_ms is None or not a.created_ms or a.created_ms >= begin_ms)
            and (not alarm_types or a.alarm_type in alarm_types)
        ]

    async def delete_alarm(self, device_id: str, alarm_id: str) -> None:
        await self._call(const.EP_ALARM_DELETE, {"deviceId": device_id, "alarmId": alarm_id})

    async def get_alarm(self, device_id: str, alarm_id: str) -> Alarm | None:
        result = await self._call(const.EP_ALARM, {"deviceId": device_id, "alarmId": alarm_id})
        return Alarm.from_json(result) if isinstance(result, dict) and result.get("id") else None

    async def get_file_details(self, file_ids: list[str]) -> list[CloudFile]:
        if not file_ids:
            return []
        result = await self._call(const.EP_FILE_DETAILS, {"fileIds": file_ids})
        if not isinstance(result, list):
            return []
        return [CloudFile.from_json(item) for item in result if isinstance(item, dict)]

    async def get_userspace_brief(self) -> dict[str, Any]:
        result = await self._call(const.EP_USERSPACE_BRIEF)
        return result if isinstance(result, dict) else {}

    async def download(self, url: str, dest: str) -> int:
        """Download a pre-signed cloud URL to ``dest`` (written atomically).

        Blocking file I/O runs in the default executor.
        """
        loop = asyncio.get_running_loop()
        tmp = f"{dest}.part"
        size = 0
        try:
            async with self._session.get(url, timeout=DOWNLOAD_TIMEOUT) as resp:
                if resp.status != 200:
                    raise MaiApiError("download", resp.status, resp.reason)
                handle = await loop.run_in_executor(None, open, tmp, "wb")
                try:
                    async for chunk in resp.content.iter_chunked(1 << 16):
                        size += len(chunk)
                        await loop.run_in_executor(None, handle.write, chunk)
                finally:
                    await loop.run_in_executor(None, handle.close)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise MaiConnectionError(f"download failed: {err}") from err
        await loop.run_in_executor(None, _replace, tmp, dest)
        return size

    # ------------------------------------------------------------------ #
    # live view control plane
    # ------------------------------------------------------------------ #

    async def get_user_id(self) -> int | None:
        """Account user id: from the login answer, else from getAllUserInfo."""
        if self.user_id is None:
            self.user_id = _find_user_id(await self._call(const.EP_USER_INFO))
        return self.user_id

    async def get_tutk_token(self, device_id: str) -> TutkToken:
        result = await self._call(const.EP_TUTK_TOKEN, {"deviceId": device_id})
        if not isinstance(result, dict) or not result.get("tutkUID"):
            raise MaiApiError(const.EP_TUTK_TOKEN, None, "no TUTK credentials")
        return TutkToken.from_json(result)

    async def living(self, device_id: str, elapsed_ms: int) -> int | None:
        """Live-view heartbeat; returns the remaining live quota (ms)."""
        result = await self._call(const.EP_LIVING, {"deviceId": device_id, "time": int(elapsed_ms)})
        if isinstance(result, dict) and result.get("remainingTs") is not None:
            return int(result["remainingTs"])
        return None


def _find_user_id(data: Any, depth: int = 0) -> int | None:
    if not isinstance(data, dict) or depth > 3:
        return None
    for key in ("userID", "userId", "userid"):
        try:
            return int(data[key])
        except (KeyError, TypeError, ValueError):
            continue
    for value in data.values():
        if (found := _find_user_id(value, depth + 1)) is not None:
            return found
    return None


def _replace(src: str, dest: str) -> None:
    import os

    os.replace(src, dest)
