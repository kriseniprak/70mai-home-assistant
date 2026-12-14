"""Live view: cloud side, stream for the player, life of the sessions."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
import voluptuous as vol
from yarl import URL

from custom_components.seventymai import live as live_module
from custom_components.seventymai.const import CONF_REGION, CONF_UUID, DOMAIN

from .fake_cloud import DEVICE_ID, FakeMaiClient
from .fake_connection import DELTA, KEY, FakeConnection

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")


@pytest.fixture
async def entry(hass: HomeAssistant, tmp_path) -> MockConfigEntry:
    FakeMaiClient.instances.clear()
    FakeMaiClient.alarms = []
    FakeMaiClient.status_code = 2  # awake, parking surveillance
    FakeConnection.reset()
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="me@example.com",
        data={"email": "me@example.com", "password": "pw", CONF_REGION: "eu", CONF_UUID: "UUID-1"},
        options={"media_dir": str(tmp_path)},
    )
    config_entry.add_to_hass(hass)
    with (
        patch("custom_components.seventymai.coordinator.MaiClient", FakeMaiClient),
        patch.object(live_module, "DashcamConnection", FakeConnection),
    ):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
        manager = config_entry.runtime_data.live
        yield config_entry
        await manager.async_shutdown()
    FakeMaiClient.status_code = 3


async def _start(hass: HomeAssistant, **extra) -> str:
    response = await hass.services.async_call(
        DOMAIN, "start_live", {"device_id": DEVICE_ID, **extra}, blocking=True, return_response=True
    )
    return response["stream_url"]


async def _stop(hass: HomeAssistant) -> None:
    await hass.services.async_call(DOMAIN, "stop_live", {"device_id": DEVICE_ID}, blocking=True)


async def _wait_for_state(hass: HomeAssistant, state: str) -> None:
    async with asyncio.timeout(5):
        while hass.states.get("sensor.my_car_live_view").state != state:
            await asyncio.sleep(0.01)


async def test_start_and_stop_live(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    url = URL(await _start(hass))
    assert (url.scheme, url.host, url.port) == ("http", hass.config.api.host, hass.config.api.port)
    assert url.path.startswith("/api/seventymai/live/") and len(url.name) == 32
    conn = FakeConnection.opened[0]
    assert conn.credentials == ("UID123", "tok", "eu", 4242, "PUBKEY")
    assert conn.camera == "front"
    assert hass.states.get("sensor.my_car_live_view").state == "streaming"
    assert float(hass.states.get("sensor.my_car_live_quota_left").state) == 10.0
    assert hass.states.get("switch.my_car_live_view").state == "on"

    await _stop(hass)
    assert conn.closed
    assert hass.states.get("sensor.my_car_live_view").state == "idle"
    assert any(call.startswith("living:") for call in FakeMaiClient.instances[-1].calls)


async def test_stream_for_the_player(hass: HomeAssistant, entry: MockConfigEntry, hass_client_no_auth) -> None:
    path = URL(await _start(hass)).path
    client = await hass_client_no_auth()
    response = await client.get(path)
    assert response.status == 200
    assert response.headers["Content-Type"] == "video/h264"
    assert await response.content.readexactly(len(KEY) + len(DELTA)) == KEY + DELTA
    assert (await client.get("/api/seventymai/live/idle")).status == 404

    await _stop(hass)
    async with asyncio.timeout(5):
        assert await response.content.read() == b""  # ends with the live view
    assert (await client.get(path)).status == 404


async def test_https(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """The certificate is not for the address used by go2rtc, which checks it with https."""
    hass.config.api.use_ssl = True
    assert (await _start(hass)).startswith("httpx://")


async def test_live_error_reported(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    FakeConnection.fail_with = "the dashcam does not answer"
    with pytest.raises(HomeAssistantError, match="does not answer"):
        await _start(hass)
    state = hass.states.get("sensor.my_car_live_view")
    assert state.state == "error"
    assert "does not answer" in state.attributes["error"]


async def test_stop_while_connecting(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    FakeConnection.hang = True
    start = asyncio.create_task(_start(hass))
    async with asyncio.timeout(5):
        while not FakeConnection.opened:
            await asyncio.sleep(0.01)
    await _stop(hass)
    with pytest.raises(HomeAssistantError, match="stopped"):
        await start
    assert FakeConnection.opened[0].closed
    assert hass.states.get("sensor.my_car_live_view").state == "idle"


async def test_dashcam_ends_the_session(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await _start(hass)
    FakeConnection.opened[0].video.put(None)
    await _wait_for_state(hass, "idle")
    assert hass.states.get("sensor.my_car_live_view").attributes["error"] == "the dashcam closed the session"
    assert hass.states.get("switch.my_car_live_view").state == "off"


async def test_stops_without_viewers(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    with patch.object(live_module, "LIVE_HEARTBEAT_SECONDS", 0.02), patch.object(live_module, "VIEWER_GRACE", 0.1):
        await _start(hass)
        await _wait_for_state(hass, "idle")
    assert FakeConnection.opened[0].closed


@pytest.mark.parametrize("how", ["stop", "unload"])
async def test_ends_with_home_assistant(hass: HomeAssistant, entry: MockConfigEntry, how: str) -> None:
    await _start(hass)
    if how == "unload":
        assert await hass.config_entries.async_unload(entry.entry_id)
    else:
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
        await hass.async_block_till_done()
    assert FakeConnection.opened[0].closed


async def test_provider_probe_does_not_start_live(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """HA asks the stream source to pick a WebRTC provider: no live session for that."""
    camera = hass.data["camera"].get_entity("camera.my_car")

    async def async_get_supported_provider() -> str | None:  # same name as in HA core
        return await camera.stream_source()

    assert (await async_get_supported_provider()).endswith("/api/seventymai/live/idle")
    assert not FakeConnection.opened
    assert hass.states.get("sensor.my_car_live_view").state == "idle"

    url = await camera.stream_source()  # a real viewer starts it
    assert len(FakeConnection.opened) == 1
    assert await async_get_supported_provider() == url


async def test_start_live_other_camera(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    url = await _start(hass, camera="rear")
    assert FakeConnection.opened[-1].camera == "rear"

    assert await _start(hass) == url  # no camera: the running session is reused
    assert len(FakeConnection.opened) == 1

    assert await _start(hass, camera="front") != url  # another camera: restarted
    assert FakeConnection.opened[0].closed
    assert FakeConnection.opened[1].camera == "front"

    with pytest.raises(vol.Invalid):
        await _start(hass, camera="side")


class FakeStream:
    """Home Assistant's own (HLS) stream of a camera."""

    available = True

    def __init__(self, source: str) -> None:
        self.source = source
        self.stopped = 0

    async def stop(self) -> None:
        self.stopped += 1


async def test_stream_stops_with_the_session(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Otherwise Home Assistant asks for the ended session again and again."""
    camera = hass.data["camera"].get_entity("camera.my_car")
    camera.stream = stream = FakeStream(await camera.stream_source())

    entry.runtime_data.async_update_listeners()  # an ordinary update during the live view
    await hass.async_block_till_done()
    assert camera.stream is stream and not stream.stopped

    await _stop(hass)
    await hass.async_block_till_done()
    assert camera.stream is None  # the next session gets a new one
    assert stream.stopped == 1


async def test_stream_stops_when_the_entry_is_unloaded(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    camera = hass.data["camera"].get_entity("camera.my_car")
    camera.stream = stream = FakeStream("http://localhost/old")
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert stream.stopped == 1
