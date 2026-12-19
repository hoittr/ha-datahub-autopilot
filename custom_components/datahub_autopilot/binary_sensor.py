"""Connectivity binary sensor: the link to Signal K or to the DataHub feed."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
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
    """On when the link to the data source (Signal K or DataHub) is up.

    Signal K backend: this is the link to the Signal K server only. Whether
    the pilot itself is talking shows in the Steering switch and Pilot state
    sensor, which go unavailable when its data is more than 10 s old.
    """

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, engine) -> None:
        super().__init__(engine, "datahub_link")

    @callback
    def _update_attrs(self) -> None:
        self._attr_is_on = self._engine.connected
