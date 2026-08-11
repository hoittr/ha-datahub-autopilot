"""Steering switch: engage/disengage the pilot (or the streamed route)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import AutopilotEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the steering switch."""
    async_add_entities([SteeringSwitch(entry.runtime_data)])


class SteeringSwitch(AutopilotEntity, SwitchEntity):
    """On = the pilot is actively steering under this remote's control.

    Signal K backend: on = pilot in Auto/Wind/Route, off = Standby — turning it
    off means the helm must be attended immediately, exactly like pressing
    STANDBY on the p70. DataHub backend: on = locked heading is being streamed.
    """

    _attr_icon = "mdi:ship-wheel"

    def __init__(self, engine) -> None:
        super().__init__(engine, "steering")

    @property
    def available(self) -> bool:
        # Signal K mirrors the pilot's state: while disconnected the mirror is
        # stale, so show unavailable instead of a possibly-wrong on/off.
        if self._engine.state_is_mirrored:
            return self._engine.connected
        return True

    @property
    def is_on(self) -> bool:
        return self._engine.engaged

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        engine = self._engine
        attrs: dict[str, Any] = {
            "backend": engine.backend,
            "last_disengage_reason": engine.last_disengage_reason,
            "heading_source": engine.heading_source,
        }
        if engine.supports_pilot_state:
            attrs["pilot_state"] = engine.pilot_state
        if engine.engaged:
            attrs["engaged_at"] = (
                engine.engaged_at.isoformat() if engine.engaged_at else None
            )
            remaining = engine.runtime_remaining
            if remaining is not None:
                attrs["auto_stop_in_s"] = round(remaining)
        return attrs

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._engine.async_engage()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._engine.async_disengage("switched off")
