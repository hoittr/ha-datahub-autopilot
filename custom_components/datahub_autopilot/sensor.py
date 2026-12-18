"""Sensors: locked heading readout plus live boat/pilot data."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import DEGREE, EntityCategory, UnitOfSpeed
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import StateType

from .const import PILOT_STATES
from .entity import AutopilotEntity


@dataclass(frozen=True, kw_only=True)
class AutopilotSensorDescription(SensorEntityDescription):
    """Describes an autopilot sensor."""

    value_fn: Callable[[Any], StateType]
    available_fn: Callable[[Any], bool] = lambda engine: True
    attributes_fn: Callable[[Any], dict[str, Any]] | None = None
    exists_fn: Callable[[Any], bool] = lambda engine: True


def _locked_heading_attrs(engine: Any) -> dict[str, Any]:
    attrs: dict[str, Any] = {"heading_source": engine.heading_source}
    streamed = getattr(engine, "streamed", None)
    if engine.supports_streamed_heading:
        attrs["streamed_heading"] = (
            round(streamed, 1) if streamed is not None else None
        )
        if engine.engaged and engine.target is not None and streamed is not None:
            delta = (engine.target - streamed + 540) % 360 - 180
            attrs["ramping"] = abs(delta) > 0.05
    return attrs


SENSORS: tuple[AutopilotSensorDescription, ...] = (
    AutopilotSensorDescription(
        key="locked_heading",
        icon="mdi:compass",
        native_unit_of_measurement=DEGREE,
        suggested_display_precision=0,
        value_fn=lambda engine: engine.target if engine.engaged else None,
        # Mirrored backend: only while the pilot's own state is fresh.
        available_fn=lambda engine: engine.pilot_live,
        attributes_fn=_locked_heading_attrs,
    ),
    AutopilotSensorDescription(
        key="pilot_state",
        icon="mdi:robot",
        device_class=SensorDeviceClass.ENUM,
        options=PILOT_STATES,
        value_fn=lambda engine: engine.pilot_state
        if engine.pilot_state in PILOT_STATES
        else None,
        available_fn=lambda engine: engine.pilot_live,
        exists_fn=lambda engine: engine.supports_pilot_state,
    ),
    AutopilotSensorDescription(
        key="streamed_heading",
        icon="mdi:compass-outline",
        native_unit_of_measurement=DEGREE,
        suggested_display_precision=1,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda engine: round(engine.streamed, 1)
        if engine.streamed is not None
        else None,
        exists_fn=lambda engine: engine.supports_streamed_heading,
    ),
    AutopilotSensorDescription(
        key="boat_heading",
        icon="mdi:navigation",
        native_unit_of_measurement=DEGREE,
        suggested_display_precision=0,
        # Boat data stays available while the link is up; a value that has
        # gone stale reads unknown rather than keeping its last number.
        value_fn=lambda engine: engine.heading,
        available_fn=lambda engine: engine.connected,
    ),
    AutopilotSensorDescription(
        key="rudder_angle",
        icon="mdi:sail-boat",
        native_unit_of_measurement=DEGREE,
        suggested_display_precision=1,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda engine: engine.rudder,
        available_fn=lambda engine: engine.connected,
    ),
    AutopilotSensorDescription(
        key="speed_over_ground",
        device_class=SensorDeviceClass.SPEED,
        native_unit_of_measurement=UnitOfSpeed.KNOTS,
        suggested_display_precision=1,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda engine: engine.sog,
        available_fn=lambda engine: engine.connected,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the sensors supported by this backend."""
    engine = entry.runtime_data
    async_add_entities(
        AutopilotSensor(engine, desc) for desc in SENSORS if desc.exists_fn(engine)
    )


class AutopilotSensor(AutopilotEntity, SensorEntity):
    """A sensor backed by the engine's live state."""

    entity_description: AutopilotSensorDescription

    def __init__(self, engine, description: AutopilotSensorDescription) -> None:
        super().__init__(engine, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> StateType:
        return self.entity_description.value_fn(self._engine)

    @property
    def available(self) -> bool:
        return self.entity_description.available_fn(self._engine)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self.entity_description.attributes_fn is None:
            return None
        return self.entity_description.attributes_fn(self._engine)
