"""Config flow for the autopilot remote: pick a backend, then connect."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_HOST, CONF_NAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import (
    BACKEND_DATAHUB,
    BACKEND_SIGNALK,
    CONF_BACKEND,
    CONF_COG_FALLBACK,
    CONF_COG_MIN_SOG,
    CONF_GPS_STALE_TIMEOUT,
    CONF_MAGNETIC_VARIATION,
    CONF_MAX_RUNTIME,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_RAMP_RATE,
    CONF_SSL,
    CONF_TCP_PORT,
    CONF_UDP_PORT,
    CONF_USERNAME,
    CONF_WAYPOINT_DISTANCE,
    DEFAULT_HOST,
    DEFAULT_NAME,
    DEFAULT_OPTIONS,
    DEFAULT_SK_HOST,
    DEFAULT_SK_PORT,
    DEFAULT_TCP_PORT,
    DOMAIN,
    MAX_RAMP_RATE,
    MIN_RAMP_RATE,
)

_LOGGER = logging.getLogger(__name__)

SIGNALK_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST, default=DEFAULT_SK_HOST): str,
        vol.Required(CONF_PORT, default=DEFAULT_SK_PORT): NumberSelector(
            NumberSelectorConfig(min=1, max=65535, step=1, mode=NumberSelectorMode.BOX)
        ),
        vol.Optional(CONF_USERNAME, default=""): str,
        vol.Optional(CONF_PASSWORD, default=""): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD)
        ),
        vol.Required(CONF_SSL, default=False): BooleanSelector(),
        vol.Required(CONF_NAME, default=DEFAULT_NAME): str,
    }
)

DATAHUB_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST, default=DEFAULT_HOST): str,
        vol.Required(CONF_NAME, default=DEFAULT_NAME): str,
    }
)


async def _async_check_signalk(
    hass: HomeAssistant,
    host: str,
    port: int,
    ssl: bool,
    username: str,
    password: str,
) -> str | None:
    """Return an error key, or None if the Signal K server checks out."""
    session = async_get_clientsession(hass)
    base = f"{'https' if ssl else 'http'}://{host}:{port}"
    try:
        resp = await session.get(
            f"{base}/signalk", timeout=aiohttp.ClientTimeout(total=8)
        )
        if resp.status != 200:
            return "cannot_connect"
        data = await resp.json(content_type=None)
        if "endpoints" not in (data or {}):
            return "not_signalk"
    except (aiohttp.ClientError, TimeoutError, asyncio.TimeoutError, ValueError):
        return "cannot_connect"
    if username:
        try:
            resp = await session.post(
                f"{base}/signalk/v1/auth/login",
                json={"username": username, "password": password},
                timeout=aiohttp.ClientTimeout(total=8),
            )
            if resp.status != 200:
                return "invalid_auth"
        except (aiohttp.ClientError, TimeoutError, asyncio.TimeoutError):
            return "cannot_connect"
    return None


async def _async_check_datahub(hass: HomeAssistant, host: str, port: int) -> bool:
    """Check that the DataHub NMEA TCP feed is reachable."""
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=5
        )
    except (OSError, TimeoutError, asyncio.TimeoutError):
        return False
    writer.close()
    with contextlib.suppress(Exception):
        await writer.wait_closed()
    return True


class DataHubAutopilotConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the initial setup."""

    VERSION = 2

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """First step: choose the backend."""
        if user_input is not None:
            if user_input[CONF_BACKEND] == BACKEND_SIGNALK:
                return await self.async_step_signalk()
            return await self.async_step_datahub()
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_BACKEND, default=BACKEND_SIGNALK
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[BACKEND_SIGNALK, BACKEND_DATAHUB],
                            mode=SelectSelectorMode.LIST,
                            translation_key="backend",
                        )
                    )
                }
            ),
        )

    async def async_step_signalk(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Connect to a Signal K server (signalk-autopilot on the Cerbo)."""
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            port = int(user_input[CONF_PORT])
            await self.async_set_unique_id(f"{BACKEND_SIGNALK}-{host}:{port}")
            self._abort_if_unique_id_configured()
            error = await _async_check_signalk(
                self.hass,
                host,
                port,
                user_input[CONF_SSL],
                user_input.get(CONF_USERNAME, "").strip(),
                user_input.get(CONF_PASSWORD, ""),
            )
            if error is None:
                return self.async_create_entry(
                    title=user_input[CONF_NAME],
                    data={
                        CONF_BACKEND: BACKEND_SIGNALK,
                        CONF_HOST: host,
                        CONF_PORT: port,
                        CONF_SSL: user_input[CONF_SSL],
                        CONF_USERNAME: user_input.get(CONF_USERNAME, "").strip(),
                        CONF_PASSWORD: user_input.get(CONF_PASSWORD, ""),
                    },
                )
            errors["base"] = error
        return self.async_show_form(
            step_id="signalk",
            data_schema=self.add_suggested_values_to_schema(
                SIGNALK_SCHEMA, user_input
            ),
            errors=errors,
        )

    async def async_step_datahub(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Connect to a PredictWind DataHub (legacy Track-mode backend)."""
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            await self.async_set_unique_id(f"{BACKEND_DATAHUB}-{host}")
            self._abort_if_unique_id_configured()
            if await _async_check_datahub(self.hass, host, DEFAULT_TCP_PORT):
                return self.async_create_entry(
                    title=user_input[CONF_NAME],
                    data={CONF_BACKEND: BACKEND_DATAHUB, CONF_HOST: host},
                )
            errors["base"] = "cannot_connect"
        return self.async_show_form(
            step_id="datahub",
            data_schema=self.add_suggested_values_to_schema(
                DATAHUB_SCHEMA, user_input
            ),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options flow."""
        return AutopilotOptionsFlow(config_entry)


class AutopilotOptionsFlow(OptionsFlow):
    """Options: streaming tunables (DataHub backend only)."""

    def __init__(self, config_entry: ConfigEntry) -> None:
        # Stored privately: assigning self.config_entry is deprecated in newer
        # Home Assistant and it is not auto-populated in older versions.
        self._entry = config_entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show and save the options."""
        if self._entry.data.get(CONF_BACKEND, BACKEND_DATAHUB) == BACKEND_SIGNALK:
            return self.async_abort(reason="no_options_signalk")
        if user_input is not None:
            return self.async_create_entry(data=user_input)

        opts = {**DEFAULT_OPTIONS, **self._entry.options}
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_RAMP_RATE, default=opts[CONF_RAMP_RATE]
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=MIN_RAMP_RATE,
                        max=MAX_RAMP_RATE,
                        step=0.1,
                        unit_of_measurement="°/s",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Required(
                    CONF_MAX_RUNTIME, default=opts[CONF_MAX_RUNTIME]
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0,
                        max=1440,
                        step=1,
                        unit_of_measurement="min",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Required(
                    CONF_GPS_STALE_TIMEOUT, default=opts[CONF_GPS_STALE_TIMEOUT]
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=5,
                        max=60,
                        step=1,
                        unit_of_measurement="s",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Required(
                    CONF_WAYPOINT_DISTANCE, default=opts[CONF_WAYPOINT_DISTANCE]
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=1,
                        max=10,
                        step=0.5,
                        unit_of_measurement="nm",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Required(
                    CONF_MAGNETIC_VARIATION, default=opts[CONF_MAGNETIC_VARIATION]
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=-30,
                        max=30,
                        step=0.5,
                        unit_of_measurement="°E",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Required(
                    CONF_COG_FALLBACK, default=opts[CONF_COG_FALLBACK]
                ): BooleanSelector(),
                vol.Required(
                    CONF_COG_MIN_SOG, default=opts[CONF_COG_MIN_SOG]
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0.5,
                        max=5,
                        step=0.1,
                        unit_of_measurement="kn",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Required(
                    CONF_UDP_PORT, default=opts[CONF_UDP_PORT]
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=1, max=65535, step=1, mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Required(
                    CONF_TCP_PORT, default=opts[CONF_TCP_PORT]
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=1, max=65535, step=1, mode=NumberSelectorMode.BOX
                    )
                ),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
