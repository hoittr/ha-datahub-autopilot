"""The DataHub Autopilot Remote integration.

Steers a Raymarine Evolution autopilot (in TRACK mode) through a PredictWind
DataHub by streaming a ramped synthetic route — the proven "steer from the bow"
method. Provides an engage switch, +/-1 and +/-10 degree buttons, and a locked
heading readout.
"""

from __future__ import annotations

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .const import (
    ATTR_DEGREES,
    ATTR_HEADING,
    DOMAIN,
    SERVICE_ADJUST_HEADING,
    SERVICE_DISENGAGE,
    SERVICE_ENGAGE,
    SERVICE_SET_HEADING,
)
from .engine import AutopilotEngine

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.NUMBER,
    Platform.SENSOR,
    Platform.SWITCH,
]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

SET_HEADING_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_HEADING): vol.All(
            vol.Coerce(float), vol.Range(min=0, max=360)
        )
    }
)
ADJUST_HEADING_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_DEGREES): vol.All(
            vol.Coerce(float), vol.Range(min=-180, max=180)
        )
    }
)


def _loaded_engines(hass: HomeAssistant) -> list[AutopilotEngine]:
    engines: list[AutopilotEngine] = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is ConfigEntryState.LOADED:
            engine = getattr(entry, "runtime_data", None)
            if engine is not None:
                engines.append(engine)
    return engines


def _require_engines(hass: HomeAssistant) -> list[AutopilotEngine]:
    engines = _loaded_engines(hass)
    if not engines:
        raise ServiceValidationError(
            "No DataHub Autopilot Remote is configured and loaded"
        )
    return engines


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the domain services."""

    async def handle_engage(call: ServiceCall) -> None:
        for engine in _require_engines(hass):
            engine.engage()

    async def handle_disengage(call: ServiceCall) -> None:
        for engine in _require_engines(hass):
            engine.disengage("disengage service called")

    async def handle_set_heading(call: ServiceCall) -> None:
        for engine in _require_engines(hass):
            engine.set_target(call.data[ATTR_HEADING])

    async def handle_adjust_heading(call: ServiceCall) -> None:
        for engine in _require_engines(hass):
            engine.adjust(round(call.data[ATTR_DEGREES]))

    hass.services.async_register(DOMAIN, SERVICE_ENGAGE, handle_engage)
    hass.services.async_register(DOMAIN, SERVICE_DISENGAGE, handle_disengage)
    hass.services.async_register(
        DOMAIN, SERVICE_SET_HEADING, handle_set_heading, schema=SET_HEADING_SCHEMA
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_ADJUST_HEADING,
        handle_adjust_heading,
        schema=ADJUST_HEADING_SCHEMA,
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up a DataHub Autopilot Remote from a config entry."""
    engine = AutopilotEngine(hass, entry)
    entry.runtime_data = engine
    await engine.async_start()

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, engine.async_on_ha_stop)
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry when options change."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        await entry.runtime_data.async_stop()
    return unload_ok
