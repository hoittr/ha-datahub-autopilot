"""Brief end-to-end check of the legacy DataHub backend in the same harness."""

from __future__ import annotations

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from ha_plugin import MockConfigEntry

import voluptuous as vol

from fake_datahub import nmea
from helpers import DOMAIN, LINK, LOCKED, NUMBER, STBD_10, SWITCH, capture_events, settle, st, wait_for


async def setup_datahub(hass: HomeAssistant, datahub) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, version=2, title="Autopilot remote",
                            data={"backend": "datahub", "host": datahub.host},
                            unique_id=f"datahub-{datahub.host}")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    engine = entry.runtime_data
    await wait_for(lambda: engine.connected and engine.fix_age is not None
                   and engine.heading is not None, what="datahub feed live")
    await settle(hass, 0.1)
    return entry


async def test_datahub_entities_and_engage_cycle(hass: HomeAssistant, datahub) -> None:
    engaged = capture_events(hass, "datahub_autopilot_engaged")
    disengaged = capture_events(hass, "datahub_autopilot_disengaged")
    entry = await setup_datahub(hass, datahub)
    assert entry.state is ConfigEntryState.LOADED

    ids = {e.entity_id for e in
           er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)}
    assert "sensor.autopilot_remote_streamed_heading" in ids
    assert "sensor.autopilot_remote_pilot_state" not in ids
    assert LINK in ids and st(hass, LINK) == "on"
    assert st(hass, SWITCH) == "off" and st(hass, STBD_10) == "unavailable"

    await hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True)
    assert st(hass, SWITCH) == "on" and st(hass, LOCKED) == "90"
    # The listener runs one loop turn after the service call returns.
    await wait_for(lambda: len(engaged) >= 1, timeout=3, what="engaged event")
    assert len(engaged) == 1 and engaged[0].data["heading"] == 90
    await wait_for(lambda: any(s[3:6] == "APB" for s in datahub.udp_received), timeout=3,
                   what="route sentences on UDP")

    await hass.services.async_call("button", "press", {"entity_id": STBD_10}, blocking=True)
    assert st(hass, LOCKED) == "100" and st(hass, NUMBER) == "100"
    await hass.services.async_call(DOMAIN, "adjust_heading", {"degrees": -25}, blocking=True)
    assert st(hass, LOCKED) == "75"
    await hass.services.async_call(DOMAIN, "set_heading", {"heading": 200}, blocking=True)
    assert st(hass, LOCKED) == "200"

    await hass.services.async_call("switch", "turn_off", {"entity_id": SWITCH}, blocking=True)
    assert st(hass, SWITCH) == "off" and st(hass, LOCKED) == "unknown"
    # (the event is fired on the bus: on a loaded machine a moment after the call returns)
    await wait_for(lambda: disengaged, what="the disengaged event")
    assert len(disengaged) == 1 and disengaged[0].data["last_heading"] == 200


async def test_signalk_only_services_are_refused_on_datahub(hass: HomeAssistant, datahub) -> None:
    await setup_datahub(hass, datahub)
    for service, data in (("tack", {"direction": "port"}), ("advance_waypoint", {})):
        with pytest.raises(ServiceValidationError) as info:
            await hass.services.async_call(DOMAIN, service, data, blocking=True)
        assert str(info.value) == "This service requires the Signal K backend"


async def test_datahub_engage_refused_without_fix(hass: HomeAssistant, datahub) -> None:
    datahub.send_fix = False
    entry = MockConfigEntry(domain=DOMAIN, version=2, title="Autopilot remote",
                            data={"backend": "datahub", "host": datahub.host},
                            unique_id=f"datahub-{datahub.host}")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await wait_for(lambda: entry.runtime_data.connected, what="feed")
    with pytest.raises(HomeAssistantError) as info:
        await hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True)
    assert "no fresh GPS fix" in str(info.value)


async def test_datahub_unload_while_engaged_stops_streaming(hass: HomeAssistant, datahub) -> None:
    disengaged = capture_events(hass, "datahub_autopilot_disengaged")
    entry = await setup_datahub(hass, datahub)
    await hass.services.async_call(DOMAIN, "engage", {}, blocking=True)
    await wait_for(lambda: datahub.udp_received, timeout=3, what="streaming")
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert len(disengaged) == 1 and disengaged[0].data["auto"] is True
    count = len(datahub.udp_received)
    await settle(hass, 1.3)
    assert len(datahub.udp_received) == count, "still streaming after unload"


async def test_auto_disengage_notification_is_dismissed_by_the_next_engage(
    hass: HomeAssistant, datahub
) -> None:
    """'Stopped streaming: take the helm' must not stay on screen once it is streaming again."""
    from homeassistant.components import persistent_notification

    def notes() -> set[str]:
        return set(persistent_notification._async_get_or_create_notifications(hass))

    entry = await setup_datahub(hass, datahub)
    engine = entry.runtime_data
    note = f"{DOMAIN}_{entry.entry_id}_auto_disengage"
    await hass.services.async_call(DOMAIN, "engage", {}, blocking=True)
    assert note not in notes()
    engine.disengage("GPS fix lost", auto=True)          # what the watchdog does
    await hass.async_block_till_done()
    assert note in notes()

    # an engage that is refused leaves the alert standing
    stale_timeout = engine.gps_stale_timeout
    engine.gps_stale_timeout = 0.3
    datahub.send_fix = False
    await wait_for(lambda: engine.fix_age is not None and engine.fix_age > 0.3, what="fix stale")
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(DOMAIN, "engage", {}, blocking=True)
    await hass.async_block_till_done()
    assert note in notes()
    # (0.3 s was only to get a stale fix quickly. Left in force, the rest of
    # the test would hang on the fake's 10 Hz feed never running 0.2 s late:
    # one stall, and the watchdog disengages and raises the alert again.)
    engine.gps_stale_timeout = stale_timeout

    datahub.send_fix = True
    await wait_for(lambda: engine.fix_age is not None and engine.fix_age < 0.2, what="fix back")
    await hass.services.async_call(DOMAIN, "engage", {}, blocking=True)
    await hass.async_block_till_done()
    assert note not in notes()
    # a manual disengage raises no alert
    await hass.services.async_call(DOMAIN, "disengage", {}, blocking=True)
    await hass.async_block_till_done()
    assert note not in notes()


async def test_datahub_dial_is_capped_like_the_signalk_one(hass: HomeAssistant, datahub) -> None:
    await setup_datahub(hass, datahub)
    await hass.services.async_call(DOMAIN, "engage", {}, blocking=True)
    assert st(hass, NUMBER) == "90"
    await hass.services.async_call("number", "set_value", {"entity_id": NUMBER, "value": 120},
                                   blocking=True)
    assert st(hass, NUMBER) == "120"
    with pytest.raises(ServiceValidationError) as info:
        await hass.services.async_call("number", "set_value", {"entity_id": NUMBER, "value": 2},
                                       blocking=True)
    assert str(info.value) == (
        "Refusing a 118° change from the Target heading dial (limit 30° per entry): "
        "use the set_heading service for a larger course change"
    )
    assert st(hass, NUMBER) == "120"
    await hass.services.async_call(DOMAIN, "set_heading", {"heading": 2}, blocking=True)
    assert st(hass, NUMBER) == "2"


async def test_datahub_rejects_non_finite_numbers(hass: HomeAssistant, datahub) -> None:
    entry = await setup_datahub(hass, datahub)
    engine = entry.runtime_data
    await hass.services.async_call(DOMAIN, "engage", {}, blocking=True)
    nan = float("nan")
    for service, data in (("set_heading", {"heading": nan}), ("adjust_heading", {"degrees": nan}),
                          ("adjust_heading", {"degrees": float("inf")})):
        with pytest.raises(vol.Invalid):
            await hass.services.async_call(DOMAIN, service, data, blocking=True)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call("number", "set_value", {"entity_id": NUMBER, "value": nan},
                                       blocking=True)
    for bad in (nan, float("inf"), float("-inf")):
        with pytest.raises(ServiceValidationError):
            await engine.async_set_target(bad)
        with pytest.raises(ServiceValidationError):
            await engine.async_adjust(bad)
    assert engine.target == 90 and st(hass, NUMBER) == "90"
    # fractions are rounded, as before
    await hass.services.async_call(DOMAIN, "adjust_heading", {"degrees": 2.6}, blocking=True)
    assert engine.target == 93


async def test_datahub_adjustment_that_rounds_to_nothing_is_refused(
    hass: HomeAssistant, datahub
) -> None:
    """A fractional nudge must not report success after changing nothing, and
    a half rounds away from zero (Python's round() would turn 0.5 into 0)."""
    entry = await setup_datahub(hass, datahub)
    engine = entry.runtime_data
    await hass.services.async_call(DOMAIN, "engage", {}, blocking=True)
    assert engine.target == 90
    for degrees in (0.4, -0.4, 0.01):
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(DOMAIN, "adjust_heading", {"degrees": degrees},
                                           blocking=True)
        assert "less than half a degree" in str(err.value)
        assert "nothing was changed" in str(err.value)
        assert engine.target == 90
    await hass.services.async_call(DOMAIN, "adjust_heading", {"degrees": 0.5}, blocking=True)
    assert engine.target == 91
    await hass.services.async_call(DOMAIN, "adjust_heading", {"degrees": -2.5}, blocking=True)
    assert engine.target == 88
    # zero itself is not an error: there is nothing to round away
    await hass.services.async_call(DOMAIN, "adjust_heading", {"degrees": 0}, blocking=True)
    assert engine.target == 88


async def test_datahub_never_streams_a_bearing_of_360(hass: HomeAssistant, datahub) -> None:
    """359.97 formatted to one decimal is '360.0', which is not a bearing."""
    datahub.heading_true = 359.97
    entry = await setup_datahub(hass, datahub)
    await hass.services.async_call(DOMAIN, "engage", {}, blocking=True)
    assert entry.runtime_data.target == 0
    await wait_for(lambda: sum(s[3:6] == "APB" for s in datahub.udp_received) >= 2, timeout=4,
                   what="two stream ticks")
    route = [s for s in datahub.udp_received if s[3:6] in ("APB", "RMB", "BOD")]
    assert route and not [s for s in route if "360.0" in s or ",360," in s], route
    assert any(",000.0," in s or ",0.0," in s for s in route), route


async def test_datahub_ignores_lines_with_a_wrong_checksum(hass: HomeAssistant, datahub) -> None:
    """A corrupted heading sentence must not become the heading that gets locked."""
    entry = await setup_datahub(hass, datahub)
    engine = entry.runtime_data
    assert round(engine.heading) == 90
    good = nmea("HEHDT,200.0,T")
    datahub.raw_heading_line = good[:-4] + ("00" if good[-4:-2] != "00" else "01") + "\r\n"
    await settle(hass, 0.5)
    assert round(engine.heading) == 90, "a line that failed its checksum was used"
    # ... while a line without any checksum is accepted, as before
    datahub.raw_heading_line = "$HEHDT,200.0,T\r\n"
    await wait_for(lambda: round(engine.heading) == 200, what="unchecked line accepted")
    datahub.raw_heading_line = good
    await settle(hass, 0.2)
    assert round(engine.heading) == 200
