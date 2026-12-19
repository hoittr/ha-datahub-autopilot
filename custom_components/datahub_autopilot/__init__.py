"""Marine autopilot remote for Home Assistant.

Two backends drive a Raymarine Evolution pilot:

- **Signal K** (recommended): commands go to a Signal K server (e.g. Venus OS
  Large on a Victron Cerbo GX) running signalk-autopilot, which emits the real
  Raymarine keypad/mode messages on NMEA2000: ±1/±10 in Auto mode. At the dock,
  on one boat with v2.1.0, the pilot took them with no confirmation prompt;
  not yet tried under way.
- **DataHub Track-mode** (legacy): streams a ramped synthetic route to a
  PredictWind DataHub for a pilot in Track mode. Kept for experimentation; see
  the README's Known issues before relying on it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import logging
import math
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_HOST, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .const import (
    ATTR_CONFIG_ENTRY_ID,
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

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

BACKEND_LABELS = {BACKEND_SIGNALK: "Signal K", BACKEND_DATAHUB: "DataHub"}


def _finite_float(value: Any) -> float:
    """Coerce to float and refuse NaN/inf.

    A range check alone is not a reliable NaN guard (every comparison with
    NaN is false), and a NaN that reaches the wire is serialised as null,
    which the plugin turns into "steer 000".
    """
    try:
        number = float(value)
    except (TypeError, ValueError) as err:
        raise vol.Invalid("expected a number") from err
    if not math.isfinite(number):
        raise vol.Invalid("expected a finite number")
    return number


# Every service takes an optional config_entry_id naming the remote it is for.
_ENTRY_FIELD = {vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string}

BASE_SCHEMA = vol.Schema(_ENTRY_FIELD)
# Disengage alone takes whatever it is given. A strict schema fails closed:
# an automation that passes a target or an entity_id (the v2.0.0 service had
# no schema at all), or a config_entry_id template that renders to nothing
# because the entity was renamed, would be rejected and Standby never sent.
# Refusing is the safe direction for every other service; for this one it is
# sending. A missing, null or empty id means "not given", and an id that
# matches no loaded remote (whatever its type) means every remote: see
# _resolve_engines.
DISENGAGE_SCHEMA = vol.Schema(
    {vol.Optional(ATTR_CONFIG_ENTRY_ID): object},
    extra=vol.ALLOW_EXTRA,
)
SET_HEADING_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_HEADING): vol.All(
            _finite_float, vol.Range(min=0, max=360)
        ),
        **_ENTRY_FIELD,
    }
)
ADJUST_HEADING_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_DEGREES): vol.All(
            _finite_float, vol.Range(min=-180, max=180)
        ),
        **_ENTRY_FIELD,
    }
)
TACK_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_DIRECTION): vol.In(["port", "starboard"]),
        **_ENTRY_FIELD,
    }
)


def _loaded_engines(hass: HomeAssistant) -> list:
    engines = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is ConfigEntryState.LOADED:
            engine = getattr(entry, "runtime_data", None)
            if engine is not None:
                engines.append(engine)
    return engines


def _label(engine: Any) -> str:
    """How an engine is named in errors: entry title plus backend."""
    return f"{engine.name} ({BACKEND_LABELS.get(engine.backend, engine.backend)})"


def _resolve_engines(
    hass: HomeAssistant,
    call: ServiceCall,
    *,
    all_when_ambiguous: bool = False,
    signalk_only: bool = False,
) -> list:
    """Decide which remote(s) a service call is for. Does no I/O.

    - ``config_entry_id`` given: that entry, which must be loaded.
    - not given (missing, null or empty), one remote loaded: that one.
    - not given, several loaded: an error asking for ``config_entry_id``.
      A command that reaches two entries is either sent to the pilot twice
      (the same server added under two addresses) or reported as failed by
      an entry it was never meant for (a leftover DataHub entry). The one
      exception is disengage (``all_when_ambiguous``): stopping is the safe
      direction, so it goes to every remote.

    Disengage is never refused for its target either. An id that matches no
    loaded remote (an automation that still holds the id of an entry that was
    deleted and added again, or of one that failed to load) would otherwise
    lose its Standby without anyone noticing: it goes to every loaded remote
    instead, and the log says so. Only with no remote loaded at all is there
    nothing to send to.
    """
    entry_id = call.data.get(ATTR_CONFIG_ENTRY_ID)
    engine = None
    if entry_id:
        entry = (
            hass.config_entries.async_get_entry(entry_id)
            if isinstance(entry_id, str)
            else None
        )
        if (
            entry is not None
            and entry.domain == DOMAIN
            and entry.state is ConfigEntryState.LOADED
        ):
            engine = getattr(entry, "runtime_data", None)
        if engine is None and not all_when_ambiguous:
            if entry is None or entry.domain != DOMAIN:
                raise ServiceValidationError(
                    f"config_entry_id '{entry_id}' is not an autopilot remote"
                )
            raise ServiceValidationError(
                f"Autopilot remote '{entry.title}' is not loaded"
            )
    if engine is not None:
        engines = [engine]
    elif entry_id:
        # Disengage for a remote that is not there: every remote that is.
        engines = _loaded_engines(hass)
        if not engines:
            raise ServiceValidationError(
                "No autopilot remote is configured and loaded"
            )
        _LOGGER.warning(
            "Disengage was called with config_entry_id '%s', which matches no "
            "loaded autopilot remote: Standby is sent to every loaded remote "
            "instead (%s). Correct the id in the automation or script",
            entry_id,
            ", ".join(_label(engine) for engine in engines),
        )
    else:
        engines = _loaded_engines(hass)
        if not engines:
            raise ServiceValidationError(
                "No autopilot remote is configured and loaded"
            )
        if len(engines) > 1 and not all_when_ambiguous:
            names = ", ".join(_label(engine) for engine in engines)
            raise ServiceValidationError(
                f"Several autopilot remotes are loaded ({names}): pass "
                "config_entry_id to say which one this command is for. "
                "Nothing was sent"
            )
    if signalk_only and any(e.backend != BACKEND_SIGNALK for e in engines):
        raise ServiceValidationError("This service requires the Signal K backend")
    return engines


async def _run_on_engines(
    engines: list, action: Callable[[Any], Awaitable[None]]
) -> None:
    """Run an action on the resolved engine(s); name the remote in any error.

    With several engines (disengage only) they run concurrently and no
    engine's failure keeps the command from another.
    """
    if len(engines) == 1:
        engine = engines[0]
        try:
            await action(engine)
        except ServiceValidationError as err:
            raise ServiceValidationError(f"{_label(engine)}: {err}") from err
        except HomeAssistantError as err:
            raise HomeAssistantError(f"{_label(engine)}: {err}") from err
        return
    results = await asyncio.gather(
        *(action(engine) for engine in engines), return_exceptions=True
    )
    errors: list[str] = []
    for engine, result in zip(engines, results):
        if isinstance(result, HomeAssistantError):
            errors.append(f"{_label(engine)}: {result}")
        elif isinstance(result, BaseException):
            raise result
    if errors:
        raise HomeAssistantError("; ".join(errors))


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the domain services."""

    async def handle_engage(call: ServiceCall) -> None:
        await _run_on_engines(
            _resolve_engines(hass, call), lambda e: e.async_engage()
        )

    async def handle_disengage(call: ServiceCall) -> None:
        await _run_on_engines(
            _resolve_engines(hass, call, all_when_ambiguous=True),
            lambda e: e.async_disengage("disengage service called"),
        )

    async def handle_set_heading(call: ServiceCall) -> None:
        await _run_on_engines(
            _resolve_engines(hass, call),
            lambda e: e.async_set_target(call.data[ATTR_HEADING]),
        )

    async def handle_adjust_heading(call: ServiceCall) -> None:
        await _run_on_engines(
            _resolve_engines(hass, call),
            lambda e: e.async_adjust(call.data[ATTR_DEGREES]),
        )

    async def handle_tack(call: ServiceCall) -> None:
        await _run_on_engines(
            _resolve_engines(hass, call, signalk_only=True),
            lambda e: e.async_tack(call.data[ATTR_DIRECTION]),
        )

    async def handle_advance_waypoint(call: ServiceCall) -> None:
        await _run_on_engines(
            _resolve_engines(hass, call, signalk_only=True),
            lambda e: e.async_advance_waypoint(),
        )

    hass.services.async_register(
        DOMAIN, SERVICE_ENGAGE, handle_engage, schema=BASE_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_DISENGAGE, handle_disengage, schema=DISENGAGE_SCHEMA
    )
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
        DOMAIN, SERVICE_ADVANCE_WAYPOINT, handle_advance_waypoint, schema=BASE_SCHEMA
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

    # A one-shot listener is gone once it has fired, and removing it again
    # makes Home Assistant log "Unable to remove unknown job listener" with a
    # traceback. So the remover is dropped when the stop event arrives and
    # an unload after that (a reload during shutdown) finds nothing to remove.
    stop_listener: list[CALLBACK_TYPE] = []

    async def _on_ha_stop(event: Event) -> None:
        stop_listener.clear()
        await engine.async_on_ha_stop(event)

    @callback
    def _remove_stop_listener() -> None:
        while stop_listener:
            stop_listener.pop()()

    stop_listener.append(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _on_ha_stop)
    )
    entry.async_on_unload(_remove_stop_listener)

    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except BaseException:
        # A failed setup is not unloaded by Home Assistant: stop the engine's
        # tasks and release its session here instead of leaking them.
        await engine.async_stop()
        raise
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry when its options or (via Reconfigure) its data change."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        await entry.runtime_data.async_stop()
    return unload_ok
