"""Target heading number: dial a course directly while engaged."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import DEGREE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import AutopilotEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the target heading number."""
    async_add_entities([TargetHeadingNumber(entry.runtime_data)])


class TargetHeadingNumber(AutopilotEntity, NumberEntity):
    """Set the pilot's locked heading to an absolute course.

    Signal K backend: degrees magnetic (what the p70 shows), sent as a
    locked-heading command; only accepted in Auto mode. DataHub backend:
    degrees true, ramped on the wire.
    """

    _attr_icon = "mdi:compass-rose"
    _attr_native_min_value = 0
    _attr_native_max_value = 359
    _attr_native_step = 1
    _attr_native_unit_of_measurement = DEGREE
    _attr_mode = NumberMode.BOX

    def __init__(self, engine) -> None:
        super().__init__(engine, "target_heading")

    @property
    def available(self) -> bool:
        return self._engine.can_set_target

    @property
    def native_value(self) -> float | None:
        target = self._engine.target
        return round(target) if target is not None else None

    async def async_set_native_value(self, value: float) -> None:
        await self._engine.async_set_target(value)
