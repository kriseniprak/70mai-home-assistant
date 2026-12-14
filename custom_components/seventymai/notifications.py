"""Phone notifications of the 70mai Dashcam 4G integration.

Like the 70mai app, the integration notifies the alarms of the alarm center
and the messages of the account about the data of the 4G SIM. It adds two
warnings that the cloud does not send: the vehicle battery getting low while
parked, and a dashcam that stays offline.

Messages go to the notify services and notify entities chosen in the options.
The companion app also gets a status-bar icon, an optional large icon, the
alarm picture once it is archived, a channel for alarms and one for notices,
and a tag per dashcam and kind of message: a newer message replaces the older
one instead of piling up, and alarms of the same kind ring at most once in
``BURST_WINDOW`` while their notification is on screen. Other targets get the
text of the messages that ring, without the updates.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import CALLBACK_TYPE, CoreState, Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceNotFound
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.translation import async_get_translations
from homeassistant.util import dt as dt_util, slugify

from .api.const import NOTIFY_TYPE_SIM, STATUS_OFFLINE, STATUS_ONLINE
from .api.models import Alarm, NotifyMessage
from .const import (
    ALARM_TYPES,
    CONF_NOTIFY_CLICK_URL,
    CONF_NOTIFY_EVENTS,
    CONF_NOTIFY_ICON_URL,
    CONF_NOTIFY_LOW_VOLTAGE,
    CONF_NOTIFY_OFFLINE_MINUTES,
    CONF_NOTIFY_TARGETS,
    DEFAULT_NOTIFY_LOW_VOLTAGE,
    DEFAULT_NOTIFY_OFFLINE_MINUTES,
    DOMAIN,
    NOTIFY_EVENTS,
    NOTIFY_LOW_VOLTAGE,
    NOTIFY_OFFLINE,
    NOTIFY_SIM,
)
from .media import media_url_path
from .settings import PARKING_MODES

if TYPE_CHECKING:
    from .coordinator import DeviceState, SeventyMaiCoordinator

_LOGGER = logging.getLogger(__name__)

NOTIFY_DOMAIN = "notify"
# Fired by the Android companion app when a notification is swiped away
EVENT_NOTIFICATION_CLEARED = "mobile_app_notification_cleared"
# Translation category of the notification texts (strings.json)
TEXT_CATEGORY = "common"
# Key of notify_store for what concerns the account rather than one dashcam
ACCOUNT = "account"

# Alarms found late (e.g. after Home Assistant was down) are not notified.
MAX_ALARM_AGE = timedelta(hours=2)
# Messages of the account found later than this are not notified either.
MAX_MESSAGE_AGE = timedelta(days=2)
# Alarms of one kind closer than this to the last ringing one update it silently.
BURST_WINDOW = timedelta(minutes=10)
# Notified alarms remembered for their updates (picture, collision outcome)
MAX_TRACKED_ALARMS = 50
# A voltage measured longer ago than this is not reliable enough to warn.
MAX_VOLTAGE_AGE = timedelta(hours=6)
# The battery warning comes back only after the voltage rose by this much.
VOLTAGE_REARM_MARGIN = 0.4
# A shutdown alarm this close to the last contact explains going offline.
SHUTDOWN_EXPLAINS_OFFLINE = timedelta(hours=1)
# A last contact this much older than the first poll that found the dashcam
# offline is not believed (the cloud may keep an old value).
MAX_CONTACT_GAP = timedelta(hours=24)
SHUTDOWN_ALARMS = {"overheat", "low_battery", "parking_timeout"}
# Seconds an urgent message waits for a phone out of reach before it is dropped
URGENT_TTL = 6 * 3600

# Messages of the account about the data of the 4G SIM, by triggerType
SIM_MESSAGES = {101: "sim_data_low", 102: "sim_data_exhausted", 103: "sim_data_expiring"}
# The number each of them needs; without it the generic text is used.
SIM_AMOUNTS = {"sim_data_low": ("mb", "remindMB"), "sim_data_expiring": ("days", "remindDays")}

# Kinds that need attention now: they ring at once, also in doze mode.
URGENT = {
    "collision",
    "suspicious_person",
    "emergency_video",
    "geofence_exit",
    "geofence_enter",
    NOTIFY_LOW_VOLTAGE,
    "low_battery",
    "overheat",
}
# Kinds that share one notification per dashcam: the newest replaces the others.
TOPICS = {
    NOTIFY_LOW_VOLTAGE: "battery",
    "low_battery": "battery",
    NOTIFY_OFFLINE: "connection",
    "online": "connection",
} | dict.fromkeys(SIM_MESSAGES.values(), "sim")
# Option event that turns on the kinds that are not events themselves
EVENTS = {"online": NOTIFY_OFFLINE} | dict.fromkeys(SIM_MESSAGES.values(), NOTIFY_SIM)

# Status-bar icons of the companion app (Material Design Icons only)
ICONS = {
    "collision": "mdi:car-emergency",
    "suspicious_person": "mdi:account-alert",
    "emergency_video": "mdi:alarm-light",
    "geofence_exit": "mdi:map-marker-remove",
    "geofence_enter": "mdi:map-marker-check",
    NOTIFY_LOW_VOLTAGE: "mdi:car-battery",
    "low_battery": "mdi:car-battery",
    "overheat": "mdi:thermometer-alert",
    "parking_timeout": "mdi:timer-off-outline",
    NOTIFY_OFFLINE: "mdi:cloud-off-outline",
    "online": "mdi:cloud-check-outline",
    "sim_data_low": "mdi:sim-alert",
    "sim_data_exhausted": "mdi:sim-off",
    "sim_data_expiring": "mdi:sim-alert",
    "remote_photo": "mdi:camera",
    "remote_video": "mdi:video",
    "other": "mdi:bell-alert",
    "test": "mdi:bell-check-outline",
}


@dataclass(slots=True)
class Note:
    """One notification, before it is sent to the targets."""

    kind: str
    device_id: str
    device_name: str
    title: str
    message: str
    tag: str
    image: str | None = None
    # Replaces the notification on screen without ringing again...
    quiet: bool = False
    # ...and only refreshes an earlier message: dropped when that was swiped away.
    follow_up: bool = False

    @property
    def urgent(self) -> bool:
        return self.kind in URGENT


@dataclass(slots=True)
class _Tracked:
    """A notified alarm whose notification may still change."""

    kind: str
    tag: str
    status: str | None
    count: int  # alarms of this kind in the burst, this one included
    first: datetime | None  # time of the first alarm of the burst
    image: str | None = None


@dataclass(slots=True)
class _Burst:
    rang: datetime
    first: datetime | None
    count: int


@dataclass(frozen=True, slots=True)
class _Num:
    """A number to write with ``digits`` decimals, in the language of the texts."""

    value: float
    digits: int


class _TargetMissing(HomeAssistantError):
    """No notify service or entity has the name of the target."""


def alarm_kind(alarm: Alarm) -> str:
    """Notification kind of an alarm: its type name, or "other"."""
    return ALARM_TYPES.get(alarm.alarm_type if alarm.alarm_type is not None else -1, "other")


def _picture(files: Mapping[str, str]) -> str | None:
    """The best picture among the archived files: the photo, else a video cover."""
    if path := files.get("picture"):
        return path
    covers = sorted(key for key in files if key.endswith("cover"))
    return files[covers[0]] if covers else None


def _amount(value: Any) -> _Num | None:
    """A number sent by the cloud, written without a useless ".0"."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return _Num(number, 0 if number.is_integer() else 1)


class NotificationManager:
    """Sends the notifications of one config entry."""

    def __init__(self, hass: HomeAssistant, coordinator: SeventyMaiCoordinator, options: Mapping[str, Any]) -> None:
        self.hass = hass
        self.coordinator = coordinator
        self.targets: list[str] = [str(t).strip() for t in options.get(CONF_NOTIFY_TARGETS) or [] if str(t).strip()]
        self.events: set[str] = set(options.get(CONF_NOTIFY_EVENTS, NOTIFY_EVENTS))
        self.low_voltage = float(options.get(CONF_NOTIFY_LOW_VOLTAGE) or DEFAULT_NOTIFY_LOW_VOLTAGE)
        self.offline_after = timedelta(
            minutes=float(options.get(CONF_NOTIFY_OFFLINE_MINUTES) or DEFAULT_NOTIFY_OFFLINE_MINUTES)
        )
        self.icon_url = str(options.get(CONF_NOTIFY_ICON_URL) or "").strip() or None
        self.click_url = str(options.get(CONF_NOTIFY_CLICK_URL) or "").strip() or None
        self._tracked: OrderedDict[str, _Tracked] = OrderedDict()
        self._latest: dict[str, str] = {}  # tag -> alarm shown in that notification
        self._bursts: dict[str, _Burst] = {}
        self._cleared: set[str] = set()  # tags of the notifications swiped away
        # Messages are built and sent one at a time, in the order they happened.
        self._lock = asyncio.Lock()
        self._failing: set[str] = set()

    def wants(self, kind: str) -> bool:
        return bool(self.targets) and EVENTS.get(kind, kind) in self.events

    @staticmethod
    def tag(kind: str, device_id: str) -> str:
        return f"{DOMAIN}_{TOPICS.get(kind, kind)}_{device_id}"

    @callback
    def async_listen(self) -> CALLBACK_TYPE:
        """Follow the notifications swiped away on the phones; returns the callback to stop."""
        return self.hass.bus.async_listen(EVENT_NOTIFICATION_CLEARED, self._async_cleared)

    @callback
    def _async_cleared(self, event: Event) -> None:
        tag = event.data.get("tag")
        if isinstance(tag, str) and tag.startswith(f"{DOMAIN}_"):
            self._cleared.add(tag)

    # ------------------------------------------------------------------ #
    # what happens
    # ------------------------------------------------------------------ #

    @callback
    def async_alarm(self, state: DeviceState, alarm: Alarm) -> None:
        """A new alarm of the alarm center."""
        kind = alarm_kind(alarm)
        device_id = state.device.device_id
        if kind == "low_battery":
            # The shutdown says more than a later low-voltage warning would.
            self.coordinator.notify_store(device_id)["low_voltage"] = True
            self.coordinator.async_save_soon()
        if not self.wants(kind):
            return
        now = dt_util.utcnow()
        if alarm.happened and now - alarm.happened > MAX_ALARM_AGE:
            _LOGGER.debug("Alarm %s is too old to be notified", alarm.alarm_id)
            return
        if alarm.status_name == "cancelled":
            return  # the owner got in: the app does not warn either
        tag = self.tag(kind, device_id)
        burst = self._bursts.get(tag)
        quiet = burst is not None and now - burst.rang < BURST_WINDOW
        if burst is not None and quiet:
            burst.count += 1
        else:
            burst = self._bursts[tag] = _Burst(rang=now, first=alarm.happened, count=1)
        self._tracked[alarm.alarm_id] = _Tracked(kind, tag, alarm.status_name, burst.count, burst.first)
        while len(self._tracked) > MAX_TRACKED_ALARMS:
            self._tracked.popitem(last=False)
        self._latest[tag] = alarm.alarm_id
        self._run(lambda: self._async_alarm_note(state, alarm, quiet=quiet))

    @callback
    def async_media_saved(self, state: DeviceState, alarm: Alarm, files: Mapping[str, str]) -> None:
        """Media of an alarm reached the archive: show its picture in the notification."""
        tracked = self._tracked.get(alarm.alarm_id)
        if tracked is None or tracked.image or not (path := _picture(files)):
            return
        if not (image := media_url_path(self.hass, path)):
            return
        tracked.image = image
        if self._latest.get(tracked.tag) == alarm.alarm_id:
            self._run(lambda: self._async_alarm_note(state, alarm, quiet=True, follow_up=True))

    @callback
    def async_messages(self, data: Mapping[str, DeviceState], messages: list[NotifyMessage]) -> None:
        """Messages of the account message center about the data of the 4G SIM."""
        store = self.coordinator.notify_store(ACCOUNT)
        now = dt_util.utcnow()
        seen = dt_util.parse_datetime(store.get("messages_seen") or "")
        newest = max((m.created for m in messages if m.created), default=None)
        if seen is None or (newest is not None and newest > seen):
            store["messages_seen"] = (newest or now).isoformat()
            self.coordinator.async_save_soon()
        if seen is None:
            return  # the first look: what is there came before the notifications
        for message in sorted(messages, key=lambda m: m.created or now):
            if message.notify_type not in (None, NOTIFY_TYPE_SIM) or message.created is None:
                continue
            kind = SIM_MESSAGES.get(message.trigger_type or 0)
            if kind is None or message.created <= seen or now - message.created > MAX_MESSAGE_AGE:
                continue
            if not self.wants(kind):
                continue
            state = data.get(message.device_id or "")
            if state is None and len(data) == 1:
                state = next(iter(data.values()))  # the only dashcam of the account
            if state is None:
                _LOGGER.debug("SIM message %s is about an unknown dashcam", message.message_id)
                continue
            values: dict[str, Any] = {}
            key = None
            if amount := SIM_AMOUNTS.get(kind):
                name, field = amount
                if (number := _amount(message.body.get(field))) is not None:
                    values[name] = number
                else:
                    key = f"message_{kind}_generic"
            self._note(state, kind, key=key, **values)

    @callback
    def async_poll_done(self, data: Mapping[str, DeviceState]) -> None:
        """Checks after every refresh: collision outcome, battery, connection."""
        now = dt_util.utcnow()
        for state in data.values():
            # Followed also without targets, so that an offline that began
            # earlier is not taken for a new one when targets are added.
            self._check_connection(state, now)
            if self.targets:
                self._check_collisions(state)
                self._check_voltage(state, now)

    def _check_collisions(self, state: DeviceState) -> None:
        for alarm in state.alarms:
            tracked = self._tracked.get(alarm.alarm_id)
            if tracked is None or alarm.status_name is None or tracked.status == alarm.status_name:
                continue
            tracked.status = alarm.status_name
            if self._latest.get(tracked.tag) == alarm.alarm_id:
                self._run(lambda alarm=alarm: self._async_alarm_note(state, alarm, quiet=True, follow_up=True))

    def _check_voltage(self, state: DeviceState, now: datetime) -> None:
        if not self.wants(NOTIFY_LOW_VOLTAGE) or state.voltage is None or state.voltage_time is None:
            return
        if now - state.voltage_time > MAX_VOLTAGE_AGE:
            return
        store = self.coordinator.notify_store(state.device.device_id)
        factor = 2 if state.voltage > 18 else 1  # a 24 V vehicle
        threshold = self.low_voltage * factor
        if store.get("low_voltage"):
            if state.voltage_series == "running" or state.voltage >= threshold + VOLTAGE_REARM_MARGIN * factor:
                store.pop("low_voltage")
                self.coordinator.async_save_soon()
            return
        if state.voltage_series == "running" or state.voltage >= threshold:
            return
        store["low_voltage"] = True
        self.coordinator.async_save_soon()
        self._note(state, NOTIFY_LOW_VOLTAGE, voltage=_Num(state.voltage, 2), threshold=_Num(threshold, 1))

    def _check_connection(self, state: DeviceState, now: datetime) -> None:
        if state.status is None or state.status.status is None:
            return
        status = state.status.status
        store = self.coordinator.notify_store(state.device.device_id)
        if status != STATUS_OFFLINE:
            changed = store.get("last_status") != status
            store["last_status"] = status
            if "offline_since" in store:
                changed = True
                notified = store.pop("offline_notified", False)
                store.pop("offline_since")
                store.pop("offline_from", None)
                if notified and self.wants(NOTIFY_OFFLINE):
                    self._note(state, "online", quiet=True)
            if changed:
                self.coordinator.async_save_soon()
            return
        since = dt_util.parse_datetime(store.get("offline_since") or "")
        if since is None:
            store["offline_since"] = now.isoformat()
            store["offline_from"] = store.get("last_status")  # what it was doing before
            self.coordinator.async_save_soon()
            return
        if "offline_notified" in store or now - since < self.offline_after:
            return
        # The last contact can be earlier than the first poll that found it
        # offline, e.g. when Home Assistant was not running.
        report_time = state.detail.report_time if state.detail else None
        last_seen = since
        if report_time and since - MAX_CONTACT_GAP <= report_time < since:
            last_seen = report_time
        parking = [value for name in PARKING_MODES if (value := state.setting(name)) is not None]
        explained = (
            # parking surveillance off: the dashcam turns off with the car
            (bool(parking) and "1" not in parking)
            # settings unknown, but it went offline right after driving: the same
            or (not parking and store.get("offline_from") == STATUS_ONLINE)
            # it turned itself off: battery protection, overheating, end of surveillance
            or any(
                alarm_kind(alarm) in SHUTDOWN_ALARMS
                and alarm.happened is not None
                and alarm.happened >= last_seen - SHUTDOWN_EXPLAINS_OFFLINE
                for alarm in state.alarms
            )
        )
        notify = self.wants(NOTIFY_OFFLINE) and not explained
        store["offline_notified"] = notify
        self.coordinator.async_save_soon()
        if notify:
            self._note(state, NOTIFY_OFFLINE, last_seen=last_seen)

    # ------------------------------------------------------------------ #
    # building the messages
    # ------------------------------------------------------------------ #

    @callback
    def _run(self, job: Callable[[], Awaitable[None]]) -> None:
        """Build and send a message in the background, after the earlier ones."""

        async def run_in_order() -> None:
            async with self._lock:
                await self._async_until_started()
                await job()

        self.coordinator.config_entry.async_create_background_task(self.hass, run_in_order(), f"{DOMAIN} notification")

    async def _async_until_started(self) -> None:
        """Wait for Home Assistant to finish starting: the notify services of the phones load late."""
        if self.hass.state is CoreState.running:
            return
        started = self.hass.loop.create_future()

        @callback
        def _started(hass: HomeAssistant) -> None:
            if not started.done():
                started.set_result(None)

        cancel = async_at_started(self.hass, _started)
        try:
            await started
        finally:
            cancel()

    @callback
    def _note(
        self, state: DeviceState, kind: str, *, key: str | None = None, quiet: bool = False, **values: Any
    ) -> None:
        self._run(lambda: self._async_note(state, kind, values, key=key, quiet=quiet))

    async def _async_alarm_note(
        self, state: DeviceState, alarm: Alarm, *, quiet: bool, follow_up: bool = False
    ) -> None:
        tracked = self._tracked.get(alarm.alarm_id)
        kind = tracked.kind if tracked else alarm_kind(alarm)
        status = tracked.status if tracked else alarm.status_name
        texts = await self._async_texts()
        values = {
            "time": self._time(texts, alarm.happened),
            "fence": alarm.fence_name or "",
            "code": alarm.alarm_type if alarm.alarm_type is not None else "",
        }
        key = f"message_{kind}"
        if kind == "collision" and status in ("confirmed", "cancelled"):
            key = f"message_collision_{status}"
        elif kind in ("geofence_exit", "geofence_enter") and not alarm.fence_name:
            key = f"message_{kind}_unnamed"
        parts = [_format(texts, key, values)]
        if tracked and tracked.count > 1:
            parts.append(
                _format(texts, "message_burst", {"count": tracked.count, "first": self._time(texts, tracked.first)})
            )
        if tracked and tracked.image:
            parts.append(_format(texts, "message_media_saved", values))
        await self._async_send(
            Note(
                kind=kind,
                device_id=state.device.device_id,
                device_name=state.name,
                title=_format(texts, f"title_{kind}", {"device": state.name}),
                message=" ".join(part for part in parts if part),
                tag=tracked.tag if tracked else self.tag(kind, state.device.device_id),
                image=tracked.image if tracked else None,
                quiet=quiet,
                follow_up=follow_up,
            ),
            texts,
        )

    async def _async_note(
        self, state: DeviceState, kind: str, values: Mapping[str, Any], *, key: str | None, quiet: bool
    ) -> None:
        texts = await self._async_texts()
        separator = texts.get("decimal_separator") or "."
        formatted: dict[str, Any] = {"device": state.name}
        for name, value in values.items():
            if isinstance(value, datetime):
                formatted[name] = self._time(texts, value)
            elif isinstance(value, _Num):
                formatted[name] = f"{value.value:.{value.digits}f}".replace(".", separator)
            else:
                formatted[name] = value
        await self._async_send(
            Note(
                kind=kind,
                device_id=state.device.device_id,
                device_name=state.name,
                title=_format(texts, f"title_{kind}", formatted),
                message=_format(texts, key or f"message_{kind}", formatted),
                tag=self.tag(kind, state.device.device_id),
                quiet=quiet,
            ),
            texts,
        )

    async def async_send_test(self, state: DeviceState) -> None:
        """Send one test message now; raises when no target accepted it."""
        if not self.targets:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="no_notify_targets")
        async with self._lock:
            texts = await self._async_texts()
            values = {"device": state.name}
            failed = await self._async_send(
                Note(
                    kind="test",
                    device_id=state.device.device_id,
                    device_name=state.name,
                    title=_format(texts, "title_test", values),
                    message=_format(texts, "message_test", values),
                    tag=self.tag("test", state.device.device_id),
                ),
                texts,
            )
        if len(failed) == len(self.targets):
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="notify_failed",
                translation_placeholders={"targets": ", ".join(failed)},
            )

    async def _async_texts(self) -> dict[str, str]:
        translations = await async_get_translations(self.hass, self.hass.config.language, TEXT_CATEGORY, [DOMAIN])
        prefix = f"component.{DOMAIN}.{TEXT_CATEGORY}."
        return {key.removeprefix(prefix): value for key, value in translations.items() if key.startswith(prefix)}

    @staticmethod
    def _time(texts: Mapping[str, str], when: datetime | None) -> str:
        if when is None:
            return "--:--"
        local = dt_util.as_local(when)
        if local.date() == dt_util.now().date():
            return local.strftime("%H:%M")
        return local.strftime(texts.get("format_day_time") or "%Y-%m-%d %H:%M")

    # ------------------------------------------------------------------ #
    # sending
    # ------------------------------------------------------------------ #

    def _service(self, target: str) -> tuple[str, dict[str, Any], bool]:
        """Notify service, its target data, and whether it takes the companion app options."""
        if target.startswith(f"{NOTIFY_DOMAIN}."):
            name = target.removeprefix(f"{NOTIFY_DOMAIN}.")
            if (entity := self.hass.states.get(target)) is not None:
                if entity.state == STATE_UNAVAILABLE:
                    raise HomeAssistantError(f"{target} is unavailable")
                return "send_message", {"entity_id": target}, False  # a notify entity: text only
            target = name  # a notify service written with its domain
        if not self.hass.services.has_service(NOTIFY_DOMAIN, target) or target == "send_message":
            raise _TargetMissing(f"no notify service or entity is called {target}")
        return target, {}, target.startswith("mobile_app_")

    async def _async_send(self, note: Note, texts: Mapping[str, str]) -> list[str]:
        """Send to every target; returns the targets that failed."""
        if note.quiet and note.tag in self._cleared:
            if note.follow_up:
                return []  # the message it would refresh was swiped away
            note.quiet = False  # news after the last one was swiped away: ring again
        if not note.quiet:
            self._cleared.discard(note.tag)
        failed: list[str] = []
        for target in self.targets:
            try:
                await self._async_send_to(target, note, texts)
            except (_TargetMissing, ServiceNotFound) as err:
                failed.append(target)
                # Shown in Settings > Repairs: e.g. the phone was renamed in the companion app.
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    self._issue_id(target),
                    is_fixable=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key="notify_target_missing",
                    translation_placeholders={"target": target},
                )
                self._warn_once(target, err)
            except Exception as err:  # a target that fails must not stop the others
                failed.append(target)
                self._warn_once(target, err)
            else:
                if target in self._failing:
                    self._failing.discard(target)
                    ir.async_delete_issue(self.hass, DOMAIN, self._issue_id(target))
        return failed

    async def _async_send_to(self, target: str, note: Note, texts: Mapping[str, str]) -> None:
        service, service_data, companion_app = self._service(target)
        if note.quiet and not companion_app:
            return  # text only: an update would arrive as one more message
        service_data |= {"title": note.title, "message": note.message}
        if companion_app:
            service_data["data"] = self._app_data(note, texts)
        await self.hass.services.async_call(NOTIFY_DOMAIN, service, service_data, blocking=True)

    def _warn_once(self, target: str, err: Exception) -> None:
        if target not in self._failing:
            self._failing.add(target)
            _LOGGER.warning("Cannot send the 70mai notification to %s: %s", target, err)

    @staticmethod
    def _issue_id(target: str) -> str:
        return f"notify_target_missing_{slugify(target)}"

    @callback
    def async_clear_issues(self) -> None:
        """Forget the problems of these targets: the options may be changing."""
        for target in self.targets:
            ir.async_delete_issue(self.hass, DOMAIN, self._issue_id(target))

    def _app_data(self, note: Note, texts: Mapping[str, str]) -> dict[str, Any]:
        """Options of the companion app: Android keys, plus the iOS ones that differ."""
        channel = "channel_alarms" if note.urgent else "channel_notices"
        data: dict[str, Any] = {
            "tag": note.tag,
            "group": f"70mai {note.device_name}",
            "channel": texts.get(channel) or channel,
            "importance": "high" if note.urgent else "default",
            "notification_icon": ICONS.get(note.kind, ICONS["other"]),
        }
        if note.quiet:
            data["alert_once"] = True
            data["push"] = {"interruption-level": "passive"}
        elif note.urgent:
            # Deliver at once, also when the phone is idle
            data["priority"] = "high"
            data["ttl"] = URGENT_TTL
            data["push"] = {"interruption-level": "time-sensitive"}
        if self.icon_url:
            data["icon_url"] = self.icon_url
        if self.click_url:
            data["clickAction"] = self.click_url
            data["url"] = self.click_url
        if note.image:
            data["image"] = note.image
        return data


class _Blank(dict[str, Any]):
    def __missing__(self, key: str) -> str:
        return ""


def _format(texts: Mapping[str, str], key: str, values: Mapping[str, Any]) -> str:
    template = texts.get(key)
    if template is None:
        _LOGGER.debug("Missing notification text %s", key)
        template = texts.get("message_other" if key.startswith("message_") else "title_other", "")
    try:
        return template.format_map(_Blank(values)).strip()
    except (ValueError, IndexError, AttributeError):
        return template
