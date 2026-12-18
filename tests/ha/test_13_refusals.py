"""What is refused before it is sent, what is asked twice, and what never is refused.

- ``advance_waypoint`` needs the pilot live in Track, like every other
  course command needs its mode: the plugin would check against Signal K's
  cache, which never expires, and send the command to a silent pilot.
- While a Standby is in progress nothing else is sent.
- A command that the plugin refuses for a pilot state the pilot is not in
  (its view lags a mode change by up to a second) is offered once more.
- ``disengage`` is never refused for its target.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time

import pytest
from aiohttp import web
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from ha_plugin import MockConfigEntry

from custom_components.datahub_autopilot import signalk
from fake_signalk import PATH_STATE, PATH_TARGET, Boat
from helpers import (
    DOMAIN, NUMBER, SK_PREFIX, STBD_10, SWITCH, assert_keys_paced, in_auto, integration_log,
    live, rest_puts, setup_sk, settle, st, wait_for, ws_puts,
)

ADJUST = "steering.autopilot.actions.adjustHeading"
TACK = "steering.autopilot.actions.tack"
ADVANCE = "steering.autopilot.actions.advanceWaypoint"

STATE_UNKNOWN = "pilot state unknown (no live data from the pilot)"
BUSY = "another course command is in progress; nothing was sent"
ABORTED = "stopped by a disengage command; nothing was sent"
STANDBY_IN_PROGRESS = "a Standby command is in progress; nothing was sent"
NEED_TRACK = "advancing a waypoint needs Track mode"
FAILED = "Autopilot command failed: "
# What each command says it needs when the pilot is live in another mode.
NEEDS = {
    "adjust_heading": "nudges need Auto or Wind mode (engage first)",
    "tack": "tack needs Auto or Wind mode",
    "set_heading": "setting a course needs Auto mode",
    "advance_waypoint": NEED_TRACK,
}
USERS = {"ha": {"password": "s3cret", "type": "readwrite"}}

# The four commands the plugin judges by its own idea of the pilot state:
# (service, data, Signal K path, pilot mode, the plugin's refusal).
REFUSABLE = [
    ("adjust_heading", {"degrees": 1}, ADJUST, "auto", "Autopilot not in auto or wind mode"),
    ("tack", {"direction": "port"}, TACK, "auto", "Autopilot not in wind or auto mode"),
    ("set_heading", {"heading": 235}, PATH_TARGET, "auto", "Autopilot not in auto mode"),
    ("advance_waypoint", {}, ADVANCE, "route", "Autopilot not in track mode"),
]
REFUSABLE_IDS = [case[0] for case in REFUSABLE]


async def call(hass: HomeAssistant, domain: str, service: str, data: dict | None = None):
    await hass.services.async_call(domain, service, data or {}, blocking=True)


async def call_err(hass: HomeAssistant, domain: str, service: str, data: dict | None = None) -> str:
    """Call a service that is expected to fail; return what the user is shown."""
    with pytest.raises(HomeAssistantError) as info:
        await hass.services.async_call(domain, service, data or {}, blocking=True)
    return str(info.value)


async def result_of(hass: HomeAssistant, domain: str, service: str, data: dict | None = None) -> str:
    """"OK", or what the user is shown when the call fails."""
    try:
        await hass.services.async_call(domain, service, data or {}, blocking=True)
    except HomeAssistantError as err:
        return str(err)
    return "OK"


def p70(boat, mode: str, heading_deg: float = 100.0) -> None:
    """The crew changes the mode at the pilot's own keypad."""
    if mode != "standby":
        boat.pilot.heading = math.radians(heading_deg)
        boat.pilot.locked = boat.pilot.quantize(math.radians(heading_deg))
    boat.pilot.p70_set_mode(mode)


def in_mode(boat, mode: str, heading_deg: float = 100.0) -> None:
    """Pilot steering in ``mode`` (or in Standby), as last broadcast on the bus."""
    if mode != "standby":
        in_auto(boat, heading_deg)
        boat.pilot.state = mode
    boat.pilot.publish_all()


def requests(boat, path: str) -> list:
    """Every request Signal K received for a path, over either transport."""
    return [p["value"] for p in boat.sk.put_log if p["path"] == path]


def refuse(boat, path: str, message: str, which: tuple[int, ...] = (1,)) -> dict:
    """Make the plugin refuse the n-th requests in ``which`` (it then sends nothing).

    That is what its late echo of the previous pilot state does for up to a
    second after a mode change.
    """
    real = boat.sk.put_handlers[path][boat.plugin.SOURCE]
    seen = {"n": 0}

    def handler(context, put_path, value, cb):
        seen["n"] += 1
        if seen["n"] in which:
            return {"message": message, "state": "COMPLETED", "statusCode": 400}
        return real(context, put_path, value, cb)

    boat.sk.register_put_handler(path, boat.plugin.SOURCE, handler)
    return seen


# --------------------------------------------------------------------------- advance_waypoint


async def test_advance_waypoint_is_not_sent_to_a_silent_pilot(hass: HomeAssistant, boat,
                                                             short_stale) -> None:
    """The pilot was in Track and has gone silent: "route" is still in Signal K's cache.

    The plugin reads that cache and would transmit the command. Nothing is
    sent: the pilot's state is not known.
    """
    in_mode(boat, "route")
    entry = await setup_sk(hass, boat)
    assert entry.runtime_data.pilot_state == "route"
    await wait_for(lambda: entry.runtime_data.pilot_state is None, timeout=4, what="stale")
    assert boat.sk.get_self_path("steering.autopilot.state.value") == "route"
    msg = await call_err(hass, DOMAIN, "advance_waypoint")
    assert msg == SK_PREFIX + STATE_UNKNOWN
    assert boat.sk.put_log == [] and boat.pilot.commands == []


@pytest.mark.parametrize("mode", ["standby", "auto", "wind"])
async def test_advance_waypoint_is_refused_outside_track(hass: HomeAssistant, boat, mode) -> None:
    in_mode(boat, mode)
    live(boat)
    await setup_sk(hass, boat)
    msg = await call_err(hass, DOMAIN, "advance_waypoint")
    assert msg == SK_PREFIX + f"Pilot is in '{mode}' — {NEED_TRACK}"
    assert boat.sk.put_log == [] and boat.pilot.commands == []


async def test_advance_waypoint_is_sent_once_to_a_pilot_live_in_track(hass: HomeAssistant,
                                                                     boat) -> None:
    in_mode(boat, "route")
    live(boat)
    await setup_sk(hass, boat)
    await call(hass, DOMAIN, "advance_waypoint")
    await settle(hass, 0.5)
    assert ws_puts(boat, ADVANCE) == [1]
    assert rest_puts(boat) == []
    assert boat.pilot.commands == [("advance_waypoint", None)]


async def test_advance_waypoint_takes_its_turn_like_a_tack(hass: HomeAssistant, boat,
                                                          monkeypatch, key_sends) -> None:
    """One course command at a time, a gap between two keys, nothing after a Standby."""
    monkeypatch.setattr(signalk, "SEQUENCE_WAIT", 0.6)
    in_mode(boat, "route")
    live(boat)
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data

    # two in a row are sent a keypress gap apart
    await asyncio.gather(call(hass, DOMAIN, "advance_waypoint"),
                         call(hass, DOMAIN, "advance_waypoint"))
    assert len(boat.sk.put_log) == 2
    assert_keys_paced(key_sends, 2)

    # another course command is running: it waits SEQUENCE_WAIT, then gives up unsent
    await engine._sequence_lock.acquire()
    try:
        t0 = time.monotonic()
        msg = await call_err(hass, DOMAIN, "advance_waypoint")
        assert msg == SK_PREFIX + BUSY
        assert 0.5 < time.monotonic() - t0 < 1.0

        # ordered before a Standby, its turn comes after: dropped, although the
        # pilot (which did not obey) is still live in Track
        boat.pilot.obeys_mode = False
        boat.plugin.verify_interval = 0.05
        waiting = hass.async_create_task(call_err(hass, DOMAIN, "advance_waypoint"))
        await asyncio.sleep(0.1)
        standby = hass.async_create_task(call_err(hass, DOMAIN, "disengage"))
        await wait_for(lambda: rest_puts(boat, PATH_STATE) == ["standby"], what="standby PUT")
    finally:
        engine._sequence_lock.release()
    assert await asyncio.wait_for(waiting, 2.0) == SK_PREFIX + ABORTED
    assert (await asyncio.wait_for(standby, 5.0)).startswith(SK_PREFIX + FAILED)
    assert engine.pilot_state == "route"
    assert ws_puts(boat, ADVANCE) == [1, 1], "a command was sent after the disengage"


TURN_TAKERS = [
    ("advance_waypoint", {}, ADVANCE, "route"),
    ("tack", {"direction": "port"}, TACK, "auto"),
]


@pytest.mark.parametrize(("service", "data", "path", "mode"), TURN_TAKERS,
                         ids=[case[0] for case in TURN_TAKERS])
async def test_a_command_whose_turn_comes_after_the_pilot_went_silent_is_not_sent(
    hass: HomeAssistant, boat, short_stale, monkeypatch, service, data, path, mode
) -> None:
    """It passed every check, then waited for another course command to finish.

    Meanwhile the pilot went silent. Signal K's cache still holds the mode,
    so the plugin would transmit the command: it must not be offered to it.
    """
    monkeypatch.setattr(signalk, "SEQUENCE_WAIT", 5.0)
    in_mode(boat, mode)                            # published once: no broadcast
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    boat.pilot.publish_all()
    await settle(hass, 0.1)
    # (the report above has to ARRIVE for the pilot to be live here: the one
    # from before the setup is 1.5 s good, and the setup is not timed)
    await wait_for(lambda: engine.pilot_state == mode, what="the fresh pilot report mirrored")
    assert engine.pilot_state == mode
    await engine._sequence_lock.acquire()          # another course command is running
    try:
        waiting = hass.async_create_task(call_err(hass, DOMAIN, service, data))
        await wait_for(lambda: engine.pilot_state is None, timeout=4, what="stale")
    finally:
        engine._sequence_lock.release()
    assert await asyncio.wait_for(waiting, 2.0) == SK_PREFIX + STATE_UNKNOWN
    await settle(hass, 0.3)
    assert boat.sk.get_self_path("steering.autopilot.state.value") == mode
    assert requests(boat, path) == [] and boat.pilot.commands == []


@pytest.mark.parametrize(("service", "data", "path", "mode"), TURN_TAKERS,
                         ids=[case[0] for case in TURN_TAKERS])
async def test_a_command_whose_turn_comes_after_the_pilot_left_the_mode_is_not_sent(
    hass: HomeAssistant, boat, monkeypatch, service, data, path, mode
) -> None:
    """The same, with Standby pressed at the p70 while the command waited (no disengage)."""
    monkeypatch.setattr(signalk, "SEQUENCE_WAIT", 5.0)
    in_mode(boat, mode)
    live(boat)
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    await engine._sequence_lock.acquire()
    try:
        waiting = hass.async_create_task(call_err(hass, DOMAIN, service, data))
        await asyncio.sleep(0.1)
        p70(boat, "standby")
        await wait_for(lambda: engine.pilot_state == "standby", what="the pilot in Standby")
    finally:
        engine._sequence_lock.release()
    assert await asyncio.wait_for(waiting, 2.0) == (
        SK_PREFIX + f"Pilot is in 'standby' — {NEEDS[service]}"
    )
    await settle(hass, 0.3)
    assert requests(boat, path) == [] and boat.pilot.commands == []


# --------------------------------------------------------------------------- Standby in progress


async def test_nothing_else_is_sent_while_a_standby_is_in_progress(hass: HomeAssistant,
                                                                  boat) -> None:
    """Until the pilot answers a Standby, the mirror still reads Auto.

    Every other command would pass its checks (or, for engage, report "already
    in Auto" as success). All of them are refused, by whatever way they come;
    a second disengage is not.
    """
    boat.plugin.verify_interval = 0.2
    boat.pilot.latency = 1.5                  # the pilot takes its time to obey
    in_auto(boat, 100.0)
    live(boat)
    entry = await setup_sk(hass, boat)
    standby = hass.async_create_task(call(hass, DOMAIN, "disengage"))
    await wait_for(lambda: rest_puts(boat, PATH_STATE) == ["standby"], what="standby PUT")
    assert entry.runtime_data.pilot_state == "auto" and st(hass, SWITCH) == "on"

    t0 = time.monotonic()
    for service, data in (("engage", {}), ("adjust_heading", {"degrees": 10}),
                          ("set_heading", {"heading": 120}), ("tack", {"direction": "port"}),
                          ("advance_waypoint", {})):
        assert await call_err(hass, DOMAIN, service, data) == SK_PREFIX + STANDBY_IN_PROGRESS, (
            service
        )
    for domain, service, data in (("switch", "turn_on", {"entity_id": SWITCH}),
                                  ("button", "press", {"entity_id": STBD_10}),
                                  ("number", "set_value", {"entity_id": NUMBER, "value": 110})):
        assert await call_err(hass, domain, service, data) == STANDBY_IN_PROGRESS, service
    assert time.monotonic() - t0 < 1.0, "a refusal waited for something"
    assert entry.runtime_data.pilot_state == "auto", "the window closed before the last call"
    assert len(boat.sk.put_log) == 1 and boat.pilot.commands == [("mode", "standby")]

    # a second disengage is sent like the first
    again = hass.async_create_task(call(hass, DOMAIN, "disengage"))
    await wait_for(lambda: rest_puts(boat, PATH_STATE) == ["standby"] * 2, what="second PUT")
    # (with one of the two still running, the refusal stands: the next test)
    await asyncio.wait_for(standby, 5.0)
    await asyncio.wait_for(again, 5.0)
    assert boat.pilot.state == "standby" and st(hass, SWITCH) == "off"
    assert [p["value"] for p in boat.sk.put_log] == ["standby", "standby"]
    assert ws_puts(boat) == []


async def test_the_refusal_stands_until_the_last_of_two_overlapping_disengages_has_returned(
    hass: HomeAssistant, boat
) -> None:
    """Switch off, then the Standby button a second later, and the pilot does not obey.

    The first returns with its failure while the second is still running.
    The mirror reads Auto all along, so a nudge would pass every other check.
    """
    boat.plugin.verify_interval = 0.3
    boat.pilot.obeys_mode = False
    in_auto(boat, 100.0)
    live(boat)
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    first = hass.async_create_task(call_err(hass, DOMAIN, "disengage"))
    await wait_for(lambda: rest_puts(boat, PATH_STATE) == ["standby"], what="first PUT")
    await asyncio.sleep(1.0)
    second = hass.async_create_task(call_err(hass, DOMAIN, "disengage"))
    await wait_for(lambda: rest_puts(boat, PATH_STATE) == ["standby"] * 2, what="second PUT")
    assert (await asyncio.wait_for(first, 8.0)).startswith(SK_PREFIX + FAILED)
    assert not second.done() and engine.pilot_state == "auto"
    assert await call_err(hass, DOMAIN, "adjust_heading", {"degrees": 10}) == (
        SK_PREFIX + STANDBY_IN_PROGRESS
    )
    assert not second.done(), "the second disengage had returned before the nudge was judged"
    assert ws_puts(boat) == [] and boat.pilot.keys() == []
    assert (await asyncio.wait_for(second, 8.0)).startswith(SK_PREFIX + FAILED)
    # both have returned: the live mirror decides again
    await call(hass, DOMAIN, "adjust_heading", {"degrees": 1})
    assert boat.pilot.keys() == ["+1"]


async def test_engage_during_a_disengage_is_refused_not_reported_as_done(hass: HomeAssistant,
                                                                        boat) -> None:
    """The measured case: engage 0.1 s after a disengage returned OK and sent nothing."""
    boat.plugin.verify_interval = 0.2
    boat.pilot.latency = 0.6
    in_auto(boat, 100.0)
    live(boat)
    await setup_sk(hass, boat)
    standby = hass.async_create_task(call(hass, DOMAIN, "disengage"))
    await wait_for(lambda: rest_puts(boat, PATH_STATE) == ["standby"], what="standby PUT")
    await asyncio.sleep(0.1)
    assert await call_err(hass, DOMAIN, "engage") == SK_PREFIX + STANDBY_IN_PROGRESS
    await asyncio.wait_for(standby, 5.0)
    assert boat.pilot.state == "standby"
    assert rest_puts(boat, PATH_STATE) == ["standby"]
    # once the Standby is done, the pilot's own state decides again
    await call(hass, DOMAIN, "engage")
    assert boat.pilot.state == "auto"
    assert rest_puts(boat, PATH_STATE) == ["standby", "auto"]


async def test_after_an_unconfirmed_standby_the_live_mirror_decides_again(hass: HomeAssistant,
                                                                         boat) -> None:
    """The pilot ignored the Standby and goes on reporting Auto: it can be steered."""
    boat.plugin.verify_interval = 0.2
    boat.pilot.obeys_mode = False
    in_auto(boat, 100.0)
    live(boat)
    await setup_sk(hass, boat)
    standby = hass.async_create_task(call_err(hass, DOMAIN, "disengage"))
    await wait_for(lambda: rest_puts(boat, PATH_STATE) == ["standby"], what="standby PUT")
    assert await call_err(hass, DOMAIN, "adjust_heading", {"degrees": 1}) == (
        SK_PREFIX + STANDBY_IN_PROGRESS
    )
    msg = await asyncio.wait_for(standby, 8.0)
    assert msg == SK_PREFIX + FAILED + "Did not receive change confirmation auto != standby"
    assert boat.pilot.keys() == []
    await call(hass, DOMAIN, "adjust_heading", {"degrees": 1})
    assert boat.pilot.keys() == ["+1"]
    await call(hass, DOMAIN, "engage")        # already in Auto: nothing to send
    assert rest_puts(boat, PATH_STATE) == ["standby"]


async def test_a_disengage_while_engage_is_checking_its_permission_stops_the_engage(
    hass: HomeAssistant, boat
) -> None:
    """Engage asks Signal K about its write permission first; a Standby comes meanwhile.

    The Standby has returned by the time the answer arrives. The Auto must not
    follow it out.
    """
    boat.plugin.verify_interval = 0.2
    live(boat)                                # in Standby
    entry = await setup_sk(hass, boat)
    answer = asyncio.Event()

    async def hook(request: web.Request):
        if request.method == "GET" and request.path == "/skServer/loginStatus":
            await answer.wait()
        return None

    boat.sk.http_hook = hook
    entry.runtime_data.write_access = False   # as found at connect: asked again per command
    asked = len(boat.sk.http_log)
    engage = hass.async_create_task(call_err(hass, DOMAIN, "engage"))
    await wait_for(lambda: len(boat.sk.http_log) > asked, what="the permission question")
    await call(hass, DOMAIN, "disengage")
    answer.set()
    assert await asyncio.wait_for(engage, 2.0) == SK_PREFIX + ABORTED
    await settle(hass, 0.3)
    assert rest_puts(boat, PATH_STATE) == ["standby"]
    assert boat.pilot.state == "standby"


@pytest.mark.parametrize("meanwhile", ["wind", "route", "auto"])
async def test_engage_looks_at_the_pilot_again_after_asking_about_its_permission(
    hass: HomeAssistant, boat, meanwhile
) -> None:
    """Engage asks Signal K about its write permission; the crew uses the p70 meanwhile.

    "Turn on" must never take the pilot out of the mode the crew chose, and
    an Auto sent to a pilot that is in Auto already is not "nothing".
    """
    boat.plugin.verify_interval = 0.2
    live(boat, 0.1)                           # in Standby
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    answer = asyncio.Event()

    async def hook(request: web.Request):
        if request.method == "GET" and request.path == "/skServer/loginStatus":
            await answer.wait()
        return None

    boat.sk.http_hook = hook
    engine.write_access = False               # as found at connect: asked again per command
    asked = len(boat.sk.http_log)
    engage = hass.async_create_task(result_of(hass, DOMAIN, "engage"))
    await wait_for(lambda: len(boat.sk.http_log) > asked, what="the permission question")
    p70(boat, meanwhile)
    await wait_for(lambda: engine.pilot_state == meanwhile, what="the pilot's new mode")
    answer.set()
    assert await asyncio.wait_for(engage, 5.0) == (
        "OK" if meanwhile == "auto"
        else SK_PREFIX + f"already steering in {meanwhile}; mode not changed"
    )
    await settle(hass, 0.5)
    assert rest_puts(boat) == [], "Auto was sent to a pilot the crew had put in another mode"
    assert boat.pilot.commands == [] and boat.pilot.state == meanwhile


@pytest.mark.parametrize(("command", "data", "before", "meanwhile", "error"), [
    ("engage", {}, "standby", "wind", "already steering in wind; mode not changed"),
    ("engage", {}, "standby", "auto", None),
    ("set_heading", {"heading": 140}, "auto", "standby",
     "Pilot is in 'standby' — setting a course needs Auto mode"),
], ids=["engage-wind", "engage-auto", "set_heading-standby"])
async def test_a_command_looks_at_the_pilot_again_after_it_has_logged_in(
    hass: HomeAssistant, boat, command, data, before, meanwhile, error
) -> None:
    """The token is gone and the command logs in first; the crew uses the p70 meanwhile.

    What is written after the login is judged by the pilot as it is then.
    """
    boat.plugin.verify_interval = 0.2
    boat.sk.enable_security(users=USERS)
    in_mode(boat, before)
    live(boat, 0.1)
    entry = await setup_sk(hass, boat, username="ha", password="s3cret")
    engine = entry.runtime_data
    engine._token = None                      # as after an expired or revoked token
    release = asyncio.Event()
    logins: list[int] = []

    async def hook(request: web.Request):
        if request.method == "POST" and request.path == "/signalk/v1/auth/login":
            logins.append(1)
            await release.wait()
        return None

    boat.sk.http_hook = hook
    task = hass.async_create_task(result_of(hass, DOMAIN, command, data))
    await wait_for(lambda: logins, what="the command logging in")
    p70(boat, meanwhile)
    await wait_for(lambda: engine.pilot_state == meanwhile, what="the pilot's new mode")
    release.set()
    assert await asyncio.wait_for(task, 5.0) == ("OK" if error is None else SK_PREFIX + error)
    await settle(hass, 0.5)
    assert rest_puts(boat) == [], "sent to a pilot that had changed its mode meanwhile"
    assert boat.pilot.commands == [] and boat.pilot.state == meanwhile


# --------------------------------------------------------------------------- asked once more


@pytest.mark.parametrize(("service", "data", "path", "mode", "refusal"), REFUSABLE,
                         ids=REFUSABLE_IDS)
async def test_a_refusal_for_a_state_the_pilot_is_not_in_is_asked_once_more(
    hass: HomeAssistant, boat, service, data, path, mode, refusal
) -> None:
    """Refused, then accepted a second later: the command reaches the pilot exactly once."""
    in_mode(boat, mode)
    live(boat)
    await setup_sk(hass, boat)
    refuse(boat, path, refusal)
    t0 = time.monotonic()
    await call(hass, DOMAIN, service, data)
    elapsed = time.monotonic() - t0
    assert 1.0 <= elapsed < 2.0, elapsed
    await settle(hass, 0.5)
    assert len(requests(boat, path)) == 2
    assert len(boat.pilot.commands) == 1, boat.pilot.commands
    assert boat.pilot.commands[0][0] == {
        ADJUST: "key", TACK: "key", PATH_TARGET: "locked_heading", ADVANCE: "advance_waypoint",
    }[path]


@pytest.mark.parametrize(("service", "data", "path", "mode", "refusal"), REFUSABLE,
                         ids=REFUSABLE_IDS)
async def test_a_second_refusal_is_reported_with_the_pilots_live_state(
    hass: HomeAssistant, boat, monkeypatch, service, data, path, mode, refusal
) -> None:
    """Refused twice: nothing reaches the pilot, and there is no third attempt."""
    monkeypatch.setattr(signalk, "PLUGIN_RETRY_WAIT", 0.3)
    in_mode(boat, mode)
    live(boat)
    await setup_sk(hass, boat)
    refuse(boat, path, refusal, which=(1, 2))
    msg = await call_err(hass, DOMAIN, service, data)
    assert msg == SK_PREFIX + FAILED + f"{refusal} (refused twice; pilot state reads '{mode}')"
    await settle(hass, 0.8)
    assert len(requests(boat, path)) == 2
    assert boat.pilot.commands == []


@pytest.mark.parametrize(("service", "data", "path", "mode", "refusal"), REFUSABLE,
                         ids=REFUSABLE_IDS)
async def test_a_disengage_during_the_wait_ends_it_and_nothing_is_sent(
    hass: HomeAssistant, boat, service, data, path, mode, refusal
) -> None:
    boat.plugin.verify_interval = 0.2
    in_mode(boat, mode)
    live(boat)
    await setup_sk(hass, boat)
    refuse(boat, path, refusal)               # the second request would be accepted
    waiting = hass.async_create_task(call_err(hass, DOMAIN, service, data))
    await wait_for(lambda: len(requests(boat, path)) == 1, what="the refused request")
    await asyncio.sleep(0.2)
    t0 = time.monotonic()
    standby = hass.async_create_task(call(hass, DOMAIN, "disengage"))
    msg = await asyncio.wait_for(waiting, 2.0)
    assert time.monotonic() - t0 < 0.4, "the wait went on after the disengage"
    # (a nudge run words it without "nothing was sent": part of it may have gone out)
    assert msg == SK_PREFIX + (
        "stopped by a disengage command" if service == "adjust_heading" else ABORTED
    )
    await asyncio.wait_for(standby, 5.0)
    await settle(hass, 1.2)
    assert len(requests(boat, path)) == 1
    assert boat.pilot.commands == [("mode", "standby")]
    assert boat.pilot.state == "standby"


async def test_a_disengage_ends_the_wait_at_once_not_at_the_pilots_next_report(
    hass: HomeAssistant, boat, monkeypatch
) -> None:
    """Nothing moves in the mirror for a while: only the disengage itself can end the wait."""
    monkeypatch.setattr(signalk, "PLUGIN_RETRY_WAIT", 3.0)
    boat.plugin.verify_interval = 0.2
    boat.pilot.latency = 1.0                  # the pilot takes its time to obey
    in_auto(boat, 100.0)
    live(boat, 5.0)                           # and reports rarely
    await setup_sk(hass, boat)
    refuse(boat, ADJUST, "Autopilot not in auto or wind mode")
    waiting = hass.async_create_task(call_err(hass, DOMAIN, "adjust_heading", {"degrees": 1}))
    await wait_for(lambda: len(requests(boat, ADJUST)) == 1, what="the refused request")
    await asyncio.sleep(0.2)
    t0 = time.monotonic()
    standby = hass.async_create_task(call(hass, DOMAIN, "disengage"))
    msg = await asyncio.wait_for(waiting, 2.0)
    assert time.monotonic() - t0 < 0.4, "the wait went on after the disengage"
    assert msg == SK_PREFIX + "stopped by a disengage command"
    await asyncio.wait_for(standby, 5.0)
    await settle(hass, 2.2)                   # past the moment the second request was due
    assert len(requests(boat, ADJUST)) == 1 and boat.pilot.keys() == []
    assert boat.pilot.state == "standby"


@pytest.mark.parametrize(("service", "data", "path", "mode", "refusal"), REFUSABLE,
                         ids=REFUSABLE_IDS)
async def test_the_second_request_is_not_sent_to_a_pilot_that_went_silent_during_the_wait(
    hass: HomeAssistant, boat, short_stale, monkeypatch, service, data, path, mode, refusal
) -> None:
    """Refused once; during the wait the pilot goes silent (power, bus fault).

    The plugin would accept the second request on the strength of Signal K's
    cache and transmit to a pilot nobody can see. Everything that was checked
    before the first request is checked again before the second.
    """
    monkeypatch.setattr(signalk, "PLUGIN_RETRY_WAIT", 2.0)   # longer than the 1.5 s of freshness
    in_mode(boat, mode)                                      # published once: no broadcast
    entry = await setup_sk(hass, boat)
    refuse(boat, path, refusal)                              # the second would be accepted
    boat.pilot.publish_all()
    await settle(hass, 0.1)
    # (the report above has to ARRIVE for the pilot to be live here: the one
    # from before the setup is 1.5 s good, and the setup is not timed)
    await wait_for(lambda: entry.runtime_data.pilot_state == mode,
                   what="the fresh pilot report mirrored")
    assert entry.runtime_data.pilot_state == mode
    assert await call_err(hass, DOMAIN, service, data) == SK_PREFIX + STATE_UNKNOWN
    await settle(hass, 0.3)
    assert entry.runtime_data.pilot_state is None
    assert boat.sk.get_self_path("steering.autopilot.state.value") == mode
    assert len(requests(boat, path)) == 1 and boat.pilot.commands == []


@pytest.mark.parametrize(("service", "data", "path", "mode", "refusal"), REFUSABLE,
                         ids=REFUSABLE_IDS)
async def test_the_second_request_is_not_sent_to_a_pilot_that_left_the_mode_during_the_wait(
    hass: HomeAssistant, boat, monkeypatch, service, data, path, mode, refusal
) -> None:
    """Refused once; during the wait Standby is pressed at the p70 (no disengage of ours)."""
    monkeypatch.setattr(signalk, "PLUGIN_RETRY_WAIT", 0.6)
    in_mode(boat, mode)
    live(boat)
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    refuse(boat, path, refusal)
    waiting = hass.async_create_task(call_err(hass, DOMAIN, service, data))
    await wait_for(lambda: len(requests(boat, path)) == 1 and engine._mirror_waiters,
                   what="the command waiting to ask again")
    p70(boat, "standby")
    assert await asyncio.wait_for(waiting, 3.0) == (
        SK_PREFIX + f"Pilot is in 'standby' — {NEEDS[service]}"
    )
    await settle(hass, 0.8)
    assert len(requests(boat, path)) == 1 and boat.pilot.commands == []
    assert boat.pilot.state == "standby"


async def test_a_run_of_nudges_is_given_one_retry_in_all(hass: HomeAssistant, boat) -> None:
    """+20 is two keys: the first is refused once, the second is refused too."""
    in_auto(boat, 100.0)
    live(boat)
    await setup_sk(hass, boat)
    refuse(boat, ADJUST, "Autopilot not in auto or wind mode", which=(1, 3))
    msg = await call_err(hass, DOMAIN, "adjust_heading", {"degrees": 20})
    assert msg == SK_PREFIX + (
        "applied 1 of 2 keypresses (+10 of +20 deg): "
        "Autopilot command failed: Autopilot not in auto or wind mode"
    )
    await settle(hass, 1.3)
    assert requests(boat, ADJUST) == [10, 10, 10]
    assert boat.pilot.keys() == ["+10"]


async def test_a_refusal_is_final_when_the_pilot_has_left_the_mode(hass: HomeAssistant,
                                                                  boat) -> None:
    """The plugin is right: the pilot went to Standby as the key arrived. No second try."""
    in_auto(boat, 100.0)
    await setup_sk(hass, boat)

    def handler(context, path, value, cb):
        boat.pilot.p70_set_mode("standby")
        return {"message": "Autopilot not in auto or wind mode",
                "state": "COMPLETED", "statusCode": 400}

    boat.sk.register_put_handler(ADJUST, boat.plugin.SOURCE, handler)
    t0 = time.monotonic()
    msg = await call_err(hass, DOMAIN, "adjust_heading", {"degrees": 1})
    assert time.monotonic() - t0 < 0.5
    assert msg == SK_PREFIX + FAILED + "Autopilot not in auto or wind mode"
    await settle(hass, 1.3)
    assert requests(boat, ADJUST) == [1]


@pytest.mark.parametrize(
    "answer",
    [
        # another command's refusal, the plugin's other 400s, a handler that threw
        {"message": "Autopilot not in auto mode", "statusCode": 400},
        {"message": "Autopilot not in wind vane mode", "statusCode": 400},
        {"message": "Invalid adjustment: 1", "statusCode": 400},
        {"message": "Autopilot not in auto or wind mode ", "statusCode": 400},
        {"message": "Autopilot not in auto or wind mode", "statusCode": 500},
        {"statusCode": 400},
    ],
    ids=["other-command", "wind-vane", "invalid", "not-exact", "status-500", "no-message"],
)
async def test_no_other_answer_is_asked_twice(hass: HomeAssistant, boat, answer) -> None:
    in_auto(boat, 100.0)
    live(boat)
    await setup_sk(hass, boat)
    boat.sk.register_put_handler(
        ADJUST, boat.plugin.SOURCE,
        lambda context, path, value, cb: {"state": "COMPLETED", **answer},
    )
    t0 = time.monotonic()
    msg = await call_err(hass, DOMAIN, "adjust_heading", {"degrees": 1})
    assert time.monotonic() - t0 < 0.5
    assert msg == SK_PREFIX + FAILED + answer.get("message", f"HTTP {answer['statusCode']}")
    await settle(hass, 1.3)
    assert requests(boat, ADJUST) == [1]
    assert boat.pilot.commands == []


async def test_a_timeout_is_never_asked_twice(hass: HomeAssistant, boat, monkeypatch,
                                             fast_reconnect) -> None:
    """Neither a keypress that is not acknowledged nor a course change left unanswered."""
    monkeypatch.setattr(signalk, "KEYPRESS_TIMEOUT", 0.4)
    monkeypatch.setattr(signalk, "HTTP_TIMEOUT", 0.4)
    in_auto(boat, 100.0)
    live(boat)
    entry = await setup_sk(hass, boat)

    async def hook(request: web.Request):
        if request.method == "PUT":
            await asyncio.sleep(1.0)
            return web.json_response(
                {"state": "COMPLETED", "statusCode": 400,
                 "message": "Autopilot not in auto mode"}, status=400)
        return None

    boat.sk.http_hook = hook
    msg = await call_err(hass, DOMAIN, "set_heading", {"heading": 235})
    assert msg.startswith(SK_PREFIX + "Signal K request failed: no answer within"), msg
    await settle(hass, 1.6)
    assert len([e for e in boat.sk.http_log if e["method"] == "PUT"]) == 1

    boat.sk.ws_put_hook = lambda message: True         # swallowed, never answered
    msg = await call_err(hass, DOMAIN, "adjust_heading", {"degrees": 1})
    assert msg.startswith(SK_PREFIX + "Signal K did not acknowledge the keypress"), msg
    await wait_for(lambda: entry.runtime_data.connected, what="stream back")
    await settle(hass, 1.3)
    assert ws_puts(boat, ADJUST) == [1]
    assert boat.pilot.commands == []


# --------------------------------------------------------------------------- disengage's target


def stray_warnings(caplog) -> list[str]:
    return [m for m in integration_log(caplog, logging.WARNING)
            if "matches no loaded autopilot remote" in m]


async def test_disengage_for_a_remote_that_is_not_there_goes_to_every_loaded_remote(
    hass: HomeAssistant, boat, caplog
) -> None:
    """An automation holds the id of an entry that was deleted and added again.

    Its Standby must not be lost: it goes to every loaded remote, and the log
    names the id once. Only with no remote loaded is there an error.
    """
    other = Boat()
    await other.start()
    try:
        boat.plugin.verify_interval = other.plugin.verify_interval = 0.2
        in_auto(boat)
        in_auto(other, 200.0)
        live(boat)
        live(other)
        first = await setup_sk(hass, boat)
        second = await setup_sk(hass, other, title="Tender pilot")
        foreign = MockConfigEntry(domain="other_integration", title="Something else")
        foreign.add_to_hass(hass)

        sent = 0
        for stray in ("0123456789abcdef0123456789abcdef", foreign.entry_id, ["a", "list"], 42):
            caplog.clear()
            await call(hass, DOMAIN, "disengage", {"config_entry_id": stray})
            sent += 1
            assert boat.pilot.state == other.pilot.state == "standby", stray
            assert rest_puts(boat, PATH_STATE) == rest_puts(other, PATH_STATE) == (
                ["standby"] * sent
            )
            warnings = stray_warnings(caplog)
            assert len(warnings) == 1, warnings
            assert f"config_entry_id '{stray}'" in warnings[0]
            assert "Autopilot remote (Signal K), Tender pilot (Signal K)" in warnings[0]
            boat.pilot.p70_set_mode("auto")
            other.pilot.p70_set_mode("auto")
            await settle(hass, 0.2)

        # an id that IS a loaded remote: that one alone, and no warning
        caplog.clear()
        await call(hass, DOMAIN, "disengage", {"config_entry_id": first.entry_id})
        assert (boat.pilot.state, other.pilot.state) == ("standby", "auto")
        assert stray_warnings(caplog) == []

        # a remote that exists but is not loaded: the ones that are
        boat.pilot.p70_set_mode("auto")
        await settle(hass, 0.2)
        assert await hass.config_entries.async_unload(second.entry_id)
        await hass.async_block_till_done()
        before = len(other.sk.put_log)
        caplog.clear()
        await call(hass, DOMAIN, "disengage", {"config_entry_id": second.entry_id})
        assert boat.pilot.state == "standby"
        assert len(other.sk.put_log) == before and other.pilot.state == "auto"
        warnings = stray_warnings(caplog)
        assert len(warnings) == 1 and f"config_entry_id '{second.entry_id}'" in warnings[0]

        # no remote loaded at all: nothing to send to, and it says so
        assert await hass.config_entries.async_unload(first.entry_id)
        await hass.async_block_till_done()
        before = len(boat.sk.put_log)
        for stray in ("0123456789abcdef0123456789abcdef", first.entry_id):
            with pytest.raises(ServiceValidationError) as info:
                await call(hass, DOMAIN, "disengage", {"config_entry_id": stray})
            assert str(info.value) == "No autopilot remote is configured and loaded"
        assert len(boat.sk.put_log) == before
    finally:
        for entry in hass.config_entries.async_entries(DOMAIN):
            await hass.config_entries.async_unload(entry.entry_id)
        await other.stop()
