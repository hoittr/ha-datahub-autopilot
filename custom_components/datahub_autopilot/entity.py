"""Base entity for the autopilot remote integration."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity

from .const import BACKEND_SIGNALK, DOMAIN

if TYPE_CHECKING:
    from homeassistant.helpers.entity_platform import EntityPlatform


class AutopilotEntity(Entity):
    """Common base: device info + push updates from either engine backend.

    An entity publishes a reading, not the engine itself: _refresh copies what
    the engine says at one instant into Home Assistant's _attr_ values, and
    every state write publishes those. No subclass reads the engine in an
    available, is_on, native_value or extra_state_attributes property. Home
    Assistant asks for these one after the other, and writes a state on its
    own as well (when the entity is renamed, say); the Signal K engine's
    answers depend on the clock, so two of them could belong to different
    moments and add up to a state the pilot was never in.

    Home Assistant also delivers an action (switch.turn_off, a button press)
    by the entity's reading: an entity that reads "unavailable" is skipped
    without a word. So the reading must never be behind the engine at a
    moment when an automation can run. That is why a push comes as two
    signals: on the first every entity takes its reading, and only then, on
    the second, they are written one after the other. Written each with its
    own fresh look, the first state change of a push could start an
    automation while the entities after it still held the reading from
    before, and a Standby meant for the switch would be dropped. The engine
    sends the first signal alone before it fires an event, for the same
    reason.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, engine: Any, key: str) -> None:
        self._engine = engine
        self._attr_unique_id = f"{engine.entry_id}_{key}"
        self._attr_translation_key = key
        if engine.backend == BACKEND_SIGNALK:
            model = "Signal K autopilot remote"
            configuration_url = (
                f"{'https' if engine.ssl else 'http'}://{engine.host}:{engine.port}"
            )
        else:
            model = "DataHub autopilot remote (Track mode)"
            configuration_url = f"http://{engine.host}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, engine.entry_id)},
            name=engine.name,
            manufacturer="Raymarine (via Signal K)"
            if engine.backend == BACKEND_SIGNALK
            else "PredictWind",
            model=model,
            configuration_url=configuration_url,
        )

    @callback
    def add_to_platform_start(
        self,
        hass: HomeAssistant,
        platform: EntityPlatform,
        parallel_updates: asyncio.Semaphore | None,
    ) -> None:
        """Take a first reading before Home Assistant can write any state.

        async_added_to_hass is too late for that: a sensor that is registered
        for the first time has its state written while it is still being
        added (Home Assistant 2024.6 and 2025.4 store its display precision
        in the entity registry, and a registry update writes the state).
        Without a reading that write says "unknown" for a pilot that is
        simply not connected yet. And __init__ is too early: a subclass may
        not be complete there (the sensor sets its description after the
        base has been initialised).
        """
        super().add_to_platform_start(hass, platform, parallel_updates)
        self._refresh()

    async def async_added_to_hass(self) -> None:
        """Subscribe to engine updates, and take the reading for the first write."""
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, self._engine.signal_refresh, self._refresh
            )
        )
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, self._engine.signal_update, self._handle_update
            )
        )
        self._refresh()

    async def async_update(self) -> None:
        """Take a new reading when asked to (homeassistant.update_entity)."""
        self._refresh()

    @callback
    def _handle_update(self) -> None:
        """Publish the reading. The engine has just had every entity take it."""
        self.async_write_ha_state()

    @callback
    def _refresh(self) -> None:
        """Take one reading of the engine: this is what gets published."""
        with self._engine.one_instant():
            self._update_attrs()

    @callback
    def _update_attrs(self) -> None:
        """Set the _attr_ values from the engine. Runs inside one_instant.

        Nothing to set here: an entity that does not override this is
        available for as long as it exists and has no state of its own to
        mirror (the Standby button).
        """
