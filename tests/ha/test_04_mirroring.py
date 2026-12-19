"""Mirroring the pilot into entity states, availability, and engage/disengage events."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time

import pytest
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from fake_signalk import (
    ECHO_REF, EV1_REF, GPS_REF, PATH_HEADING, PATH_RUDDER, PATH_SOG, PATH_STATE, PATH_TARGET,
    SELF_CONTEXT, iso_ago,
)
from helpers import (
    BOAT_HEADING, LINK, LOCKED, NUMBER, PILOT_STATE, PORT_1, PORT_10, README_ENTITY_IDS,
    RUDDER, SOG, STANDBY, STBD_1, STBD_10, SWITCH, all_states, capture_events, in_auto,
    integration_log, live, setup_sk, settle, st, wait_for,
)

BUTTONS = (PORT_10, PORT_1, STBD_1, STBD_10)
ENGAGED = "datahub_autopilot_engaged"
DISENGAGED = "datahub_autopilot_disengaged"
OTHER_COMPASS = "N2K.c0788c00e7e04312"


async def flush(hass: HomeAssistant, boat) -> None:
    """Let a second pass, then send one more delta.

    Continuous values reach the entities at most once a second; this gets a
    test past that window in the same way a real stream does.
    """
    await asyncio.sleep(1.05)
    boat.pilot.publish_sog()
    await settle(hass, 0.05)


async def send_raw(boat, *updates: dict) -> None:
    """Put a delta on every stream socket exactly as given (no server model)."""
    for client in list(boat.sk.ws_clients):
        await client.ws.send_str(json.dumps({"context": SELF_CONTEXT, "updates": list(updates)}))


def bus(path: str, value, *, ago: float | None = 0.0, pgn: int = 65379,
        ref: str = EV1_REF) -> dict:
    """One update as n2k-signalk produces it; ``ago=None`` leaves the timestamp out."""
    update = {
        "source": {"label": "N2K", "type": "NMEA2000", "pgn": pgn, "src": "204",
                   "canName": ref.split(".", 1)[-1]},
        "$source": ref,
        "values": [{"path": path, "value": value}],
    }
    if ago is not None:
        update["timestamp"] = iso_ago(ago)
    return update


def track_switch(hass: HomeAssistant) -> list[str]:
    """Every CHANGE of the Steering switch's state, in order."""
    seen: list[str] = []

    @callback                # run inside the fire: in order, with no thread hop
    def on_change(event) -> None:
        if event.data["entity_id"] != SWITCH:
            return
        new = event.data["new_state"]
        value = None if new is None else new.state
        if not seen or seen[-1] != value:
            seen.append(value)

    hass.bus.async_listen("state_changed", on_change)
    return seen


@pytest.mark.parametrize(
    ("mode", "switch", "nudge", "dial", "locked_shown"),
    [
        ("standby", "off", False, False, False),
        ("auto", "on", True, True, True),
        ("wind", "on", True, False, True),
        ("route", "on", False, False, True),
    ],
)
async def test_pilot_state_mapping(hass: HomeAssistant, boat, mode, switch, nudge, dial,
                                   locked_shown) -> None:
    boat.pilot.state = "auto"
    boat.pilot.locked = boat.pilot.quantize(math.radians(235.0))
    boat.pilot.publish_all()
    boat.pilot.state = mode
    boat.pilot.publish_state()
    await setup_sk(hass, boat)
    states = all_states(hass)
    assert states[PILOT_STATE] == mode
    assert states[SWITCH] == switch
    for button in BUTTONS:
        assert (states[button] != "unavailable") is nudge, (button, states[button])
    assert (states[NUMBER] != "unavailable") is dial
    if locked_shown:
        assert round(float(states[LOCKED])) == 235
    else:
        assert states[LOCKED] == "unknown"
    assert hass.states.get(SWITCH).attributes["pilot_state"] == mode


async def test_units_and_sign_conventions(hass: HomeAssistant, boat) -> None:
    """Radians and m/s in, the helm's units out: whole degrees, 0.1 kn, 0.1° of rudder."""
    boat.pilot.state = "auto"
    boat.pilot.locked = 4.1015           # rad == 234.9986 deg
    boat.pilot.heading = 6.1699          # rad == 353.509 deg (value seen on the real Cerbo)
    boat.pilot.sog = 2.5722              # m/s == 5.0 kn
    boat.pilot.rudder = -0.0873          # rad == -5.0019 deg (port)
    boat.pilot.publish_all()
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    states = all_states(hass)
    assert states[LOCKED] == "235"
    assert states[NUMBER] == "235"
    assert states[BOAT_HEADING] == "354"
    assert states[SOG] == "5.0"
    assert states[RUDDER] == "-5.0"
    # the engine hands out the rounded values with their types
    assert (engine.target, engine.heading, engine.sog, engine.rudder) == (235, 354, 5.0, -5.0)
    assert isinstance(engine.target, int) and isinstance(engine.heading, int)
    assert hass.states.get(SOG).attributes["unit_of_measurement"] == "kn"
    assert hass.states.get(LOCKED).attributes["unit_of_measurement"] == "°"


async def test_locked_heading_just_below_north_is_not_shown_as_360(hass: HomeAssistant, boat) -> None:
    """A locked heading of 359.7° must read 0 (the p70 shows 000), never 360.

    round(target) on a value normalised to [0, 360) yields 360: above the
    number entity's own max of 359, and not a bearing.
    """
    events = capture_events(hass, ENGAGED)
    entry = await setup_sk(hass, boat)
    boat.pilot.heading = math.radians(359.7)
    boat.pilot.locked = boat.pilot.quantize(math.radians(359.7))
    boat.pilot.state = "auto"
    boat.pilot.publish_target()
    boat.pilot.publish_state()
    boat.pilot.publish_heading()
    await flush(hass, boat)
    number = hass.states.get(NUMBER)
    assert number.state != "unavailable"
    assert float(number.state) <= number.attributes["max"], (
        f"number shows {number.state} but max is {number.attributes['max']}"
    )
    assert number.state == "0"
    assert st(hass, LOCKED) == "0"
    assert st(hass, BOAT_HEADING) == "0"
    assert entry.runtime_data.target == 0 and entry.runtime_data.heading == 0
    assert events and events[-1].data["heading"] == 0, events[-1].data


async def test_missing_and_malformed_values(hass: HomeAssistant, boat, caplog) -> None:
    """null / non-numeric / non-finite values are ignored: the last good value stays."""
    boat.pilot.state = "auto"
    boat.pilot.locked = 1.0              # 57.3 deg
    boat.pilot.publish_all()
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    before = (engine.target, engine.heading, engine.sog)
    boat.sk.set_value(PATH_TARGET, None)
    boat.sk.set_value(PATH_TARGET, "235")
    boat.sk.set_value(PATH_TARGET, True)
    boat.sk.set_value(PATH_HEADING, "n/a")
    boat.sk.set_value(PATH_SOG, None)
    boat.sk.set_value(PATH_SOG, [1.0])
    boat.sk.set_value(PATH_RUDDER, {"oops": 1})
    await send_raw(boat, bus(PATH_TARGET, float("nan"), pgn=65360),
                   bus(PATH_HEADING, float("inf"), pgn=65359))
    await settle(hass, 0.1)
    assert engine.connected
    assert (engine.target, engine.heading, engine.sog) == before == (57, 100, 6.0)
    assert engine.rudder is None           # never had a good value
    await flush(hass, boat)
    assert st(hass, LOCKED) == "57"
    assert st(hass, RUDDER) == "unknown"
    assert integration_log(caplog, logging.ERROR) == []


async def test_garbage_frames_do_not_break_the_stream(hass: HomeAssistant, boat, caplog) -> None:
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    client = next(iter(boat.sk.ws_clients))
    for raw in ("not json", "[]", "42", '"str"', "null", '{"updates": null}',
                '{"updates": [{"values": null}]}', '{"updates": [{"meta": [{"path": "x"}]}]}',
                '{"updates": [{"values": [{"value": 1}]}]}'):
        await client.ws.send_str(raw)
    boat.pilot.p70_set_mode("auto")
    await wait_for(lambda: engine.pilot_state == "auto", what="the mode change after the garbage")
    await settle(hass, 0.2)
    assert engine.connected
    assert engine.pilot_state == "auto"
    assert integration_log(caplog, logging.WARNING) == []


async def test_malformed_delta_shape_is_survived(hass: HomeAssistant, boat, caplog) -> None:
    """A delta whose members are not objects is skipped: the connection stays up.

    (A real Signal K server never sends these; a proxy or another server
    flavour might. Dropping the link over one would blind the remote.)
    """
    boat.pilot.state = "auto"
    boat.pilot.locked = 1.0
    boat.pilot.publish_all()
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    client = next(iter(boat.sk.ws_clients))
    for raw in ('{"updates": ["x"]}', '{"updates": [3, null, []]}', '{"updates": "x"}',
                '{"updates": {"values": []}}', '{"updates": [{"values": ["x", 3, null]}]}',
                '{"updates": [{"values": [{"path": 7, "value": 1}]}]}',
                '{"updates": [{"source": "N2K", "$source": 5, "timestamp": 12,'
                ' "values": [{"path": "steering.autopilot.state", "value": {"a": 1}}]}]}',
                '{"requestId": "nobody-asked", "state": "COMPLETED", "statusCode": 200}',
                '{"requestId": 5}'):
        await client.ws.send_str(raw)
    await settle(hass, 0.3)
    assert engine.connected
    assert len(boat.sk.ws_connect_log) == 1, "the stream was dropped and reopened"
    assert engine.pilot_state == "auto"
    boat.pilot.p70_set_mode("standby")
    await wait_for(lambda: st(hass, SWITCH) == "off", what="switch off")
    await settle(hass, 0.2)
    assert st(hass, SWITCH) == "off"
    assert integration_log(caplog, logging.WARNING) == []


async def test_startup_seed_fires_no_events(hass: HomeAssistant, boat) -> None:
    engaged = capture_events(hass, ENGAGED)
    disengaged = capture_events(hass, DISENGAGED)
    boat.pilot.state = "auto"
    boat.pilot.locked = 1.0
    boat.pilot.publish_all()
    await setup_sk(hass, boat)
    await settle(hass, 0.2)
    assert engaged == [] and disengaged == []
    assert st(hass, SWITCH) == "on"


async def test_engage_and_disengage_events_from_the_p70(hass: HomeAssistant, boat) -> None:
    engaged = capture_events(hass, ENGAGED)
    disengaged = capture_events(hass, DISENGAGED)
    entry = await setup_sk(hass, boat)
    boat.pilot.heading = math.radians(123.0)
    boat.pilot.p70_set_mode("auto")
    # (the mode travels over the socket: the fixed pause below is no measure
    # of how long that takes on a loaded machine)
    await wait_for(lambda: len(engaged) >= 1, what="engaged event")
    await settle(hass, 0.1)
    assert len(engaged) == 1
    assert engaged[0].data["entry_id"] == entry.entry_id
    assert engaged[0].data["source"] == "pilot state -> auto"
    assert set(engaged[0].data) == {"entry_id", "heading", "source"}
    boat.pilot.p70_set_mode("wind")     # still engaged: no event
    # (the mode has arrived, so "no event" below is about an event it could have fired)
    await wait_for(lambda: entry.runtime_data.pilot_state == "wind", what="mirror reads wind")
    await settle(hass, 0.1)
    assert len(engaged) == 1 and disengaged == []
    boat.pilot.p70_set_mode("standby")
    await wait_for(lambda: len(disengaged) >= 1, what="disengaged event")
    await settle(hass, 0.1)
    assert len(disengaged) == 1
    data = disengaged[0].data
    assert set(data) == {"entry_id", "reason", "auto", "last_heading"}
    assert data["reason"] == "pilot state -> standby"
    assert data["auto"] is False
    assert data["last_heading"] == 123
    await flush(hass, boat)
    assert hass.states.get(SWITCH).attributes["last_disengage_reason"] == "pilot state -> standby"


async def test_engaged_event_reports_the_newly_locked_heading(hass: HomeAssistant, boat) -> None:
    """examples/automations.yaml: 'Pilot engaged — locked {{ trigger.event.data.heading }}°'.

    The pilot reports its mode (PGN 65379) and its locked heading (PGN 65360)
    as separate deltas. The event must carry the heading of THIS engagement:
    not None, and not the previous leg's.
    """
    engaged = capture_events(hass, ENGAGED)
    await setup_sk(hass, boat)
    boat.pilot.heading = math.radians(123.0)
    boat.pilot.p70_set_mode("auto")          # state delta, then target delta
    await wait_for(lambda: len(engaged) >= 1, what="first engaged event")
    await settle(hass, 0.1)
    first = engaged[0].data["heading"]
    boat.pilot.p70_set_mode("standby")
    await settle(hass, 0.1)
    boat.pilot.heading = math.radians(275.0)
    boat.pilot.p70_set_mode("auto")
    await wait_for(lambda: len(engaged) >= 2, what="second engaged event")
    await settle(hass, 0.1)
    second = engaged[1].data["heading"]
    assert (first, second) == (123, 275), f"event headings were {first!r} then {second!r}"


async def test_engaged_event_when_the_lock_arrives_before_the_mode(hass: HomeAssistant, boat) -> None:
    """Same, with the two PGNs in the other order: lock first, then mode."""
    engaged = capture_events(hass, ENGAGED)
    in_auto(boat, 50.0)
    await setup_sk(hass, boat)
    boat.pilot.p70_set_mode("standby")
    await settle(hass, 0.1)
    boat.pilot.state = "auto"
    boat.pilot.locked = boat.pilot.quantize(math.radians(275.0))
    boat.pilot.publish_target()              # PGN 65360 first ...
    await settle(hass, 0.05)
    assert engaged == []
    boat.pilot.publish_state()               # ... then PGN 65379
    await wait_for(lambda: len(engaged) >= 1, what="engaged event")
    await settle(hass, 0.1)
    assert [e.data["heading"] for e in engaged] == [275]


async def test_engaged_event_without_a_lock_fires_after_two_seconds_with_none(
    hass: HomeAssistant, boat
) -> None:
    """If the pilot never reports a locked heading, the event still fires: heading None."""
    engaged = capture_events(hass, ENGAGED)
    in_auto(boat, 50.0)                       # a previous leg locked on 050
    await setup_sk(hass, boat)
    boat.pilot.p70_set_mode("standby")
    await settle(hass, 0.1)
    boat.pilot.state = "wind"
    boat.pilot.publish_state()                # mode only; no PGN 65360 follows
    await settle(hass, 1.0)
    assert engaged == [], "the event must wait for the lock"
    assert st(hass, SWITCH) == "on", "the switch does not wait for the event"
    await wait_for(lambda: engaged, timeout=2.0, what="engaged event")
    assert engaged[0].data["heading"] is None, "the previous leg's heading was reported"
    assert engaged[0].data["source"] == "pilot state -> wind"
    await settle(hass, 0.5)
    assert len(engaged) == 1


async def test_disengage_right_after_engage_fires_both_events_in_order(
    hass: HomeAssistant, boat
) -> None:
    """Standby within the 2 s the engaged event waits for the lock."""
    order: list[tuple[str, object]] = []

    # (callbacks, so that the list is in the order the events were fired in:
    # plain functions would run in the executor, in whatever order its
    # threads got to them)
    @callback
    def on_engaged(event) -> None:
        order.append(("engaged", event.data["heading"]))

    @callback
    def on_disengaged(event) -> None:
        order.append(("disengaged", event.data["last_heading"]))

    hass.bus.async_listen(ENGAGED, on_engaged)
    hass.bus.async_listen(DISENGAGED, on_disengaged)
    await setup_sk(hass, boat)
    boat.pilot.state = "auto"
    boat.pilot.publish_state()                # no lock reported
    await settle(hass, 0.2)
    boat.pilot.state = "standby"
    boat.pilot.publish_state()
    await wait_for(lambda: len(order) >= 2, what="both events")
    await settle(hass, 0.2)
    assert order == [("engaged", None), ("disengaged", None)]
    await settle(hass, 2.2)
    assert len(order) == 2, "the deferred engaged event fired a second time"


async def test_disconnect_makes_entities_unavailable_and_reconnect_restores(
    hass: HomeAssistant, boat, fast_reconnect, caplog
) -> None:
    boat.pilot.state = "auto"
    boat.pilot.locked = 1.0
    boat.pilot.publish_all()
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    assert st(hass, SWITCH) == "on"
    await boat.sk.drop_ws()
    await wait_for(lambda: not engine.connected, what="disconnect noticed")
    await hass.async_block_till_done()
    states = all_states(hass)
    assert states[LINK] == "off"
    for entity_id in README_ENTITY_IDS - {LINK, STANDBY}:
        assert states[entity_id] == "unavailable", (entity_id, states[entity_id])
    # the one control left: Standby can be sent blind (REST does not need the stream)
    assert states[STANDBY] != "unavailable"
    # nothing mirrored before the gap is handed out during it
    assert (engine.pilot_state, engine.target, engine.heading, engine.sog) == (None,) * 4
    await wait_for(lambda: engine.connected, what="reconnect")
    # (`connected` flips before the engine has even subscribed: what Signal
    # K replays on the new connection arrives after it)
    await wait_for(lambda: engine.pilot_state == "auto",
                   what="pilot state replayed on the new connection")
    await settle(hass, 0.2)
    assert st(hass, LINK) == "on"
    assert st(hass, SWITCH) == "on"
    assert st(hass, PILOT_STATE) == "auto"
    warnings = integration_log(caplog, logging.WARNING)
    assert len(warnings) == 1 and "disconnected" in warnings[0]
    # exactly one subscription per connection, nothing but subscribes was sent
    assert all(set(m) == {"context", "subscribe"} for m in boat.sk.ws_message_log)
    assert len(boat.sk.ws_message_log) == 2


async def test_state_change_while_disconnected_fires_event_on_reconnect(
    hass: HomeAssistant, boat, fast_reconnect
) -> None:
    disengaged = capture_events(hass, DISENGAGED)
    boat.pilot.state = "auto"
    boat.pilot.locked = 1.0
    boat.pilot.publish_all()
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    port = boat.sk.port
    await boat.sk.stop()
    await wait_for(lambda: not engine.connected, what="disconnect noticed")
    boat.pilot.p70_set_mode("standby")       # crew presses STANDBY while HA is blind
    await boat.sk.start(port)
    await wait_for(lambda: engine.connected, what="reconnect")
    await wait_for(lambda: st(hass, SWITCH) == "off" and len(disengaged) >= 1,
                   what="Standby replayed on the new connection, and its event")
    await settle(hass, 0.2)
    assert st(hass, SWITCH) == "off"
    assert len(disengaged) == 1
    # the heading the pilot was last seen holding, from before the gap
    assert disengaged[0].data["last_heading"] == 57


async def test_hard_link_loss_is_noticed(hass: HomeAssistant, boat, fast_reconnect) -> None:
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    boat.sk.kill_ws()                         # TCP reset, no close frame
    await wait_for(lambda: not engine.connected, what="reset noticed")
    await wait_for(lambda: engine.connected, what="reconnect")


# --------------------------------------------------------------------------- the subscription


async def test_subscription_asks_for_state_and_lock_unbuffered(hass: HomeAssistant, boat) -> None:
    """State and locked heading: policy instant. Heading, SOG, rudder: 1 s period.

    With a period the server sends one message per SOURCE per path, newest
    source first, so the plugin's stale echo of the state would land last.
    There is no REST seed: the subscribe replay is the seed.
    """
    await setup_sk(hass, boat)
    assert boat.sk.ws_connect_log[0]["query"] == {"subscribe": "none"}
    (message,) = boat.sk.ws_message_log
    assert message["context"] == "vessels.self"
    assert message["subscribe"] == [
        {"path": PATH_STATE, "policy": "instant"},
        {"path": PATH_TARGET, "policy": "instant"},
        {"path": PATH_HEADING, "period": 1000},
        {"path": PATH_SOG, "period": 1000},
        {"path": PATH_RUDDER, "period": 1000},
    ]
    assert [e for e in boat.sk.http_log if e["method"] == "GET"
            and e["path"].startswith("/signalk/v1/api")] == [], "REST seed is gone"


# --------------------------------------------------------------------------- freshness


async def test_stale_pilot_data_is_not_presented_as_live(hass: HomeAssistant, boat) -> None:
    """Pilot/N2K gone, Signal K still up: the last cached values must not look live.

    Signal K replays the last cached value of every subscribed path on
    subscribe (subscriptionmanager.js:370-388) and never expires it. On the
    real Cerbo (instruments off since 2026-12-15T23:54Z) it still said
    state=standby, heading=6.1699 two days later.

    Scenario: pilot was in Auto when the N2K link to the Cerbo dropped; the
    crew has since pressed STANDBY on the p70.
    """
    engaged = capture_events(hass, ENGAGED)
    disengaged = capture_events(hass, DISENGAGED)
    old = "2026-12-15T23:54:20.445Z"
    boat.sk.set_value(PATH_STATE, "auto", pgn=65379, timestamp=old)
    boat.sk.set_value(PATH_TARGET, 4.1015, pgn=65360, timestamp=old)
    boat.sk.set_value(PATH_HEADING, 6.1699, pgn=65359, timestamp=old)
    boat.sk.set_value(PATH_SOG, 0.01, ref=GPS_REF, src="2", pgn=129026, timestamp=old)
    boat.pilot.powered = False                # nothing new will ever arrive
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    await settle(hass, 1.5)
    states = all_states(hass)
    assert states[LINK] == "on"
    # Two-day-old data: the pilot's real state is unknown.
    assert states[SWITCH] == "unavailable", f"switch shows {states[SWITCH]!r} from 2-day-old data"
    assert states[PILOT_STATE] == "unavailable", states[PILOT_STATE]
    assert states[LOCKED] == "unavailable", states[LOCKED]
    assert states[NUMBER] == "unavailable"
    for button in BUTTONS:
        assert states[button] == "unavailable", (button, states[button])
    # the link is up, so these are available, with no value to show
    assert states[BOAT_HEADING] == "unknown" and states[SOG] == "unknown"
    snapshot = engine.state_snapshot()
    assert snapshot["connected"] is True and snapshot["pilot_live"] is False
    assert (snapshot["pilot_state"], snapshot["target"], snapshot["boat_heading"],
            snapshot["sog_kn"], snapshot["engaged"]) == (None, None, None, None, False)
    # the pilot comes back: in Standby. That is a seed, not a disengagement
    # anybody watched.
    boat.pilot.powered = True
    boat.pilot.state = "standby"
    boat.pilot.publish_all()
    await wait_for(lambda: st(hass, SWITCH) == "off", what="switch off")
    await settle(hass, 0.2)
    assert st(hass, SWITCH) == "off"
    assert engaged == [] and disengaged == []


@pytest.mark.slow
async def test_pilot_going_silent_is_detected(hass: HomeAssistant, boat) -> None:
    """Live stream stops (pilot breaker off / N2K cable out) while Signal K stays up.

    Real time, with the real constant: data older than 10 s is not shown.
    """
    engaged = capture_events(hass, ENGAGED)
    disengaged = capture_events(hass, DISENGAGED)
    boat.pilot.state = "auto"
    boat.pilot.locked = 1.0
    boat.pilot.publish_all()
    t0 = time.monotonic()
    entry = await setup_sk(hass, boat)
    assert st(hass, SWITCH) == "on"
    boat.pilot.powered = False
    await asyncio.sleep(max(0.0, t0 + 8.0 - time.monotonic()))
    assert st(hass, SWITCH) == "on", "8 s old is still inside the 10 s window"
    await wait_for(lambda: st(hass, SWITCH) == "unavailable", timeout=4.5,
                   what="switch unavailable once the data is 10 s old")
    took = time.monotonic() - t0
    assert 10.0 <= took <= 11.6, f"went stale after {took:.1f} s"
    await hass.async_block_till_done()
    states = all_states(hass)
    assert states[LINK] == "on"
    assert states[PILOT_STATE] == "unavailable" and states[LOCKED] == "unavailable"
    assert states[NUMBER] == "unavailable"
    for button in BUTTONS:
        assert states[button] == "unavailable"
    assert states[BOAT_HEADING] == "unknown" and states[SOG] == "unknown"
    assert entry.runtime_data.pilot_live is False
    # going stale is not a disengagement
    assert engaged == [] and disengaged == []


async def test_stale_then_back_fires_events_only_for_real_transitions(
    hass: HomeAssistant, boat, short_stale
) -> None:
    """A gap in the pilot's data fires nothing; what it says afterwards is compared
    with what it last said."""
    engaged = capture_events(hass, ENGAGED)
    disengaged = capture_events(hass, DISENGAGED)
    in_auto(boat, 235.0)
    await setup_sk(hass, boat)
    assert st(hass, SWITCH) == "on"
    await wait_for(lambda: st(hass, SWITCH) == "unavailable", timeout=4, what="stale")
    assert engaged == [] and disengaged == []
    boat.pilot.publish_all()                  # back, still in Auto: no event
    await wait_for(lambda: st(hass, SWITCH) == "on", what="switch on again")
    await settle(hass, 0.2)
    assert st(hass, SWITCH) == "on"
    assert engaged == [] and disengaged == []
    await wait_for(lambda: st(hass, SWITCH) == "unavailable", timeout=4, what="stale again")
    boat.pilot.state = "standby"              # back in Standby: it was disengaged meanwhile
    boat.pilot.publish_all()
    await wait_for(lambda: st(hass, SWITCH) == "off" and len(disengaged) >= 1,
                   what="switch off, and the disengaged event")
    await settle(hass, 0.2)
    assert st(hass, SWITCH) == "off"
    assert engaged == []
    assert [e.data["last_heading"] for e in disengaged] == [235]


async def test_unknown_pilot_state_is_not_shown_as_standby(hass: HomeAssistant, bare_server) -> None:
    """Connected to Signal K but no steering.autopilot.state exists at all.

    (Signal K restarted while the pilot/N2K feed is down, wrong N2K interface,
    or plugin/pilot not yet discovered.) "Off" on the Steering switch means
    "the pilot says Standby": it must never mean "we do not know".
    """
    await setup_sk(hass, bare_server)
    await settle(hass, 0.3)
    assert st(hass, LINK) == "on"
    assert st(hass, PILOT_STATE) == "unavailable"
    assert st(hass, SWITCH) == "unavailable", (
        f"switch shows {st(hass, SWITCH)!r} although the pilot state is unknown"
    )


async def test_freshness_is_judged_on_the_servers_clock(hass: HomeAssistant, boat) -> None:
    """A Cerbo without GPS or network time can be days off. That must not matter.

    The hello carries the server's clock; update timestamps are compared with
    it, never with Home Assistant's.
    """
    for offset in (-3 * 86400.0, 2 * 3600.0):
        boat.sk.clock_offset = offset
        in_auto(boat, 235.0)                  # stamped by the server's (wrong) clock
        entry = await setup_sk(hass, boat)
        engine = entry.runtime_data
        assert engine.state_snapshot()["server_clock_known"] is True
        assert st(hass, SWITCH) == "on", f"clock offset {offset} blinded the mirror"
        assert st(hass, LOCKED) == "235"
        assert await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()

    # ... and old data on a wrong clock is still old
    boat.sk.clock_offset = 2 * 3600.0
    boat.sk.set_value(PATH_STATE, "auto", pgn=65379, timestamp=boat.sk.now_iso(-60.0))
    boat.sk.set_value(PATH_TARGET, 4.1015, pgn=65360, timestamp=boat.sk.now_iso(-60.0))
    entry = await setup_sk(hass, boat)
    assert st(hass, SWITCH) == "unavailable"
    assert st(hass, LOCKED) == "unavailable"


async def test_without_a_server_clock_a_path_is_live_once_it_advances(
    hass: HomeAssistant, boat, short_stale
) -> None:
    """Hello without a timestamp (older servers): a replayed value cannot be dated.

    It is shown only once its source sends something newer on this connection.
    """
    boat.sk.hello_timestamp = False
    in_auto(boat, 235.0)
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    assert engine.state_snapshot()["server_clock_known"] is False
    assert st(hass, LINK) == "on"
    assert st(hass, SWITCH) == "unavailable", "a replayed value of unknown age was shown"
    assert engine.heading is None
    await asyncio.sleep(0.02)
    boat.pilot.publish_all()                  # the same sources, newer timestamps
    await wait_for(
        lambda: st(hass, SWITCH) == "on" and st(hass, LOCKED) == "235" and engine.heading == 235,
        what="state, lock and heading shown",
    )
    await settle(hass, 0.2)
    assert st(hass, SWITCH) == "on"
    assert st(hass, LOCKED) == "235"
    assert engine.heading == 235
    # a repeat of the SAME timestamp is a replay, not news
    await wait_for(lambda: st(hass, SWITCH) == "unavailable", timeout=4, what="stale")
    leaf = boat.sk.sources[PATH_STATE][EV1_REF]
    await send_raw(boat, {"source": leaf["source"], "$source": EV1_REF,
                          "timestamp": leaf["timestamp"],
                          "values": [{"path": PATH_STATE, "value": "auto"}]})
    await settle(hass, 0.2)
    assert st(hass, SWITCH) == "unavailable"


async def test_updates_without_timestamps_need_a_second_one_to_count(
    hass: HomeAssistant, bare_server, short_stale
) -> None:
    """No timestamp on the update: accepted, live from the second one of its source."""
    entry = await setup_sk(hass, bare_server)
    engine = entry.runtime_data
    await send_raw(bare_server, bus(PATH_STATE, "auto", ago=None))
    await settle(hass, 0.1)
    assert engine.pilot_state is None
    await send_raw(bare_server, bus(PATH_STATE, "auto", ago=None))
    await settle(hass, 0.1)
    assert engine.pilot_state == "auto"
    assert st(hass, SWITCH) == "on"


async def test_out_of_order_updates_are_ignored(hass: HomeAssistant, bare_server) -> None:
    """Older than the last one applied: ignored. Older by more than 5 s: a clock step."""
    engaged = capture_events(hass, ENGAGED)
    disengaged = capture_events(hass, DISENGAGED)
    entry = await setup_sk(hass, bare_server)
    engine = entry.runtime_data
    start = time.monotonic()

    def before_start(seconds: float) -> float:
        """The ``ago`` of a moment ``seconds`` before this point of the test.

        Every update below is stamped against this one instant. Stamped
        against the moment it is sent, a "straggler" is older than what was
        applied before it only while the test runs fast enough: the pauses in
        between add to its timestamp.
        """
        return seconds + (time.monotonic() - start)

    await send_raw(bare_server, bus(PATH_STATE, "standby", ago=before_start(1.0)))
    await send_raw(bare_server, bus(PATH_STATE, "auto", ago=before_start(0.5)),
                   bus(PATH_TARGET, math.radians(235.0), ago=before_start(0.5), pgn=65360))
    await wait_for(lambda: (engine.pilot_state, engine.target) == ("auto", 235),
                   what="the first two updates")
    await settle(hass, 0.1)
    assert (engine.pilot_state, engine.target) == ("auto", 235)
    # stragglers stamped before what was already applied
    await send_raw(bare_server, bus(PATH_STATE, "standby", ago=before_start(0.8)),
                   bus(PATH_TARGET, math.radians(10.0), ago=before_start(3.0), pgn=65360),
                   bus(PATH_TARGET, math.radians(20.0), ago=before_start(5.4), pgn=65360))
    await settle(hass, 0.1)
    assert (engine.pilot_state, engine.target) == ("auto", 235)
    assert len(engaged) == 1 and disengaged == []
    # the server's clock was set back by more than 5 s: carry on from there
    await send_raw(bare_server,
                   bus(PATH_TARGET, math.radians(240.0), ago=before_start(6.5), pgn=65360),
                   bus(PATH_STATE, "wind", ago=before_start(6.5)))
    await wait_for(lambda: (engine.pilot_state, engine.target) == ("wind", 240),
                   what="the updates after the clock step")
    await settle(hass, 0.1)
    assert (engine.pilot_state, engine.target) == ("wind", 240)
    # ... and the guard has moved with it
    await send_raw(bare_server,
                   bus(PATH_TARGET, math.radians(250.0), ago=before_start(6.4), pgn=65360),
                   bus(PATH_TARGET, math.radians(245.0), ago=before_start(6.45), pgn=65360))
    await wait_for(lambda: engine.target == 250, what="the newer target after the clock step")
    await settle(hass, 0.1)     # ... and the older 245 sent after it must not replace it
    assert engine.target == 250
    assert len(engaged) == 1 and disengaged == []


async def test_continuous_updates_are_throttled_but_the_last_one_always_lands(
    hass: HomeAssistant, boat
) -> None:
    """Heading/SOG/rudder reach the entities at most once a second: none is lost.

    The last value of a burst must show up without any further delta arriving.
    """
    in_auto(boat, 100.0)
    await setup_sk(hass, boat)
    writes: list[str] = []

    @callback                # run inside the fire: in order, with no thread hop
    def on_change(event) -> None:
        if event.data["entity_id"] == BOAT_HEADING:
            writes.append(event.data["new_state"].state)

    hass.bus.async_listen("state_changed", on_change)
    await asyncio.sleep(1.1)
    for degrees in range(101, 121):           # 20 changes in 0.4 s (the bus sends 10 Hz)
        boat.sk.set_value(PATH_HEADING, math.radians(degrees), pgn=65359)
        await asyncio.sleep(0.02)
    await hass.async_block_till_done()
    assert writes[0] == "101", "the first change is pushed at once"
    assert len(writes) <= 2, f"not throttled: {writes}"
    # nothing else arrives; the trailing value is flushed by the watchdog
    await wait_for(lambda: st(hass, BOAT_HEADING) == "120", timeout=1.5,
                   what="last heading of the burst on the sensor")
    assert len(writes) <= 3


async def test_continuous_values_only_dispatch_when_the_shown_value_changes(
    hass: HomeAssistant, boat
) -> None:
    """Sensor noise below the displayed resolution pushes nothing to the entities."""
    in_auto(boat, 100.0)
    entry = await setup_sk(hass, boat)
    await asyncio.sleep(1.1)
    writes: list[str] = []

    @callback                # run inside the fire: nothing is still on its way to the list
    def on_change(event) -> None:
        writes.append(event.data["entity_id"])

    hass.bus.async_listen("state_changed", on_change)
    pushes: list[float] = []
    entry.async_on_unload(async_dispatcher_connect(
        hass, entry.runtime_data.signal_update, lambda: pushes.append(time.monotonic())
    ))
    for step in range(12):
        boat.sk.set_value(PATH_HEADING, math.radians(100.0 + 0.03 * (step % 3)), pgn=65359)
        boat.sk.set_value(PATH_SOG, 3.1 + 0.001 * (step % 3), ref=GPS_REF, src="2",
                          pgn=129026)
        boat.pilot.publish_state()
        boat.pilot.publish_target()
        await asyncio.sleep(0.2)
    await settle(hass, 1.2)
    assert writes == []
    assert pushes == [], f"{len(pushes)} pushes for values that read the same"


async def test_state_change_is_pushed_to_entities_without_waiting_for_another_delta(
    hass: HomeAssistant, boat
) -> None:
    """A pilot mode change must reach the entities when it arrives.

    Even if something was dispatched in the last second: only heading, SOG and
    rudder are throttled.
    """
    disengaged = capture_events(hass, DISENGAGED)
    boat.pilot.state = "auto"
    boat.pilot.locked = 1.0
    boat.pilot.publish_all()
    entry = await setup_sk(hass, boat)
    await asyncio.sleep(1.05)
    boat.pilot.heading += 0.1
    boat.pilot.publish_heading()              # normal traffic -> a dispatch happens now
    await settle(hass, 0.05)
    boat.pilot.p70_set_mode("standby")        # 50 ms later the crew hits STANDBY
    # Until it has ARRIVED: the mirror, not the entities (the event is fired
    # with the mirror). How soon the entities follow is what this test is about.
    await wait_for(lambda: entry.runtime_data.pilot_state == "standby", what="Standby mirrored")
    await settle(hass, 0.3)
    assert entry.runtime_data.pilot_state == "standby"
    assert len(disengaged) == 1
    assert st(hass, SWITCH) == "off"
    assert st(hass, PILOT_STATE) == "standby"


async def test_latency_with_real_signalk_cadence(hass: HomeAssistant, boat) -> None:
    """Real cadence: 1 Hz broadcast, the server buffering `period: 1000` rows for 1 s.

    A mode change and a new locked heading are subscribed unbuffered and are
    dispatched at once: they show within a fraction of a second.
    """
    boat.sk.period_scale = 1.0
    boat.pilot.state = "auto"
    boat.pilot.locked = 1.0
    boat.pilot.start_broadcast(1.0)
    await setup_sk(hass, boat)
    await wait_for(lambda: st(hass, SWITCH) == "on", timeout=6, what="switch on")
    await asyncio.sleep(1.3)
    t0 = time.monotonic()
    boat.pilot.p70_set_mode("standby")
    await wait_for(lambda: st(hass, SWITCH) == "off", timeout=6, what="switch off")
    lag_state = time.monotonic() - t0
    boat.pilot.p70_set_mode("auto")
    await wait_for(lambda: st(hass, SWITCH) == "on", timeout=6, what="switch on again")
    await asyncio.sleep(1.3)
    t0 = time.monotonic()
    before = round(boat.pilot.locked_deg)
    boat.pilot.cmd_key("+10")
    target = (before + 10) % 360
    await wait_for(lambda: st(hass, LOCKED) not in ("unknown", "unavailable")
                   and round(float(st(hass, LOCKED))) == target, timeout=8, what="locked +10")
    lag_target = time.monotonic() - t0
    print(f"\nLATENCY p70 standby -> switch off: {lag_state:.2f}s ; "
          f"+10 key -> locked heading readout: {lag_target:.2f}s")
    assert lag_state < 0.5, f"mode change took {lag_state:.2f} s to show"
    assert lag_target < 0.5, f"new locked heading took {lag_target:.2f} s to show"
    # the buffered paths arrive too, a period later
    boat.pilot.heading = math.radians(77.0)
    await wait_for(lambda: st(hass, BOAT_HEADING) == "77", timeout=4.5, what="heading 077")


# --------------------------------------------------------------------------- whose value is it


async def test_plugin_echo_does_not_flip_the_mirror(hass: HomeAssistant, boat) -> None:
    """signalk-autopilot re-emits the pilot state under its own source, up to 500 ms late.

    Applied in arrival order the mirror reads new / old / new on a mode
    change, and fires a false engaged or disengaged event on 25-100 % of them.
    Once the pilot's own NMEA 2000 data has been seen, the echo is ignored.
    """
    engaged = capture_events(hass, ENGAGED)
    disengaged = capture_events(hass, DISENGAGED)
    boat.plugin.echo_delay = 0.3              # the old state's echo lands after the new state
    boat.pilot.state = "auto"
    boat.pilot.locked = boat.pilot.quantize(math.radians(235.0))
    live(boat, 0.25)
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    switch = track_switch(hass)
    for mode in ("standby", "auto", "standby", "auto", "wind", "standby"):
        boat.pilot.p70_set_mode(mode)
        # (first the new mode has to arrive; from then on it must not flip back)
        await wait_for(lambda: engine.pilot_state == mode, what=f"mirror reads {mode}")
        for _ in range(16):
            await asyncio.sleep(0.05)
            assert engine.pilot_state == mode, f"mirror read {engine.pilot_state!r} in {mode}"
    await hass.async_block_till_done()
    assert boat.plugin.echoes >= 15, "the scenario needs the echo to be flowing"
    echoed = [m for c in boat.sk.ws_clients for m in c.sent
              if "updates" in m and m["updates"][0]["$source"] == ECHO_REF]
    assert len(echoed) >= 15 and all("source" not in m["updates"][0] for m in echoed)
    assert switch == ["off", "on", "off", "on", "off"]
    assert [e.data["source"] for e in engaged] == ["pilot state -> auto"] * 2
    assert [e.data["reason"] for e in disengaged] == ["pilot state -> standby"] * 3


@pytest.mark.parametrize("echo_first", [True, False])
async def test_replayed_echo_and_bus_value_in_either_order(hass: HomeAssistant, bare_server,
                                                          echo_first: bool) -> None:
    """On subscribe both sources of the state are replayed; the pilot's own one counts."""
    sk = bare_server.sk
    if echo_first:
        sk.set_value(PATH_STATE, "auto", ref=ECHO_REF, n2k=False)
        sk.set_value(PATH_STATE, "auto", pgn=65379)
    else:
        sk.set_value(PATH_STATE, "auto", pgn=65379)
        sk.set_value(PATH_STATE, "auto", ref=ECHO_REF, n2k=False)
    engaged = capture_events(hass, ENGAGED)
    disengaged = capture_events(hass, DISENGAGED)
    entry = await setup_sk(hass, bare_server)
    engine = entry.runtime_data
    assert list(sk.sources[PATH_STATE]) == ([ECHO_REF, EV1_REF] if echo_first
                                            else [EV1_REF, ECHO_REF])
    assert engine.pilot_state == "auto"
    assert st(hass, SWITCH) == "on"
    # from here on the echo has no say, whatever it claims
    sk.set_value(PATH_STATE, "standby", ref=ECHO_REF, n2k=False)
    await settle(hass, 0.2)
    assert engine.pilot_state == "auto"
    assert st(hass, SWITCH) == "on"
    assert engaged == [] and disengaged == []


async def test_replayed_echo_that_disagrees_loses_to_the_bus_value(hass: HomeAssistant,
                                                                 bare_server) -> None:
    """Connected within the echo's lag of a mode change: the echo still says the old mode."""
    sk = bare_server.sk
    sk.set_value(PATH_STATE, "standby", ref=ECHO_REF, n2k=False)
    sk.set_value(PATH_STATE, "auto", pgn=65379)
    sk.set_value(PATH_TARGET, math.radians(235.0), pgn=65360)
    entry = await setup_sk(hass, bare_server)
    assert list(sk.sources[PATH_STATE]) == [ECHO_REF, EV1_REF]
    assert entry.runtime_data.pilot_state == "auto"
    assert st(hass, SWITCH) == "on"
    assert st(hass, LOCKED) == "235"


async def test_stale_bus_value_beats_a_fresh_echo(hass: HomeAssistant, bare_server) -> None:
    """The pilot's own last word is old; only the plugin still talks. Not live."""
    sk = bare_server.sk
    sk.set_value(PATH_STATE, "auto", ref=ECHO_REF, n2k=False)
    sk.set_value(PATH_STATE, "auto", pgn=65379, timestamp=iso_ago(120.0))
    entry = await setup_sk(hass, bare_server)
    assert entry.runtime_data.pilot_state is None
    assert st(hass, SWITCH) == "unavailable"
    sk.set_value(PATH_STATE, "auto", ref=ECHO_REF, n2k=False)
    await settle(hass, 0.1)
    assert st(hass, SWITCH) == "unavailable"


async def test_setup_without_nmea2000_sources_is_mirrored(hass: HomeAssistant, bare_server) -> None:
    """No NMEA 2000 source for the pilot (another provider): any source is accepted."""
    sk = bare_server.sk
    engaged = capture_events(hass, ENGAGED)
    sk.set_value(PATH_STATE, "standby", ref="pypilot", n2k=False)
    entry = await setup_sk(hass, bare_server)
    engine = entry.runtime_data
    assert st(hass, SWITCH) == "off"
    sk.set_value(PATH_TARGET, math.radians(88.0), ref="pypilot", n2k=False)
    sk.set_value(PATH_STATE, "auto", ref="pypilot", n2k=False)
    await wait_for(
        lambda: (engine.pilot_state, engine.target) == ("auto", 88) and len(engaged) >= 1,
        what="auto on 088 mirrored, and its event",
    )
    await settle(hass, 0.1)
    assert (engine.pilot_state, engine.target) == ("auto", 88)
    assert [e.data["heading"] for e in engaged] == [88]
    # the day a NMEA 2000 source shows up, it takes over for good
    sk.set_value(PATH_STATE, "standby", pgn=65379)
    await wait_for(lambda: engine.pilot_state == "standby", what="mirror reads standby")
    await settle(hass, 0.1)
    assert engine.pilot_state == "standby"
    sk.set_value(PATH_STATE, "auto", ref="pypilot", n2k=False)
    sk.set_value(PATH_TARGET, math.radians(99.0), ref="pypilot", n2k=False)
    await settle(hass, 0.1)
    assert engine.pilot_state == "standby"
    sk.set_value(PATH_STATE, "auto", pgn=65379)
    sk.set_value(PATH_TARGET, math.radians(120.0), pgn=65360)
    sk.set_value(PATH_TARGET, math.radians(99.0), ref="pypilot", n2k=False)
    await wait_for(lambda: (engine.pilot_state, engine.target) == ("auto", 120),
                   what="auto on 120 mirrored")
    await settle(hass, 0.1)
    assert (engine.pilot_state, engine.target) == ("auto", 120)


async def test_pilot_mode_pgn_wins_over_the_keystroke_pgn(hass: HomeAssistant, bare_server) -> None:
    """On this boat the state comes from PGN 65379 and PGN 126720, same $source.

    Once 65379 has been seen, state updates from other PGNs are ignored.
    """
    sk = bare_server.sk
    disengaged = capture_events(hass, DISENGAGED)
    sk.set_value(PATH_STATE, "auto", pgn=126720)
    entry = await setup_sk(hass, bare_server)
    engine = entry.runtime_data
    assert engine.pilot_state == "auto", "before 65379 is seen, any PGN is taken"
    sk.set_value(PATH_STATE, "wind", pgn=126720)
    await wait_for(lambda: engine.pilot_state == "wind", what="mirror reads wind")
    await settle(hass, 0.05)
    assert engine.pilot_state == "wind"
    sk.set_value(PATH_STATE, "auto", pgn=65379)
    await wait_for(lambda: engine.pilot_state == "auto", what="mirror reads auto")
    await settle(hass, 0.05)
    assert engine.pilot_state == "auto"
    sk.set_value(PATH_STATE, "standby", pgn=126720)
    await settle(hass, 0.05)
    assert engine.pilot_state == "auto"
    assert disengaged == []
    sk.set_value(PATH_STATE, "standby", pgn=65379)
    await wait_for(lambda: engine.pilot_state == "standby" and len(disengaged) >= 1,
                   what="Standby mirrored, and its event")
    await settle(hass, 0.05)
    assert engine.pilot_state == "standby"
    assert len(disengaged) == 1


async def test_second_compass_does_not_alternate_with_the_pilots_heading(
    hass: HomeAssistant, boat, short_stale
) -> None:
    """Two heading sources: the one the pilot steers by is shown while it is fresh."""
    in_auto(boat, 100.0)
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    assert engine.heading == 100
    for _ in range(6):
        boat.sk.set_value(PATH_HEADING, math.radians(140.0), ref=OTHER_COMPASS, src="35",
                          pgn=127250)
        await asyncio.sleep(0.02)
        assert engine.heading == 100
        boat.pilot.publish_heading()
        boat.pilot.publish_state()
        await asyncio.sleep(0.1)
        assert engine.heading == 100
    # the pilot's heading sensor stops talking (its state keeps coming):
    # after the staleness window the other compass is better than nothing
    deadline = time.monotonic() + 4.0
    while engine.heading != 140:
        assert time.monotonic() < deadline, f"heading stuck on {engine.heading}"
        boat.pilot.publish_state()
        boat.sk.set_value(PATH_HEADING, math.radians(140.0), ref=OTHER_COMPASS, src="35",
                          pgn=127250)
        await asyncio.sleep(0.1)
        assert engine.heading in (100, None, 140)
    # ... and the pilot's own takes over again when it returns, even though
    # the other compass's timestamps are a little ahead of it in every batch
    for _ in range(4):
        boat.sk.set_value(PATH_HEADING, math.radians(140.0), ref=OTHER_COMPASS, src="35",
                          pgn=127250)
        boat.sk.set_value(PATH_HEADING, boat.pilot.quantize(boat.pilot.heading), pgn=65359,
                          timestamp=iso_ago(0.05))
        boat.pilot.publish_state()
        await asyncio.sleep(0.1)
    assert engine.heading == 100


async def test_null_and_non_string_states_are_ignored(hass: HomeAssistant, boat,
                                                      short_stale) -> None:
    """A null / numeric / empty state fires nothing and does not count as news."""
    engaged = capture_events(hass, ENGAGED)
    disengaged = capture_events(hass, DISENGAGED)
    in_auto(boat, 100.0)
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    for junk in (None, 3, "", ["auto"], {"value": "standby"}, False):
        boat.sk.set_value(PATH_STATE, junk, pgn=65379)
        await settle(hass, 0.05)
        assert engine.pilot_state == "auto"
        assert st(hass, SWITCH) == "on"
    # junk alone does not keep the pilot "live"
    deadline = time.monotonic() + 4.0
    while st(hass, SWITCH) != "unavailable":
        assert time.monotonic() < deadline, "junk states kept the mirror alive"
        boat.sk.set_value(PATH_STATE, None, pgn=65379)
        await settle(hass, 0.2)
    assert engaged == [] and disengaged == []


async def test_unrecognised_pilot_state_is_neither_on_nor_off(hass: HomeAssistant, boat) -> None:
    """A mode string this integration does not know (a newer plugin, another pilot)."""
    engaged = capture_events(hass, ENGAGED)
    disengaged = capture_events(hass, DISENGAGED)
    in_auto(boat, 100.0)
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    boat.sk.set_value(PATH_STATE, "heading-hold", pgn=65379)
    await wait_for(lambda: engine.pilot_state == "heading-hold" and len(disengaged) >= 1,
                   what="the unknown mode mirrored, and the disengaged event")
    await settle(hass, 0.1)
    assert engine.pilot_state == "heading-hold", "the raw string is kept"
    assert engine.engaged is False
    assert st(hass, SWITCH) == "unknown"
    assert st(hass, PILOT_STATE) == "unknown"
    assert hass.states.get(SWITCH).attributes["pilot_state"] == "heading-hold"
    for button in BUTTONS:
        assert st(hass, button) == "unavailable"
    assert st(hass, NUMBER) == "unavailable"
    assert len(disengaged) == 1 and engaged == []


# --------------------------------------------------------------------------- the locked heading


async def test_locked_heading_is_cleared_in_standby(hass: HomeAssistant, boat,
                                                    fast_reconnect) -> None:
    """In Standby the pilot sends no locked heading and Signal K serves the old one forever.

    It must not be shown in Standby, and it must not be mistaken for the lock
    of the next engagement.
    """
    engaged = capture_events(hass, ENGAGED)
    in_auto(boat, 235.0)
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    assert engine.target == 235 and st(hass, LOCKED) == "235"
    boat.pilot.p70_set_mode("standby")
    await wait_for(lambda: engine.pilot_state == "standby", what="mirror reads standby")
    await settle(hass, 0.1)
    assert engine.target is None
    assert st(hass, LOCKED) == "unknown" and st(hass, NUMBER) == "unavailable"
    assert PATH_TARGET in boat.sk.values, "Signal K still serves the old lock"

    # a reconnect replays that old lock; still nothing to show
    await boat.sk.drop_ws()
    await wait_for(lambda: not engine.connected, what="disconnect")
    await wait_for(lambda: engine.connected, what="reconnect")
    # (`connected` flips before the replay arrives)
    await wait_for(lambda: engine.pilot_state == "standby",
                   what="pilot state replayed on the new connection")
    await settle(hass, 0.2)
    assert engine.pilot_state == "standby" and engine.target is None

    # engage again: the mode arrives, the new lock has not been reported yet
    boat.pilot.state = "auto"
    boat.pilot.publish_state()
    await wait_for(lambda: st(hass, SWITCH) == "on", what="switch on")
    await settle(hass, 0.1)
    assert st(hass, SWITCH) == "on"
    assert engine.target is None, "the previous leg's lock was shown as the new one"
    assert st(hass, LOCKED) == "unknown"
    assert engaged == []
    boat.pilot.locked = boat.pilot.quantize(math.radians(80.0))
    boat.pilot.publish_target()
    await wait_for(lambda: engine.target == 80 and len(engaged) >= 1,
                   what="the new lock mirrored, and the engaged event")
    await settle(hass, 0.1)
    assert engine.target == 80 and st(hass, LOCKED) == "80" and st(hass, NUMBER) == "80"
    assert [e.data["heading"] for e in engaged] == [80]


# --------------------------------------------------------------------------- the server clock


def accepted_streams(boat) -> int:
    """How many stream connections the server has accepted so far."""
    return len([c for c in boat.sk.ws_connect_log if c["accepted"]])


@pytest.mark.parametrize("skew", [9.5, 30.0, -3000.0])
async def test_server_clock_misread_at_connect_is_read_again(hass: HomeAssistant, boat, skew,
                                                            caplog) -> None:
    """The server clock is read once per connection, from the hello.

    ``skew``: how far that reading is ahead of the clock the data is stamped
    with (the server clock was stepped right after the hello; or, on a
    connection that stays up for days, the two clocks drifted apart).

      9.5 s  every update looks 9.5 s old: live for half a second each, so the
             pilot's 1 Hz data makes the whole remote flap, for good
      30 s   every update looks stale: the remote is blind
      -3000  the clock jumped forward (a GPS fix on a Cerbo without a battery
             clock): everything is stamped in the "future"

    Updates whose source is sending right now say how wrong the reading is:
    after a run of them the stream is reopened once, to read the clock again.
    """
    caplog.set_level(logging.INFO)
    engaged = capture_events(hass, ENGAGED)
    disengaged = capture_events(hass, DISENGAGED)
    boat.sk.hello_skew = [skew]
    in_auto(boat, 235.0)
    live(boat, 0.1)
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    await wait_for(lambda: accepted_streams(boat) == 2, timeout=5.0,
                   what="a second connection, to read the clock again")
    await wait_for(lambda: engine.connected and engine.pilot_live, timeout=3.0,
                   what="pilot data live on the new connection")
    await hass.async_block_till_done()
    # judged on a clock that is right, the data has the whole 10 s in hand
    seen = track_switch(hass)
    for _ in range(15):
        await asyncio.sleep(0.1)
        assert engine.pilot_live
        margin = engine._paths[PATH_STATE].live_until - time.monotonic()
        assert margin > 9.0, f"live by a margin of {margin:.2f} s only"
    await hass.async_block_till_done()
    assert st(hass, SWITCH) == "on" and st(hass, LOCKED) == "235"
    assert seen == [], f"the switch flapped: {seen}"
    assert accepted_streams(boat) == 2, "one resync is enough"
    # our own doing, not an outage, and no pilot transition either
    assert integration_log(caplog, logging.WARNING) == []
    assert engaged == [] and disengaged == []
    notes = [m for m in integration_log(caplog, logging.INFO)
             if "reconnecting to read the clock again" in m]
    assert len(notes) == 1, notes
    assert ("ahead of" if skew < 0 else "behind") in notes[0]


async def test_clock_resync_waits_for_a_running_command(hass: HomeAssistant, boat,
                                                       monkeypatch) -> None:
    """Reopening the stream under a keypress would leave its outcome unknown."""
    from custom_components.datahub_autopilot import signalk

    # due about 1.5 s after the connection: in the middle of the sequence below
    monkeypatch.setattr(signalk, "RESYNC_AFTER_UPDATES", 60)
    boat.sk.hello_skew = [9.5]
    in_auto(boat, 100.0)
    live(boat, 0.1)
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    task = hass.async_create_task(
        hass.services.async_call("datahub_autopilot", "adjust_heading", {"degrees": 90},
                                 blocking=True)
    )
    await wait_for(lambda: engine._resync_requested, timeout=4.0, what="resync due")
    assert not task.done() and 1 <= len(boat.pilot.keys()) < 9
    await asyncio.wait_for(task, 5.0)         # raises if a keypress lost its socket
    assert boat.pilot.keys() == ["+10"] * 9
    assert len([m for m in boat.sk.ws_message_log if "put" in m]) == 9
    # ... and it is done as soon as the command has finished
    await wait_for(lambda: accepted_streams(boat) == 2, timeout=3.0, what="resync afterwards")
    await wait_for(lambda: engine.connected and engine.pilot_live, timeout=3.0, what="live again")
    await settle(hass, 0.2)
    assert round(boat.pilot.locked_deg) == 190 and st(hass, LOCKED) == "190"


async def test_clock_resync_backs_off_while_it_does_not_help(hass: HomeAssistant,
                                                           bare_server) -> None:
    """Data that really is stamped late must not cost a reconnect every five minutes."""
    from custom_components.datahub_autopilot import signalk

    entry = await setup_sk(hass, bare_server)   # no data: nothing else feeds the counter
    engine = entry.runtime_data
    run = signalk.RESYNC_AFTER_UPDATES

    def skewed(now: float, count: int = run, age: float = 9.5) -> bool:
        """A new connection, then ``count`` fresh updates that all look ``age`` s old."""
        engine._skew_run = 0
        engine._resync_requested = False
        for _ in range(count):
            engine._note_clock(age, now)
        return engine._resync_requested

    try:
        t = 50_000.0
        assert not skewed(t, run - 1), "one update short of a run"
        assert skewed(t), "the first resync is not delayed"
        # it did not help: 10 min to the next one, then 20, 40, and 60 from there on
        waits = [600.0, 1200.0, 2400.0, 3600.0, 3600.0]
        for wait in waits:
            assert not skewed(t + wait - 1.0), f"resync before {wait:.0f} s had passed"
            t += wait
            assert skewed(t), f"no resync after {wait:.0f} s"
        # an update that agrees with the clock: the reading is good again
        engine._note_clock(0.4, t + 1.0)
        assert engine._skew_run == 0
        assert not skewed(t + 299.0)
        assert skewed(t + 300.0)
        # ahead of the clock counts like behind it; within the band nothing counts
        t += 10_000.0
        engine._note_clock(0.0, t)
        assert skewed(t + 300.0, age=-6.0)
        engine._note_clock(0.0, t + 301.0)
        for age in (-5.0, 0.0, 3.0):
            assert not skewed(t + 5000.0, age=age), age
        # a single good update in between starts the count again
        engine._skew_run = 0
        engine._resync_requested = False
        for _ in range(run - 1):
            engine._note_clock(9.5, t + 9000.0)
        engine._note_clock(1.0, t + 9000.0)
        for _ in range(run - 1):
            engine._note_clock(9.5, t + 9000.0)
        assert engine._resync_requested is False
    finally:
        engine._skew_run = 0
        engine._resync_requested = False


async def test_replayed_and_backlogged_values_do_not_move_the_clock(hass: HomeAssistant,
                                                                 bare_server) -> None:
    """Only updates from a source that is sending NOW say anything about the clock,
    and none of them is ever shown on the strength of its timestamp advancing."""
    entry = await setup_sk(hass, bare_server)
    engine = entry.runtime_data
    seen = track_switch(hass)
    # first words of thirty sources, each 8 s old: replays from the cache, for all we know
    for i in range(30):
        await send_raw(bare_server, bus(PATH_SOG, 2.0, ago=8.0, pgn=129026,
                                        ref=f"N2K.{i:016x}"))
    await settle(hass, 0.3)
    assert engine._resync_requested is False and accepted_streams(bare_server) == 1
    # a source working off a backlog: its timestamps advance, and every one is old
    for i in range(40):
        await send_raw(bare_server, bus(PATH_STATE, "auto", ago=60.0 - i))
        await asyncio.sleep(0.01)
        assert engine.pilot_state is None, "an old update was shown because it advanced"
    await settle(hass, 0.3)
    assert st(hass, SWITCH) == "unavailable" and seen == []


async def test_cached_value_stamped_ahead_of_the_server_clock_is_not_shown(
    hass: HomeAssistant, boat
) -> None:
    """The pilot last spoke before the server's clock was set back (here by 50 min).

    Its cached state is then stamped in the server's future. How old it really
    is cannot be told: it must not be shown as live, let alone for 10 s on
    every reconnect. Data that keeps coming is shown.
    """
    engaged = capture_events(hass, ENGAGED)
    ahead = boat.sk.now_iso(3000.0)
    boat.sk.set_value(PATH_STATE, "auto", pgn=65379, timestamp=ahead)
    boat.sk.set_value(PATH_TARGET, 4.1015, pgn=65360, timestamp=ahead)
    boat.sk.set_value(PATH_HEADING, 4.1015, pgn=65359, timestamp=ahead)
    boat.pilot.powered = False                # switched off since
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    await settle(hass, 0.3)
    assert engine.state_snapshot()["server_clock_known"] is True
    assert st(hass, LINK) == "on"
    assert st(hass, SWITCH) == "unavailable", "a state from the server's future was shown"
    assert st(hass, PILOT_STATE) == "unavailable" and st(hass, LOCKED) == "unavailable"
    assert engine.pilot_state is None and engine.heading is None
    for button in BUTTONS:
        assert st(hass, button) == "unavailable"
    # the pilot comes back, stamped by the clock as it is now: shown at once
    boat.pilot.powered = True
    boat.pilot.state = "standby"
    boat.pilot.publish_all()
    # (until it has arrived: the mirror, not the entities, which must follow at once)
    await wait_for(lambda: engine.pilot_state == "standby", what="mirror reads standby")
    await settle(hass, 0.2)
    assert st(hass, SWITCH) == "off" and st(hass, PILOT_STATE) == "standby"
    assert engaged == []
