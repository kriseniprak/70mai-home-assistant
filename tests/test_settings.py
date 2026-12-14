"""Dashcam settings, upload choices and geofence in Home Assistant."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.seventymai import settings as settings_module
from custom_components.seventymai.api.models import DeviceSwitch, Geofence
from custom_components.seventymai.const import CONF_REGION, CONF_UUID, DOMAIN
from custom_components.seventymai.p2p.settings import SETTINGS
from custom_components.seventymai.settings import SETTING_SELECTS, SETTING_SWITCHES

from .fake_cloud import DEVICE_ID, FakeMaiClient
from .fake_connection import FakeConnection

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "seventymai"

MENU = {
    "collision_detection_enable": "1",
    "collision_detection_sens": "4",
    "parking_activity_enable": "1",
    "parking_activity_sens": "2",
    "lapserec_on": "0",
    "default_duration": "0",
    "parking_duration": ["0", "24", "12", "8", "4", "2"],
    "battery_protection_level": "3",
    "audioin_mute": "0",
    "front_resolution": "3840x2160_HDR",
}


@pytest.fixture
def dashcam() -> type[FakeConnection]:
    FakeConnection.reset()
    FakeConnection.menu = dict(MENU)
    return FakeConnection


@pytest.fixture
async def entry(hass: HomeAssistant, tmp_path, dashcam: type[FakeConnection]) -> MockConfigEntry:
    FakeMaiClient.instances.clear()
    FakeMaiClient.alarms = []
    FakeMaiClient.status_code = 2
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="me@example.com",
        data={"email": "me@example.com", "password": "pw", CONF_REGION: "eu", CONF_UUID: "UUID-1"},
        options={"media_dir": str(tmp_path)},
    )
    config_entry.add_to_hass(hass)
    with (
        patch("custom_components.seventymai.coordinator.MaiClient", FakeMaiClient),
        patch("custom_components.seventymai.live.DashcamConnection", FakeConnection),
        patch.object(settings_module, "BATCH_DELAY", 0.01),
    ):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
        yield config_entry
    FakeMaiClient.status_code = 3


async def _call(hass: HomeAssistant, domain: str, service: str, entity_id: str, **data) -> None:
    await hass.services.async_call(domain, service, {"entity_id": entity_id, **data}, blocking=True)


async def _read(hass: HomeAssistant) -> None:
    await _call(hass, "button", "press", "button.my_car_read_settings")
    await hass.async_block_till_done()


async def test_entities_appear_after_the_first_read(hass: HomeAssistant, entry, dashcam: type[FakeConnection]) -> None:
    assert hass.states.get("switch.my_car_collision_detection") is None
    await _read(hass)
    assert dashcam.changes == [{}]
    assert dashcam.opened[0].credentials[0] == "UID123"
    assert dashcam.opened[0].closed
    assert hass.states.get("switch.my_car_collision_detection").state == "on"
    assert hass.states.get("switch.my_car_parking_time_lapse").state == "off"
    assert hass.states.get("switch.my_car_parking_surveillance").state == "on"
    assert hass.states.get("switch.my_car_audio_recording").state == "on"  # audioin_mute = 0
    assert hass.states.get("select.my_car_collision_sensitivity").state == "ultra_high"
    assert hass.states.get("select.my_car_battery_protection").state == "v12_0"
    duration = hass.states.get("select.my_car_surveillance_duration")
    assert duration.state == "unlimited"
    assert duration.attributes["options"] == ["2_h", "4_h", "8_h", "12_h", "24_h", "unlimited"]
    # The dashcam has no such setting: no entity
    assert hass.states.get("select.my_car_speaker_volume") is None
    assert hass.states.get("sensor.my_car_settings_read").attributes["front_resolution"] == "3840x2160_HDR"
    # The connection counts as live time, like in the app
    assert any(call.startswith("living:") for call in FakeMaiClient.instances[-1].calls)


async def test_changes_share_one_connection(hass: HomeAssistant, entry, dashcam: type[FakeConnection]) -> None:
    await _read(hass)
    await asyncio.gather(
        _call(hass, "select", "select_option", "select.my_car_collision_sensitivity", option="medium"),
        _call(hass, "switch", "turn_off", "switch.my_car_audio_recording"),
    )
    assert len(dashcam.opened) == 2
    assert dashcam.changes[1] == {"collision_detection_sens": "2", "audioin_mute": "1"}
    assert hass.states.get("select.my_car_collision_sensitivity").state == "medium"
    assert hass.states.get("switch.my_car_audio_recording").state == "off"


async def test_refused_change_goes_back(hass: HomeAssistant, entry, dashcam: type[FakeConnection]) -> None:
    await _read(hass)
    dashcam.refuse = {"collision_detection_enable": "connect the parking surveillance cable first"}
    with pytest.raises(HomeAssistantError, match="cable"):
        await _call(hass, "switch", "turn_off", "switch.my_car_collision_detection")
    assert hass.states.get("switch.my_car_collision_detection").state == "on"


async def test_parking_surveillance_comes_back_as_it_was(
    hass: HomeAssistant, entry, dashcam: type[FakeConnection]
) -> None:
    await _read(hass)
    await _call(hass, "switch", "turn_off", "switch.my_car_parking_surveillance")
    assert dashcam.changes[-1] == {
        "collision_detection_enable": "0",
        "parking_activity_enable": "0",
        "lapserec_on": "0",
    }
    assert hass.states.get("switch.my_car_parking_surveillance").state == "off"
    await _call(hass, "switch", "turn_on", "switch.my_car_parking_surveillance")
    assert dashcam.changes[-1] == {"collision_detection_enable": "1", "parking_activity_enable": "1"}


async def test_settings_survive_a_reload(hass: HomeAssistant, entry, dashcam: type[FakeConnection]) -> None:
    await _read(hass)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("select.my_car_collision_sensitivity").state == "ultra_high"
    assert len(dashcam.opened) == 1


async def test_settings_use_the_running_live(hass: HomeAssistant, entry, dashcam: type[FakeConnection]) -> None:
    await hass.services.async_call(DOMAIN, "start_live", {"device_id": DEVICE_ID}, blocking=True)
    await _read(hass)
    assert dashcam.changes == [{}]
    assert len(dashcam.opened) == 1 and not dashcam.opened[0].closed
    await hass.services.async_call(DOMAIN, "stop_live", {"device_id": DEVICE_ID}, blocking=True)
    assert dashcam.opened[0].closed


async def test_unreachable_dashcam(hass: HomeAssistant, entry, dashcam: type[FakeConnection]) -> None:
    dashcam.fail_with = "the dashcam does not answer"
    with pytest.raises(HomeAssistantError, match="does not answer"):
        await _read(hass)
    assert dashcam.opened[0].closed


async def test_upload_cameras(hass: HomeAssistant, entry) -> None:
    assert hass.states.get("switch.my_car_collision_upload_front").state == "on"
    assert hass.states.get("switch.my_car_collision_upload_rear").state == "off"
    assert hass.states.get("switch.my_car_motion_upload_rear").state == "on"  # never chosen: all
    with pytest.raises(HomeAssistantError, match="At least one camera"):
        await _call(hass, "switch", "turn_off", "switch.my_car_collision_upload_front")
    await _call(hass, "switch", "turn_on", "switch.my_car_collision_upload_rear")
    client = FakeMaiClient.instances[-1]
    assert client.upload == {
        "monitorVedioUpload": True,
        "details": [
            {"eventType": 3, "resourceKeys": ["front_video", "backend_video"]},
            {"eventType": 6, "resourceKeys": ["front_video", "backend_video", "internal_video"]},
        ],
    }
    assert hass.states.get("switch.my_car_collision_upload_rear").state == "on"


async def test_geofence(hass: HomeAssistant, entry) -> None:
    client = FakeMaiClient.instances[-1]
    assert hass.states.get("switch.my_car_geofence") is None
    await hass.services.async_call(DOMAIN, "set_geofence", {"device_id": DEVICE_ID, "radius": 5}, blocking=True)
    await hass.async_block_till_done()
    assert client.fence == Geofence(hass.config.latitude, hass.config.longitude, 5)
    assert hass.states.get("switch.my_car_geofence").state == "on"
    assert hass.states.get("number.my_car_geofence_radius").state == "5"
    await _call(hass, "number", "set_value", "number.my_car_geofence_radius", value=8)
    assert client.fence.radius_km == 8
    await _call(hass, "switch", "turn_off", "switch.my_car_geofence")
    assert hass.states.get("switch.my_car_geofence").state == "off"
    await hass.services.async_call(DOMAIN, "delete_geofence", {"device_id": DEVICE_ID}, blocking=True)
    assert hass.states.get("switch.my_car_geofence").state == "unavailable"


def test_geofence_json() -> None:
    assert Geofence.from_json({}) is None
    miles = {"coordinatesLat": "45.1", "coordinatesLng": 9, "radius": 10, "radiusUnit": 2, "status": True}
    fence = Geofence.from_json(miles)
    assert fence == Geofence(45.1, 9.0, 16, enabled=True)
    assert fence.to_json("x")["radiusUnit"] == 1


def test_upload_details_keep_other_events() -> None:
    other = {"eventType": 9, "resourceKeys": ["front_video"]}
    details = DeviceSwitch.from_json({"monitorVedioUpload": True, "details": [other]}).details_with(
        6, "internal_video", False
    )
    assert details[1] == {"eventType": 6, "resourceKeys": ["front_video", "backend_video"]}
    assert details[2] == other


@pytest.mark.parametrize("name", ["strings.json", "translations/en.json", "translations/it.json"])
def test_every_setting_is_translated(name: str) -> None:
    entity = json.loads((COMPONENT / name).read_text(encoding="utf-8"))["entity"]
    for setting in SETTING_SWITCHES:
        assert entity["switch"][setting.key]["name"]
    for setting in SETTING_SELECTS:
        assert set(setting.options) <= set(entity["select"][setting.key]["state"])


def test_every_setting_can_be_written() -> None:
    for setting in SETTING_SWITCHES:
        assert {setting.on, setting.off} == set(SETTINGS[setting.name].values)
    for setting in SETTING_SELECTS:
        assert set(setting.options.values()) == set(SETTINGS[setting.name].values)
    assert len(SETTINGS) == len(SETTING_SWITCHES) + len(SETTING_SELECTS)
