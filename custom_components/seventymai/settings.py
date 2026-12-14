"""Dashcam settings, read and changed over a direct connection.

The dashcam keeps its settings itself: they are only reachable over the same
P2P connection as the live view. Home Assistant shows the last values read and
refreshes them after every change, during every live view and on request.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant

from .api import MaiLiveError

if TYPE_CHECKING:
    from .coordinator import SeventyMaiCoordinator
    from .live import LiveManager

# Changes made within this time share one connection to the dashcam.
BATCH_DELAY = 1.5

# The three kinds of parking surveillance; all off = the dashcam turns off with the car.
PARKING_MODES = ("collision_detection_enable", "parking_activity_enable", "lapserec_on")
DURATION_CHOICES = "parking_duration"

SENSITIVITY = {"ultra_low": "5", "low": "1", "medium": "2", "high": "3", "ultra_high": "4"}


@dataclass(frozen=True)
class SettingSwitch:
    """An on/off setting; ``name`` is its name on the dashcam."""

    name: str
    key: str
    on: str = "1"
    off: str = "0"


@dataclass(frozen=True)
class SettingSelect:
    """A setting with a list of choices (option -> value on the dashcam)."""

    name: str
    key: str
    options: dict[str, str]


SETTING_SWITCHES = (
    SettingSwitch("collision_detection_enable", "collision_detection"),
    SettingSwitch("parking_activity_enable", "motion_detection"),
    SettingSwitch("lapserec_on", "parking_time_lapse"),
    SettingSwitch("parking_collision_indicator_enable", "collision_light"),
    SettingSwitch("parking_activity_indicator_enable", "motion_light"),
    SettingSwitch("internal_record_enable", "cabin_recording"),
    SettingSwitch("audioin_mute", "audio_recording", on="0", off="1"),
    SettingSwitch("emergency_video_enable", "emergency_video"),
    SettingSwitch("speed_mark_enable", "speed_watermark"),
    SettingSwitch("latitude_mark_enable", "coordinates_watermark"),
    SettingSwitch("logoshowenable", "logo_watermark"),
    SettingSwitch("demist_enable", "defog"),
    SettingSwitch("driving_reminder_enable", "fatigue_reminder"),
    SettingSwitch("voicecontrolenable", "voice_control"),
    SettingSwitch("volum_mute_enable", "speaker_mute"),
    SettingSwitch("key_volume", "button_sound"),
    SettingSwitch("soundenable", "power_sound"),
)

SETTING_SELECTS = (
    SettingSelect("collision_detection_sens", "collision_sensitivity", SENSITIVITY),
    SettingSelect("parking_activity_sens", "motion_sensitivity", SENSITIVITY),
    SettingSelect("default_duration", "surveillance_duration", {}),  # choices listed by the dashcam
    SettingSelect("collision_response_strategy", "collision_response", {"immediate": "0", "after_5_min": "5"}),
    SettingSelect(
        "parking_record_mode",
        "parking_cameras",
        {"front": "0", "front_cabin": "1", "front_rear": "2", "front_cabin_rear": "3"},
    ),
    SettingSelect(
        "battery_protection_level",
        "battery_protection",
        # Levels 1-9: 11.8 to 12.6 V (twice as much on 24 V vehicles)
        {f"v{volts // 10}_{volts % 10}": str(level) for level, volts in enumerate(range(118, 127), start=1)},
    ),
    SettingSelect(
        "nomove_autoshutdown_time", "auto_power_off", {"never": "0", "5_min": "5", "10_min": "10", "20_min": "20"}
    ),
    SettingSelect("irled_mode", "infrared_light", {"on": "1", "off": "0", "auto": "2"}),
    SettingSelect("emergency_video_sens", "emergency_sensitivity", SENSITIVITY),
    SettingSelect(
        "volume_level", "volume", {"ultra_low": "5", "low": "2", "medium": "1", "high": "0", "ultra_high": "4"}
    ),
    SettingSelect("screenoff_type", "screen_standby", {"always_on": "3", "clock": "2", "off": "0"}),
)


def select_options(setting: SettingSelect, values: dict[str, Any]) -> dict[str, str]:
    """Options of a select for this dashcam (option -> value)."""
    if setting.options:
        return setting.options
    choices = [str(choice) for choice in values.get(DURATION_CHOICES) or []]
    hours = sorted(int(choice) for choice in choices if choice.isdigit() and choice != "0")
    return {f"{h}_h": str(h) for h in hours} | ({"unlimited": "0"} if "0" in choices else {})


class SettingsManager:
    """Reads and changes the settings, one connection for several changes."""

    def __init__(self, hass: HomeAssistant, coordinator: SeventyMaiCoordinator, live: LiveManager) -> None:
        self.hass = hass
        self.coordinator = coordinator
        self.live = live
        self._queue: dict[str, dict[str, str]] = {}
        self._batches: dict[str, asyncio.Task[dict[str, str]]] = {}

    async def async_refresh(self, device_id: str) -> None:
        """Read all the settings again."""
        await self._async_call(device_id, {})

    async def async_change(self, device_id: str, changes: dict[str, str]) -> None:
        """Write settings (name -> value); raise when the dashcam refuses one of them."""
        self._queue.setdefault(device_id, {}).update(changes)
        self.coordinator.data[device_id].settings_pending.update(changes)
        self.coordinator.async_update_listeners()
        batch = self._batches.get(device_id)
        if batch is None:
            batch = self.hass.async_create_task(self._async_batch(device_id), f"70mai settings {device_id}")
            self._batches[device_id] = batch
        errors = await asyncio.shield(batch)
        if refused := [errors[name] for name in changes if name in errors]:
            raise MaiLiveError("; ".join(refused))

    async def async_set_parking_monitor(self, device_id: str, enabled: bool) -> None:
        """Turn the whole parking surveillance off, or on as it was before."""
        values = self.coordinator.data[device_id].settings or {}
        modes = [name for name in PARKING_MODES if name in values]
        if enabled:
            before = self.coordinator.last_parking_modes(device_id)
            modes = [name for name in modes if name in before] or modes
        await self.async_change(device_id, dict.fromkeys(modes, "1" if enabled else "0"))

    async def _async_batch(self, device_id: str) -> dict[str, str]:
        await asyncio.sleep(BATCH_DELAY)
        self._batches.pop(device_id, None)
        changes = self._queue.pop(device_id, {})
        try:
            return await self._async_call(device_id, changes)
        finally:
            newer = self._queue.get(device_id, {})
            if state := (self.coordinator.data or {}).get(device_id):
                for name in changes:
                    if name not in newer:
                        state.settings_pending.pop(name, None)
            self.coordinator.async_update_listeners()

    async def _async_call(self, device_id: str, changes: dict[str, str]) -> dict[str, str]:
        values, errors = await self.live.async_settings(device_id, changes)
        self.coordinator.async_store_settings(device_id, values)
        return errors
