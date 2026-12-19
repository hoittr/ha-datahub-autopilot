"""One reading per state: what an entity publishes belongs to a single instant.

The Signal K engine judges every mirrored value by its age, so each answer it
gives depends on the clock. An entity's state is put together from several of
those answers (is the pilot live, in which mode, engaged or not). When the
freshness deadline fell between two of them, one state write came out as a
state the pilot was never in: the Steering switch "off", or "unknown", while
the pilot steered in Auto throughout.

Most tests here run one synchronous stretch on a hand-stepped engine clock
(``engine_clock``): the only way to put the deadline between two particular
readings. The others run in real time with the watchdog held (``held_watchdog``),
which stretches the second between two of its ticks to as long as a test needs.

The last part is about the other side of publishing a reading. Home Assistant
delivers an action by it (an entity that reads "unavailable" is skipped
without a word), so no entity's reading may be behind the engine at a moment
when an automation can run: inside the first state change of a push, or
inside one of the integration's own events.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import time

import pytest
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_platform, entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.setup import async_setup_component
from ha_plugin import MockConfigEntry

from fake_signalk import PATH_STATE, PATH_TARGET
from helpers import (
    BOAT_HEADING, DOMAIN, LINK, LOCKED, NUMBER, PILOT_STATE, PORT_1, PORT_10, README_ENTITY_IDS,
    RUDDER, SOG, STANDBY, STBD_1, STBD_10, SWITCH, all_states, in_auto, live, rest_puts,
    setup_sk, settle, sk_entry, st, wait_for, ws_puts,
)

BUTTONS = [PORT_10, PORT_1, STBD_1, STBD_10]
# Shown from the pilot's own state: unavailable when that state is not live.
PILOT_ENTITIES = [SWITCH, LOCKED, PILOT_STATE, NUMBER, *BUTTONS]
# Shown from the boat's data: available while the link is up, unknown when stale.
BOAT_ENTITIES = [BOAT_HEADING, SOG, RUDDER]
STREAMED = "sensor.autopilot_remote_streamed_heading"
PATH_ADJUST = "steering.autopilot.actions.adjustHeading"
STATE_UNKNOWN = "pilot state unknown (no live data from the pilot)"


# --------------------------------------------------------------------------- tools


class EngineClock:
    """Stands in for the ``time`` module inside signalk.py.

    ``before``: every mirrored path is still live. ``after``: every one of
    them has run out.
    """

    def __init__(self, before: float, after: float) -> None:
        self.before = before
        self.after = after
        self.now = before
        self._left: int | None = None

    def step_after(self, readings: int) -> None:
        """Answer ``before`` to the next ``readings`` readings, ``after`` from then on."""
        self.now = self.before
        self._left = readings

    def monotonic(self) -> float:
        if self._left is not None:
            if self._left == 0:
                self.now = self.after
                self._left = None
            else:
                self._left -= 1
        return self.now


@contextlib.contextmanager
def engine_clock(monkeypatch: pytest.MonkeyPatch, engine):
    """Run a stretch of the test on a clock that is stepped by hand.

    Only signalk.py's own name for the time module is replaced, nothing
    global, and the stretch must not await: the engine's stream and watchdog
    tasks never run on this clock.
    """
    from custom_components.datahub_autopilot import signalk

    deadlines = [mirror.live_until for mirror in engine._paths.values()]
    assert min(deadlines) > time.monotonic() + 1.0, "every path live, with time to spare"
    clock = EngineClock(min(deadlines) - 0.001, max(deadlines) + 0.001)
    last_dispatch = engine._last_dispatch
    with monkeypatch.context() as patch:
        patch.setattr(signalk, "time", clock)
        yield clock
    # (the stepped clock ran ahead of the real one: what the engine noted of
    # it would hold back its throttled pushes for the rest of the test)
    engine._last_dispatch = last_dispatch


@contextlib.contextmanager
def held_watchdog(monkeypatch: pytest.MonkeyPatch, engine):
    """Hold the engine's watchdog: its ticks do nothing inside the block.

    The watchdog notices stale data once a second. What happens between a
    value running out and the next tick is what these tests are about, and
    this makes that second last.
    """
    with monkeypatch.context() as patch:
        patch.setattr(engine, "_watchdog_tick", lambda: None)
        yield


def entity_of(hass: HomeAssistant, entity_id: str):
    """The integration's own entity object behind an entity id."""
    for platform in entity_platform.async_get_platforms(hass, DOMAIN):
        if entity_id in platform.entities:
            return platform.entities[entity_id]
    raise AssertionError(f"{entity_id} is not an entity of {DOMAIN}")


def track(hass: HomeAssistant) -> list[tuple[str, str]]:
    """Every CHANGE of state of the remote's entities from now on, in order."""
    seen: list[tuple[str, str]] = []

    @callback                # run inside the fire: in order, with no thread hop
    def on_change(event) -> None:
        old, new = event.data["old_state"], event.data["new_state"]
        if "autopilot" in event.data["entity_id"] and new is not None:
            if old is None or old.state != new.state:
                seen.append((event.data["entity_id"], new.state))

    hass.bus.async_listen("state_changed", on_change)
    return seen


def count_pushes(hass: HomeAssistant, entry) -> list[float]:
    """One entry per push of the engine to its entities, from now on."""
    pushes: list[float] = []

    @callback
    def pushed() -> None:
        pushes.append(time.monotonic())

    entry.async_on_unload(async_dispatcher_connect(hass, entry.runtime_data.signal_update, pushed))
    return pushes


def shown(hass: HomeAssistant, entity_id: str) -> tuple[str, dict]:
    state = hass.states.get(entity_id)
    return state.state, dict(state.attributes)


async def steering_in_auto(hass: HomeAssistant, boat, *, broadcast: bool = False):
    """The pilot in Auto on 100 degrees, all five paths mirrored and shown."""
    boat.pilot.rudder = 0.05
    in_auto(boat, 100.0)
    if broadcast:
        live(boat)
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    await wait_for(lambda: all(mirror.was_live for mirror in engine._paths.values()),
                   what="all five paths live")
    await hass.async_block_till_done()
    assert {e: st(hass, e) for e in (SWITCH, PILOT_STATE, LOCKED, NUMBER, BOAT_HEADING)} == {
        SWITCH: "on", PILOT_STATE: "auto", LOCKED: "100", NUMBER: "100", BOAT_HEADING: "100"}
    assert all(st(hass, button) != "unavailable" for button in BUTTONS)
    return entry


async def pilot_falls_silent(hass: HomeAssistant, boat, engine) -> None:
    """The pilot stops talking and its data runs out. (Hold the watchdog first.)"""
    await boat.pilot.stop_broadcast()
    await wait_for(lambda: not engine.pilot_live, timeout=5,
                   what="the pilot's last report to be older than the freshness window")
    await hass.async_block_till_done()


# --------------------------------------------------------------------------- the torn write


def by_push(entity) -> None:
    """What the engine's push does to one entity: it takes its reading, then
    it is written."""
    entity._refresh()
    entity._handle_update()


def by_home_assistant(entity) -> None:
    """A write Home Assistant makes on its own (as after a rename)."""
    entity.async_write_ha_state()


# (entity, readings answered before the clock passes the deadline). Every one
# of these was a torn state before the entities published a reading:
TORN_WRITES = [
    # available, then pilot state gone: "unknown"
    pytest.param(SWITCH, 1, id="switch-after-the-availability-reading"),
    # available, a known mode, then not engaged: "off" for a pilot in Auto
    pytest.param(SWITCH, 2, id="switch-between-the-two-mode-readings"),
    # "on", with the attributes of a pilot that is gone
    pytest.param(SWITCH, 3, id="switch-before-the-attributes"),
    pytest.param(LOCKED, 1, id="locked-heading-after-the-availability-reading"),
    pytest.param(LOCKED, 2, id="locked-heading-after-engaged"),
    pytest.param(LOCKED, 3, id="locked-heading-before-the-target"),
    pytest.param(LOCKED, 4, id="locked-heading-before-the-attributes"),
    pytest.param(PILOT_STATE, 1, id="pilot-state-after-the-availability-reading"),
    pytest.param(PILOT_STATE, 2, id="pilot-state-between-its-two-readings"),
    pytest.param(NUMBER, 1, id="target-heading-after-the-availability-reading"),
    pytest.param(NUMBER, 2, id="target-heading-before-the-target"),
]


@pytest.mark.parametrize("write", [by_push, by_home_assistant])
@pytest.mark.parametrize(("entity_id", "readings"), TORN_WRITES)
async def test_a_write_that_the_deadline_falls_into_publishes_one_reading(
    hass: HomeAssistant, boat, monkeypatch, entity_id, readings, write
) -> None:
    """The freshness deadline passes in the middle of ONE state write.

    The pilot is in Auto the whole time. Whatever is published must be true
    of one moment: here the moment the write began, when everything was
    live, so exactly what was shown before. The data has run out by the time
    the watchdog looks, and its tick takes the entity from that straight to
    "unavailable". Never "off", never "unknown", and no attributes of a pilot
    that is gone under a state that says it is there.

    (An automation waiting for the switch to go from "on" to "unavailable",
    like the remote-blind alert in examples/automations.yaml, never matches
    on -> off -> unavailable; one waiting for "off" fires for a pilot that
    did not go to Standby.)
    """
    entry = await steering_in_auto(hass, boat)
    engine = entry.runtime_data
    entity = entity_of(hass, entity_id)
    before = shown(hass, entity_id)
    changes = track(hass)
    with engine_clock(monkeypatch, engine) as clock:
        clock.step_after(readings)
        write(entity)
        written = shown(hass, entity_id)
        clock.now = clock.after          # for good now, as the watchdog finds it
        engine._watchdog_tick()
    assert written[0] == before[0], (
        f"{entity_id} said {written[0]!r} for a pilot that was in Auto throughout "
        f"(the deadline passed after reading {readings} of the write)"
    )
    assert written[1] == before[1], f"{entity_id}: attributes of two different moments"
    assert [state for changed, state in changes if changed == entity_id] == ["unavailable"]


@pytest.mark.parametrize("readings", [1, 2, 4, 7, 11])
async def test_the_entities_of_one_push_agree(hass: HomeAssistant, boat, monkeypatch,
                                             readings) -> None:
    """The deadline passes in the middle of ONE push, between two entities.

    The entities are written one after the other. They must all show the
    same moment: all of them what they showed before, or all of them the
    pilot gone, and not the switch "on" beside a locked heading that is
    unavailable. The watchdog then takes all of them along in one push.

    (A push reads the clock once, for all of them, so here every case comes
    out as "what they showed before". The cases tell apart the ways of
    getting it wrong: an entity that looks at the clock for itself is caught
    by the early ones, entities that do not share the push's instant by the
    late ones.)
    """
    entry = await steering_in_auto(hass, boat)
    engine = entry.runtime_data
    live_states = all_states(hass)
    gone_states = {
        **live_states,
        **dict.fromkeys(PILOT_ENTITIES, "unavailable"),
        **dict.fromkeys(BOAT_ENTITIES, "unknown"),
    }
    changes = track(hass)
    with engine_clock(monkeypatch, engine) as clock:
        clock.step_after(readings)
        engine.async_dispatch()
        told = all_states(hass)
        clock.now = clock.after
        engine._watchdog_tick()
    assert told in (live_states, gone_states), {
        e: told[e] for e in told if told[e] != live_states[e]}
    assert all_states(hass) == gone_states
    # the link is up and the Standby button is there whatever the pilot says
    assert gone_states[LINK] == "on" and gone_states[STANDBY] != "unavailable"
    # every entity changed once, and none of them by way of another state
    assert sorted(changed for changed, _ in changes) == sorted(PILOT_ENTITIES + BOAT_ENTITIES)


async def test_the_watchdogs_push_shows_what_the_watchdog_found(hass: HomeAssistant, boat,
                                                               monkeypatch) -> None:
    """A tick that finds everything live, a hair before the deadline, and has
    a throttled update to flush: the entities it pushes to must find the same,
    although the deadline has passed by the time they are written."""
    entry = await steering_in_auto(hass, boat)
    engine = entry.runtime_data
    live_states = all_states(hass)
    changes = track(hass)
    with engine_clock(monkeypatch, engine) as clock:
        engine._dispatch_pending = True
        clock.step_after(1)              # the tick's own look at the clock
        engine._watchdog_tick()
        assert engine._dispatch_pending is False, "the tick did not push"
        told = all_states(hass)
        engine._watchdog_tick()          # the next one finds them stale
    assert told == live_states and all_states(hass) != live_states
    assert sorted(changed for changed, _ in changes) == sorted(PILOT_ENTITIES + BOAT_ENTITIES)


async def test_only_the_entities_reading_is_held_still_during_a_push(hass: HomeAssistant, boat,
                                                                    monkeypatch) -> None:
    """Whatever else runs inside a push goes by the clock.

    A state change written during a push can start an automation, and with
    it a command, before the push returns. A command must judge the pilot's
    data by the real time, so the push's instant is for the entities' reading
    and for nothing else.
    """
    entry = await steering_in_auto(hass, boat)
    engine = entry.runtime_data
    seen: list[tuple[bool, str | None]] = []

    @callback
    def not_an_entity() -> None:
        seen.append((engine.pilot_live, engine.pilot_state))

    entry.async_on_unload(async_dispatcher_connect(hass, engine.signal_update, not_an_entity))
    with engine_clock(monkeypatch, engine) as clock:
        clock.step_after(1)              # the push's instant; the clock moves on
        engine.async_dispatch()
        assert engine._instant is None
    assert st(hass, SWITCH) == "on" and st(hass, LOCKED) == "100"
    assert seen == [(False, None)]


async def test_a_state_change_written_by_a_push_is_heard_on_the_clock(hass: HomeAssistant, boat,
                                                                     monkeypatch) -> None:
    """What an automation's trigger sees: a listener that runs inside the
    entity's own state write, during a push. The instant the entities took
    their reading at is let go of before the first of them is written."""
    entry = await steering_in_auto(hass, boat)
    engine = entry.runtime_data
    seen: list[tuple[bool, str | None, float | None]] = []

    @callback
    def on_change(event) -> None:
        if event.data["entity_id"] == SWITCH:
            seen.append((engine.pilot_live, engine.pilot_state, engine._instant))

    hass.bus.async_listen("state_changed", on_change)
    engine.last_disengage_reason = "a test"      # something for the push to write
    with engine_clock(monkeypatch, engine) as clock:
        clock.step_after(1)              # the push's instant; the clock moves on
        engine.async_dispatch()
    assert hass.states.get(SWITCH).attributes["last_disengage_reason"] == "a test"
    assert st(hass, SWITCH) == "on" and st(hass, LOCKED) == "100"
    assert seen == [(False, None, None)]


async def test_the_diagnostics_download_is_one_reading_too(hass: HomeAssistant, boat,
                                                          monkeypatch) -> None:
    entry = await steering_in_auto(hass, boat)
    engine = entry.runtime_data
    with engine_clock(monkeypatch, engine) as clock:
        clock.step_after(2)              # its own look at the clock, and one more
        told = engine.state_snapshot()
    assert {k: told[k] for k in ("pilot_live", "pilot_state", "engaged", "target",
                                 "boat_heading")} == {
        "pilot_live": True, "pilot_state": "auto", "engaged": True, "target": 100,
        "boat_heading": 100}


def test_no_entity_reads_the_engine_in_a_property() -> None:
    """Every entity publishes its reading (the _attr_ values). One that
    answered Home Assistant straight from the engine would be torn again."""
    from custom_components.datahub_autopilot import (  # noqa: F401  (the entity classes)
        binary_sensor, button, number, sensor, switch,
    )
    from custom_components.datahub_autopilot.entity import AutopilotEntity

    classes = [AutopilotEntity, *AutopilotEntity.__subclasses__()]
    assert len(classes) == 7
    live_reading = {"available", "is_on", "native_value", "extra_state_attributes", "state"}
    assert {cls.__name__: sorted(live_reading & vars(cls).keys()) for cls in classes} == {
        cls.__name__: [] for cls in classes}


# --------------------------------------------------------------------------- one_instant itself


async def test_one_instant_holds_the_clock_still_inside_the_block_only(hass: HomeAssistant, boat,
                                                                      monkeypatch) -> None:
    entry = await steering_in_auto(hass, boat)
    engine = entry.runtime_data

    def reading() -> tuple:
        return (engine.pilot_live, engine.pilot_state, engine.engaged, engine.target,
                engine.can_nudge, engine.can_set_target, engine.heading_source, engine.heading)

    there = (True, "auto", True, 100, True, True, "pilot (auto)", 100)
    gone = (False, None, False, None, False, False, None, None)
    with engine_clock(monkeypatch, engine) as clock:
        # outside the block every reading goes by the clock, as it always did
        assert reading() == there
        clock.now = clock.after
        assert reading() == gone
        clock.now = clock.before
        assert reading() == there

        with engine.one_instant():
            clock.now = clock.after
            assert reading() == there            # judged at the instant of entry
            with engine.one_instant():           # re-entrant: the outer instant stays
                assert reading() == there
            assert reading() == there            # and is still held after the inner block
        assert reading() == gone                 # outside again: the clock

        with engine.one_instant():               # entered after the deadline
            clock.now = clock.before
            assert reading() == gone
        assert reading() == there


async def test_one_instant_lets_go_when_the_block_raises(hass: HomeAssistant, boat,
                                                        monkeypatch) -> None:
    entry = await steering_in_auto(hass, boat)
    engine = entry.runtime_data
    with engine_clock(monkeypatch, engine) as clock:
        with pytest.raises(RuntimeError):
            with engine.one_instant():
                with pytest.raises(KeyError):
                    with engine.one_instant():
                        raise KeyError("inner")
                # an error in the inner block has not let go of the outer instant
                clock.now = clock.after
                assert engine.pilot_live
                raise RuntimeError("outer")
        # the clock again, both ways
        assert not engine.pilot_live
        clock.now = clock.before
        assert engine.pilot_live
        assert engine._instant is None


async def test_a_push_that_fails_does_not_leave_its_instant_behind(hass: HomeAssistant, boat,
                                                                  monkeypatch) -> None:
    """(Home Assistant logs a listener's error and carries on, so this takes a
    send that fails as a whole.)"""
    from custom_components.datahub_autopilot import signalk

    entry = await steering_in_auto(hass, boat)
    engine = entry.runtime_data

    def broken(*args) -> None:
        raise RuntimeError("the send failed")

    with monkeypatch.context() as patch:
        patch.setattr(signalk, "async_dispatcher_send", broken)
        with pytest.raises(RuntimeError):
            engine.async_dispatch()
    with engine_clock(monkeypatch, engine) as clock:
        clock.now = clock.after
        with engine.one_instant():       # the clock's instant, not the failed push's
            assert not engine.pilot_live
        clock.now = clock.before
        assert engine.pilot_live


# --------------------------------------------------------------------------- between two ticks


async def test_a_write_of_home_assistants_own_publishes_the_last_reading(
    hass: HomeAssistant, boat, short_stale, monkeypatch
) -> None:
    """Renaming an entity makes Home Assistant write its state, with no push
    from the engine. In the second between the pilot's data running out and
    the watchdog noticing, that write publishes the reading the entity has
    (the pilot in Auto, with its attributes), not a second, different look at
    the engine. The watchdog's push then says "unavailable" for all of them.
    """
    entry = await steering_in_auto(hass, boat, broadcast=True)
    engine = entry.runtime_data
    read = {e: shown(hass, e) for e in PILOT_ENTITIES}
    assert read[SWITCH][0] == "on" and read[SWITCH][1]["pilot_state"] == "auto"
    assert read[SWITCH][1]["heading_source"] == "pilot (auto)"
    with held_watchdog(monkeypatch, engine):
        pushes = count_pushes(hass, entry)
        await pilot_falls_silent(hass, boat, engine)
        assert pushes == [], "the entities were told: this is no longer the second in between"

        er.async_get(hass).async_update_entity(SWITCH, name="Helm")
        await hass.async_block_till_done()
        state, attributes = shown(hass, SWITCH)
        assert "Helm" in attributes["friendly_name"], "Home Assistant did not write the state"
        assert state == "on"
        assert {**attributes, "friendly_name": read[SWITCH][1]["friendly_name"]} == read[SWITCH][1]

        for entity_id in PILOT_ENTITIES:
            if entity_id == SWITCH:
                continue
            entity_of(hass, entity_id).async_write_ha_state()
            assert shown(hass, entity_id) == read[entity_id], entity_id
        assert pushes == []
    await wait_for(lambda: st(hass, SWITCH) == "unavailable", timeout=3,
                   what="the watchdog's push")
    states = all_states(hass)
    assert {states[e] for e in PILOT_ENTITIES} == {"unavailable"}
    assert states[STANDBY] != "unavailable"


async def test_update_entity_takes_a_new_reading(hass: HomeAssistant, boat, short_stale,
                                                 monkeypatch) -> None:
    """homeassistant.update_entity asks for the truth of this moment: in the
    second before the watchdog notices, that is "unavailable"."""
    assert await async_setup_component(hass, "homeassistant", {})
    entry = await steering_in_auto(hass, boat, broadcast=True)
    engine = entry.runtime_data
    # (no update queue in front of an entity: Standby must never wait in one)
    assert all(entity_of(hass, e).parallel_updates is None for e in (*PILOT_ENTITIES, STANDBY))
    with held_watchdog(monkeypatch, engine):
        pushes = count_pushes(hass, entry)
        await pilot_falls_silent(hass, boat, engine)
        assert st(hass, SWITCH) == "on" and st(hass, NUMBER) == "100"
        await hass.services.async_call(
            "homeassistant", "update_entity", {"entity_id": [SWITCH, LOCKED]}, blocking=True)
        await hass.async_block_till_done()
        assert st(hass, SWITCH) == "unavailable" and st(hass, LOCKED) == "unavailable"
        # only the ones that were asked
        assert st(hass, NUMBER) == "100" and st(hass, PILOT_STATE) == "auto"
        assert pushes == []


async def test_a_pilot_that_is_back_before_the_watchdog_noticed_is_shown_again(
    hass: HomeAssistant, boat, short_stale, monkeypatch
) -> None:
    """The pilot's state runs out, something else pushes (the rudder moved), and
    the pilot speaks again in the same mode: all inside one second, between
    two ticks of the watchdog.

    The push has shown the pilot as gone. The watchdog never saw it gone, so
    to the engine the pilot's return was no news, and nothing told the
    entities: the switch stayed "unavailable" beside a live pilot until
    something else changed. Home Assistant does not deliver an action to an
    entity it holds to be unavailable.
    """
    from custom_components.datahub_autopilot import signalk

    entry = await steering_in_auto(hass, boat, broadcast=True)
    engine = entry.runtime_data

    async def other_instruments() -> None:
        # heading, speed and rudder keep coming, unchanged: nothing to push
        while True:
            boat.pilot.publish_heading()
            boat.pilot.publish_sog()
            boat.pilot.publish_rudder()
            await asyncio.sleep(0.2)

    with held_watchdog(monkeypatch, engine):
        await boat.pilot.stop_broadcast()
        instruments = asyncio.get_running_loop().create_task(other_instruments())
        try:
            await wait_for(lambda: not engine.pilot_live, timeout=5,
                           what="the pilot's state to run out")
            assert st(hass, SWITCH) == "on"
            await wait_for(
                lambda: time.monotonic() - engine._last_dispatch >= signalk.DISPATCH_INTERVAL,
                what="a rudder change to be pushed at once")
            boat.pilot.rudder = 0.10
            await wait_for(lambda: st(hass, SWITCH) == "unavailable",
                           what="the push that shows the pilot as gone")
            boat.pilot.publish_state()
            boat.pilot.publish_target()
            await wait_for(lambda: engine.pilot_live and engine.target == 100,
                           what="the engine to have the pilot's state again")
        finally:
            instruments.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await instruments
    # the watchdog is running again, and has nothing to report: nothing is stale
    await wait_for(lambda: st(hass, SWITCH) == "on" and st(hass, LOCKED) == "100", timeout=1.3,
                   what="the Steering switch to show the pilot, which the engine has had "
                        "back all along")


# What an action does in the second between the pilot's data running out and
# the watchdog noticing. The entity still shows the pilot (its last reading),
# so Home Assistant delivers the action, and the engine decides by the clock:
# Standby is sent; anything else is refused, says so, and sends nothing.
# (pilot mode, service, data, error or None, what went out)
IN_BETWEEN = [
    pytest.param("auto", ("switch", "turn_off"), {"entity_id": SWITCH}, None,
                 [("rest", PATH_STATE, "standby")], id="switch.turn_off"),
    pytest.param("auto", ("switch", "toggle"), {"entity_id": SWITCH}, None,
                 [("rest", PATH_STATE, "standby")], id="switch.toggle-shown-on"),
    pytest.param("standby", ("switch", "turn_on"), {"entity_id": SWITCH}, STATE_UNKNOWN,
                 [], id="switch.turn_on"),
    pytest.param("standby", ("switch", "toggle"), {"entity_id": SWITCH}, STATE_UNKNOWN,
                 [], id="switch.toggle-shown-off"),
    pytest.param("auto", ("button", "press"), {"entity_id": PORT_1}, STATE_UNKNOWN,
                 [], id="nudge-button"),
    pytest.param("auto", ("number", "set_value"), {"entity_id": NUMBER, "value": 110},
                 STATE_UNKNOWN, [], id="number.set_value"),
    pytest.param("auto", ("button", "press"), {"entity_id": STANDBY}, None,
                 [("rest", PATH_STATE, "standby")], id="standby-button"),
]


@pytest.mark.parametrize(("mode", "service", "data", "error", "sent"), IN_BETWEEN)
async def test_an_action_in_the_second_before_the_watchdog_notices(
    hass: HomeAssistant, boat, short_stale, monkeypatch, mode, service, data, error, sent
) -> None:
    boat.pilot.rudder = 0.05
    if mode == "auto":
        in_auto(boat, 100.0)
    live(boat)
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    assert st(hass, SWITCH) == ("on" if mode == "auto" else "off")
    with held_watchdog(monkeypatch, engine):
        pushes = count_pushes(hass, entry)
        await pilot_falls_silent(hass, boat, engine)
        assert pushes == [] and st(hass, SWITCH) == ("on" if mode == "auto" else "off")
        if error is None:
            await hass.services.async_call(*service, data, blocking=True)
        else:
            with pytest.raises(HomeAssistantError) as raised:
                await hass.services.async_call(*service, data, blocking=True)
            assert str(raised.value) == error
        await hass.async_block_till_done()
    assert [(p["via"], p["path"], p["value"]) for p in boat.sk.put_log] == sent
    assert rest_puts(boat, PATH_TARGET) == [] and ws_puts(boat, PATH_ADJUST) == []
    if sent:
        assert boat.pilot.state == "standby"
        await wait_for(lambda: st(hass, SWITCH) == "off", what="the pilot's own Standby report")


# --------------------------------------------------------------------------- the DataHub backend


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


async def test_datahub_entities_publish_what_they_always_did(hass: HomeAssistant, datahub) -> None:
    """The DataHub engine owns its state: its entities show it at every push,
    and a write of Home Assistant's own changes nothing."""
    assert await async_setup_component(hass, "homeassistant", {})
    entry = await setup_datahub(hass, datahub)
    engine = entry.runtime_data
    assert shown(hass, SWITCH)[0] == "off"
    attributes = shown(hass, SWITCH)[1]
    assert {k: attributes.get(k, "absent") for k in (
        "backend", "last_disengage_reason", "heading_source", "pilot_state", "engaged_at",
        "auto_stop_in_s")} == {
        "backend": "datahub", "last_disengage_reason": None, "heading_source": None,
        "pilot_state": "absent", "engaged_at": "absent", "auto_stop_in_s": "absent"}
    assert st(hass, LINK) == "on" and st(hass, LOCKED) == "unknown"
    assert st(hass, STREAMED) == "unknown"
    # (this engine pushes its boat data at most once a second)
    await wait_for(lambda: st(hass, BOAT_HEADING) == "90.0", what="the boat heading to be pushed")
    assert {st(hass, e) for e in (NUMBER, *BUTTONS)} == {"unavailable"}
    assert st(hass, STANDBY) is None and st(hass, PILOT_STATE) is None

    await hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True)
    state, attributes = shown(hass, SWITCH)
    assert state == "on"
    assert attributes["heading_source"] == "heading sensor (HDT)"
    assert attributes["engaged_at"] == engine.engaged_at.isoformat()
    assert attributes["auto_stop_in_s"] in (3599, 3600)
    state, attributes = shown(hass, LOCKED)
    assert state == "90"
    assert {k: attributes[k] for k in ("heading_source", "streamed_heading", "ramping")} == {
        "heading_source": "heading sensor (HDT)", "streamed_heading": 90.0, "ramping": False}
    assert st(hass, NUMBER) == "90" and st(hass, STREAMED) == "90.0"
    assert all(st(hass, button) != "unavailable" for button in BUTTONS)

    # a write of Home Assistant's own, and update_entity: the same state
    for entity_id in (SWITCH, LOCKED, NUMBER, STBD_1, LINK):
        state = st(hass, entity_id)
        entity_of(hass, entity_id).async_write_ha_state()
        assert st(hass, entity_id) == state
        await hass.services.async_call("homeassistant", "update_entity",
                                       {"entity_id": entity_id}, blocking=True)
        assert st(hass, entity_id) == state
    # the pushes keep coming: the countdown to the automatic stop runs
    await wait_for(lambda: shown(hass, SWITCH)[1]["auto_stop_in_s"] < 3599, timeout=5,
                   what="the auto-stop countdown to move")

    await hass.services.async_call(DOMAIN, "set_heading", {"heading": 200}, blocking=True)
    state, attributes = shown(hass, LOCKED)
    assert state == "200" and attributes["ramping"] is True and st(hass, NUMBER) == "200"

    await hass.services.async_call("switch", "turn_off", {"entity_id": SWITCH}, blocking=True)
    state, attributes = shown(hass, SWITCH)
    assert state == "off" and attributes["last_disengage_reason"] == "switched off"
    assert "engaged_at" not in attributes and "auto_stop_in_s" not in attributes
    assert st(hass, LOCKED) == "unknown"
    assert {st(hass, e) for e in (NUMBER, *BUTTONS)} == {"unavailable"}


async def test_datahub_one_instant_holds_nothing_still(hass: HomeAssistant, datahub,
                                                       monkeypatch) -> None:
    """The entities enter one_instant on either engine. On this one it is
    empty: everything inside the block still goes by the clock."""
    from custom_components.datahub_autopilot import engine as engine_module

    entry = await setup_datahub(hass, datahub)
    engine = entry.runtime_data
    await hass.services.async_call(DOMAIN, "engage", {}, blocking=True)

    class Clock:
        now = time.monotonic()

        def monotonic(self) -> float:
            return self.now

    clock = Clock()
    with monkeypatch.context() as patch:         # (no await in here)
        patch.setattr(engine_module, "time", clock)
        remaining = engine.runtime_remaining
        fix_age = engine.fix_age
        with engine.one_instant():
            with engine.one_instant():           # re-entrant
                clock.now += 60.0
                assert engine.runtime_remaining == pytest.approx(remaining - 60.0)
                assert engine.fix_age == pytest.approx(fix_age + 60.0)
            with pytest.raises(RuntimeError):
                with engine.one_instant():
                    raise RuntimeError
            clock.now += 60.0
            assert engine.runtime_remaining == pytest.approx(remaining - 120.0)
        assert engine.runtime_remaining == pytest.approx(remaining - 120.0)
    assert st(hass, SWITCH) == "on"


# --------------------------------------------------------------------------- the first state


async def test_the_first_state_ever_written_is_a_reading(hass: HomeAssistant, boat) -> None:
    """Entities that are registered for the first time, with the server down.

    Home Assistant writes a sensor's state while it is still adding it, when
    it stores the display precision in the entity registry (2024.6 and
    2025.4 do). Even that write must say "unavailable", not "unknown": the
    entity has its reading before anything can be written.
    """
    written: dict[str, list[str]] = {}

    @callback
    def on_change(event) -> None:
        if "autopilot" in event.data["entity_id"] and event.data["new_state"] is not None:
            written.setdefault(event.data["entity_id"], []).append(event.data["new_state"].state)

    hass.bus.async_listen("state_changed", on_change)
    entry = sk_entry(boat)
    await boat.sk.stop()                 # nothing is listening on that port now
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass, 0.3)
    assert set(written) == README_ENTITY_IDS
    assert {e: set(states) for e, states in written.items()} == {
        **dict.fromkeys(README_ENTITY_IDS, {"unavailable"}), LINK: {"off"}, STANDBY: {"unknown"}}


async def test_a_rudder_a_hair_to_port_reads_zero(hass: HomeAssistant, boat) -> None:
    """-0.03 degrees rounds to -0.0. Home Assistant holds that to be the same
    reading as 0.0 and keeps whichever it was given first, so the state would
    depend on what the rudder did before. It is "0.0" either way."""
    boat.pilot.rudder = math.radians(-0.03)
    in_auto(boat, 100.0)
    entry = await setup_sk(hass, boat)
    await wait_for(lambda: st(hass, RUDDER) not in ("unknown", "unavailable"), what="the rudder")
    assert st(hass, RUDDER) == "0.0"
    assert str(entry.runtime_data.rudder) == "0.0"


# --------------------------------------------------------------------------- never behind the engine


def behind(hass: HomeAssistant, engine) -> dict[str, tuple]:
    """The entities whose reading is not what the engine says right now.

    Only what decides whether an action is delivered, and what a toggle does:
    {entity: (its reading, the engine)}; empty when all is well.
    """
    switch = entity_of(hass, SWITCH)
    live_now = engine.pilot_live
    have = {SWITCH: (switch.available, switch.is_on if switch.available else None),
            NUMBER: (entity_of(hass, NUMBER).available,),
            **{button: (entity_of(hass, button).available,) for button in BUTTONS}}
    want = {SWITCH: (live_now, engine.engaged if live_now else None),
            NUMBER: (engine.can_set_target,),
            **{button: (engine.can_nudge,) for button in BUTTONS}}
    return {e: (have[e], want[e]) for e in want if have[e] != want[e]}


def heard(hass: HomeAssistant, engine, event_type: str) -> list[tuple[str, dict]]:
    """(what the engine says, who is behind it) at every event of this type from now on."""
    seen: list[tuple[str, dict]] = []

    @callback                # inside the fire, where an automation's trigger runs
    def on_event(event) -> None:
        if event_type == "state_changed" and (
            "autopilot" not in event.data["entity_id"] or event.data["new_state"] is None
        ):
            return           # somebody else's entity, or one of ours being removed
        if engine._stopping:
            return           # the entry is being unloaded: its entities are going
        seen.append((engine.pilot_state or str(engine.engaged), behind(hass, engine)))

    hass.bus.async_listen(event_type, on_event)
    return seen


def helm_engages(boat) -> None:
    """Auto is pressed at the helm: the pilot reports its lock, then its mode."""
    boat.pilot.heading = math.radians(100.0)
    boat.pilot.state = "auto"
    boat.pilot.locked = boat.pilot.quantize(boat.pilot.heading)
    boat.pilot.publish_target()
    boat.pilot.publish_state()


async def gone_then_back_in_auto(hass: HomeAssistant, boat, how: str) -> None:
    """The remote has shown the pilot as gone; it comes back steering in Auto.

    (``live(boat)`` first. The link dropping leaves that traffic running.)
    """
    if how == "silence":
        await boat.pilot.stop_broadcast()
    else:
        await boat.sk.drop_ws()
    await wait_for(lambda: st(hass, SWITCH) == "unavailable", timeout=6,
                   what="the remote to show the pilot as gone")
    await hass.async_block_till_done()
    helm_engages(boat)
    if how == "silence":
        live(boat)


@pytest.mark.parametrize("how", ["silence", "reconnect"])
async def test_every_entity_has_its_reading_before_the_first_one_is_written(
    hass: HomeAssistant, boat, short_stale, fast_reconnect, how
) -> None:
    """The pilot was shown as gone and is back in Auto: one push changes eight
    entities. Whichever is written first, an automation it starts must find
    all the others with their new reading: the switch that still read
    "unavailable" there had its Standby dropped."""
    live(boat)
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    assert st(hass, SWITCH) == "off"
    seen = heard(hass, engine, "state_changed")
    await gone_then_back_in_auto(hass, boat, how)
    await wait_for(lambda: st(hass, SWITCH) == "on" and st(hass, NUMBER) == "100",
                   what="the pilot to be shown in Auto")
    await hass.async_block_till_done()
    assert "auto" in [state for state, _ in seen], "no state was written with the pilot in Auto"
    assert [late for late in seen if late[1]] == []


async def test_every_entity_has_its_reading_when_an_event_is_fired(hass: HomeAssistant, boat,
                                                                  short_stale) -> None:
    """The engaged and the disengaged event are fired before the push."""
    live(boat)
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    engaged = heard(hass, engine, f"{DOMAIN}_engaged")
    disengaged = heard(hass, engine, f"{DOMAIN}_disengaged")
    await gone_then_back_in_auto(hass, boat, "silence")
    await wait_for(lambda: engaged and st(hass, SWITCH) == "on", what="the engaged event")
    boat.pilot.p70_set_mode("standby")
    await wait_for(lambda: disengaged and st(hass, SWITCH) == "off", what="the disengaged event")
    assert engaged == [("auto", {})] and disengaged == [("standby", {})]


async def test_datahub_every_entity_has_its_reading_when_an_event_is_fired(hass: HomeAssistant,
                                                                          datahub) -> None:
    entry = await setup_datahub(hass, datahub)
    engine = entry.runtime_data
    engaged = heard(hass, engine, f"{DOMAIN}_engaged")
    disengaged = heard(hass, engine, f"{DOMAIN}_disengaged")
    changes = heard(hass, engine, "state_changed")
    await hass.services.async_call(DOMAIN, "engage", {}, blocking=True)
    await hass.services.async_call(DOMAIN, "disengage", {}, blocking=True)
    await hass.async_block_till_done()
    assert engaged == [("True", {})] and disengaged == [("False", {})]
    assert len(changes) >= 12 and [late for late in changes if late[1]] == []


async def automation(hass: HomeAssistant, trigger: dict, action: dict) -> None:
    assert await async_setup_component(hass, "automation", {"automation": [
        {"alias": "from inside", "trigger": [trigger], "action": [action]}]})
    await hass.async_block_till_done()


# A real automation, started by one entity's state change and acting on
# another entity of the same push. The two of a pair go opposite ways, so
# that whichever of the two entities is written first, one of them is the
# case where the action lands on an entity that has not been written yet.
INSIDE_A_PUSH = {
    "a-button-then-the-switch": (
        {"platform": "state", "entity_id": STBD_1, "from": "unavailable"},
        {"service": "switch.turn_off", "target": {"entity_id": SWITCH}}),
    "the-switch-then-a-button": (
        {"platform": "state", "entity_id": SWITCH, "to": "on"},
        {"service": "button.press", "target": {"entity_id": STBD_1}}),
}


@pytest.mark.parametrize("pair", list(INSIDE_A_PUSH))
@pytest.mark.parametrize("how", ["silence", "reconnect", "start-up"])
async def test_an_automation_acts_on_another_entity_of_the_same_push(
    hass: HomeAssistant, boat, short_stale, fast_reconnect, how, pair
) -> None:
    """The pilot comes back steering in Auto (after it fell silent, after the
    link dropped, or as Home Assistant starts), and an automation answers:
    Standby through the Steering switch, or a nudge. It must get through."""
    live(boat)
    if how == "start-up":
        helm_engages(boat)
        await automation(hass, *INSIDE_A_PUSH[pair])
        await setup_sk(hass, boat)
    else:
        await setup_sk(hass, boat)
        assert st(hass, SWITCH) == "off"
        await automation(hass, *INSIDE_A_PUSH[pair])
        await gone_then_back_in_auto(hass, boat, how)
    if pair == "a-button-then-the-switch":
        await wait_for(lambda: boat.pilot.state == "standby" and st(hass, SWITCH) == "off",
                       what="the automation's Standby to reach the pilot")
        assert set(rest_puts(boat, PATH_STATE)) == {"standby"}
    else:
        await wait_for(lambda: ws_puts(boat, PATH_ADJUST), what="the automation's +1")
        await settle(hass, 0.2)
        # (not "exactly one": on a busy machine the switch can come on, drop
        # out and come on again while the mirror is being seeded, and the
        # automation answers each time)
        assert set(ws_puts(boat, PATH_ADJUST)) == {1} and boat.pilot.state == "auto"


async def test_an_automation_on_the_engaged_event_reaches_the_switch(hass: HomeAssistant, boat,
                                                                    short_stale) -> None:
    """An interlock on the integration's own event: when the pilot engages,
    put it back in Standby. The event is fired before the entities are
    written (Home Assistant 2024.6 runs the automation right there)."""
    live(boat)
    await setup_sk(hass, boat)
    await automation(hass, {"platform": "event", "event_type": f"{DOMAIN}_engaged"},
                     {"service": "switch.turn_off", "target": {"entity_id": SWITCH}})
    await gone_then_back_in_auto(hass, boat, "silence")
    await wait_for(lambda: boat.pilot.state == "standby" and st(hass, SWITCH) == "off",
                   what="the automation's Standby to reach the pilot")
    assert set(rest_puts(boat, PATH_STATE)) == {"standby"}


@pytest.mark.parametrize(("action", "data", "engaged", "target"), [
    pytest.param("button.press", {"entity_id": STBD_10}, True, 100, id="a-nudge"),
    pytest.param("number.set_value", {"entity_id": NUMBER, "value": 100}, True, 100, id="the-dial"),
    pytest.param("switch.toggle", {"entity_id": SWITCH}, False, None, id="a-toggle"),
])
async def test_datahub_an_automation_on_the_engaged_event_reaches_the_entities(
    hass: HomeAssistant, datahub, action, data, engaged, target
) -> None:
    """Steering is engaged on 90 degrees, and an automation answers the
    engaged event: the nudge buttons and the dial were unavailable until this
    moment, and the switch read "off"."""
    entry = await setup_datahub(hass, datahub)
    engine = entry.runtime_data
    await automation(hass, {"platform": "event", "event_type": f"{DOMAIN}_engaged"},
                     {"service": action, "data": data})
    await hass.services.async_call(DOMAIN, "engage", {}, blocking=True)
    await wait_for(lambda: (engine.engaged, engine.target) == (engaged, target),
                   what=f"the automation's {action} to be carried out")
    await hass.async_block_till_done()
    assert st(hass, SWITCH) == ("on" if engaged else "off")
