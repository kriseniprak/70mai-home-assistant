"""Data coordinator of the 70mai Dashcam 4G integration."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    MaiAuthError,
    MaiClient,
    MaiConnectionError,
    MaiError,
    MaiTokenInvalidError,
    MaiWebSocket,
    Region,
    const as api_const,
)
from .api.models import (
    Alarm,
    DashcamDetail,
    DashcamStatus,
    Device,
    DeviceSwitch,
    Firmware,
    Geofence,
    LostStatus,
    Position,
)
from .const import (
    CONF_BASE_URL,
    CONF_DOWNLOAD_MEDIA,
    CONF_DOWNLOAD_VIDEOS,
    CONF_IMAGE_DIR,
    CONF_MEDIA_DIR,
    CONF_REGION,
    CONF_REQUIRE_MOUNT,
    CONF_RETENTION_DAYS,
    CONF_SCAN_INTERVAL,
    CONF_UUID,
    DEFAULT_DOWNLOAD_MEDIA,
    DEFAULT_DOWNLOAD_VIDEOS,
    DEFAULT_REQUIRE_MOUNT,
    DEFAULT_RETENTION_DAYS,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    EVENT_ALARM,
    EVENT_MEDIA_SAVED,
    FIRMWARE_REFRESH,
    INITIAL_ALARM_LOOKBACK,
    MEDIA_PENDING_WINDOW,
    MESSAGES_RETRY,
    NOTIFY_SIM,
    SLOW_REFRESH,
    STORAGE_VERSION,
    alarm_type_name,
)
from .media import AlarmMediaArchive, default_media_dir, media_source_uri
from .settings import PARKING_MODES

if TYPE_CHECKING:
    from .live import LiveManager
    from .notifications import NotificationManager
    from .settings import SettingsManager

_LOGGER = logging.getLogger(__name__)

RELOGIN_BACKOFF_SECONDS = 600
MAX_SEEN_ALARMS = 500
ALARMS_PER_POLL = 20


def signal_new_alarm(entry_id: str, device_id: str) -> str:
    return f"{DOMAIN}_{entry_id}_{device_id}_new_alarm"


@dataclass
class RealtimePosition:
    """Position pushed by the WebSocket while lost mode is on."""

    latitude: float
    longitude: float
    updated: datetime | None
    address: str | None = None


@dataclass
class DeviceState:
    """Everything known about one dashcam."""

    device: Device
    detail: DashcamDetail | None = None
    status: DashcamStatus | None = None
    position: Position | None = None
    realtime_position: RealtimePosition | None = None
    lost: LostStatus | None = None
    switch: DeviceSwitch | None = None
    geofence: Geofence | None = None
    out_power: bool | None = None
    voltage: float | None = None
    voltage_time: datetime | None = None
    voltage_series: str | None = None
    firmware: Firmware | None = None
    alarms: list[Alarm] = field(default_factory=list)
    last_alarm: Alarm | None = None
    last_alarm_files: dict[str, str] = field(default_factory=dict)
    alarms_today: int = 0
    saved_files_total: int = 0
    live_state: str = "idle"
    live_remaining_ms: int | None = None
    live_stream_url: str | None = None
    live_error: str | None = None
    # Settings kept by the dashcam: last values read, and changes on their way
    settings: dict[str, Any] | None = None
    settings_time: datetime | None = None
    settings_pending: dict[str, str] = field(default_factory=dict)

    def setting(self, name: str) -> str | None:
        return self.settings_pending.get(name, (self.settings or {}).get(name))

    @property
    def name(self) -> str:
        if self.detail and self.detail.device and self.detail.device.nickname:
            return self.detail.device.nickname
        return self.device.name

    @property
    def best_position(self) -> tuple[float, float, datetime | None] | None:
        """Most recent fix between polling and real-time tracking."""
        candidates: list[tuple[float, float, datetime | None]] = []
        if self.position and self.position.has_fix:
            assert self.position.latitude is not None and self.position.longitude is not None
            candidates.append((self.position.latitude, self.position.longitude, self.position.updated))
        if self.realtime_position:
            rt = self.realtime_position
            candidates.append((rt.latitude, rt.longitude, rt.updated))
        if not candidates:
            return None
        return max(candidates, key=lambda c: c[2] or dt_util.utc_from_timestamp(0))


class SeventyMaiCoordinator(DataUpdateCoordinator[dict[str, DeviceState]]):
    """Polls the 70mai cloud for every dashcam of an account."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        interval = int(entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL))
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {entry.title}",
            update_interval=timedelta(seconds=interval),
        )
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self._stored: dict[str, Any] = {}
        self.client = MaiClient(
            async_get_clientsession(hass),
            entry.data[CONF_EMAIL],
            entry.data[CONF_PASSWORD],
            region=Region(entry.data.get(CONF_REGION, Region.EU.value)),
            install_uuid=entry.data[CONF_UUID],
            base_url=entry.data.get(CONF_BASE_URL) or None,
            on_token_change=self._token_changed,
        )
        self.client.relogin_backoff = RELOGIN_BACKOFF_SECONDS
        self.devices: dict[str, Device] = {}
        self._last_slow: dict[str, datetime] = {}
        self._last_firmware: dict[str, datetime] = {}
        self._last_device_list: datetime | None = None
        self._next_messages: datetime | None = None
        self._baseline_done = False
        self._media_lock = asyncio.Lock()
        self._files_counted = False
        self._media_task: asyncio.Task[None] | None = None
        self._websockets: dict[str, MaiWebSocket] = {}
        self._ws_lock = asyncio.Lock()
        self.live: LiveManager | None = None
        self.settings: SettingsManager | None = None
        self.notifier: NotificationManager | None = None
        options = entry.options
        self.download_media = bool(options.get(CONF_DOWNLOAD_MEDIA, DEFAULT_DOWNLOAD_MEDIA))
        self.download_videos = bool(options.get(CONF_DOWNLOAD_VIDEOS, DEFAULT_DOWNLOAD_VIDEOS))
        self.archive = AlarmMediaArchive(
            hass,
            options.get(CONF_MEDIA_DIR) or default_media_dir(hass),
            int(options.get(CONF_RETENTION_DAYS, DEFAULT_RETENTION_DAYS)),
            require_mount=bool(options.get(CONF_REQUIRE_MOUNT, DEFAULT_REQUIRE_MOUNT)),
            image_dir=options.get(CONF_IMAGE_DIR) or None,
        )

    # ------------------------------------------------------------------ #
    # persistence
    # ------------------------------------------------------------------ #

    async def _async_setup(self) -> None:
        self._stored = await self._store.async_load() or {}
        self._stored.setdefault("alarms", {})
        self._baseline_done = bool(self._stored.get("baseline_done"))
        if token := self._stored.get("token"):
            # Reusing the session avoids a login, which would kick the phone app out.
            self.client.token = token
            self.client.user_id = self._stored.get("user_id")

    @callback
    def _token_changed(self, token: str | None) -> None:
        self._stored["token"] = token
        self._stored["user_id"] = self.client.user_id
        self._schedule_save()

    @callback
    def _schedule_save(self) -> None:
        self._store.async_delay_save(lambda: self._stored, 5)

    def _alarm_store(self, device_id: str) -> dict[str, Any]:
        store = self._stored["alarms"].setdefault(device_id, {})
        store.setdefault("seen", [])
        store.setdefault("media", {})
        return store

    def _new_state(self, device: Device) -> DeviceState:
        state = DeviceState(device=device)
        if saved := self._stored.get("settings", {}).get(device.device_id):
            state.settings = saved["values"]
            state.settings_time = dt_util.parse_datetime(saved["time"])
        return state

    @callback
    def async_store_settings(self, device_id: str, values: dict[str, Any]) -> None:
        """Keep the settings read from the dashcam, also across restarts."""
        now = dt_util.utcnow()
        saved = self._stored.setdefault("settings", {}).setdefault(device_id, {})
        saved.update(values=values, time=now.isoformat())
        if modes := [name for name in PARKING_MODES if values.get(name) == "1"]:
            saved["parking_modes"] = modes
        self._schedule_save()
        if state := (self.data or {}).get(device_id):
            state.settings, state.settings_time = values, now
            self.async_update_listeners()

    def last_parking_modes(self, device_id: str) -> list[str]:
        """Kinds of parking surveillance that were on before it was turned off."""
        return self._stored.get("settings", {}).get(device_id, {}).get("parking_modes", [])

    def notify_store(self, device_id: str) -> dict[str, Any]:
        """What the notifications remember about a dashcam, also across restarts."""
        return self._stored.setdefault("notify", {}).setdefault(device_id, {})

    @callback
    def async_save_soon(self) -> None:
        self._schedule_save()

    # ------------------------------------------------------------------ #
    # polling
    # ------------------------------------------------------------------ #

    async def _async_update_data(self) -> dict[str, DeviceState]:
        try:
            return await self._async_poll()
        except MaiTokenInvalidError as err:
            raise UpdateFailed(f"70mai session in use by another client: {err}") from err
        except MaiAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except MaiConnectionError as err:
            raise UpdateFailed(f"70mai cloud unreachable: {err}") from err
        except MaiError as err:
            raise UpdateFailed(str(err)) from err

    async def _async_poll(self) -> dict[str, DeviceState]:
        now = dt_util.utcnow()
        if not self.devices or not self._last_device_list or now - self._last_device_list > SLOW_REFRESH:
            devices = await self.client.get_devices()
            self.devices = {d.device_id: d for d in devices if d.is_cloud_device}
            self._last_device_list = now

        data: dict[str, DeviceState] = dict(self.data or {})
        for device_id, device in self.devices.items():
            state = data.get(device_id) or self._new_state(device)
            state.device = device
            await self._async_poll_device(state, now)
            data[device_id] = state
        for device_id in list(data):
            if device_id not in self.devices:
                data.pop(device_id)

        new_alarms = self._process_alarms(data)
        if not self._baseline_done:
            self._baseline_done = True
            self._stored["baseline_done"] = True
            self._schedule_save()
        else:
            for device_id, alarms in new_alarms.items():
                for alarm in alarms:
                    self._announce_alarm(data[device_id], alarm)

        if self.notifier:
            await self._async_check_messages(data, now)
            self.notifier.async_poll_done(data)
        if self.download_media:
            self._start_media_task(data)
        await self._async_manage_tracking(data)
        return data

    async def _async_check_messages(self, data: dict[str, DeviceState], now: datetime) -> None:
        """Read the messages of the account about the 4G SIM, when they are notified."""
        if not self.notifier or not self.notifier.wants(NOTIFY_SIM):
            return
        if self._next_messages and now < self._next_messages:
            return
        messages = await self._optional(
            self.client.get_notify_messages(api_const.NOTIFY_TYPE_SIM), "SIM messages", "the account"
        )
        self._next_messages = now + (SLOW_REFRESH if messages is not None else MESSAGES_RETRY)
        if messages is not None:
            self.notifier.async_messages(data, messages)

    async def _optional(self, coro: Any, what: str, device_id: str) -> Any:
        """Run a call whose failure must not fail the whole refresh."""
        try:
            return await coro
        except (MaiConnectionError, MaiAuthError):
            raise
        except MaiError as err:
            _LOGGER.debug("%s unavailable for %s: %s", what, device_id, err)
            return None

    async def _async_poll_device(self, state: DeviceState, now: datetime) -> None:
        device_id = state.device.device_id
        state.status = await self.client.get_dashcam_status(device_id)
        if (position := await self._optional(self.client.get_position(device_id), "position", device_id)) is not None:
            state.position = position
        if (lost := await self._optional(self.client.get_lost_status(device_id), "lost status", device_id)) is not None:
            state.lost = lost

        lookback = now - INITIAL_ALARM_LOOKBACK
        alarms = await self._optional(
            self.client.get_alarms(
                device_id, begin_ms=int(lookback.timestamp() * 1000), page_count=ALARMS_PER_POLL, max_pages=1
            ),
            "alarms",
            device_id,
        )
        if alarms is not None:
            state.alarms = sorted(alarms, key=lambda a: a.happened or now, reverse=True)
            if state.alarms:
                if state.last_alarm is None or state.last_alarm.alarm_id != state.alarms[0].alarm_id:
                    # A newer alarm: its files are not known yet.
                    state.last_alarm_files = {}
                state.last_alarm = state.alarms[0]
            today = dt_util.as_local(now).date()
            state.alarms_today = sum(
                1 for a in state.alarms if a.happened and dt_util.as_local(a.happened).date() == today
            )

        if now - self._last_slow.get(device_id, datetime.min.replace(tzinfo=now.tzinfo)) > SLOW_REFRESH:
            self._last_slow[device_id] = now
            if (
                detail := await self._optional(self.client.get_dashcam_detail(device_id), "detail", device_id)
            ) is not None:
                state.detail = detail
            if (
                switch := await self._optional(self.client.get_device_switch(device_id), "switch", device_id)
            ) is not None:
                state.switch = switch
            state.geofence = await self._optional(self.client.get_fence(device_id), "geofence", device_id)
            if state.out_power is None:
                state.out_power = await self._optional(
                    self.client.supports_out_power(device_id), "out power", device_id
                )
            local_now = dt_util.now()
            voltage = await self._optional(self.client.get_battery_voltage(device_id, local_now), "voltage", device_id)
            if voltage is None:
                voltage = await self._optional(
                    self.client.get_battery_voltage(device_id, local_now - timedelta(days=1)),
                    "voltage",
                    device_id,
                )
            if voltage:
                state.voltage = voltage.volts
                state.voltage_series = voltage.series
                ts = voltage.timestamp_ms
                state.voltage_time = dt_util.utc_from_timestamp(ts / 1000) if ts else None

        if now - self._last_firmware.get(device_id, datetime.min.replace(tzinfo=now.tzinfo)) > FIRMWARE_REFRESH:
            self._last_firmware[device_id] = now
            firmware = await self._optional(self.client.check_firmware(state.device), "firmware", device_id)
            if firmware is not None:
                state.firmware = firmware

    # ------------------------------------------------------------------ #
    # alarms
    # ------------------------------------------------------------------ #

    def _process_alarms(self, data: dict[str, DeviceState]) -> dict[str, list[Alarm]]:
        """Return the alarms never seen before, oldest first."""
        new: dict[str, list[Alarm]] = {}
        for device_id, state in data.items():
            store = self._alarm_store(device_id)
            seen: list[str] = store["seen"]
            seen_set = set(seen)
            fresh = [a for a in state.alarms if a.alarm_id not in seen_set]
            if not fresh:
                continue
            fresh.sort(key=lambda a: a.happened or dt_util.utcnow())
            seen.extend(a.alarm_id for a in fresh)
            del seen[:-MAX_SEEN_ALARMS]
            new[device_id] = fresh
            self._schedule_save()
        return new

    @callback
    def _announce_alarm(self, state: DeviceState, alarm: Alarm) -> None:
        payload = {
            "device_id": state.device.device_id,
            "device_name": state.name,
            "alarm_id": alarm.alarm_id,
            "type": alarm.alarm_type,
            "type_name": alarm_type_name(alarm.alarm_type),
            "status": alarm.status_name,
            "fence_name": alarm.fence_name,
            "time": alarm.happened.isoformat() if alarm.happened else None,
            "latitude": alarm.latitude,
            "longitude": alarm.longitude,
            "picture_url": alarm.picture_url,
            "video_url": alarm.video_url,
            "has_media": alarm.has_media,
        }
        self.hass.bus.async_fire(EVENT_ALARM, payload)
        async_dispatcher_send(self.hass, signal_new_alarm(self.config_entry.entry_id, state.device.device_id), alarm)
        if self.notifier:
            self.notifier.async_alarm(state, alarm)

    @callback
    def _start_media_task(self, data: dict[str, DeviceState]) -> None:
        if self._media_task and not self._media_task.done():
            return
        self._media_task = self.config_entry.async_create_background_task(
            self.hass, self._async_download_pending(data), f"{DOMAIN} alarm media download"
        )

    async def _async_download_pending(self, data: dict[str, DeviceState], *, since: datetime | None = None) -> int:
        """Download the media of recent alarms that is not archived yet."""
        total = 0
        async with self._media_lock:
            if not await self.archive.async_ready():
                # Network share not mounted: leave the alarms pending for the next poll.
                return 0
            recounted = False
            if not self._files_counted:
                await self._async_count_archived(data)
                self._files_counted = recounted = True
            for state in data.values():
                # After a restart the files of the last alarm are only on disk.
                alarm = state.last_alarm
                if (
                    alarm
                    and alarm.has_media
                    and not state.last_alarm_files
                    and (found := await self.archive.async_find_files(state.name, alarm))
                ):
                    state.last_alarm_files.update(found)
                    recounted = True
            now = dt_util.utcnow()
            window_start = since or (
                now - MEDIA_PENDING_WINDOW if self._stored.get("initial_media_done") else now - INITIAL_ALARM_LOOKBACK
            )
            for device_id, state in data.items():
                store = self._alarm_store(device_id)
                media: dict[str, list[str]] = store["media"]
                for alarm in state.alarms:
                    if not alarm.has_media or (alarm.happened and alarm.happened < window_start):
                        continue
                    saved = set(media.get(alarm.alarm_id, []))
                    try:
                        written = await self.archive.async_save(
                            self.client, state.name, alarm, include_videos=self.download_videos, already_saved=saved
                        )
                    except MaiError as err:
                        _LOGGER.warning("Cannot archive media of alarm %s: %s", alarm.alarm_id, err)
                        continue
                    except OSError as err:
                        _LOGGER.error("Cannot write alarm media to %s: %s", self.archive.base_dir, err)
                        return total
                    if not written:
                        continue
                    total += len(written)
                    media[alarm.alarm_id] = sorted(saved | set(written))
                    state.saved_files_total += len(written)
                    if state.last_alarm and state.last_alarm.alarm_id == alarm.alarm_id:
                        state.last_alarm_files.update(written)
                    self.hass.bus.async_fire(
                        EVENT_MEDIA_SAVED,
                        {
                            "device_id": device_id,
                            "device_name": state.name,
                            "alarm_id": alarm.alarm_id,
                            "type_name": alarm_type_name(alarm.alarm_type),
                            "files": written,
                            "media_content_ids": {
                                key: uri for key, path in written.items() if (uri := media_source_uri(self.hass, path))
                            },
                        },
                    )
                    if self.notifier:
                        self.notifier.async_media_saved(state, alarm, written)
                # Keep the media index bounded.
                if len(media) > MAX_SEEN_ALARMS:
                    for alarm_id in list(media)[: len(media) - MAX_SEEN_ALARMS]:
                        media.pop(alarm_id, None)
            self._stored["initial_media_done"] = True
            self._schedule_save()
            if await self.archive.async_cleanup():
                await self._async_count_archived(data)
                recounted = True
        if total or recounted:
            self.async_update_listeners()
        return total

    async def _async_count_archived(self, data: dict[str, DeviceState]) -> None:
        """Read the number of archived files from the archive folder."""
        for state in data.values():
            try:
                state.saved_files_total = await self.archive.async_count_files(state.name)
            except OSError as err:
                _LOGGER.debug("Cannot count the archived files of %s: %s", state.name, err)

    async def async_download_alarm_media(self, days: int, device_id: str | None = None) -> int:
        """Service helper: archive the media of the last ``days`` days."""
        since = dt_util.utcnow() - timedelta(days=days)
        data = dict(self.data or {})
        if device_id:
            data = {k: v for k, v in data.items() if k == device_id}
        for state in data.values():
            alarms = await self.client.get_alarms(
                state.device.device_id, begin_ms=int(since.timestamp() * 1000), page_count=100, max_pages=20
            )
            known = {a.alarm_id for a in state.alarms}
            state.alarms = state.alarms + [a for a in alarms if a.alarm_id not in known]
        return await self._async_download_pending(data, since=since)

    # ------------------------------------------------------------------ #
    # cloud websocket (wake-up and real-time tracking)
    # ------------------------------------------------------------------ #

    async def async_get_websocket(self, device_id: str) -> MaiWebSocket:
        async with self._ws_lock:
            ws = self._websockets.get(device_id)
            if ws and ws.connected:
                return ws
            if ws:
                await ws.close()
            info = await self.client.get_websocket_info(device_id)
            ws = MaiWebSocket(
                async_get_clientsession(self.hass),
                device_id,
                info,
                on_notification=lambda t, p, d=device_id: self._on_ws_notification(d, t, p),
            )
            await ws.connect()
            self._websockets[device_id] = ws
            return ws

    async def async_close_websocket(self, device_id: str) -> None:
        async with self._ws_lock:
            if ws := self._websockets.pop(device_id, None):
                await ws.close()

    async def async_wake_up(self, device_id: str, wait: float = 40) -> DashcamStatus:
        """Wake a sleeping dashcam and wait until it reports as awake."""
        status = await self.client.get_dashcam_status(device_id)
        if status.is_awake:
            return status
        if status.status == api_const.STATUS_OFFLINE or not status.is_reachable:
            raise MaiError("dashcam offline (4G module unpowered or without signal)")
        if not status.allow_pull_alive:
            raise MaiError("the cloud does not allow waking this dashcam up now")
        ws = await self.async_get_websocket(device_id)
        if not await ws.call_device():
            raise MaiError("wake-up request refused by the cloud")
        deadline = asyncio.get_running_loop().time() + wait
        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(2)
            status = await self.client.get_dashcam_status(device_id)
            if status.is_awake:
                break
        if self.data and device_id in self.data:
            self.data[device_id].status = status
            self.async_update_listeners()
        if not status.is_awake:
            raise MaiError("the dashcam did not wake up in time")
        return status

    @callback
    def _on_ws_notification(self, device_id: str, msg_type: int, payload: dict[str, Any]) -> None:
        state = (self.data or {}).get(device_id)
        if state is None:
            return
        if msg_type == api_const.WS_TYPE_TRACK_POS:
            lat, lng = payload.get("coordinatesLat"), payload.get("coordinatesLng")
            if lat is None or lng is None:
                return
            ts = payload.get("timestamp")
            state.realtime_position = RealtimePosition(
                latitude=float(lat),
                longitude=float(lng),
                updated=dt_util.utc_from_timestamp(ts / 1000) if ts else dt_util.utcnow(),
                address=payload.get("address") or payload.get("poi"),
            )
            self.async_update_listeners()
        elif msg_type == api_const.WS_TYPE_TRACK_STATUS:
            state.lost = LostStatus.from_json(payload)
            self.async_update_listeners()
        else:
            _LOGGER.debug("Websocket notification %s for %s: %s", msg_type, device_id, payload)

    async def _async_manage_tracking(self, data: dict[str, DeviceState]) -> None:
        """Keep a websocket open while lost mode streams real-time positions."""
        for device_id, state in data.items():
            tracking = bool(state.lost and state.lost.lost)
            live_active = bool(self.live and self.live.is_active(device_id))
            if tracking:
                try:
                    await self.async_get_websocket(device_id)
                except MaiError as err:
                    _LOGGER.debug("Real-time tracking unavailable for %s: %s", device_id, err)
            elif device_id in self._websockets and not live_active:
                state.realtime_position = None
                await self.async_close_websocket(device_id)

    async def async_set_lost_mode(self, device_id: str, enabled: bool) -> None:
        lost = await self.client.set_lost_mode(device_id, enabled)
        state = (self.data or {}).get(device_id)
        if state:
            try:
                state.lost = await self.client.get_lost_status(device_id)
            except MaiError:
                state.lost = lost
            await self._async_manage_tracking({device_id: state})
            self.async_update_listeners()

    async def async_save_geofence(self, device_id: str, fence: Geofence) -> None:
        """Create the geofence, or replace the existing one."""
        if await self.client.get_fence(device_id) is None:
            await self.client.create_fence(device_id, fence)
        else:
            await self.client.update_fence(device_id, fence)
        await self.async_refresh_geofence(device_id)

    async def async_refresh_geofence(self, device_id: str) -> None:
        fence = await self.client.get_fence(device_id)
        if state := (self.data or {}).get(device_id):
            state.geofence = fence
            self.async_update_listeners()

    async def async_set_upload_camera(self, device_id: str, event: int, key: str, enabled: bool) -> None:
        """Choose whether the videos of one camera are uploaded for an event."""
        switch = await self.client.get_device_switch(device_id)
        details = switch.details_with(event, key, enabled)
        await self.client.set_device_switch(device_id, bool(switch.monitor_video_upload), details)
        self.data[device_id].switch = await self.client.get_device_switch(device_id)
        self.async_update_listeners()

    async def async_shutdown(self) -> None:
        await super().async_shutdown()
        for device_id in list(self._websockets):
            await self.async_close_websocket(device_id)
        if self._media_task and not self._media_task.done():
            self._media_task.cancel()
        await self._store.async_save(self._stored)
