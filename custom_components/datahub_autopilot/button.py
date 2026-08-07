"""Course-nudge buttons: port/starboard 1 and 10 degrees."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .engine import AutopilotEngine
from .entity import AutopilotEntity


@dataclass(frozen=True, kw_only=True)
class NudgeButtonDescription(ButtonEntityDescription):
    """Describes a heading-nudge button."""

    delta: int


BUTTONS: tuple[NudgeButtonDescription, ...] = (
    NudgeButtonDescription(
        key="port_10", delta=-10, icon="mdi:rotate-left"
    ),
    NudgeButtonDescription(
        key="port_1", delta=-1, icon="mdi:chevron-left"
    ),
    NudgeButtonDescription(
        key="starboard_1", delta=1, icon="mdi:chevron-right"
    ),
    NudgeButtonDescription(
        key="starboard_10", delta=10, icon="mdi:rotate-right"
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the nudge buttons."""
    engine: AutopilotEngine = entry.runtime_data
    async_add_entities(NudgeButton(engine, desc) for desc in BUTTONS)


class NudgeButton(AutopilotEntity, ButtonEntity):
    """Nudge the locked heading, like a Raymarine remote keypad press."""

    entity_description: NudgeButtonDescription

    def __init__(self, engine: AutopilotEngine, description: NudgeButtonDescription) -> None:
        super().__init__(engine, description.key)
        self.entity_description = description

    @property
    def available(self) -> bool:
        # Greyed out until steering is engaged: presses only make sense while
        # a locked heading is being streamed.
        return self._engine.connected and self._engine.engaged

    async def async_press(self) -> None:
        self._engine.adjust(self.entity_description.delta)
