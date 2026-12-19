"""Entry setup, the exact entity ids, and what entities show before/without data."""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er

import pytest
from homeassistant.exceptions import HomeAssistantError

from fake_signalk import PATH_STATE
from helpers import (
    BOAT_HEADING, DOMAIN, LINK, LOCKED, NUMBER, PILOT_STATE, PORT_1, PORT_10,
    README_ENTITY_IDS, RUDDER, SOG, STANDBY, STBD_1, STBD_10, SWITCH, all_states,
    integration_log, rest_puts, setup_sk, sk_entry, st, wait_for, settle,
)


async def test_setup_creates_exactly_the_documented_entities(hass: HomeAssistant, boat) -> None:
    """docs/reference.md 'Entities' table + examples/*.yaml use these ids with the default name."""
    entry = await setup_sk(hass, boat)
    assert entry.state is ConfigEntryState.LOADED

    registry = er.async_get(hass)
    ids = {e.entity_id for e in er.async_entries_for_config_entry(registry, entry.entry_id)}
    assert ids == README_ENTITY_IDS, ids ^ README_ENTITY_IDS
    # The DataHub-only diagnostic sensor must not exist on the Signal K backend
    assert "sensor.autopilot_remote_streamed_heading" not in ids

    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert len(devices) == 1
    device = devices[0]
    assert device.identifiers == {(DOMAIN, entry.entry_id)}
    assert device.name == "Autopilot remote"
    assert device.configuration_url == f"http://{boat.sk.host}:{boat.sk.port}"


async def test_initial_mirror_standby(hass: HomeAssistant, boat) -> None:
    """Pilot in Standby, heading 100°M, SOG 3.1 m/s, no rudder reference."""
    await setup_sk(hass, boat)
    states = all_states(hass)
    assert states[LINK] == "on"
    assert states[SWITCH] == "off"
    assert states[PILOT_STATE] == "standby"
    assert states[LOCKED] == "unknown"  # blank when not engaged
    assert float(states[BOAT_HEADING]) == 100.0 or abs(float(states[BOAT_HEADING]) - 100.0) < 0.01
    assert abs(float(states[SOG]) - 3.1 * 1.9438444924406046) < 0.06
    assert states[RUDDER] == "unknown"
    for button in (PORT_10, PORT_1, STBD_1, STBD_10):
        assert states[button] == "unavailable"
    assert states[NUMBER] == "unavailable"
    assert states[STANDBY] == "unknown"       # a button that was never pressed: available


async def test_before_connection_everything_is_unavailable(hass: HomeAssistant, boat) -> None:
    """Server unreachable at setup: setup still succeeds and entities are unavailable.

    All but the Standby button: it is the one control that must work when the
    remote knows nothing, and Home Assistant drops an action on an unavailable
    entity without an error.
    """
    entry = sk_entry(boat)
    await boat.sk.stop()  # nothing is listening on that port now
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await settle(hass, 0.3)
    assert entry.state is ConfigEntryState.LOADED
    states = all_states(hass)
    assert states[LINK] == "off"
    for entity_id in README_ENTITY_IDS - {LINK, STANDBY}:
        assert states[entity_id] == "unavailable", (entity_id, states[entity_id])
    assert states[STANDBY] != "unavailable"
    # ... and a press is carried out: it tries to send and says why it could not
    with pytest.raises(HomeAssistantError, match="Signal K request failed"):
        await hass.services.async_call(
            "button", "press", {"entity_id": STANDBY}, blocking=True
        )


async def test_standby_button_works_while_the_switch_is_unavailable(
    hass: HomeAssistant, boat
) -> None:
    """Pilot data not live (two days old): the switch is unavailable, so switch.turn_off
    is dropped by Home Assistant without an error and without a command. The Standby
    button stays available and sends Standby."""
    boat.plugin.verify_interval = 0.1
    old = "2026-12-15T23:54:20.445Z"
    boat.sk.set_value(PATH_STATE, "auto", pgn=65379, timestamp=old)
    boat.pilot.state = "auto"
    boat.pilot.powered = False                # silent for now
    await setup_sk(hass, boat)
    assert st(hass, SWITCH) == "unavailable"
    assert st(hass, STANDBY) == "unknown"

    # what the dashboard's switch does in this state: nothing at all
    await hass.services.async_call("switch", "turn_off", {"entity_id": SWITCH}, blocking=True)
    assert rest_puts(boat, PATH_STATE) == []

    boat.pilot.powered = True                 # the pilot hears the command and answers
    await hass.services.async_call("button", "press", {"entity_id": STANDBY}, blocking=True)
    assert rest_puts(boat, PATH_STATE) == ["standby"]
    assert boat.pilot.state == "standby"
    assert st(hass, STANDBY) not in ("unknown", "unavailable")   # the time it was pressed
    await settle(hass, 0.2)
    assert st(hass, SWITCH) == "off"          # the pilot's own report made it live again


async def test_setup_logs_no_warnings_or_errors(hass: HomeAssistant, boat, caplog) -> None:
    """A clean setup against a healthy server must not log WARNING+ from the integration."""
    await setup_sk(hass, boat)
    assert integration_log(caplog, logging.WARNING) == []
    # and nothing from Home Assistant core that names the integration, except the
    # standard 'custom integration ... not been tested' notice
    noisy = [
        (r.name, r.getMessage())
        for r in caplog.records
        if r.levelno >= logging.WARNING
        and DOMAIN in r.getMessage()
        and "has not been tested by Home Assistant" not in r.getMessage()
    ]
    assert noisy == []
