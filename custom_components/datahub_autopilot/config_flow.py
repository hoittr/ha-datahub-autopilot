"""Config flow for the DataHub Autopilot Remote integration."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_HOST, CONF_NAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
)

from .const import (
    CONF_COG_FALLBACK,
    CONF_COG_MIN_SOG,
    CONF_GPS_STALE_TIMEOUT,
    CONF_MAGNETIC_VARIATION,
    CONF_MAX_RUNTIME,
    CONF_RAMP_RATE,
    CONF_TCP_PORT,
    CONF_UDP_PORT,
    CONF_WAYPOINT_DISTANCE,
    DEFAULT_HOST,
    DEFAULT_NAME,
    DEFAULT_OPTIONS,
    DEFAULT_TCP_PORT,
    DOMAIN,
    MAX_RAMP_RATE,
    MIN_RAMP_RATE,
)

_LOGGER = logging.getLogger(__name__)

USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST, default=DEFAULT_HOST): str,
        vol.Required(CONF_NAME, default=DEFAULT_NAME): str,
    }
)


async def _async_can_connect(hass: HomeAssistant, host: str, port: int) -> bool:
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

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """First (and only) setup step: host + name."""
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            await self.async_set_unique_id(host)
            self._abort_if_unique_id_configured()
            if await _async_can_connect(self.hass, host, DEFAULT_TCP_PORT):
                return self.async_create_entry(
                    title=user_input[CONF_NAME],
                    data={CONF_HOST: host},
                )
            errors["base"] = "cannot_connect"
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(USER_SCHEMA, user_input),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options flow."""
        return DataHubAutopilotOptionsFlow(config_entry)


class DataHubAutopilotOptionsFlow(OptionsFlow):
    """Tune streaming parameters after setup."""

    def __init__(self, config_entry: ConfigEntry) -> None:
        # Stored privately: assigning self.config_entry is deprecated in newer
        # Home Assistant and it is not auto-populated in older versions.
        self._entry = config_entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show and save the options."""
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
