"""Marine autopilot remote for Home Assistant.

Two backends drive a Raymarine Evolution pilot:

- **Signal K** (recommended): commands go to a Signal K server (e.g. Venus OS
  Large on a Victron Cerbo GX) running signalk-autopilot, which emits the real
  Raymarine keypad/mode messages on NMEA2000. Prompt-free ±1/±10 in Auto mode.
- **DataHub Track-mode** (legacy): streams a ramped synthetic route to a
  PredictWind DataHub for a pilot in Track mode. Kept for experimentation; see
  the README's Known issues before relying on it.
"""

from __future__ import annotations

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_HOST, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .const import (
    ATTR_DEGREES,
    ATTR_DIRECTION,
    ATTR_HEADING,
    BACKEND_DATAHUB,
    BACKEND_SIGNALK,
    CONF_BACKEND,
    DOMAIN,
    SERVICE_ADJUST_HEADING,
    SERVICE_ADVANCE_WAYPOINT,
    SERVICE_DISENGAGE,
    SERVICE_ENGAGE,
    SERVICE_SET_HEADING,
    SERVICE_TACK,
)
from .engine import AutopilotEngine
from .signalk import SignalKEngine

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
TACK_SCHEMA = vol.Schema(
    {vol.Required(ATTR_DIRECTION): vol.In(["port", "starboard"])}
)


def _loaded_engines(hass: HomeAssistant) -> list:
    engines = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is ConfigEntryState.LOADED:
            engine = getattr(entry, "runtime_data", None)
            if engine is not None:
                engines.append(engine)
    return engines


def _require_engines(hass: HomeAssistant) -> list:
    engines = _loaded_engines(hass)
    if not engines:
        raise ServiceValidationError(
            "No autopilot remote is configured and loaded"
        )
    return engines


async def _run_on_engines(hass: HomeAssistant, action, signalk_only: bool = False) -> None:
    """Run an action on every capable engine; no engine's failure blocks another."""
    engines = _require_engines(hass)
    if signalk_only:
        engines = [e for e in engines if e.backend == BACKEND_SIGNALK]
        if not engines:
            raise ServiceValidationError(
                "This service requires the Signal K backend"
            )
    errors: list[str] = []
    for engine in engines:
        try:
            await action(engine)
        except HomeAssistantError as err:
            errors.append(f"{engine.name}: {err}")
    if errors:
        raise HomeAssistantError("; ".join(errors))


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the domain services."""

    async def handle_engage(call: ServiceCall) -> None:
        await _run_on_engines(hass, lambda e: e.async_engage())

    async def handle_disengage(call: ServiceCall) -> None:
        await _run_on_engines(
            hass, lambda e: e.async_disengage("disengage service called")
        )

    async def handle_set_heading(call: ServiceCall) -> None:
        await _run_on_engines(
            hass, lambda e: e.async_set_target(call.data[ATTR_HEADING])
        )

    async def handle_adjust_heading(call: ServiceCall) -> None:
        await _run_on_engines(
            hass, lambda e: e.async_adjust(round(call.data[ATTR_DEGREES]))
        )

    async def handle_tack(call: ServiceCall) -> None:
        await _run_on_engines(
            hass, lambda e: e.async_tack(call.data[ATTR_DIRECTION]), signalk_only=True
        )

    async def handle_advance_waypoint(call: ServiceCall) -> None:
        await _run_on_engines(
            hass, lambda e: e.async_advance_waypoint(), signalk_only=True
        )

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
    hass.services.async_register(DOMAIN, SERVICE_TACK, handle_tack, schema=TACK_SCHEMA)
    hass.services.async_register(
        DOMAIN, SERVICE_ADVANCE_WAYPOINT, handle_advance_waypoint
    )
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate v1 entries (DataHub-only era) to v2 (backend-aware)."""
    if entry.version > 2:
        return False
    if entry.version == 1:
        data = {**entry.data}
        data.setdefault(CONF_BACKEND, BACKEND_DATAHUB)
        # v1 used the bare host as unique_id; v2 prefixes the backend so the
        # duplicate-entry guard keeps working against newly added entries.
        new_unique_id = entry.unique_id
        if new_unique_id and not new_unique_id.startswith(f"{BACKEND_DATAHUB}-"):
            new_unique_id = f"{BACKEND_DATAHUB}-{data[CONF_HOST]}"
        hass.config_entries.async_update_entry(
            entry, data=data, unique_id=new_unique_id, version=2
        )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up an autopilot remote from a config entry."""
    backend = entry.data.get(CONF_BACKEND, BACKEND_DATAHUB)
    if backend == BACKEND_SIGNALK:
        engine = SignalKEngine(hass, entry)
    else:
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
