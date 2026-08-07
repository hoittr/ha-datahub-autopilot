"""Connectivity binary sensor for the DataHub NMEA feed."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .engine import AutopilotEngine
from .entity import AutopilotEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the connectivity sensor."""
    engine: AutopilotEngine = entry.runtime_data
    async_add_entities([DataHubLinkSensor(engine)])


class DataHubLinkSensor(AutopilotEntity, BinarySensorEntity):
    """On when the TCP NMEA feed from the DataHub is up."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, engine: AutopilotEngine) -> None:
        super().__init__(engine, "datahub_link")

    @property
    def is_on(self) -> bool:
        return self._engine.connected
