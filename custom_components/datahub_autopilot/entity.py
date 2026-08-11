"""Base entity for the autopilot remote integration."""

from __future__ import annotations

from typing import Any

from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity

from .const import BACKEND_SIGNALK, DOMAIN


class AutopilotEntity(Entity):
    """Common base: device info + push updates from either engine backend."""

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
