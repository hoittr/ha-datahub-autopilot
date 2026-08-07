"""Base entity for the DataHub Autopilot Remote integration."""

from __future__ import annotations

from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity

from .const import DOMAIN
from .engine import AutopilotEngine


class AutopilotEntity(Entity):
    """Common base: device info + push updates from the engine."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, engine: AutopilotEngine, key: str) -> None:
        self._engine = engine
        self._attr_unique_id = f"{engine.entry_id}_{key}"
        self._attr_translation_key = key
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, engine.entry_id)},
            name=engine.name,
            manufacturer="PredictWind",
            model="DataHub autopilot remote (Track mode)",
            configuration_url=f"http://{engine.host}",
        )

    async def async_added_to_hass(self) -> None:
        """Subscribe to engine updates."""
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, self._engine.signal_update, self._handle_update
            )
        )

    @callback
    def _handle_update(self) -> None:
        self.async_write_ha_state()
