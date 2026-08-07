"""Steering switch: engage/disengage the streamed route."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .engine import AutopilotEngine
from .entity import AutopilotEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the steering switch."""
    engine: AutopilotEngine = entry.runtime_data
    async_add_entities([SteeringSwitch(engine)])


class SteeringSwitch(AutopilotEntity, SwitchEntity):
    """On = locked heading is being streamed to the DataHub.

    Turning on locks the boat's current heading (HOLD) and starts the 1 Hz
    route stream. The pilot must separately be put in TRACK mode on the p70 —
    the DataHub cannot press the pilot's buttons.
    """

    _attr_icon = "mdi:ship-wheel"

    def __init__(self, engine: AutopilotEngine) -> None:
        super().__init__(engine, "steering")

    @property
    def is_on(self) -> bool:
        return self._engine.engaged

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        engine = self._engine
        attrs: dict[str, Any] = {
            "last_disengage_reason": engine.last_disengage_reason,
            "heading_source": engine.heading_source,
        }
        if engine.engaged:
            attrs["engaged_at"] = (
                engine.engaged_at.isoformat() if engine.engaged_at else None
            )
            remaining = engine.runtime_remaining
            attrs["auto_stop_in_s"] = (
                round(remaining) if remaining is not None else None
            )
        return attrs

    async def async_turn_on(self, **kwargs: Any) -> None:
        self._engine.engage()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._engine.disengage("switched off")
