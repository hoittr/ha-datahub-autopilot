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

from .entity import AutopilotEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the connectivity sensor."""
    async_add_entities([DataHubLinkSensor(entry.runtime_data)])


class DataHubLinkSensor(AutopilotEntity, BinarySensorEntity):
    """On when the link to the data source (Signal K or DataHub) is up."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, engine) -> None:
        super().__init__(engine, "datahub_link")

    @property
    def is_on(self) -> bool:
        return self._engine.connected
