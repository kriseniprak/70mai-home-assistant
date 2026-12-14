"""Setup, entities, alarm events, media archive and services."""

from __future__ import annotations

from pathlib import Path
import time
from unittest.mock import patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_capture_events

from custom_components.seventymai.const import (
    CONF_DOWNLOAD_MEDIA,
    CONF_DOWNLOAD_VIDEOS,
    CONF_MEDIA_DIR,
    CONF_REGION,
    CONF_UUID,
    DOMAIN,
    EVENT_ALARM,
    EVENT_MEDIA_SAVED,
)

from .fake_cloud import DEVICE_ID, FakeMaiClient, alarm_json

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")


def get_device(hass: HomeAssistant, entry: MockConfigEntry, device_id: str) -> dr.DeviceEntry | None:
    for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id):
        if (DOMAIN, device_id) in device.identifiers:
            return device
    return None


@pytest.fixture
def fake_client():
    FakeMaiClient.instances.clear()
    now_ms = int(time.time() * 1000)
    FakeMaiClient.alarms = [alarm_json("old", now_ms - 3_600_000)]
    with patch("custom_components.seventymai.coordinator.MaiClient", FakeMaiClient):
        yield FakeMaiClient


@pytest.fixture
async def entry(hass: HomeAssistant, fake_client, tmp_path: Path) -> MockConfigEntry:
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="me@example.com",
        title="me@example.com",
        data={"email": "me@example.com", "password": "pw", CONF_REGION: "eu", CONF_UUID: "UUID-1"},
        options={CONF_MEDIA_DIR: str(tmp_path / "archive"), CONF_DOWNLOAD_MEDIA: True, CONF_DOWNLOAD_VIDEOS: True},
    )
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return config_entry


async def test_setup_entities(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert entry.state is ConfigEntryState.LOADED
    device = get_device(hass, entry, DEVICE_ID)
    assert device is not None
    assert device.model == "A810" and device.name == "My car"
    # Wi-Fi-only dashcams (MAC ids) have no cloud features.
    assert get_device(hass, entry, "AA:BB:CC:DD:EE:FF") is None

    entities = {
        e.translation_key or e.original_name: e.entity_id
        for e in er.async_entries_for_device(er.async_get(hass), device.id, include_disabled_entities=True)
    }

    def state(key: str):
        return hass.states.get(entities[key])

    assert state("status").state == "sleep"
    assert state("status").attributes["can_wake_up"] is True
    assert state("vehicle_state").state == "parked"
    assert float(state("battery_voltage").state) == pytest.approx(12.48)
    assert state("battery_voltage").attributes["vehicle_state"] == "parked"
    assert state("last_alarm_type").state == "collision"
    assert state("last_alarm").attributes["status"] == "confirmed"
    assert state("connected").state == "on"
    assert state("awake").state == "off"
    assert state("vehicle_running").state == "off"
    assert state("tracking_remaining").state == "5"
    assert state("firmware").state == "1.0.7"
    tracker = state("position")
    assert tracker.attributes["latitude"] == pytest.approx(45.4642)
    assert state("parking_video_upload").attributes["events"] == {"collision": ["front_video"]}
    assert state("live_view").state == "off"


async def test_new_alarm_event_and_archive(hass: HomeAssistant, entry: MockConfigEntry, tmp_path: Path) -> None:
    coordinator = entry.runtime_data
    client = FakeMaiClient.instances[-1]
    archive = tmp_path / "archive"
    # The baseline (first refresh) archives the recent alarms but fires no event.
    baseline_files = sorted(p.name for p in archive.rglob("*") if p.is_file())
    assert any(name.endswith("_collision_old_picture.jpg") for name in baseline_files)
    assert any(name.endswith("_collision_old.json") for name in baseline_files)

    alarm_events = async_capture_events(hass, EVENT_ALARM)
    media_events = async_capture_events(hass, EVENT_MEDIA_SAVED)
    now_ms = int(time.time() * 1000)
    FakeMaiClient.alarms = [alarm_json("new", now_ms, 107), *FakeMaiClient.alarms]
    await coordinator.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)

    assert len(alarm_events) == 1
    assert alarm_events[0].data["alarm_id"] == "new"
    assert alarm_events[0].data["type_name"] == "suspicious_person"
    event_entity = hass.states.get("event.my_car_alarm")
    assert event_entity is not None and event_entity.attributes["event_type"] == "suspicious_person"

    assert len(media_events) == 1
    files = media_events[0].data["files"]
    assert set(files) == {"picture", "front_video", "front_video_cover"}
    for path in files.values():
        assert Path(path).is_file()
        assert Path(path).parent.parent.name == "my_car"
    assert files["front_video"].endswith("_suspicious_person_new_front_video.mp4")

    # Nothing is downloaded twice.
    downloads = len(client.downloads)
    await coordinator.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(client.downloads) == downloads
    assert len(alarm_events) == 1

    last_alarm = hass.states.get("sensor.my_car_last_alarm")
    assert last_alarm.attributes["local_files"]["front_video"] == files["front_video"]
    image = hass.states.get("image.my_car_last_alarm_picture")
    assert image is not None and image.state not in ("unknown", "unavailable")


async def test_services_and_lost_mode(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    response = await hass.services.async_call(
        DOMAIN, "download_alarm_media", {"days": 2}, blocking=True, return_response=True
    )
    assert response == {"files_saved": 0}  # all archived already

    device = get_device(hass, entry, DEVICE_ID)
    assert device is not None
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": "switch.my_car_anti_theft_tracking"}, blocking=True
    )
    assert hass.states.get("switch.my_car_anti_theft_tracking").state == "on"


async def test_unload(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_bridge_options_are_dropped(hass: HomeAssistant, fake_client, tmp_path: Path) -> None:
    """Version 0.1 needed a separate container for the live view."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="me@example.com",
        data={"email": "me@example.com", "password": "pw", CONF_REGION: "eu", CONF_UUID: "UUID-1"},
        options={"bridge_url": "http://bridge.local:8571", "bridge_token": "x", CONF_MEDIA_DIR: str(tmp_path)},
    )
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    assert config_entry.options == {CONF_MEDIA_DIR: str(tmp_path)}
    assert (config_entry.version, config_entry.minor_version) == (1, 2)
