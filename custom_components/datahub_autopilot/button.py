"""Buttons: course nudges (port/starboard 1 and 10 degrees) and Standby."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import AutopilotEntity


@dataclass(frozen=True, kw_only=True)
class NudgeButtonDescription(ButtonEntityDescription):
    """Describes a heading-nudge button."""

    delta: int


BUTTONS: tuple[NudgeButtonDescription, ...] = (
    NudgeButtonDescription(key="port_10", delta=-10, icon="mdi:rotate-left"),
    NudgeButtonDescription(key="port_1", delta=-1, icon="mdi:chevron-left"),
    NudgeButtonDescription(key="starboard_1", delta=1, icon="mdi:chevron-right"),
    NudgeButtonDescription(key="starboard_10", delta=10, icon="mdi:rotate-right"),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the nudge buttons and, for a mirrored pilot, the Standby button."""
    engine = entry.runtime_data
    entities: list[ButtonEntity] = [NudgeButton(engine, desc) for desc in BUTTONS]
    if engine.state_is_mirrored:
        # The DataHub backend owns its engaged state, so its switch never goes
        # unavailable and can always be turned off.
        entities.append(StandbyButton(engine))
    async_add_entities(entities)


class NudgeButton(AutopilotEntity, ButtonEntity):
    """Nudge the course — with Signal K this is the real Raymarine keypress.

    A successful press means the key was sent to the pilot; a keypress is not
    acknowledged by the pilot, so watch the locked heading for the effect.
    """

    entity_description: NudgeButtonDescription

    def __init__(self, engine, description: NudgeButtonDescription) -> None:
        super().__init__(engine, description.key)
        self.entity_description = description

    @callback
    def _update_attrs(self) -> None:
        # Greyed out until the pilot can accept nudges: Signal K backend, the
        # pilot is live in Auto or Wind; DataHub backend, steering is engaged.
        self._attr_available = self._engine.can_nudge

    async def async_press(self) -> None:
        await self._engine.async_adjust(self.entity_description.delta)


class StandbyButton(AutopilotEntity, ButtonEntity):
    """Send Standby to the pilot, whatever the remote knows about it.

    The steering switch mirrors the pilot, so it is unavailable exactly when
    the remote cannot see the pilot (link down, or pilot data not live), and
    Home Assistant does not deliver an action to an unavailable entity: no
    error, no command. This button is the control that is left then. It is
    available for as long as the integration is loaded and always sends the
    command; like the disengage service it fails unless the pilot itself
    confirms Standby, and the error says whether the command went out.
    """

    _attr_icon = "mdi:hand-back-left"

    def __init__(self, engine) -> None:
        super().__init__(engine, "standby")

    async def async_press(self) -> None:
        await self._engine.async_disengage("standby button")
