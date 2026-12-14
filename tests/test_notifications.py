"""Notifications: alarms, picture updates, bursts, battery, connection and SIM messages, test message."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
import json
from pathlib import Path
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_mock_service

from custom_components.seventymai.api import MaiApiError
from custom_components.seventymai.api.models import Alarm, DashcamStatus
from custom_components.seventymai.const import (
    CONF_DOWNLOAD_MEDIA,
    CONF_DOWNLOAD_VIDEOS,
    CONF_MEDIA_DIR,
    CONF_NOTIFY_CLICK_URL,
    CONF_NOTIFY_EVENTS,
    CONF_NOTIFY_ICON_URL,
    CONF_NOTIFY_LOW_VOLTAGE,
    CONF_NOTIFY_OFFLINE_MINUTES,
    CONF_NOTIFY_TARGETS,
    CONF_REGION,
    CONF_UUID,
    DOMAIN,
)
from custom_components.seventymai.media import media_url_path

from .fake_cloud import DEVICE_ID, FakeMaiClient, alarm_json

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

PHONE = "mobile_app_phone"
COLLISION_TAG = f"seventymai_collision_{DEVICE_ID}"
PERSON_TAG = f"seventymai_suspicious_person_{DEVICE_ID}"
BATTERY_TAG = f"seventymai_battery_{DEVICE_ID}"
CONNECTION_TAG = f"seventymai_connection_{DEVICE_ID}"
SIM_TAG = f"seventymai_sim_{DEVICE_ID}"
SIM_CALL = "get_notify_messages:16"


@pytest.fixture
def fake_client():
    FakeMaiClient.instances.clear()
    FakeMaiClient.status_code = 3
    FakeMaiClient.alarms = [alarm_json("old", int(time.time() * 1000) - 3_600_000)]
    FakeMaiClient.messages = []
    FakeMaiClient.messages_error = None
    with patch("custom_components.seventymai.coordinator.MaiClient", FakeMaiClient):
        yield FakeMaiClient
    FakeMaiClient.status_code = 3
    FakeMaiClient.messages = []
    FakeMaiClient.messages_error = None


@pytest.fixture
def phone(hass: HomeAssistant) -> list[ServiceCall]:
    return async_mock_service(hass, "notify", PHONE)


async def setup_entry(hass: HomeAssistant, tmp_path: Path, **options: Any) -> MockConfigEntry:
    hass.config.media_dirs = {"local": str(tmp_path)}
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="me@example.com",
        title="me@example.com",
        data={"email": "me@example.com", "password": "pw", CONF_REGION: "eu", CONF_UUID: "UUID-1"},
        options={
            CONF_MEDIA_DIR: str(tmp_path / "archive"),
            CONF_DOWNLOAD_MEDIA: True,
            CONF_DOWNLOAD_VIDEOS: True,
            CONF_NOTIFY_TARGETS: [PHONE],
            CONF_NOTIFY_ICON_URL: "/local/dashcam.png",
            CONF_NOTIFY_CLICK_URL: "/lovelace/car",
            **options,
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry


async def refresh(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)


def ms(when: datetime) -> int:
    return int(when.timestamp() * 1000)


async def new_alarm(
    hass: HomeAssistant, entry: MockConfigEntry, alarm_id: str, alarm_type: int = 101, age_s: int = 0, **extra: Any
) -> None:
    created_ms = int(time.time() * 1000) - age_s * 1000
    FakeMaiClient.alarms = [alarm_json(alarm_id, created_ms, alarm_type, **extra), *FakeMaiClient.alarms]
    await refresh(hass, entry)


async def poll(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.runtime_data.notifier.async_poll_done(entry.runtime_data.data)
    await hass.async_block_till_done(wait_background_tasks=True)


def shown_time(when: datetime) -> str:
    """The time as the English messages show it."""
    local = dt_util.as_local(when)
    return local.strftime("%H:%M" if local.date() == dt_util.now().date() else "%b %d, %H:%M")


def sim_message(message_id: int, trigger: int, created_ms: int, device: str = DEVICE_ID, **body: Any) -> dict:
    return {
        "id": message_id,
        "type": 16,
        "status": 1,
        "deviceId": device,
        "createTimeStamp": created_ms,
        "body": json.dumps({"triggerType": trigger, **body}),
    }


async def test_no_target_no_notification(hass: HomeAssistant, fake_client, phone, tmp_path: Path) -> None:
    entry = await setup_entry(hass, tmp_path, **{CONF_NOTIFY_TARGETS: []})
    await new_alarm(hass, entry, "new")
    assert phone == []
    assert SIM_CALL not in FakeMaiClient.instances[-1].calls
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(DOMAIN, "send_test_notification", {"device_id": DEVICE_ID}, blocking=True)


async def test_alarm_picture_and_outcome(hass: HomeAssistant, fake_client, phone, tmp_path: Path) -> None:
    entry = await setup_entry(hass, tmp_path)
    assert phone == []  # the alarms found at setup are only the baseline

    await new_alarm(hass, entry, "new", 101, eventStatus=1)
    # The alarm, then the same notification with the archived picture
    assert len(phone) == 2
    first, update = phone
    assert first.data["title"] == "My car: parking collision"
    assert first.data["message"].startswith("Collision detected at ")
    data = first.data["data"]
    assert data["tag"] == COLLISION_TAG
    assert data["group"] == "70mai My car"
    assert data["notification_icon"] == "mdi:car-emergency"
    assert data["icon_url"] == "/local/dashcam.png"
    assert data["clickAction"] == data["url"] == "/lovelace/car"
    assert data["priority"] == "high" and data["ttl"] == 6 * 3600 and data["importance"] == "high"
    assert data["push"] == {"interruption-level": "time-sensitive"}
    assert data["channel"] == "70mai alarms"
    assert "image" not in data and "alert_once" not in data

    data = update.data["data"]
    assert data["tag"] == COLLISION_TAG and data["channel"] == "70mai alarms"
    assert data["alert_once"] is True and "priority" not in data
    assert data["push"] == {"interruption-level": "passive"}
    image = data["image"]
    assert image.startswith("/media/local/archive/my_car/") and image.endswith("_collision_new_picture.jpg")
    assert update.data["message"].endswith("Files saved in the archive.")

    # The collision is confirmed later: the notification changes without ringing.
    FakeMaiClient.alarms[0]["eventStatus"] = 3
    await refresh(hass, entry)
    assert len(phone) == 3
    assert phone[2].data["message"].startswith("Collision at ")
    assert "uploaded" in phone[2].data["message"]
    assert phone[2].data["data"]["alert_once"] is True
    assert phone[2].data["data"]["image"] == image
    await refresh(hass, entry)
    assert len(phone) == 3  # nothing changed


async def test_video_alarm_picture(hass: HomeAssistant, fake_client, phone, tmp_path: Path) -> None:
    entry = await setup_entry(hass, tmp_path)
    await new_alarm(hass, entry, "vid", 107, pictureUrl=None)
    assert len(phone) == 2
    # Without a photo, the cover of the video
    assert phone[1].data["data"]["image"].endswith("_vid_front_video_cover.jpg")


async def test_cancelled_collision(hass: HomeAssistant, fake_client, phone, tmp_path: Path) -> None:
    entry = await setup_entry(hass, tmp_path, **{CONF_DOWNLOAD_MEDIA: False})
    await new_alarm(hass, entry, "boarding", 101, eventStatus=2)  # the owner got in
    assert phone == []
    await new_alarm(hass, entry, "bump", 101, eventStatus=1)
    FakeMaiClient.alarms[0]["eventStatus"] = 2
    await refresh(hass, entry)
    assert len(phone) == 2
    assert "warning cancelled" in phone[1].data["message"]
    assert phone[1].data["data"]["alert_once"] is True


async def test_alarm_filters(hass: HomeAssistant, fake_client, phone, tmp_path: Path) -> None:
    entry = await setup_entry(hass, tmp_path, **{CONF_NOTIFY_EVENTS: ["collision"], CONF_DOWNLOAD_MEDIA: False})
    await new_alarm(hass, entry, "person", 107)  # not chosen
    await new_alarm(hass, entry, "late", 101, age_s=3 * 3600)  # found too late
    assert phone == []
    await new_alarm(hass, entry, "hit", 101)
    assert len(phone) == 1
    assert "uploaded" in phone[0].data["message"]
    assert SIM_CALL not in FakeMaiClient.instances[-1].calls  # the SIM messages are not wanted


async def test_burst(hass: HomeAssistant, fake_client, phone, tmp_path: Path) -> None:
    entry = await setup_entry(hass, tmp_path, **{CONF_DOWNLOAD_MEDIA: False})
    await new_alarm(hass, entry, "a1", 107)
    await new_alarm(hass, entry, "a2", 107)
    await new_alarm(hass, entry, "c1", 101)
    assert len(phone) == 3
    first, second, collision = phone
    assert first.data["data"]["tag"] == second.data["data"]["tag"] == PERSON_TAG
    assert "priority" in first.data["data"] and "alert_once" not in first.data["data"]
    # The second alarm of the kind updates the first notification quietly.
    assert second.data["data"]["alert_once"] is True and "priority" not in second.data["data"]
    assert "2 alarms like this since " in second.data["message"]
    # Another kind rings on its own.
    assert collision.data["data"]["tag"] == COLLISION_TAG and "alert_once" not in collision.data["data"]

    # Ten minutes after the notification rang, the next alarm rings again.
    entry.runtime_data.notifier._bursts[PERSON_TAG].rang -= timedelta(minutes=11)
    await new_alarm(hass, entry, "a3", 107)
    assert "alert_once" not in phone[3].data["data"]
    assert "alarms like this" not in phone[3].data["message"]


async def test_swiped_notification(hass: HomeAssistant, fake_client, phone, tmp_path: Path) -> None:
    entry = await setup_entry(hass, tmp_path, **{CONF_DOWNLOAD_MEDIA: False})
    notifier = entry.runtime_data.notifier
    state = entry.runtime_data.data[DEVICE_ID]
    await new_alarm(hass, entry, "bump", 101, eventStatus=1)
    assert len(phone) == 1
    hass.bus.async_fire("mobile_app_notification_cleared", {"tag": COLLISION_TAG, "title": "x"})
    hass.bus.async_fire("mobile_app_notification_cleared", {"tag": "someone_else"})
    await hass.async_block_till_done()

    # The updates of a message swiped away are dropped: picture and outcome.
    bump = next(alarm for alarm in state.alarms if alarm.alarm_id == "bump")
    notifier.async_media_saved(state, bump, {"picture": str(tmp_path / "archive" / "bump.jpg")})
    FakeMaiClient.alarms[0]["eventStatus"] = 3
    await refresh(hass, entry)
    assert len(phone) == 1

    # A new alarm of the kind rings again, also within the burst window...
    await new_alarm(hass, entry, "bump2", 101, eventStatus=1)
    assert len(phone) == 2
    assert "alert_once" not in phone[1].data["data"] and phone[1].data["data"]["priority"] == "high"
    assert "2 alarms like this since " in phone[1].data["message"]
    # ...and the updates of the new message are sent again, quietly.
    bump2 = next(alarm for alarm in state.alarms if alarm.alarm_id == "bump2")
    notifier.async_media_saved(state, bump2, {"picture": str(tmp_path / "archive" / "bump2.jpg")})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(phone) == 3
    assert phone[2].data["data"]["alert_once"] is True
    assert phone[2].data["data"]["image"] == "/media/local/archive/bump2.jpg"


async def test_text_only_targets(hass: HomeAssistant, fake_client, phone, tmp_path: Path) -> None:
    speaker = async_mock_service(hass, "notify", "send_message")
    hass.states.async_set("notify.speaker", "unknown")
    family = async_mock_service(hass, "notify", "family")  # e.g. a notify group
    entry = await setup_entry(hass, tmp_path, **{CONF_NOTIFY_TARGETS: [PHONE, "notify.speaker", "family"]})
    await new_alarm(hass, entry, "p1", 107)  # rings, then gets its picture
    await new_alarm(hass, entry, "p2", 107)  # within the burst: an update, then its picture
    assert len(phone) == 4
    # Text-only targets cannot update a message: they get the one that rang, and nothing else.
    assert len(speaker) == 1 and len(family) == 1
    assert speaker[0].data["entity_id"] == "notify.speaker"
    assert "data" not in family[0].data
    assert family[0].data["title"] == "My car: suspicious person"


async def test_messages_keep_their_order(hass: HomeAssistant, fake_client, tmp_path: Path) -> None:
    gate = asyncio.Event()
    calls: list[ServiceCall] = []

    async def slow_phone(call: ServiceCall) -> None:
        calls.append(call)
        if len(calls) == 1:
            await gate.wait()

    hass.services.async_register("notify", "mobile_app_slow", slow_phone)
    entry = await setup_entry(hass, tmp_path, **{CONF_NOTIFY_TARGETS: ["mobile_app_slow"], CONF_DOWNLOAD_MEDIA: False})
    coordinator = entry.runtime_data
    state = coordinator.data[DEVICE_ID]
    alarm = Alarm.from_json(alarm_json("slow", int(time.time() * 1000), 107))
    coordinator.notifier.async_alarm(state, alarm)
    coordinator.notifier.async_media_saved(state, alarm, {"picture": str(tmp_path / "archive" / "slow.jpg")})
    for _ in range(10):
        await asyncio.sleep(0)
    # The picture waits for the alarm, still on its way to the slow phone.
    assert len(calls) == 1 and "image" not in calls[0].data["data"]
    gate.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(calls) == 2 and calls[1].data["data"]["image"] == "/media/local/archive/slow.jpg"


async def test_italian_texts(hass: HomeAssistant, fake_client, phone, tmp_path: Path) -> None:
    hass.config.language = "it"
    entry = await setup_entry(hass, tmp_path, **{CONF_DOWNLOAD_MEDIA: False})
    await new_alarm(hass, entry, "fence", 102, fenceName="Casa")
    await new_alarm(hass, entry, "fence2", 109)
    assert phone[0].data["title"] == "My car: uscita dal recinto virtuale"
    assert "«Casa»" in phone[0].data["message"]
    assert phone[0].data["data"]["channel"] == "Allarmi 70mai"
    assert phone[0].data["data"]["notification_icon"] == "mdi:map-marker-remove"
    assert phone[1].data["message"].startswith("L'auto è entrata nel recinto virtuale alle ")


async def test_low_voltage(hass: HomeAssistant, fake_client, phone, tmp_path: Path) -> None:
    hass.config.language = "it"
    entry = await setup_entry(hass, tmp_path, **{CONF_DOWNLOAD_MEDIA: False})
    state = entry.runtime_data.data[DEVICE_ID]
    state.voltage, state.voltage_series, state.voltage_time = 12.1, "parked", dt_util.utcnow()
    await poll(hass, entry)
    assert len(phone) == 1
    assert phone[0].data["title"] == "My car: batteria dell'auto bassa"
    assert "è a 12,10 V" in phone[0].data["message"] and "di 12,2 V" in phone[0].data["message"]
    assert phone[0].data["data"]["tag"] == BATTERY_TAG
    assert phone[0].data["data"]["notification_icon"] == "mdi:car-battery"

    await poll(hass, entry)  # still low: no repeat
    state.voltage = 12.4  # a little higher: still no repeat
    await poll(hass, entry)
    state.voltage = 11.9
    await poll(hass, entry)
    assert len(phone) == 1

    state.voltage, state.voltage_series = 14.1, "running"  # charged while driving
    await poll(hass, entry)
    state.voltage, state.voltage_series = 12.0, "parked"
    await poll(hass, entry)
    assert len(phone) == 2

    # Recharged while parked (e.g. a charger): warns again after the next drop.
    state.voltage = 12.7
    await poll(hass, entry)
    state.voltage = 12.13
    await poll(hass, entry)
    assert len(phone) == 3
    assert "è a 12,13 V" in phone[2].data["message"]

    # Readings while driving and old readings never warn.
    entry.runtime_data.notify_store(DEVICE_ID).clear()
    state.voltage_series = "running"
    await poll(hass, entry)
    state.voltage_series, state.voltage_time = "parked", dt_util.utcnow() - timedelta(hours=7)
    await poll(hass, entry)
    assert len(phone) == 3

    # A 24 V vehicle
    state.voltage, state.voltage_time = 24.6, dt_util.utcnow()
    await poll(hass, entry)
    assert len(phone) == 3
    state.voltage = 24.2
    await poll(hass, entry)
    assert len(phone) == 4
    assert "24,20 V" in phone[3].data["message"] and "24,4 V" in phone[3].data["message"]


async def test_thresholds_from_the_options(hass: HomeAssistant, fake_client, phone, tmp_path: Path) -> None:
    options = {CONF_DOWNLOAD_MEDIA: False, CONF_NOTIFY_LOW_VOLTAGE: 11.8, CONF_NOTIFY_OFFLINE_MINUTES: 60}
    entry = await setup_entry(hass, tmp_path, **options)
    coordinator = entry.runtime_data
    state = coordinator.data[DEVICE_ID]
    state.voltage, state.voltage_series, state.voltage_time = 12.0, "parked", dt_util.utcnow()
    await poll(hass, entry)
    assert phone == []
    state.voltage = 11.7
    await poll(hass, entry)
    assert len(phone) == 1
    assert "11.70 V" in phone[0].data["message"] and "11.8 V" in phone[0].data["message"]

    state.status = DashcamStatus.from_json({"status": 0})
    await poll(hass, entry)
    store = coordinator.notify_store(DEVICE_ID)
    store["offline_since"] = (dt_util.utcnow() - timedelta(minutes=31)).isoformat()
    await poll(hass, entry)
    assert len(phone) == 1
    store["offline_since"] = (dt_util.utcnow() - timedelta(minutes=61)).isoformat()
    await poll(hass, entry)
    assert len(phone) == 2
    assert phone[1].data["title"] == "My car: dashcam offline"


async def test_shutdown_replaces_battery_warning(hass: HomeAssistant, fake_client, phone, tmp_path: Path) -> None:
    entry = await setup_entry(hass, tmp_path, **{CONF_DOWNLOAD_MEDIA: False})
    await new_alarm(hass, entry, "cutoff", 105)
    assert len(phone) == 1
    assert phone[0].data["title"] == "My car: turned off, battery low"
    assert phone[0].data["data"]["tag"] == BATTERY_TAG
    # The low reading that follows the shutdown does not hide it.
    state = entry.runtime_data.data[DEVICE_ID]
    state.voltage, state.voltage_series, state.voltage_time = 11.9, "off", dt_util.utcnow()
    await poll(hass, entry)
    assert len(phone) == 1

    # Nor does the dashcam going offline because of it.
    state.status = DashcamStatus.from_json({"status": 0})
    await poll(hass, entry)
    store = entry.runtime_data.notify_store(DEVICE_ID)
    store["offline_since"] = (dt_util.utcnow() - timedelta(hours=1)).isoformat()
    await poll(hass, entry)
    assert len(phone) == 1
    state.status = DashcamStatus.from_json({"status": 1})
    await poll(hass, entry)
    assert len(phone) == 1  # no "back online" for an offline that was not notified


async def test_offline_and_back(hass: HomeAssistant, fake_client, phone, tmp_path: Path) -> None:
    entry = await setup_entry(hass, tmp_path)
    coordinator = entry.runtime_data
    state = coordinator.data[DEVICE_ID]
    state.status = DashcamStatus.from_json({"status": 0})
    await poll(hass, entry)
    store = coordinator.notify_store(DEVICE_ID)
    assert "offline_since" in store
    await poll(hass, entry)  # offline for less than 30 minutes
    assert phone == []

    since = dt_util.utcnow() - timedelta(minutes=31)
    store["offline_since"] = since.isoformat()
    await poll(hass, entry)
    await poll(hass, entry)
    assert len(phone) == 1
    assert phone[0].data["title"] == "My car: dashcam offline"
    # The last contact of the cloud is too old to be believed: the first poll that found it offline.
    assert phone[0].data["message"].startswith(f"No contact since {shown_time(since)}. ")
    data = phone[0].data["data"]
    assert data["tag"] == CONNECTION_TAG and data["channel"] == "70mai notices" and data["importance"] == "default"
    assert "priority" not in data

    state.status = DashcamStatus.from_json({"status": 3})
    await poll(hass, entry)
    assert len(phone) == 2
    assert phone[1].data["title"] == "My car: dashcam back online"
    assert phone[1].data["data"]["tag"] == CONNECTION_TAG
    assert phone[1].data["data"]["alert_once"] is True
    assert "offline_since" not in coordinator.notify_store(DEVICE_ID)

    # Back online after the offline message was swiped away: a message of its own.
    state.status = DashcamStatus.from_json({"status": 0})
    await poll(hass, entry)
    store["offline_since"] = since.isoformat()
    await poll(hass, entry)
    hass.bus.async_fire("mobile_app_notification_cleared", {"tag": CONNECTION_TAG})
    state.status = DashcamStatus.from_json({"status": 4})
    await poll(hass, entry)
    assert len(phone) == 4
    assert phone[3].data["title"] == "My car: dashcam back online"
    assert "alert_once" not in phone[3].data["data"]


async def test_offline_last_contact(hass: HomeAssistant, fake_client, phone, tmp_path: Path) -> None:
    entry = await setup_entry(hass, tmp_path, **{CONF_DOWNLOAD_MEDIA: False})
    coordinator = entry.runtime_data
    state = coordinator.data[DEVICE_ID]
    store = coordinator.notify_store(DEVICE_ID)
    now = dt_util.utcnow()

    # A shutdown long before the last contact does not explain going offline.
    state.alarms = [Alarm.from_json(alarm_json("cutoff", ms(now - timedelta(hours=5)), 105))]
    assert state.detail is not None
    state.detail = replace(state.detail, report_time=now - timedelta(minutes=40))
    state.status = DashcamStatus.from_json({"status": 0})
    await poll(hass, entry)
    store["offline_since"] = (now - timedelta(minutes=31)).isoformat()
    await poll(hass, entry)
    assert len(phone) == 1
    assert phone[0].data["message"].startswith(f"No contact since {shown_time(now - timedelta(minutes=40))}. ")

    state.status = DashcamStatus.from_json({"status": 2})
    await poll(hass, entry)
    assert len(phone) == 2  # back online

    # A shutdown within the hour before the last contact does, even if found much later.
    state.alarms = [Alarm.from_json(alarm_json("cutoff2", ms(now - timedelta(hours=2, minutes=30)), 105))]
    state.detail = replace(state.detail, report_time=now - timedelta(hours=2))
    state.status = DashcamStatus.from_json({"status": 0})
    await poll(hass, entry)
    store["offline_since"] = (now - timedelta(minutes=31)).isoformat()
    await poll(hass, entry)
    assert len(phone) == 2


async def test_offline_and_parking_surveillance(hass: HomeAssistant, fake_client, phone, tmp_path: Path) -> None:
    entry = await setup_entry(hass, tmp_path, **{CONF_DOWNLOAD_MEDIA: False})
    coordinator = entry.runtime_data
    state = coordinator.data[DEVICE_ID]
    store = coordinator.notify_store(DEVICE_ID)

    async def offline_after(status: int) -> None:
        state.status = DashcamStatus.from_json({"status": status})
        await poll(hass, entry)
        state.status = DashcamStatus.from_json({"status": 0})
        await poll(hass, entry)
        store["offline_since"] = (dt_util.utcnow() - timedelta(minutes=31)).isoformat()
        await poll(hass, entry)

    # Settings unknown: offline right after driving is a dashcam that turns off with the car...
    await offline_after(1)
    assert phone == []
    # ...offline while parked is not.
    await offline_after(2)
    assert len(phone) == 1
    # One kind of parking surveillance on: the dashcam should stay online, also after driving.
    state.settings = {"collision_detection_enable": "1", "parking_activity_enable": "0", "lapserec_on": "0"}
    await offline_after(1)
    assert [call.data["title"] for call in phone] == [
        "My car: dashcam offline",
        "My car: dashcam back online",
        "My car: dashcam offline",
    ]


async def test_offline_with_parking_surveillance_off(hass: HomeAssistant, fake_client, phone, tmp_path: Path) -> None:
    entry = await setup_entry(hass, tmp_path)
    state = entry.runtime_data.data[DEVICE_ID]
    state.settings = {"collision_detection_enable": "0", "parking_activity_enable": "0", "lapserec_on": "0"}
    state.status = DashcamStatus.from_json({"status": 0})
    await poll(hass, entry)
    entry.runtime_data.notify_store(DEVICE_ID)["offline_since"] = (dt_util.utcnow() - timedelta(hours=2)).isoformat()
    await poll(hass, entry)
    assert phone == []  # the dashcam turns off with the car


async def test_offline_before_the_targets(hass: HomeAssistant, fake_client, phone, tmp_path: Path) -> None:
    entry = await setup_entry(hass, tmp_path, **{CONF_NOTIFY_TARGETS: [], CONF_DOWNLOAD_MEDIA: False})
    state = entry.runtime_data.data[DEVICE_ID]
    state.status = DashcamStatus.from_json({"status": 0})
    await poll(hass, entry)
    store = entry.runtime_data.notify_store(DEVICE_ID)
    store["offline_since"] = (dt_util.utcnow() - timedelta(hours=1)).isoformat()
    await poll(hass, entry)
    assert store["offline_notified"] is False  # followed even without targets

    # Targets added while it is still offline: the old episode is not announced.
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_NOTIFY_TARGETS: [PHONE]})
    await hass.async_block_till_done(wait_background_tasks=True)
    FakeMaiClient.status_code = 0
    await refresh(hass, entry)
    assert phone == []


async def test_state_survives_reload(hass: HomeAssistant, fake_client, phone, tmp_path: Path) -> None:
    entry = await setup_entry(hass, tmp_path, **{CONF_DOWNLOAD_MEDIA: False})
    coordinator = entry.runtime_data
    state = coordinator.data[DEVICE_ID]
    state.voltage, state.voltage_series, state.voltage_time = 12.0, "parked", dt_util.utcnow()
    state.status = DashcamStatus.from_json({"status": 0})
    await poll(hass, entry)
    coordinator.notify_store(DEVICE_ID)["offline_since"] = (dt_util.utcnow() - timedelta(hours=1)).isoformat()
    await poll(hass, entry)
    assert [call.data["title"] for call in phone] == ["My car: car battery low", "My car: dashcam offline"]

    FakeMaiClient.status_code = 0  # still offline after the reload
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    state = entry.runtime_data.data[DEVICE_ID]
    state.voltage, state.voltage_series, state.voltage_time = 12.0, "parked", dt_util.utcnow()
    await poll(hass, entry)
    assert len(phone) == 2  # neither message again

    FakeMaiClient.status_code = 3
    await refresh(hass, entry)
    assert len(phone) == 3
    assert phone[2].data["title"] == "My car: dashcam back online"


async def test_sim_messages(hass: HomeAssistant, fake_client, phone, tmp_path: Path) -> None:
    hass.config.language = "it"
    now = dt_util.utcnow()
    FakeMaiClient.messages = [sim_message(1, 101, ms(now - timedelta(hours=1)), remindMB=80)]
    entry = await setup_entry(hass, tmp_path, **{CONF_DOWNLOAD_MEDIA: False})
    coordinator = entry.runtime_data
    client = FakeMaiClient.instances[-1]
    assert client.calls.count(SIM_CALL) == 1
    assert phone == []  # the first look only takes note of what is there

    FakeMaiClient.messages = [
        sim_message(5, 102, ms(now - timedelta(seconds=10)), device="another-device"),
        sim_message(3, 103, ms(now - timedelta(seconds=30))),  # without the number of days
        sim_message(2, 101, ms(now - timedelta(minutes=1)), remindMB=50),
        sim_message(4, 2001, ms(now - timedelta(minutes=1))),  # not about the SIM
        *FakeMaiClient.messages,
    ]
    await refresh(hass, entry)
    assert phone == []  # read again only after a while
    coordinator._next_messages = None
    await refresh(hass, entry)
    assert client.calls.count(SIM_CALL) == 2
    assert [call.data["title"] for call in phone] == [
        "My car: dati 4G quasi finiti",
        "My car: piano dati 4G in scadenza",
        "My car: dati 4G esauriti",  # the only dashcam of the account
    ]
    assert phone[0].data["message"].startswith("Restano 50 MB di dati 4G per questo mese.")
    assert phone[1].data["message"].startswith("Il piano dati 4G sta per scadere.")
    data = phone[0].data["data"]
    assert data["tag"] == SIM_TAG and data["channel"] == "Avvisi 70mai" and "priority" not in data
    assert data["notification_icon"] == "mdi:sim-alert"

    coordinator._next_messages = None
    await refresh(hass, entry)
    assert len(phone) == 3  # nothing new

    # Messages found days later are old news.
    coordinator.notify_store("account")["messages_seen"] = (now - timedelta(days=4)).isoformat()
    FakeMaiClient.messages = [sim_message(6, 102, ms(now - timedelta(days=3)))]
    coordinator._next_messages = None
    await refresh(hass, entry)
    assert len(phone) == 3

    # When the message center cannot be read, it is tried again hours later.
    FakeMaiClient.messages_error = MaiApiError("/accountApi/V4/getAccountNotifyList", 1, "nope")
    coordinator._next_messages = None
    await refresh(hass, entry)
    assert coordinator.last_update_success
    assert coordinator._next_messages is not None
    assert coordinator._next_messages - dt_util.utcnow() > timedelta(hours=5)


async def test_targets_and_test_message(hass: HomeAssistant, fake_client, phone, tmp_path: Path) -> None:
    speaker = async_mock_service(hass, "notify", "send_message")
    hass.states.async_set("notify.speaker", "unknown")
    other = async_mock_service(hass, "notify", "other_phone")
    targets = ["missing_service", "notify.speaker", "notify.other_phone", PHONE]
    await setup_entry(hass, tmp_path, **{CONF_NOTIFY_TARGETS: targets})
    with patch("custom_components.seventymai.notifications._LOGGER.warning") as warning:
        await hass.services.async_call(DOMAIN, "send_test_notification", {"device_id": DEVICE_ID}, blocking=True)
        await hass.services.async_call(
            "button", "press", {"entity_id": "button.my_car_test_notification"}, blocking=True
        )
    assert warning.call_count == 1  # once per failing target
    assert len(phone) == 2
    assert phone[0].data["title"] == "My car: test notification"
    assert "test" in phone[0].data["message"]
    data = phone[0].data["data"]
    assert data["tag"] == f"seventymai_test_{DEVICE_ID}"
    assert data["icon_url"] == "/local/dashcam.png"
    assert "priority" not in data
    # A notify entity gets the text only.
    assert len(speaker) == 2
    assert speaker[0].data == {
        "entity_id": "notify.speaker",
        "title": "My car: test notification",
        "message": phone[0].data["message"],
    }
    # A notify service written with its domain is still a service.
    assert len(other) == 2 and "data" not in other[0].data


async def test_test_message_fails(hass: HomeAssistant, fake_client, tmp_path: Path) -> None:
    entry = await setup_entry(hass, tmp_path, **{CONF_NOTIFY_TARGETS: ["missing_service"]})
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(DOMAIN, "send_test_notification", {"device_id": DEVICE_ID}, blocking=True)
    assert err.value.translation_key == "notify_failed"
    # The missing target shows up in Repairs until a message reaches it.
    issues = ir.async_get(hass)
    issue = issues.async_get_issue(DOMAIN, "notify_target_missing_missing_service")
    assert issue is not None and issue.translation_placeholders == {"target": "missing_service"}
    calls = async_mock_service(hass, "notify", "missing_service")
    await hass.services.async_call(DOMAIN, "send_test_notification", {"device_id": DEVICE_ID}, blocking=True)
    assert len(calls) == 1
    assert issues.async_get_issue(DOMAIN, "notify_target_missing_missing_service") is None

    hass.services.async_remove("notify", "missing_service")
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(DOMAIN, "send_test_notification", {"device_id": DEVICE_ID}, blocking=True)
    assert issues.async_get_issue(DOMAIN, "notify_target_missing_missing_service") is not None
    await hass.config_entries.async_unload(entry.entry_id)
    assert issues.async_get_issue(DOMAIN, "notify_target_missing_missing_service") is None


async def test_missing_and_unavailable_entities(hass: HomeAssistant, fake_client, tmp_path: Path) -> None:
    async_mock_service(hass, "notify", "send_message")
    hass.states.async_set("notify.tv", "unavailable")
    await setup_entry(hass, tmp_path, **{CONF_NOTIFY_TARGETS: ["notify.gone", "notify.tv"]})
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(DOMAIN, "send_test_notification", {"device_id": DEVICE_ID}, blocking=True)
    assert err.value.translation_placeholders == {"targets": "notify.gone, notify.tv"}
    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, "notify_target_missing_notify_gone") is not None
    # Unavailable for now (e.g. its integration is loading): not a missing target
    assert issues.async_get_issue(DOMAIN, "notify_target_missing_notify_tv") is None


async def test_failing_target_does_not_stop_the_others(hass: HomeAssistant, fake_client, phone, tmp_path: Path) -> None:
    async def broken(call: ServiceCall) -> None:
        raise RuntimeError("push relay down")

    hass.services.async_register("notify", "mobile_app_broken", broken)
    targets = ["mobile_app_broken", PHONE]
    entry = await setup_entry(hass, tmp_path, **{CONF_NOTIFY_TARGETS: targets, CONF_DOWNLOAD_MEDIA: False})
    with patch("custom_components.seventymai.notifications._LOGGER.warning") as warning:
        await new_alarm(hass, entry, "hit", 101)
        await new_alarm(hass, entry, "hit2", 107)
    assert len(phone) == 2
    assert warning.call_count == 1


async def test_waits_for_start(hass: HomeAssistant, fake_client, phone, tmp_path: Path) -> None:
    entry = await setup_entry(hass, tmp_path, **{CONF_DOWNLOAD_MEDIA: False})
    hass.set_state(CoreState.starting)  # e.g. the phones are not loaded yet
    FakeMaiClient.alarms = [alarm_json("early", int(time.time() * 1000), 107), *FakeMaiClient.alarms]
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert phone == []
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(phone) == 1


def test_media_url_path(tmp_path: Path) -> None:
    hass = SimpleNamespace(
        config=SimpleNamespace(media_dirs={"local": str(tmp_path / "media"), "nas": str(tmp_path / "share")})
    )
    picture = tmp_path / "media" / "nas photos" / "car" / "2026-12-11" / "a.jpg"
    assert media_url_path(hass, str(picture)) == "/media/local/nas%20photos/car/2026-12-11/a.jpg"
    assert media_url_path(hass, str(tmp_path / "share" / "b.jpg")) == "/media/nas/b.jpg"
    assert media_url_path(hass, str(tmp_path / "elsewhere" / "c.jpg")) is None
    assert media_url_path(hass, str(tmp_path / "media")) is None
    assert media_url_path(hass, str(tmp_path / "media2" / "d.jpg")) is None
