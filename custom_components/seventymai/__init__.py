"""70mai Dashcam 4G integration.

Brings the cloud features of 70mai dashcams with the 4G module into Home
Assistant: position and real-time tracking, status, battery voltage, alarm
center with automatic local archive of pictures/videos, anti-theft mode,
wake-up, remote live view and the settings kept by the dashcam.
"""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_LATITUDE, ATTR_LONGITUDE, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.typing import ConfigType
import voluptuous as vol

from .api import MaiError, MaiLiveError
from .api.const import FENCE_MAX_RADIUS_KM
from .api.models import Geofence
from .const import (
    ATTR_CAMERA,
    ATTR_DAYS,
    ATTR_DEVICE_ID,
    ATTR_NAME,
    ATTR_RADIUS,
    CONF_LIVE_CAMERA,
    CONF_LIVE_MAX_MINUTES,
    DEFAULT_LIVE_MAX_MINUTES,
    DOMAIN,
    LIVE_CAMERAS,
    PLATFORMS,
    SERVICE_DELETE_GEOFENCE,
    SERVICE_DOWNLOAD_ALARMS,
    SERVICE_SET_GEOFENCE,
    SERVICE_START_LIVE,
    SERVICE_STOP_LIVE,
    SERVICE_TEST_NOTIFICATION,
    SERVICE_WAKE_UP,
)
from .coordinator import SeventyMaiCoordinator
from .live import LiveManager
from .notifications import NotificationManager
from .settings import SettingsManager
from .stream_view import async_register as async_register_stream_view

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type SeventyMaiConfigEntry = ConfigEntry[SeventyMaiCoordinator]

SERVICE_DEVICE_SCHEMA = vol.Schema({vol.Required(ATTR_DEVICE_ID): cv.string})
SERVICE_START_LIVE_SCHEMA = vol.Schema(
    {vol.Required(ATTR_DEVICE_ID): cv.string, vol.Optional(ATTR_CAMERA): vol.In(LIVE_CAMERAS)}
)
SERVICE_SET_GEOFENCE_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): cv.string,
        vol.Required(ATTR_RADIUS): vol.All(vol.Coerce(int), vol.Range(min=1, max=FENCE_MAX_RADIUS_KM)),
        # Without coordinates: the home of Home Assistant
        vol.Inclusive(ATTR_LATITUDE, "position"): cv.latitude,
        vol.Inclusive(ATTR_LONGITUDE, "position"): cv.longitude,
        vol.Optional(ATTR_NAME, default=""): cv.string,
    }
)
SERVICE_DOWNLOAD_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_DEVICE_ID): cv.string,
        vol.Optional(ATTR_DAYS, default=1): vol.All(vol.Coerce(int), vol.Range(min=1, max=90)),
    }
)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the services and the video view (once for all accounts)."""
    _async_register_services(hass)
    async_register_stream_view(hass)
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: SeventyMaiConfigEntry) -> bool:
    if entry.version > 1:
        return False
    if entry.minor_version < 2:
        # The live view used to need a separate container, the "live bridge".
        options = {key: value for key, value in entry.options.items() if key not in ("bridge_url", "bridge_token")}
        hass.config_entries.async_update_entry(entry, options=options, minor_version=2)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: SeventyMaiConfigEntry) -> bool:
    coordinator = SeventyMaiCoordinator(hass, entry)
    coordinator.notifier = NotificationManager(hass, coordinator, entry.options)
    entry.async_on_unload(coordinator.notifier.async_clear_issues)
    entry.async_on_unload(coordinator.notifier.async_listen())
    await coordinator.async_config_entry_first_refresh()
    coordinator.live = live = LiveManager(
        hass,
        coordinator,
        entry.options.get(CONF_LIVE_CAMERA, LIVE_CAMERAS[0]),
        int(entry.options.get(CONF_LIVE_MAX_MINUTES, DEFAULT_LIVE_MAX_MINUTES)),
    )
    coordinator.settings = SettingsManager(hass, coordinator, live)
    entry.runtime_data = coordinator

    async def stop_live(event: Event) -> None:
        await live.async_shutdown()

    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stop_live))
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: SeventyMaiConfigEntry) -> bool:
    coordinator = entry.runtime_data
    if coordinator.live:
        await coordinator.live.async_shutdown()
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await coordinator.async_shutdown()
    return unloaded


async def _async_options_updated(hass: HomeAssistant, entry: SeventyMaiConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


# --------------------------------------------------------------------------- #
# services
# --------------------------------------------------------------------------- #


def _resolve(hass: HomeAssistant, device: str) -> tuple[SeventyMaiCoordinator, str]:
    """Accept a Home Assistant device id or a 70mai device id."""
    registry = dr.async_get(hass)
    if entry := registry.async_get(device):
        for domain, identifier in entry.identifiers:
            if domain == DOMAIN:
                device = identifier
                break
    for config_entry in hass.config_entries.async_loaded_entries(DOMAIN):
        coordinator: SeventyMaiCoordinator = config_entry.runtime_data
        if device in (coordinator.data or {}):
            return coordinator, device
    raise ServiceValidationError(f"Unknown 70mai device: {device}")


def _async_register_services(hass: HomeAssistant) -> None:
    async def wake_up(call: ServiceCall) -> None:
        coordinator, device_id = _resolve(hass, call.data[ATTR_DEVICE_ID])
        try:
            await coordinator.async_wake_up(device_id)
        except MaiError as err:
            raise HomeAssistantError(str(err)) from err

    async def download(call: ServiceCall) -> ServiceResponse:
        targets: list[tuple[SeventyMaiCoordinator, str | None]]
        if device := call.data.get(ATTR_DEVICE_ID):
            coordinator, device_id = _resolve(hass, device)
            targets = [(coordinator, device_id)]
        else:
            targets = [(e.runtime_data, None) for e in hass.config_entries.async_loaded_entries(DOMAIN)]
        total = 0
        for coordinator, device_id in targets:
            try:
                total += await coordinator.async_download_alarm_media(call.data[ATTR_DAYS], device_id)
            except MaiError as err:
                raise HomeAssistantError(str(err)) from err
        return {"files_saved": total}

    async def start_live(call: ServiceCall) -> ServiceResponse:
        coordinator, device_id = _resolve(hass, call.data[ATTR_DEVICE_ID])
        if coordinator.live is None:
            raise HomeAssistantError("Live view not ready")
        try:
            url = await coordinator.live.async_start(device_id, call.data.get(ATTR_CAMERA))
        except MaiLiveError as err:
            raise HomeAssistantError(str(err)) from err
        return {"stream_url": url}

    async def stop_live(call: ServiceCall) -> None:
        coordinator, device_id = _resolve(hass, call.data[ATTR_DEVICE_ID])
        if coordinator.live:
            await coordinator.live.async_stop(device_id)

    async def set_geofence(call: ServiceCall) -> None:
        coordinator, device_id = _resolve(hass, call.data[ATTR_DEVICE_ID])
        fence = Geofence(
            latitude=call.data.get(ATTR_LATITUDE, hass.config.latitude),
            longitude=call.data.get(ATTR_LONGITUDE, hass.config.longitude),
            radius_km=call.data[ATTR_RADIUS],
            name=call.data[ATTR_NAME],
        )
        try:
            await coordinator.async_save_geofence(device_id, fence)
        except MaiError as err:
            raise HomeAssistantError(f"Cannot save the geofence: {err}") from err

    async def delete_geofence(call: ServiceCall) -> None:
        coordinator, device_id = _resolve(hass, call.data[ATTR_DEVICE_ID])
        try:
            await coordinator.client.delete_fence(device_id)
            await coordinator.async_refresh_geofence(device_id)
        except MaiError as err:
            raise HomeAssistantError(f"Cannot delete the geofence: {err}") from err

    async def test_notification(call: ServiceCall) -> None:
        coordinator, device_id = _resolve(hass, call.data[ATTR_DEVICE_ID])
        assert coordinator.notifier is not None
        await coordinator.notifier.async_send_test(coordinator.data[device_id])

    hass.services.async_register(DOMAIN, SERVICE_SET_GEOFENCE, set_geofence, schema=SERVICE_SET_GEOFENCE_SCHEMA)
    hass.services.async_register(DOMAIN, SERVICE_DELETE_GEOFENCE, delete_geofence, schema=SERVICE_DEVICE_SCHEMA)
    hass.services.async_register(DOMAIN, SERVICE_WAKE_UP, wake_up, schema=SERVICE_DEVICE_SCHEMA)
    hass.services.async_register(
        DOMAIN,
        SERVICE_DOWNLOAD_ALARMS,
        download,
        schema=SERVICE_DOWNLOAD_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_START_LIVE,
        start_live,
        schema=SERVICE_START_LIVE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(DOMAIN, SERVICE_STOP_LIVE, stop_live, schema=SERVICE_DEVICE_SCHEMA)
    hass.services.async_register(DOMAIN, SERVICE_TEST_NOTIFICATION, test_notification, schema=SERVICE_DEVICE_SCHEMA)
