"""Target heading number: dial a course directly while engaged."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import DEGREE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .engine import AutopilotEngine
from .entity import AutopilotEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the target heading number."""
    engine: AutopilotEngine = entry.runtime_data
    async_add_entities([TargetHeadingNumber(engine)])


class TargetHeadingNumber(AutopilotEntity, NumberEntity):
    """Set the locked heading to an absolute course (degrees true).

    Changes still ramp on the wire at the configured rate, so a big turn is
    executed as a smooth swing rather than an abrupt course change.
    """

    _attr_icon = "mdi:compass-rose"
    _attr_native_min_value = 0
    _attr_native_max_value = 359
    _attr_native_step = 1
    _attr_native_unit_of_measurement = DEGREE
    _attr_mode = NumberMode.BOX

    def __init__(self, engine: AutopilotEngine) -> None:
        super().__init__(engine, "target_heading")

    @property
    def available(self) -> bool:
        return self._engine.connected and self._engine.engaged

    @property
    def native_value(self) -> float | None:
        return self._engine.target

    async def async_set_native_value(self, value: float) -> None:
        self._engine.set_target(value)
