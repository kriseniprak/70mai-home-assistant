"""Dashcam settings over the P2P tunnel.

``getAllMenu.cgi`` reads every setting, one CGI per item writes it (the
commands of the 70mai app). Over 4G the app itself only offers the parking
surveillance items ("Device setting" page of the remote live view,
``com.banyac.dashcam.ui.activity.cellularnet.w4``); the others are on its
Wi-Fi page but use the same commands.

Left out on purpose: what can cut the dashcam off or needs somebody next to it
(Wi-Fi, remote live switch, reset, SD format, ADAS calibration, clock), and
what restarts the recording (resolution, codec, clip length).
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import Any

from .handshake import HandshakeError, _result, get_dvr_state, signed_url

_LOGGER = logging.getLogger(__name__)

SWITCH = ("0", "1")
SENSITIVITY = ("5", "1", "2", "3", "4")  # ultra low .. ultra high
DURATION = "default_duration"
DURATION_CHOICES = "parking_duration"
RECORD_MODE = "parking_record_mode"
# Menu entries that are never shown.
_PRIVATE = ("pwd", "password", "ssid", "token", "secret", "mac_")


class SettingError(ValueError):
    """The setting does not exist or the value is not allowed."""


@dataclass(frozen=True)
class Setting:
    cgi: str
    param: str
    values: tuple[str, ...] = SWITCH
    # The app asks for the parking surveillance cable first.
    needs_cable: bool = False


SETTINGS: dict[str, Setting] = {
    # Parking surveillance, offered by the app over 4G
    "collision_detection_enable": Setting("setparkingenable.cgi", "collision_detection_enable", needs_cable=True),
    "collision_detection_sens": Setting("setparkingsens.cgi", "collision_detection_sens", SENSITIVITY),
    "parking_activity_enable": Setting("setparkingactivityenable.cgi", "parking_activity_enable", needs_cable=True),
    "parking_activity_sens": Setting("setparkingactivitysens.cgi", "parking_activity_sens", SENSITIVITY),
    "lapserec_on": Setting("setlapserecattr.cgi", "enable", needs_cable=True),
    DURATION: Setting("setparkingduration.cgi", "duration", ()),  # choices listed by the dashcam
    # Wi-Fi page of the app
    "collision_response_strategy": Setting("setparkingsens.cgi", "collision_response_strategy", ("0", "5")),
    "parking_collision_indicator_enable": Setting("setparkingcollisionindicator.cgi", "enable"),
    "parking_activity_indicator_enable": Setting("setparkingactivityindicator.cgi", "enable"),
    RECORD_MODE: Setting("setparkingrecordmode.cgi", "mode", ("0", "1", "2", "3")),
    "battery_protection_level": Setting("setbatteryprotection.cgi", "level", tuple("123456789")),
    "nomove_autoshutdown_time": Setting("setparkingsens.cgi", "nomove_autoshutdown_time", ("0", "5", "10", "20")),
    "internal_record_enable": Setting("setinternalrecord.cgi", "internal_record_enable"),
    "irled_mode": Setting("setirled.cgi", "irled_mode", ("0", "1", "2")),
    "audioin_mute": Setting("setaudioin.cgi", "enable"),
    "emergency_video_enable": Setting("setemergencyenable.cgi", "emergency_video_enable"),
    "emergency_video_sens": Setting("setemergencysens.cgi", "emergency_video_sens", SENSITIVITY),
    "speed_mark_enable": Setting("setspeedmark.cgi", "enable"),
    "latitude_mark_enable": Setting("setlatitudemark.cgi", "enable"),
    "logoshowenable": Setting("setlogoosd.cgi", "enable"),
    "demist_enable": Setting("setdemistenable.cgi", "demist_enable"),
    "driving_reminder_enable": Setting("setdrivingreminder.cgi", "enable"),
    "voicecontrolenable": Setting("setvoicecontrol.cgi", "enable"),
    "volum_mute_enable": Setting("setspeakermute.cgi", "volum_mute_enable"),
    "volume_level": Setting("setspeakervolume.cgi", "volume_level", ("5", "2", "1", "0", "4")),
    "key_volume": Setting("setkeyvolume.cgi", "enable"),
    "soundenable": Setting("setsoundenable.cgi", "enable"),
    "screenoff_type": Setting("setscreenofftype.cgi", "type", ("0", "2", "3")),
}


def _text(value: Any) -> Any:
    if isinstance(value, list):
        return [str(item) for item in value]
    return None if value is None else str(value)


def read_menu(base_url: str, connect_key: str) -> dict[str, Any]:
    """Every setting of the dashcam, without the private ones."""
    result = _result(signed_url(base_url, "getAllMenu.cgi", connect_key), "getAllMenu")
    if not isinstance(result, dict):
        raise HandshakeError(f"getAllMenu: unexpected result ({type(result).__name__})")
    menu = {str(name).lower(): value for name, value in result.items()}
    return {
        name: _text(value)
        for name, value in menu.items()
        if not isinstance(value, dict) and not any(word in name for word in _PRIVATE)
    }


def _check(menu: dict[str, Any], name: str, value: str) -> None:
    """Refuse what the app would not offer for this dashcam."""
    setting = SETTINGS.get(name)
    if setting is None:
        raise SettingError(f"unknown setting {name}")
    if menu.get(name) is None:
        raise SettingError(f"this dashcam has no setting {name}")
    values = (menu.get(DURATION_CHOICES) or ()) if name == DURATION else setting.values
    if value not in values:
        raise SettingError(f"{name}: value {value} not allowed ({', '.join(values) or 'no choices'})")


def cable_missing(base_url: str, connect_key: str) -> bool:
    """The app refuses the parking switches when ``parkingwire`` is 1."""
    result = _result(signed_url(base_url, "getparkingwire.cgi", connect_key), "getparkingwire")
    return isinstance(result, dict) and str(result.get("parkingwire")) == "1"


def _check_record_mode(base_url: str, connect_key: str, menu: dict[str, Any], value: str) -> None:
    """1 and 3 record the cabin camera too, 2 and 3 the rear one."""
    if value in ("1", "3") and menu.get("internal_record_enable") == "0":
        raise SettingError("turn the cabin recording on first")
    if value in ("2", "3") and get_dvr_state(base_url, connect_key).get("backcam") not in (None, "1"):
        raise SettingError("the rear camera is not connected to the dashcam")


def apply_changes(base_url: str, connect_key: str, changes: dict[str, str]) -> tuple[dict[str, Any], dict[str, str]]:
    """Write ``changes`` (name -> value); return the settings read back and the errors by name."""
    menu = read_menu(base_url, connect_key)
    errors: dict[str, str] = {}
    written = False
    no_cable: bool | None = None
    for name, value in changes.items():
        try:
            _check(menu, name, value)
            if menu[name] == value:
                continue
            setting = SETTINGS[name]
            if setting.needs_cable:
                if no_cable is None:
                    no_cable = cable_missing(base_url, connect_key)
                if no_cable:
                    raise SettingError("connect the parking surveillance cable to the dashcam first")
            if name == RECORD_MODE:
                _check_record_mode(base_url, connect_key, menu, value)
            _result(signed_url(base_url, setting.cgi, connect_key, {setting.param: value}), name)
        except (SettingError, HandshakeError) as err:
            _LOGGER.warning("Setting %s not changed: %s", name, err)
            errors[name] = str(err)
            continue
        _LOGGER.debug("Setting %s: %s -> %s", name, menu[name], value)
        written = True
    return (read_menu(base_url, connect_key) if written else menu), errors
