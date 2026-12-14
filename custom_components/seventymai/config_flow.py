"""Config flow of the 70mai Dashcam 4G integration."""

from __future__ import annotations

from collections.abc import Mapping
import contextlib
from dataclasses import dataclass
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.translation import async_get_translations
import voluptuous as vol

from .api import MaiAuthError, MaiClient, MaiError, Region, new_install_uuid
from .api.const import REGION_HOSTS, REGION_PROBE_ORDER
from .const import (
    CONF_BASE_URL,
    CONF_DOWNLOAD_MEDIA,
    CONF_DOWNLOAD_VIDEOS,
    CONF_IMAGE_DIR,
    CONF_LIVE_CAMERA,
    CONF_LIVE_MAX_MINUTES,
    CONF_MEDIA_DIR,
    CONF_NOTIFY_CLICK_URL,
    CONF_NOTIFY_EVENTS,
    CONF_NOTIFY_ICON_URL,
    CONF_NOTIFY_LOW_VOLTAGE,
    CONF_NOTIFY_OFFLINE_MINUTES,
    CONF_NOTIFY_TARGETS,
    CONF_REGION,
    CONF_REQUIRE_MOUNT,
    CONF_RETENTION_DAYS,
    CONF_SCAN_INTERVAL,
    CONF_UUID,
    DEFAULT_DOWNLOAD_MEDIA,
    DEFAULT_DOWNLOAD_VIDEOS,
    DEFAULT_LIVE_MAX_MINUTES,
    DEFAULT_NOTIFY_LOW_VOLTAGE,
    DEFAULT_NOTIFY_OFFLINE_MINUTES,
    DEFAULT_REQUIRE_MOUNT,
    DEFAULT_RETENTION_DAYS,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    LIVE_CAMERAS,
    MIN_SCAN_INTERVAL,
    NOTIFY_EVENTS,
    REGION_AUTO,
)
from .media import default_media_dir

_LOGGER = logging.getLogger(__name__)

REGION_OPTIONS = [REGION_AUTO, *(region.value for region in Region)]
NOTIFY_DOMAIN = "notify"


async def async_notify_target_options(hass: HomeAssistant, selected: list[str]) -> list[SelectOptionDict]:
    """Notify services and entities; the companion app services first, as they take the rich messages."""
    translations = await async_get_translations(hass, hass.config.language, "common", [DOMAIN])
    prefix = f"component.{DOMAIN}.common."
    rich = translations.get(f"{prefix}target_companion_app", "Home Assistant app")
    text_only = translations.get(f"{prefix}target_text_only", "text only")
    services = sorted(
        service
        for service in hass.services.async_services_for_domain(NOTIFY_DOMAIN)
        # the action of the notify entities, and the one that sends to every phone
        if service not in ("send_message", NOTIFY_DOMAIN)
    )
    options: dict[str, str] = {}
    for service in sorted(services, key=lambda service: not service.startswith("mobile_app_")):
        kind = rich if service.startswith("mobile_app_") else text_only
        options[service] = f"{NOTIFY_DOMAIN}.{service} ({kind})"
    for state in sorted(hass.states.async_all(NOTIFY_DOMAIN), key=lambda state: state.entity_id):
        options[state.entity_id] = f"{state.name} ({state.entity_id}, {text_only})"
    for value in selected:  # keep a choice whose service is gone for now
        options.setdefault(value, value)
    return [SelectOptionDict(value=value, label=label) for value, label in options.items()]


def notify_target_exists(hass: HomeAssistant, target: str) -> bool:
    """Whether a notify service or entity has this name (with or without "notify.")."""
    if target.startswith(f"{NOTIFY_DOMAIN}."):
        if hass.states.get(target) is not None:
            return True
        target = target.removeprefix(f"{NOTIFY_DOMAIN}.")
    return target != "send_message" and hass.services.has_service(NOTIFY_DOMAIN, target)


@dataclass(slots=True)
class LoginResult:
    region: Region
    devices: int
    base_url: str | None  # API host assigned by the cloud configuration, if different


async def _async_try_login(
    hass: HomeAssistant, email: str, password: str, region_choice: str, install_uuid: str
) -> LoginResult:
    """Log in, probing the regional servers when ``auto`` is selected.

    Raises MaiAuthError when no server accepts the credentials, MaiError on
    connection problems.
    """
    session = async_get_clientsession(hass)
    regions = REGION_PROBE_ORDER if region_choice == REGION_AUTO else (Region(region_choice),)
    first_ok: LoginResult | None = None
    auth_error: MaiAuthError | None = None
    connection_error: MaiError | None = None
    for region in regions:
        client = MaiClient(session, email, password, region=region, install_uuid=install_uuid)
        host: str | None = None
        try:
            await client.login()
            devices = await client.get_devices()
            try:
                host = await client.get_server_host()
            except MaiError as err:
                _LOGGER.debug("Cannot read the 70mai server configuration: %s", err)
        except MaiAuthError as err:
            auth_error = err
            continue
        except MaiError as err:
            connection_error = err
            continue
        finally:
            # Do not keep a session open: the integration logs in again on setup.
            with contextlib.suppress(MaiError):
                await client.logout()
        result = LoginResult(region, len(devices), host if host and host != REGION_HOSTS[region] else None)
        if devices:
            return result
        first_ok = first_ok or result
    if first_ok:
        return first_ok
    if auth_error:
        raise auth_error
    raise connection_error or MaiError("no server reachable")


class SeventyMaiConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the setup of a 70mai account."""

    VERSION = 1
    MINOR_VERSION = 2

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            email = user_input[CONF_EMAIL].strip()
            await self.async_set_unique_id(email.lower())
            self._abort_if_unique_id_configured()
            install_uuid = new_install_uuid()
            try:
                result = await _async_try_login(
                    self.hass, email, user_input[CONF_PASSWORD], user_input[CONF_REGION], install_uuid
                )
            except MaiAuthError:
                errors["base"] = "invalid_auth"
            except MaiError:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error during 70mai login")
                errors["base"] = "unknown"
            else:
                if result.devices == 0:
                    _LOGGER.warning("70mai account %s has no devices on region %s", email, result.region.value)
                return self.async_create_entry(
                    title=email,
                    data={
                        CONF_EMAIL: email,
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                        CONF_REGION: result.region.value,
                        CONF_BASE_URL: result.base_url,
                        CONF_UUID: install_uuid,
                    },
                )
        schema = vol.Schema(
            {
                vol.Required(CONF_EMAIL): TextSelector(TextSelectorConfig(type=TextSelectorType.EMAIL)),
                vol.Required(CONF_PASSWORD): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
                vol.Required(CONF_REGION, default=REGION_AUTO): SelectSelector(
                    SelectSelectorConfig(
                        options=REGION_OPTIONS, translation_key="region", mode=SelectSelectorMode.DROPDOWN
                    )
                ),
            }
        )
        return self.async_show_form(
            step_id="user", data_schema=self.add_suggested_values_to_schema(schema, user_input), errors=errors
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()
        if user_input is not None:
            try:
                result = await _async_try_login(
                    self.hass,
                    entry.data[CONF_EMAIL],
                    user_input[CONF_PASSWORD],
                    entry.data.get(CONF_REGION, REGION_AUTO),
                    entry.data[CONF_UUID],
                )
            except MaiAuthError:
                errors["base"] = "invalid_auth"
            except MaiError:
                errors["base"] = "cannot_connect"
            else:
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                        CONF_REGION: result.region.value,
                        CONF_BASE_URL: result.base_url,
                    },
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {vol.Required(CONF_PASSWORD): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))}
            ),
            description_placeholders={"email": entry.data[CONF_EMAIL]},
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return SeventyMaiOptionsFlow()


class SeventyMaiOptionsFlow(OptionsFlow):
    """Polling, alarm media archive and live view options, then the notifications."""

    def __init__(self) -> None:
        self._options: dict[str, Any] = {}

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            user_input.setdefault(CONF_IMAGE_DIR, "")
            self._options = {**self.config_entry.options, **user_input}
            return await self.async_step_notifications()
        options = self.config_entry.options
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_SCAN_INTERVAL, default=options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=MIN_SCAN_INTERVAL, max=3600, step=10, unit_of_measurement="s", mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Required(
                    CONF_DOWNLOAD_MEDIA, default=options.get(CONF_DOWNLOAD_MEDIA, DEFAULT_DOWNLOAD_MEDIA)
                ): BooleanSelector(),
                vol.Required(
                    CONF_DOWNLOAD_VIDEOS, default=options.get(CONF_DOWNLOAD_VIDEOS, DEFAULT_DOWNLOAD_VIDEOS)
                ): BooleanSelector(),
                vol.Required(
                    CONF_MEDIA_DIR, default=options.get(CONF_MEDIA_DIR, default_media_dir(self.hass))
                ): TextSelector(),
                vol.Optional(
                    CONF_IMAGE_DIR, description={"suggested_value": options.get(CONF_IMAGE_DIR, "")}
                ): TextSelector(),
                vol.Required(
                    CONF_REQUIRE_MOUNT, default=options.get(CONF_REQUIRE_MOUNT, DEFAULT_REQUIRE_MOUNT)
                ): BooleanSelector(),
                vol.Required(
                    CONF_RETENTION_DAYS, default=options.get(CONF_RETENTION_DAYS, DEFAULT_RETENTION_DAYS)
                ): NumberSelector(
                    NumberSelectorConfig(min=0, max=3650, step=1, unit_of_measurement="d", mode=NumberSelectorMode.BOX)
                ),
                vol.Required(CONF_LIVE_CAMERA, default=options.get(CONF_LIVE_CAMERA, LIVE_CAMERAS[0])): SelectSelector(
                    SelectSelectorConfig(options=LIVE_CAMERAS, translation_key="live_camera")
                ),
                vol.Required(
                    CONF_LIVE_MAX_MINUTES, default=options.get(CONF_LIVE_MAX_MINUTES, DEFAULT_LIVE_MAX_MINUTES)
                ): NumberSelector(
                    NumberSelectorConfig(min=1, max=30, step=1, unit_of_measurement="min", mode=NumberSelectorMode.BOX)
                ),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema, last_step=False)

    async def async_step_notifications(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {}
        values: Mapping[str, Any] = self._options
        if user_input is not None:
            user_input.setdefault(CONF_NOTIFY_TARGETS, [])
            user_input.setdefault(CONF_NOTIFY_EVENTS, [])
            user_input.setdefault(CONF_NOTIFY_ICON_URL, "")
            user_input.setdefault(CONF_NOTIFY_CLICK_URL, "")
            saved = set(self._options.get(CONF_NOTIFY_TARGETS, []))
            unknown = [
                target
                for target in user_input[CONF_NOTIFY_TARGETS]
                if target not in saved and not notify_target_exists(self.hass, target)
            ]
            if not unknown:
                return self.async_create_entry(data={**self._options, **user_input})
            errors[CONF_NOTIFY_TARGETS] = "unknown_target"
            placeholders["target"] = ", ".join(unknown)
            values = {**self._options, **user_input}
        targets = list(values.get(CONF_NOTIFY_TARGETS, []))
        schema = vol.Schema(
            {
                vol.Optional(CONF_NOTIFY_TARGETS, default=targets): SelectSelector(
                    SelectSelectorConfig(
                        options=await async_notify_target_options(self.hass, targets),
                        multiple=True,
                        custom_value=True,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(CONF_NOTIFY_EVENTS, default=list(values.get(CONF_NOTIFY_EVENTS, NOTIFY_EVENTS))): (
                    SelectSelector(
                        SelectSelectorConfig(
                            options=NOTIFY_EVENTS,
                            multiple=True,
                            translation_key="notify_events",
                            mode=SelectSelectorMode.LIST,
                        )
                    )
                ),
                vol.Required(
                    CONF_NOTIFY_LOW_VOLTAGE, default=values.get(CONF_NOTIFY_LOW_VOLTAGE, DEFAULT_NOTIFY_LOW_VOLTAGE)
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=10.5, max=13.5, step=0.1, unit_of_measurement="V", mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Required(
                    CONF_NOTIFY_OFFLINE_MINUTES,
                    default=values.get(CONF_NOTIFY_OFFLINE_MINUTES, DEFAULT_NOTIFY_OFFLINE_MINUTES),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=5, max=1440, step=5, unit_of_measurement="min", mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Optional(
                    CONF_NOTIFY_ICON_URL, description={"suggested_value": values.get(CONF_NOTIFY_ICON_URL, "")}
                ): TextSelector(),
                vol.Optional(
                    CONF_NOTIFY_CLICK_URL, description={"suggested_value": values.get(CONF_NOTIFY_CLICK_URL, "")}
                ): TextSelector(),
            }
        )
        return self.async_show_form(
            step_id="notifications",
            data_schema=schema,
            errors=errors,
            description_placeholders=placeholders,
            last_step=True,
        )
