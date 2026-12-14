"""Config and options flows."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.seventymai.api import MaiAuthError, MaiConnectionError, Region
from custom_components.seventymai.config_flow import LoginResult
from custom_components.seventymai.const import (
    CONF_BASE_URL,
    CONF_IMAGE_DIR,
    CONF_NOTIFY_CLICK_URL,
    CONF_NOTIFY_EVENTS,
    CONF_NOTIFY_ICON_URL,
    CONF_NOTIFY_LOW_VOLTAGE,
    CONF_NOTIFY_OFFLINE_MINUTES,
    CONF_NOTIFY_TARGETS,
    CONF_REGION,
    CONF_SCAN_INTERVAL,
    CONF_UUID,
    DOMAIN,
)

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

USER_INPUT = {"email": " Me@Example.com ", "password": "pw", "region": "auto"}


async def test_user_flow(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.FORM

    with (
        patch(
            "custom_components.seventymai.config_flow._async_try_login",
            AsyncMock(return_value=LoginResult(Region.NA, 1, "https://us2-api.70mai.com")),
        ) as login,
        patch("custom_components.seventymai.async_setup_entry", AsyncMock(return_value=True)),
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Me@Example.com"
    data = result["data"]
    assert data["email"] == "Me@Example.com"
    assert data[CONF_REGION] == "us"
    assert data[CONF_BASE_URL] == "https://us2-api.70mai.com"
    assert len(data[CONF_UUID]) == 36
    assert login.await_args.args[3] == "auto"
    assert result["result"].unique_id == "me@example.com"


@pytest.mark.parametrize(
    ("error", "key"), [(MaiAuthError("no"), "invalid_auth"), (MaiConnectionError("x"), "cannot_connect")]
)
async def test_user_flow_errors(hass: HomeAssistant, error: Exception, key: str) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    with patch("custom_components.seventymai.config_flow._async_try_login", AsyncMock(side_effect=error)):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": key}


async def test_duplicate_account(hass: HomeAssistant) -> None:
    MockConfigEntry(domain=DOMAIN, unique_id="me@example.com", data={}).add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_region_probe_prefers_region_with_devices(hass: HomeAssistant) -> None:
    from custom_components.seventymai import config_flow

    class ProbeClient:
        def __init__(self, session, email, password, *, region, install_uuid):
            self.region = region

        async def login(self):
            if self.region is Region.INTL:
                raise MaiAuthError("wrong region")

        async def get_devices(self):
            return ["dev"] if self.region is Region.NA else []

        async def get_server_host(self):
            return "https://us-api.70mai.com"

        async def logout(self):
            return None

    with patch.object(config_flow, "MaiClient", ProbeClient):
        result = await config_flow._async_try_login(hass, "a@b.c", "pw", "auto", "uuid")
    assert result == LoginResult(Region.NA, 1, None)  # same host as the region default


async def test_options_flow(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id="me@example.com", data={}, options={"retention_days": 5})
    entry.add_to_hass(hass)
    for service in ("mobile_app_phone", "send_message", "notify", "family"):
        hass.services.async_register("notify", service, AsyncMock())
    hass.states.async_set("notify.kitchen_speaker", "unknown", {"friendly_name": "Kitchen speaker"})
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["last_step"] is False
    user_input = {
        CONF_SCAN_INTERVAL: 60,
        "download_media": True,
        "download_videos": False,
        "media_dir": "/media/70mai",
        "retention_days": 10,
        "live_camera": "front",
        "live_max_minutes": 2,
    }
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "notifications"
    assert result["last_step"] is True
    schema = result["data_schema"].schema
    targets = next(key for key in schema if key == CONF_NOTIFY_TARGETS)
    labels = {option["value"]: option["label"] for option in schema[targets].config["options"]}
    # The phones of the companion app first, then the other notify services and the notify entities.
    assert next(iter(labels)) == "mobile_app_phone"
    assert labels["mobile_app_phone"] == "notify.mobile_app_phone (Home Assistant app: picture, icon, updates)"
    assert labels["family"] == "notify.family (text only)"
    assert labels["notify.kitchen_speaker"] == "Kitchen speaker (notify.kitchen_speaker, text only)"
    # Not the action of the notify entities, nor the one that sends to every phone
    assert "send_message" not in labels and "notify" not in labels

    notifications = {
        CONF_NOTIFY_TARGETS: ["mobile_app_phone", "notify.nope"],
        CONF_NOTIFY_EVENTS: ["collision", "offline"],
        CONF_NOTIFY_LOW_VOLTAGE: 12.1,
        CONF_NOTIFY_OFFLINE_MINUTES: 45,
        CONF_NOTIFY_ICON_URL: "/local/dashcam.png",
    }
    result = await hass.config_entries.options.async_configure(result["flow_id"], notifications)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_NOTIFY_TARGETS: "unknown_target"}
    assert result["description_placeholders"] == {"target": "notify.nope"}
    defaults = {str(key): key.default() for key in result["data_schema"].schema if callable(key.default)}
    assert defaults[CONF_NOTIFY_LOW_VOLTAGE] == 12.1  # what was typed is kept

    notifications[CONF_NOTIFY_TARGETS] = ["mobile_app_phone"]
    result = await hass.config_entries.options.async_configure(result["flow_id"], notifications)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_SCAN_INTERVAL] == 60
    assert entry.options["retention_days"] == 10
    assert entry.options[CONF_IMAGE_DIR] == ""
    assert entry.options[CONF_NOTIFY_TARGETS] == ["mobile_app_phone"]
    assert entry.options[CONF_NOTIFY_EVENTS] == ["collision", "offline"]
    assert entry.options[CONF_NOTIFY_ICON_URL] == "/local/dashcam.png"
    assert entry.options[CONF_NOTIFY_CLICK_URL] == ""

    # Opening the options again keeps the choices, also a target that is gone for now.
    hass.services.async_remove("notify", "mobile_app_phone")
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)
    schema = result["data_schema"].schema
    defaults = {str(key): key.default() for key in schema if callable(key.default)}
    assert defaults[CONF_NOTIFY_TARGETS] == ["mobile_app_phone"]
    assert defaults[CONF_NOTIFY_EVENTS] == ["collision", "offline"]
    assert defaults[CONF_NOTIFY_LOW_VOLTAGE] == 12.1
    assert defaults[CONF_NOTIFY_OFFLINE_MINUTES] == 45
    suggested = {str(key): (key.description or {}).get("suggested_value") for key in schema}
    assert suggested[CONF_NOTIFY_ICON_URL] == "/local/dashcam.png"
    assert suggested[CONF_NOTIFY_CLICK_URL] == ""
    targets = next(key for key in schema if key == CONF_NOTIFY_TARGETS)
    assert {"value": "mobile_app_phone", "label": "mobile_app_phone"} in schema[targets].config["options"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**notifications, CONF_NOTIFY_EVENTS: ["collision"]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_NOTIFY_TARGETS] == ["mobile_app_phone"]
