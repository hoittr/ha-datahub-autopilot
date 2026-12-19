"""Target heading number: dial a course directly while engaged."""

from __future__ import annotations

import math

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import DEGREE
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import MAX_DIAL_STEP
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

    One entry may change the course by at most MAX_DIAL_STEP degrees: the
    dashboard box commits whatever has been typed when it loses focus, so
    "23" on the way to "235" must not become a 140 degree turn. Larger course
    changes go through the set_heading service, which is deliberate and
    uncapped.
    """

    _attr_icon = "mdi:compass-rose"
    _attr_native_min_value = 0
    _attr_native_max_value = 359
    _attr_native_step = 1
    _attr_native_unit_of_measurement = DEGREE
    _attr_mode = NumberMode.BOX

    def __init__(self, engine) -> None:
        super().__init__(engine, "target_heading")

    @callback
    def _update_attrs(self) -> None:
        engine = self._engine
        self._attr_available = engine.can_set_target
        target = engine.target
        # Wrap after rounding: 359.7 reads 0 (the p70 shows 000), never 360,
        # which is above this entity's own maximum.
        self._attr_native_value = round(target) % 360 if target is not None else None

    async def async_set_native_value(self, value: float) -> None:
        # number.set_value lets NaN through (NaN is neither below min nor
        # above max), and a NaN on the wire becomes "steer 000".
        if not math.isfinite(value):
            raise ServiceValidationError("The heading must be a finite number")
        await self._engine.async_set_target(value, max_delta=MAX_DIAL_STEP)
