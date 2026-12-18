"""Every service and entity action, against each realistic Signal K outcome."""

from __future__ import annotations

import asyncio
import logging
import math
import time

import pytest
import voluptuous as vol
from aiohttp import web
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from fake_signalk import PATH_STATE, PATH_TARGET
from helpers import (
    DOMAIN, LINK, LOCKED, NUMBER, PORT_1, PORT_10, SK_PREFIX, STBD_1, STBD_10, SWITCH,
    assert_keys_paced, capture_events, in_auto, integration_log, live, rest_puts, setup_sk,
    settle, st, wait_for, ws_puts,
)
from tcp_proxy import TcpProxy

ADJUST = "steering.autopilot.actions.adjustHeading"
TACK = "steering.autopilot.actions.tack"
ADVANCE = "steering.autopilot.actions.advanceWaypoint"

STATE_UNKNOWN = "pilot state unknown (no live data from the pilot)"
NO_HANDLER = (
    "Signal K has no handler for this command: is the signalk-autopilot plugin "
    "installed and enabled?"
)
NEED_NUDGE_MODE = "Pilot is in 'standby' — nudges need Auto or Wind mode (engage first)"
BUSY = "another course command is in progress; nothing was sent"
ABORTED = "stopped by a disengage command; nothing was sent"
NOT_CONFIRMED = "Standby was sent but is NOT confirmed: "
STATE_URL = "/signalk/v1/api/vessels/self/steering/autopilot/state"


async def stream_down(hass: HomeAssistant, boat, entry) -> None:
    """Take the stream away for good (REST keeps working)."""
    async def hook(request: web.Request):
        if request.path == "/signalk/v1/stream":
            return web.Response(status=503, text="stream unavailable")
        return None

    boat.sk.http_hook = hook
    await boat.sk.drop_ws()
    await wait_for(lambda: not entry.runtime_data.connected, what="stream down")
    await hass.async_block_till_done()


async def call(hass: HomeAssistant, domain: str, service: str, data: dict | None = None):
    await hass.services.async_call(domain, service, data or {}, blocking=True)


async def call_err(hass: HomeAssistant, domain: str, service: str, data: dict | None = None) -> str:
    """Call a service that is expected to fail; return what the user is shown."""
    with pytest.raises(HomeAssistantError) as info:
        await hass.services.async_call(domain, service, data or {}, blocking=True)
    return str(info.value)


def subscribes_only(boat) -> bool:
    """True if nothing but subscriptions was sent over the stream socket."""
    return all(set(m) == {"context", "subscribe"} for m in boat.sk.ws_message_log)


# --------------------------------------------------------------------------- engage / standby


async def test_switch_on_engages_auto_and_returns_when_the_pilot_confirms(
    hass: HomeAssistant, boat
) -> None:
    """PUT state=auto -> 202 PENDING. The pilot's own broadcast is the confirmation.

    The plugin only confirms on its 1 s tick; the call does not wait for it.
    """
    engaged = capture_events(hass, "datahub_autopilot_engaged")
    live(boat)
    await setup_sk(hass, boat)
    assert boat.plugin.verify_interval == 1.0
    t0 = time.monotonic()
    await call(hass, "switch", "turn_on", {"entity_id": SWITCH})
    elapsed = time.monotonic() - t0
    assert boat.pilot.commands == [("mode", "auto")]
    assert boat.pilot.state == "auto"
    assert boat.sk.put_log[0]["path"] == PATH_STATE
    assert boat.sk.put_log[0]["context"] == "vessels.self"
    assert boat.sk.put_log[0]["via"] == "rest"
    assert rest_puts(boat) == ["auto"]
    assert elapsed < 0.5, elapsed
    # the mirror already shows it: an immediately following nudge is not refused
    assert st(hass, SWITCH) == "on"
    await settle(hass, 0.1)
    assert len(engaged) == 1 and engaged[0].data["heading"] == 100
    # mode commands travel over REST: nothing but the subscription on the socket
    assert subscribes_only(boat)
    # ... and the plugin's own verdict, a second later, changes nothing
    await settle(hass, 1.3)
    assert boat.plugin.verify_results[-1]["statusCode"] == 200
    assert st(hass, SWITCH) == "on" and len(engaged) == 1


async def test_switch_off_puts_pilot_in_standby(hass: HomeAssistant, boat) -> None:
    boat.plugin.verify_interval = 0.2
    in_auto(boat)
    live(boat)
    await setup_sk(hass, boat)
    assert st(hass, SWITCH) == "on"
    await call(hass, "switch", "turn_off", {"entity_id": SWITCH})
    assert boat.pilot.commands == [("mode", "standby")]
    assert boat.pilot.state == "standby"
    assert st(hass, SWITCH) == "off"


async def test_engage_and_disengage_services(hass: HomeAssistant, boat) -> None:
    boat.plugin.verify_interval = 0.2
    await setup_sk(hass, boat)
    await call(hass, DOMAIN, "engage")
    assert boat.pilot.state == "auto"
    await call(hass, DOMAIN, "disengage")
    assert boat.pilot.state == "standby"
    assert rest_puts(boat, PATH_STATE) == ["auto", "standby"]
    assert ws_puts(boat) == []


async def test_engage_pending_then_failure_when_pilot_does_not_respond(
    hass: HomeAssistant, boat
) -> None:
    """Pilot ignores the mode command: the plugin gives up after 7 one-second checks."""
    boat.pilot.obeys_mode = False
    live(boat)
    await setup_sk(hass, boat)
    t0 = time.monotonic()
    msg = await call_err(hass, "switch", "turn_on", {"entity_id": SWITCH})
    elapsed = time.monotonic() - t0
    assert msg == (
        "Autopilot command failed: Did not receive change confirmation standby != auto"
    )
    assert 6.5 < elapsed < 9.5, elapsed
    assert st(hass, SWITCH) == "off"


async def test_engage_when_request_can_no_longer_be_polled(hass: HomeAssistant, boat) -> None:
    """Signal K forgets the request (restart mid-command): the pilot's broadcast decides.

    The pilot DID engage; the call succeeds although no poll ever answers.
    """
    boat.plugin.verify_interval = 0.2
    live(boat)
    await setup_sk(hass, boat)

    async def hook(request: web.Request):
        if request.path.startswith("/signalk/v1/requests/"):
            return web.Response(status=500, text="Unable to check request: not found")
        return None

    boat.sk.http_hook = hook
    t0 = time.monotonic()
    await call(hass, DOMAIN, "engage")
    assert time.monotonic() - t0 < 0.5
    assert boat.pilot.state == "auto"
    assert st(hass, SWITCH) == "on"


@pytest.mark.slow
async def test_engage_nobody_confirms_times_out_after_twelve_seconds(
    hass: HomeAssistant, boat
) -> None:
    """Neither the pilot's broadcast nor the plugin ever confirms: 'not confirmed'."""
    boat.pilot.obeys_mode = False
    live(boat)
    await setup_sk(hass, boat)

    async def hook(request: web.Request):
        if request.path.startswith("/signalk/v1/requests/"):
            return web.Response(status=500, text="Unable to check request: not found")
        return None

    boat.sk.http_hook = hook
    t0 = time.monotonic()
    msg = await call_err(hass, DOMAIN, "engage")
    elapsed = time.monotonic() - t0
    assert msg == (
        SK_PREFIX + "Autopilot command failed: 'auto' was not confirmed within 12 s "
        "(pilot state reads 'standby')"
    )
    assert 11.5 < elapsed < 13.5, elapsed
    assert rest_puts(boat, PATH_STATE) == ["auto"], "the command is sent once, never repeated"


async def test_engage_plugin_confirms_first_then_the_call_waits_for_the_mirror(
    hass: HomeAssistant, boat
) -> None:
    """The plugin says 200 before the stream has delivered the new mode.

    Returning now would let an immediately following nudge be refused for
    "pilot in standby": wait (up to 3 s) until the mirror shows it too.
    """
    boat.plugin.verify_interval = 0.2
    boat.pilot.obeys_mode = False             # this test moves the pilot by hand
    await setup_sk(hass, boat)
    task = hass.async_create_task(call(hass, DOMAIN, "engage"))
    await wait_for(lambda: rest_puts(boat, PATH_STATE) == ["auto"], what="PUT sent")
    t0 = time.monotonic()
    boat.pilot.state = "auto"
    boat.sk.set_value(PATH_STATE, "auto", pgn=65379, emit=False)   # server knows; stream is late
    await wait_for(lambda: boat.plugin.verify_results, what="plugin verdict")
    assert boat.plugin.verify_results[-1]["statusCode"] == 200
    await asyncio.sleep(1.0)
    assert not task.done(), "returned on the plugin's word while the mirror still read standby"
    boat.pilot.publish_state()                # the stream catches up
    await asyncio.wait_for(task, 1.0)
    assert time.monotonic() - t0 < 2.5
    assert st(hass, SWITCH) == "on"


async def test_engage_plugin_confirms_and_the_mirror_never_does(hass: HomeAssistant, boat) -> None:
    """... and after 3 s the plugin's 200 is taken as the answer."""
    boat.plugin.verify_interval = 0.2
    boat.pilot.obeys_mode = False
    await setup_sk(hass, boat)
    t0 = time.monotonic()
    task = hass.async_create_task(call(hass, DOMAIN, "engage"))
    await wait_for(lambda: rest_puts(boat, PATH_STATE) == ["auto"], what="PUT sent")
    boat.sk.set_value(PATH_STATE, "auto", pgn=65379, emit=False)
    await asyncio.wait_for(task, 6.0)         # success, no exception
    elapsed = time.monotonic() - t0
    assert 3.0 < elapsed < 4.5, elapsed


async def test_engage_with_unknown_pilot_state_sends_nothing(hass: HomeAssistant, boat) -> None:
    """No live pilot data: engaging blind is refused."""
    old = "2026-12-15T23:54:20.445Z"
    boat.sk.set_value(PATH_STATE, "standby", pgn=65379, timestamp=old)
    boat.pilot.powered = False
    await setup_sk(hass, boat)
    assert st(hass, SWITCH) == "unavailable"
    msg = await call_err(hass, DOMAIN, "engage")
    assert msg == SK_PREFIX + STATE_UNKNOWN
    assert boat.sk.put_log == [] and boat.pilot.commands == []


async def test_engage_when_already_in_auto_sends_nothing(hass: HomeAssistant, boat) -> None:
    in_auto(boat, 235.0)
    await setup_sk(hass, boat)
    await call(hass, DOMAIN, "engage")
    await call(hass, "switch", "turn_on", {"entity_id": SWITCH})
    assert boat.sk.put_log == [] and boat.pilot.commands == []
    assert round(boat.pilot.locked_deg) == 235


@pytest.mark.parametrize("mode", ["wind", "route"])
async def test_turn_on_while_already_engaged_does_not_change_the_pilot_mode(
    hass: HomeAssistant, boat, mode
) -> None:
    """The switch is already ON in Wind-vane / Track. switch.turn_on (an automation,
    a script, a voice 'turn on the autopilot') must not kick the pilot out of that
    mode into compass Auto: it is refused, and says why."""
    boat.plugin.verify_interval = 0.2
    in_auto(boat)
    boat.pilot.p70_set_mode(mode)
    await setup_sk(hass, boat)
    assert st(hass, SWITCH) == "on"
    with pytest.raises(ServiceValidationError) as info:
        await call(hass, "switch", "turn_on", {"entity_id": SWITCH})
    assert str(info.value) == f"already steering in {mode}; mode not changed"
    with pytest.raises(ServiceValidationError) as info:
        await call(hass, DOMAIN, "engage")
    assert str(info.value) == SK_PREFIX + f"already steering in {mode}; mode not changed"
    await settle(hass, 0.1)
    assert boat.pilot.state == mode, f"pilot was switched from {mode} to {boat.pilot.state}"
    assert boat.sk.put_log == [] and boat.pilot.commands == []


async def test_disengage_is_always_sent(hass: HomeAssistant, boat) -> None:
    """Standby is sent whatever the mirror says: already Standby, or nothing known."""
    boat.plugin.verify_interval = 0.2
    await setup_sk(hass, boat)
    assert st(hass, SWITCH) == "off"
    await call(hass, DOMAIN, "disengage")     # the mirror says Standby already
    assert rest_puts(boat, PATH_STATE) == ["standby"]
    assert boat.pilot.commands == [("mode", "standby")]


async def test_disengage_with_a_blind_mirror_is_not_confirmed_by_the_plugin(
    hass: HomeAssistant, boat
) -> None:
    """Pilot data not live (here: two days old) and the pilot silent.

    Standby is still sent. The plugin answers 200, because it compares with
    Signal K's cache, which never expires and here still says "standby". That
    is not the pilot speaking: the call must not report Standby as done.
    """
    boat.plugin.verify_interval = 0.1
    old = "2026-12-15T23:54:20.445Z"
    boat.sk.set_value(PATH_STATE, "standby", pgn=65379, timestamp=old)
    boat.pilot.powered = False                # nothing hears the command
    await setup_sk(hass, boat)
    assert st(hass, SWITCH) == "unavailable"

    t0 = time.monotonic()
    msg = await call_err(hass, DOMAIN, "disengage")
    elapsed = time.monotonic() - t0
    assert msg == SK_PREFIX + NOT_CONFIRMED + (
        "Signal K has no live data from the pilot, check the p70"
    )
    assert rest_puts(boat, PATH_STATE) == ["standby"], "Standby is sent regardless"
    assert boat.pilot.commands == [("mode", "standby")]
    assert boat.plugin.verify_results[-1]["statusCode"] == 200, "the plugin did confirm it"
    assert 2.5 < elapsed < 6.0, elapsed
    assert st(hass, SWITCH) == "unavailable"

    # Signal K's model changed without a new report (same old timestamp): still not the pilot
    boat.sk.set_value(PATH_STATE, "auto", pgn=65379, timestamp=old, emit=False)
    task = hass.async_create_task(call_err(hass, DOMAIN, "disengage"))
    await wait_for(lambda: rest_puts(boat, PATH_STATE) == ["standby"] * 2, what="PUT sent")
    boat.sk.set_value(PATH_STATE, "standby", pgn=65379, timestamp=old, emit=False)
    msg = await asyncio.wait_for(task, 6.0)
    assert msg == SK_PREFIX + NOT_CONFIRMED + (
        "Signal K has no live data from the pilot, check the p70"
    )

    # the plugin never sees it: its failure is the answer
    boat.sk.set_value(PATH_STATE, "auto", pgn=65379, timestamp=old, emit=False)
    msg = await call_err(hass, DOMAIN, "disengage")
    assert msg == SK_PREFIX + (
        "Autopilot command failed: Did not receive change confirmation auto != standby"
    )
    assert rest_puts(boat, PATH_STATE) == ["standby"] * 3


async def test_disengage_with_a_blind_mirror_succeeds_on_the_pilots_own_report(
    hass: HomeAssistant, boat
) -> None:
    """Blind (old data), then the pilot answers the command: that is a confirmation."""
    boat.plugin.verify_interval = 0.1
    old = "2026-12-15T23:54:20.445Z"
    boat.pilot.state = "auto"
    boat.sk.set_value(PATH_STATE, "auto", pgn=65379, timestamp=old)
    boat.pilot.powered = False
    await setup_sk(hass, boat)
    assert st(hass, SWITCH) == "unavailable"
    boat.pilot.powered = True                 # it is listening again
    t0 = time.monotonic()
    await call(hass, DOMAIN, "disengage")
    assert time.monotonic() - t0 < 1.5
    assert boat.pilot.state == "standby"
    assert st(hass, SWITCH) == "off"


async def test_disengage_is_not_confirmed_by_what_the_mirror_showed_before(
    hass: HomeAssistant, boat
) -> None:
    """The mirror reads Standby and is still fresh, but the pilot has just lost power.

    "Standby" on the screen from before the command is not an answer to it,
    and neither is the plugin's 200 (it reads the same cached value).
    """
    boat.plugin.verify_interval = 0.1
    await setup_sk(hass, boat)
    assert st(hass, SWITCH) == "off"          # Standby, reported a moment ago
    boat.pilot.powered = False
    msg = await call_err(hass, DOMAIN, "disengage")
    assert msg == SK_PREFIX + NOT_CONFIRMED + (
        "the pilot has not reported since the command, check the p70"
    )
    assert rest_puts(boat, PATH_STATE) == ["standby"]
    assert boat.plugin.verify_results[-1]["statusCode"] == 200


async def test_disengage_works_while_the_stream_is_down(hass: HomeAssistant, boat) -> None:
    """Commands are not gated on the WebSocket: Standby goes out over REST regardless.

    Its confirmation is then read over REST too: the pilot's own entry for the
    state must carry a newer report than the one Signal K held when the
    command went out.
    """
    boat.plugin.verify_interval = 0.1
    in_auto(boat)
    live(boat)
    entry = await setup_sk(hass, boat)
    await stream_down(hass, boat, entry)
    assert st(hass, LINK) == "off" and st(hass, SWITCH) == "unavailable"
    await call(hass, DOMAIN, "disengage")
    assert boat.pilot.state == "standby"
    reads = [e for e in boat.sk.http_log if e["method"] == "GET" and e["path"] == STATE_URL]
    assert len(reads) >= 2, "a baseline and at least one newer reading"
    # ... while every command that needs the pilot's live state is refused for it
    msg = await call_err(hass, DOMAIN, "advance_waypoint")
    assert msg == SK_PREFIX + STATE_UNKNOWN
    # ... and a keypress, which travels over the stream, could not be sent anyway
    with pytest.raises(HomeAssistantError) as info:
        await entry.runtime_data._async_ws_put(ADVANCE, 1)
    assert str(info.value) == (
        f"Not connected to Signal K at 127.0.0.1:{boat.sk.port} — nothing was sent"
    )
    assert ws_puts(boat) == []


async def test_disengage_while_the_stream_is_down_is_not_confirmed_by_the_cache(
    hass: HomeAssistant, boat
) -> None:
    """Stream down AND the pilot silent, "standby" being the last thing Signal K heard.

    Over REST the top-level value is the plugin's echo of the state and the
    pilot's own entry is as old as it was before the command: no confirmation.
    """
    boat.plugin.verify_interval = 0.1
    live(boat)                                # in Standby, talking
    entry = await setup_sk(hass, boat)
    await settle(hass, 0.3)
    await stream_down(hass, boat, entry)
    await boat.pilot.stop_broadcast()
    boat.pilot.powered = False                # the pilot has lost power
    await asyncio.sleep(0.2)                  # (the plugin's last echo is out)
    msg = await call_err(hass, DOMAIN, "disengage")
    assert msg == SK_PREFIX + NOT_CONFIRMED + (
        "Signal K has no live data from the pilot, check the p70"
    )
    assert rest_puts(boat, PATH_STATE) == ["standby"]
    assert boat.plugin.verify_results[-1]["statusCode"] == 200

    # the plugin's echo alone moving on (newer timestamp, no bus data) changes nothing
    task = hass.async_create_task(call_err(hass, DOMAIN, "disengage"))
    await wait_for(lambda: rest_puts(boat, PATH_STATE) == ["standby"] * 2, what="PUT sent")
    await asyncio.sleep(0.3)
    boat.sk.set_value(PATH_STATE, "standby", ref="raymarineN2K", n2k=False, emit=False)
    msg = await asyncio.wait_for(task, 6.0)
    assert msg == SK_PREFIX + NOT_CONFIRMED + (
        "Signal K has no live data from the pilot, check the p70"
    )


async def test_disengage_while_the_stream_is_down_reports_a_pilot_still_steering(
    hass: HomeAssistant, boat
) -> None:
    """Stream down, the pilot keeps reporting Auto after the command: say so."""
    boat.plugin.verify_interval = 0.1
    in_auto(boat)
    live(boat)
    entry = await setup_sk(hass, boat)
    await stream_down(hass, boat, entry)
    boat.pilot.obeys_mode = False
    msg = await call_err(hass, DOMAIN, "disengage")
    assert msg == SK_PREFIX + (
        "Autopilot command failed: Did not receive change confirmation auto != standby"
    )
    assert boat.pilot.state == "auto"


async def test_disengage_plugin_says_ok_while_the_pilot_keeps_reporting_auto(
    hass: HomeAssistant, boat
) -> None:
    """The plugin's 200 against a pilot that goes on reporting Auto: not confirmed."""
    in_auto(boat)
    live(boat)
    await setup_sk(hass, boat)
    boat.sk.register_put_handler(
        PATH_STATE, boat.plugin.SOURCE,
        lambda context, path, value, cb: {"state": "COMPLETED", "statusCode": 200},
    )
    t0 = time.monotonic()
    msg = await call_err(hass, DOMAIN, "disengage")
    assert msg == SK_PREFIX + NOT_CONFIRMED + "the pilot still reports 'auto', check the p70"
    assert 2.5 < time.monotonic() - t0 < 5.0
    assert st(hass, SWITCH) == "on"


async def test_disengage_is_never_rejected_for_its_data(hass: HomeAssistant, boat) -> None:
    """Standby must go out whatever an automation passes along with it.

    A target or entity_id (the v2.0.0 service had no schema), an extra key, a
    config_entry_id that is null or empty (a template that rendered to
    nothing): none of them may keep the command from being sent.
    """
    boat.plugin.verify_interval = 0.2
    in_auto(boat)
    live(boat)
    entry = await setup_sk(hass, boat)
    cases = (
        {"entity_id": SWITCH},
        {"now": True},
        {"config_entry_id": None},
        {"config_entry_id": ""},
        {"config_entry_id": entry.entry_id, "reason": "squall", "device_id": ["x"]},
    )
    for data in cases:
        boat.pilot.p70_set_mode("auto")
        await wait_for(lambda: st(hass, SWITCH) == "on", what="switch on")
        await settle(hass, 0.1)
        assert st(hass, SWITCH) == "on"
        await call(hass, DOMAIN, "disengage", data)
        assert boat.pilot.state == "standby", data
    boat.pilot.p70_set_mode("auto")
    await settle(hass, 0.1)
    await hass.services.async_call(DOMAIN, "disengage", {}, blocking=True,
                                   target={"entity_id": SWITCH})
    assert boat.pilot.state == "standby"
    assert rest_puts(boat, PATH_STATE) == ["standby"] * (len(cases) + 1)
    # an id that names no remote (of whatever type) does not lose the Standby either:
    # see test_13_refusals.py for the warning and for several remotes
    strays = ("no-such-entry", ["no-such-entry"], 7)
    for stray in strays:
        boat.pilot.p70_set_mode("auto")
        await settle(hass, 0.1)
        await call(hass, DOMAIN, "disengage", {"config_entry_id": stray})
        assert boat.pilot.state == "standby", stray
    assert rest_puts(boat, PATH_STATE) == ["standby"] * (len(cases) + 1 + len(strays))
    # ... and the other services stay strict
    for service, data in (("engage", {"entity_id": SWITCH}), ("engage", {"config_entry_id": None}),
                          ("advance_waypoint", {"config_entry_id": None})):
        with pytest.raises(vol.Invalid):
            await hass.services.async_call(DOMAIN, service, data, blocking=True)


# --------------------------------------------------------------------------- nudges


@pytest.mark.parametrize(
    ("button", "key", "delta"),
    [(PORT_10, "-10", -10), (PORT_1, "-1", -1), (STBD_1, "+1", 1), (STBD_10, "+10", 10)],
)
async def test_buttons_send_the_expected_keystroke(hass: HomeAssistant, boat, button, key,
                                                  delta) -> None:
    """One press, one Signal K `put` over the stream socket, one key on the bus."""
    in_auto(boat, 100.0)
    await setup_sk(hass, boat)
    await call(hass, "button", "press", {"entity_id": button})
    assert boat.pilot.keys() == [key]
    assert ws_puts(boat, ADJUST) == [delta]
    assert type(ws_puts(boat, ADJUST)[0]) is int
    assert rest_puts(boat) == [], "a keypress must never travel over REST"
    (message,) = [m for m in boat.sk.ws_message_log if "put" in m]
    assert set(message) == {"context", "requestId", "put"}
    assert message["context"] == "vessels.self"
    assert message["put"] == {"path": ADJUST, "value": delta}
    assert len(message["requestId"]) == 36
    await wait_for(lambda: round(boat.pilot.locked_deg) == 100 + delta, what="pilot turned")


@pytest.mark.parametrize(
    ("degrees", "keys"),
    [
        (25, ["+10", "+10"] + ["+1"] * 5),
        (-13, ["-10", "-1", "-1", "-1"]),
        (1, ["+1"]),
        (-10, ["-10"]),
        (9, ["+1"] * 9),
        (-1.4, ["-1"]),
        (0, []),
        # whole numbers given as floats (what the services UI and templates send)
        (10.0, ["+10"]),
        (-3.0, ["-1"] * 3),
        # fractions: nearest whole degree, halves away from zero
        (0.5, ["+1"]),
        (-0.5, ["-1"]),
        (0.6, ["+1"]),
        (1.5, ["+1"] * 2),
        (2.5, ["+1"] * 3),
        (-2.5, ["-1"] * 3),
        (10.5, ["+10", "+1"]),
        (9.4, ["+1"] * 9),
    ],
)
async def test_adjust_heading_decomposes_into_keypresses(hass: HomeAssistant, boat, key_sends,
                                                        degrees, keys) -> None:
    in_auto(boat, 100.0)
    await setup_sk(hass, boat)
    t0 = time.monotonic()
    await call(hass, DOMAIN, "adjust_heading", {"degrees": degrees})
    elapsed = time.monotonic() - t0
    assert boat.pilot.keys() == keys
    assert rest_puts(boat) == []
    if len(keys) > 1:
        assert elapsed >= 0.3 * (len(keys) - 1) - 0.05
        assert_keys_paced(key_sends, len(keys))
    await settle(hass, 0.1)
    assert round(boat.pilot.locked_deg) == (100 + sum(int(key) for key in keys)) % 360


@pytest.mark.parametrize("degrees", [0.4, -0.4, 0.49, -0.001])
async def test_adjust_heading_that_rounds_to_nothing_is_refused(hass: HomeAssistant, boat,
                                                               degrees) -> None:
    """Less than half a degree is no keypress: the call must not report success."""
    in_auto(boat, 100.0)
    await setup_sk(hass, boat)
    with pytest.raises(ServiceValidationError) as info:
        await hass.services.async_call(
            DOMAIN, "adjust_heading", {"degrees": degrees}, blocking=True
        )
    assert str(info.value) == SK_PREFIX + (
        f"An adjustment of {degrees:g}° is less than half a degree: the pilot steps "
        "in whole degrees, so nothing was sent"
    )
    assert boat.sk.put_log == [] and subscribes_only(boat)
    assert round(boat.pilot.locked_deg) == 100


async def test_adjust_heading_180_is_eighteen_presses(hass: HomeAssistant, boat) -> None:
    in_auto(boat, 100.0)
    live(boat)
    await setup_sk(hass, boat)
    await call(hass, DOMAIN, "adjust_heading", {"degrees": 180})
    assert boat.pilot.keys() == ["+10"] * 18
    await settle(hass, 0.1)
    assert round(boat.pilot.locked_deg) == 280


async def test_concurrent_adjustments_all_arrive(hass: HomeAssistant, boat, key_sends) -> None:
    """Three at once: every key arrives, and the sequences do not interleave."""
    in_auto(boat, 100.0)
    await setup_sk(hass, boat)
    await asyncio.gather(
        call(hass, DOMAIN, "adjust_heading", {"degrees": 12}),
        call(hass, DOMAIN, "adjust_heading", {"degrees": -3}),
        call(hass, "button", "press", {"entity_id": STBD_10}),
    )
    keys = boat.pilot.keys()
    assert sorted(keys) == sorted(["+10", "+1", "+1", "-1", "-1", "-1", "+10"])
    joined = " ".join(keys)
    assert "+10 +1 +1" in joined and "-1 -1 -1" in joined, f"sequences interleaved: {keys}"
    # 0.3 s between ANY two keys, also where one sequence follows another
    assert_keys_paced(key_sends, len(keys))
    await settle(hass, 0.1)
    assert round(boat.pilot.locked_deg) == 119


async def test_quick_taps_are_spaced_like_the_presses_of_one_sequence(hass: HomeAssistant,
                                                                   boat, key_sends) -> None:
    """Three taps on +1 and a tack, fired together: sent 0.3 s apart."""
    in_auto(boat, 100.0)
    await setup_sk(hass, boat)
    t0 = time.monotonic()
    await asyncio.gather(
        call(hass, "button", "press", {"entity_id": STBD_1}),
        call(hass, "button", "press", {"entity_id": STBD_1}),
        call(hass, "button", "press", {"entity_id": STBD_1}),
        call(hass, DOMAIN, "tack", {"direction": "port"}),
    )
    assert sorted(boat.pilot.keys()) == ["+1", "+1", "+1", "-1-10"]
    assert len(boat.sk.put_log) == 4
    assert_keys_paced(key_sends, 4)
    # ... and a lone press is not delayed
    await asyncio.sleep(0.35)
    t0 = time.monotonic()
    await call(hass, "button", "press", {"entity_id": STBD_1})
    assert time.monotonic() - t0 < 0.15


async def test_nudges_are_refused_locally_when_not_engaged(hass: HomeAssistant, boat) -> None:
    await setup_sk(hass, boat)
    msg = await call_err(hass, DOMAIN, "adjust_heading", {"degrees": 10})
    assert msg == SK_PREFIX + NEED_NUDGE_MODE
    # an unavailable button is skipped by Home Assistant: no error, no command
    await hass.services.async_call("button", "press", {"entity_id": STBD_10}, blocking=True)
    assert boat.sk.put_log == []
    assert subscribes_only(boat)


async def test_nudge_with_unknown_pilot_state_sends_nothing(hass: HomeAssistant, boat,
                                                           short_stale) -> None:
    in_auto(boat)
    await setup_sk(hass, boat)
    await wait_for(lambda: st(hass, SWITCH) == "unavailable", timeout=4, what="stale")
    for service, data in (("adjust_heading", {"degrees": 10}), ("tack", {"direction": "port"}),
                          ("set_heading", {"heading": 120})):
        assert await call_err(hass, DOMAIN, service, data) == SK_PREFIX + STATE_UNKNOWN
    assert boat.sk.put_log == [] and boat.pilot.commands == []


async def test_nudge_rejected_by_plugin_is_reported(hass: HomeAssistant, boat) -> None:
    """HA's mirror says Auto, Signal K's own state says Standby -> plugin's 400 is shown.

    Asked once more a second later (the plugin's view can lag a mode change),
    and when it refuses again the error adds what the pilot itself reports.
    """
    in_auto(boat)
    await setup_sk(hass, boat)
    boat.sk.set_value(PATH_STATE, "standby", emit=False)
    t0 = time.monotonic()
    msg = await call_err(hass, "button", "press", {"entity_id": PORT_1})
    assert 1.0 <= time.monotonic() - t0 < 1.6
    assert msg == (
        "Autopilot command failed: Autopilot not in auto or wind mode "
        "(refused twice; pilot state reads 'auto')"
    )
    assert ws_puts(boat, ADJUST) == [-1, -1], "asked twice, never a third time"
    assert boat.pilot.keys() == []


async def test_multi_press_partial_failure_says_how_much_was_applied(hass: HomeAssistant,
                                                                    boat) -> None:
    """adjust_heading +30 where the 2nd of 3 presses fails.

    The pilot has already turned 10°. The error shown must say so; otherwise
    the natural reaction (repeat the +30) over-rotates the boat to +40.
    """
    in_auto(boat, 100.0)
    await setup_sk(hass, boat)
    seen = {"n": 0}

    def hook(message: dict) -> bool:
        seen["n"] += 1
        if seen["n"] == 2:
            # Signal K's own model reads Standby from here on: the plugin refuses
            boat.sk.set_value(PATH_STATE, "standby", emit=False)
        return False

    boat.sk.ws_put_hook = hook
    msg = await call_err(hass, DOMAIN, "adjust_heading", {"degrees": 30})
    await settle(hass, 0.1)
    assert boat.pilot.keys() == ["+10"]
    assert round(boat.pilot.locked_deg) == 110
    assert msg == SK_PREFIX + (
        "applied 1 of 3 keypresses (+10 of +30 deg): "
        "Autopilot command failed: Autopilot not in auto or wind mode "
        "(refused twice; pilot state reads 'auto')"
    )
    # the refused press was offered once more (the plugin sent neither), the third never
    assert ws_puts(boat, ADJUST) == [10, 10, 10], "the sequence stops at the first failure"
    answers = [r["statusCode"] for c in boat.sk.ws_clients for r in c.sent if "requestId" in r]
    assert answers == [200, 400, 400]


async def test_multi_press_stops_when_the_pilot_leaves_auto(hass: HomeAssistant, boat) -> None:
    """The crew presses STANDBY on the p70 in the middle of a -120 sequence.

    Before EVERY press the live pilot state is checked again.
    """
    in_auto(boat, 200.0)
    live(boat)
    await setup_sk(hass, boat)
    task = hass.async_create_task(call_err(hass, DOMAIN, "adjust_heading", {"degrees": -120}))
    await wait_for(lambda: len(boat.pilot.keys()) == 3, what="three presses out")
    boat.pilot.p70_set_mode("standby")
    msg = await asyncio.wait_for(task, 3.0)
    assert msg == SK_PREFIX + "applied 3 of 12 keypresses (-30 of -120 deg): " + NEED_NUDGE_MODE
    assert boat.pilot.keys() == ["-10"] * 3
    await settle(hass, 0.5)
    assert boat.pilot.keys() == ["-10"] * 3, "a key was sent after the pilot left Auto"


async def test_multi_press_stops_when_pilot_data_goes_stale(hass: HomeAssistant, boat,
                                                           short_stale) -> None:
    """The pilot's data stops arriving mid-sequence: do not keep pressing blind."""
    in_auto(boat, 100.0)
    await setup_sk(hass, boat)
    boat.pilot.publish_all()                  # fresh for 1.5 s from now
    msg = await call_err(hass, DOMAIN, "adjust_heading", {"degrees": 90})
    applied = len(boat.pilot.keys())
    assert 3 <= applied <= 6, applied
    assert msg == SK_PREFIX + (
        f"applied {applied} of 9 keypresses (+{applied * 10} of +90 deg): " + STATE_UNKNOWN
    )


async def test_disengage_stops_a_running_nudge_sequence(hass: HomeAssistant, boat) -> None:
    """Standby during a long sequence: it goes out at once and no further key follows."""
    boat.plugin.verify_interval = 0.2
    in_auto(boat, 200.0)
    live(boat)
    await setup_sk(hass, boat)
    nudge = hass.async_create_task(call_err(hass, DOMAIN, "adjust_heading", {"degrees": 120}))
    await wait_for(lambda: len(boat.pilot.keys()) == 2, what="two presses out")
    boat.pilot.obeys_mode = False             # the pilot itself stays in Auto: only the
    t0 = time.monotonic()                     # abort can stop the sequence
    standby = hass.async_create_task(call_err(hass, DOMAIN, "disengage"))
    await wait_for(lambda: rest_puts(boat, PATH_STATE) == ["standby"], timeout=0.25,
                   what="standby PUT sent without waiting for the sequence")
    assert time.monotonic() - t0 < 0.25
    msg = await asyncio.wait_for(nudge, 2.0)
    assert msg == SK_PREFIX + (
        "applied 2 of 12 keypresses (+20 of +120 deg): stopped by a disengage command"
    )
    keys_at_standby = list(boat.pilot.keys())
    assert keys_at_standby == ["+10", "+10"]
    await asyncio.wait_for(standby, 10.0)
    assert boat.pilot.keys() == keys_at_standby, "a key was sent after the disengage"
    # a nudge queued behind the stopped one is dropped too, a NEW one works
    await call(hass, DOMAIN, "adjust_heading", {"degrees": 1})
    assert boat.pilot.keys() == ["+10", "+10", "+1"]


async def test_disengage_drops_nudges_waiting_for_their_turn(hass: HomeAssistant, boat) -> None:
    boat.plugin.verify_interval = 0.2
    in_auto(boat, 200.0)
    live(boat)
    await setup_sk(hass, boat)
    boat.pilot.obeys_mode = False
    first = hass.async_create_task(call_err(hass, DOMAIN, "adjust_heading", {"degrees": 50}))
    second = hass.async_create_task(call_err(hass, DOMAIN, "adjust_heading", {"degrees": -3}))
    await wait_for(lambda: len(boat.pilot.keys()) == 1, what="first press out")
    standby = hass.async_create_task(call_err(hass, DOMAIN, "disengage"))
    assert await asyncio.wait_for(first, 2.0) == SK_PREFIX + (
        "applied 1 of 5 keypresses (+10 of +50 deg): stopped by a disengage command"
    )
    assert await asyncio.wait_for(second, 2.0) == SK_PREFIX + "stopped by a disengage command"
    await asyncio.wait_for(standby, 10.0)
    assert boat.pilot.keys() == ["+10"]


@pytest.mark.parametrize("standby_fails", [False, True], ids=["standby-ok", "standby-fails"])
@pytest.mark.parametrize(
    ("service", "data"),
    [("tack", {"direction": "port"}), ("set_heading", {"heading": 300})],
)
async def test_disengage_drops_a_tack_or_course_change_waiting_behind_a_nudge_run(
    hass: HomeAssistant, boat, service, data, standby_fails
) -> None:
    """A tack / set_heading ordered BEFORE the Standby must not be carried out after it.

    It waits for a running nudge sequence; the disengage stops that sequence
    and with it everything queued behind it. Where the Standby itself fails
    (here: HTTP 500) the mirror goes on reading Auto, so nothing but the
    abort mark keeps the queued turn from going out.
    """
    boat.plugin.verify_interval = 0.2
    in_auto(boat, 200.0)
    live(boat)
    await setup_sk(hass, boat)
    if standby_fails:
        async def hook(request: web.Request):
            if request.method == "PUT" and request.path == STATE_URL:
                return web.Response(status=500, text="handler exploded")
            return None

        boat.sk.http_hook = hook
    nudge = hass.async_create_task(call_err(hass, DOMAIN, "adjust_heading", {"degrees": 50}))
    await wait_for(lambda: len(boat.pilot.keys()) == 1, what="first press out")
    queued = hass.async_create_task(call_err(hass, DOMAIN, service, data))
    await asyncio.sleep(0.05)
    if standby_fails:
        assert await call_err(hass, DOMAIN, "disengage") == SK_PREFIX + (
            "Autopilot command failed: HTTP 500"
        )
    else:
        await call(hass, DOMAIN, "disengage")
    assert await asyncio.wait_for(nudge, 2.0) == SK_PREFIX + (
        "applied 1 of 5 keypresses (+10 of +50 deg): stopped by a disengage command"
    )
    assert await asyncio.wait_for(queued, 2.0) == SK_PREFIX + ABORTED
    await settle(hass, 0.6)
    assert boat.pilot.keys() == ["+10"], "a key was sent after the disengage"
    assert rest_puts(boat, PATH_TARGET) == [], "a course was sent after the disengage"
    if standby_fails:
        # the pilot is still in Auto, and a command given AFTER the disengage works
        assert boat.pilot.state == "auto" and st(hass, SWITCH) == "on"
        await call(hass, DOMAIN, "tack", {"direction": "starboard"})
        assert boat.pilot.keys() == ["+10", "+1+10"]
    else:
        assert boat.pilot.state == "standby"


async def test_disengage_ends_a_course_change_waiting_for_its_confirmation(
    hass: HomeAssistant, boat
) -> None:
    """set_heading holds the sequence until the pilot reports the new lock (up to 10 s).

    A disengage ends that wait: whatever is queued behind it gets its turn to
    drop out, and the caller is told the course had already been sent.
    """
    boat.plugin.verify_interval = 0.2
    in_auto(boat, 100.0)
    live(boat)
    entry = await setup_sk(hass, boat)
    boat.pilot.obeys_heading = False
    course = hass.async_create_task(call_err(hass, DOMAIN, "set_heading", {"heading": 235}))
    await wait_for(lambda: rest_puts(boat, PATH_TARGET) == [235.0], what="course PUT sent")
    # That was the server's side: it has the request. The command is "waiting
    # for its confirmation" only once the reply has reached the engine; a
    # disengage before that ends it in another way, with another message.
    await wait_for(lambda: entry.runtime_data._mirror_waiters,
                   what="the course command waiting for the pilot's confirmation")
    queued = hass.async_create_task(call_err(hass, "button", "press", {"entity_id": STBD_10}))
    await asyncio.sleep(0.05)
    t0 = time.monotonic()
    await call(hass, DOMAIN, "disengage")
    assert await asyncio.wait_for(course, 1.0) == SK_PREFIX + (
        "stopped by a disengage command: the new course was sent to the pilot "
        "but not yet confirmed"
    )
    assert await asyncio.wait_for(queued, 1.0) == "stopped by a disengage command"
    assert time.monotonic() - t0 < 2.0
    assert boat.pilot.keys() == [] and boat.pilot.state == "standby"


async def test_course_command_does_not_wait_long_for_another_one(
    hass: HomeAssistant, boat, monkeypatch
) -> None:
    """A key must go out when it is pressed or not at all.

    set_heading holds the sequence while it waits for the pilot's confirmation
    (shortened here from 10 s to 4 s). A +10 tapped, or a tack ordered, in
    the meantime used to wait for all of it and then go out: a turn at a
    moment nobody chose. Now it gives up after 2 s and says nothing was sent.
    """
    from custom_components.datahub_autopilot import signalk

    monkeypatch.setattr(signalk, "TARGET_CONFIRM_TIMEOUT", 4.0)
    in_auto(boat, 100.0)
    live(boat)
    await setup_sk(hass, boat)
    boat.pilot.obeys_heading = False          # the confirmation never comes
    course = hass.async_create_task(call_err(hass, DOMAIN, "set_heading", {"heading": 235}))
    await wait_for(lambda: rest_puts(boat, PATH_TARGET) == [235.0], what="course PUT sent")
    t0 = time.monotonic()
    results = await asyncio.gather(
        call_err(hass, "button", "press", {"entity_id": STBD_10}),
        call_err(hass, DOMAIN, "tack", {"direction": "port"}),
        call_err(hass, DOMAIN, "set_heading", {"heading": 90}),
    )
    elapsed = time.monotonic() - t0
    assert results == [BUSY, SK_PREFIX + BUSY, SK_PREFIX + BUSY]
    assert 1.8 < elapsed < 2.6, elapsed
    msg = await asyncio.wait_for(course, 4.0)
    assert msg == SK_PREFIX + (
        "Autopilot command failed: the pilot did not confirm the new course "
        "(locked heading reads 100°)"
    )
    await settle(hass, 0.6)
    assert boat.pilot.keys() == [], "a key went out after its caller was told it had not"
    assert rest_puts(boat, PATH_TARGET) == [235.0]
    # with the sequence free again a press goes out at once
    t0 = time.monotonic()
    await call(hass, "button", "press", {"entity_id": STBD_10})
    assert time.monotonic() - t0 < 0.3
    assert boat.pilot.keys() == ["+10"]


async def test_keypress_that_is_never_acknowledged_times_out(hass: HomeAssistant, boat) -> None:
    """Signal K swallows the put: after 5 s the user is told it may have gone out."""
    in_auto(boat, 100.0)
    live(boat)
    entry = await setup_sk(hass, boat)
    boat.sk.ws_put_hook = lambda message: True
    t0 = time.monotonic()
    msg = await call_err(hass, "button", "press", {"entity_id": STBD_1})
    elapsed = time.monotonic() - t0
    assert 4.5 < elapsed < 6.0, elapsed
    assert msg == (
        "Signal K did not acknowledge the keypress within 5 s (timed out); "
        "it may or may not have been sent"
    )
    assert ws_puts(boat, ADJUST) == [1], "the put is sent once, never repeated"
    # that socket is given up at once: nothing else may be queued on it
    assert entry.runtime_data.connected is False
    await hass.async_block_till_done()
    assert st(hass, LINK) == "off" and st(hass, SWITCH) == "unavailable"


async def test_unacknowledged_keypress_cannot_arrive_late(hass: HomeAssistant, boat,
                                                         fast_reconnect, caplog) -> None:
    """The link stalls with a keypress on its way; later the link recovers.

    The user was told after 5 s that the key may not have been sent. Left on
    an open socket it would be delivered when the link comes back, and the
    pilot would turn minutes later. So the socket is reset (RST, not a normal
    close, which delivers what is queued): what was still on its way is gone.
    """
    in_auto(boat, 100.0)
    live(boat)
    proxy = TcpProxy(boat.sk.host, boat.sk.port)
    await proxy.start()
    try:
        entry = await setup_sk(hass, boat, port=proxy.port)
        engine = entry.runtime_data
        assert st(hass, SWITCH) == "on"
        proxy.hold_uplink()                   # nothing from HA reaches Signal K any more
        msg = await call_err(hass, "button", "press", {"entity_id": STBD_10})
        assert msg == (
            "Signal K did not acknowledge the keypress within 5 s (timed out); "
            "it may or may not have been sent"
        )
        assert engine.connected is False, "the stalled socket is still in use"
        # the one connection with data stuck on the link: the stream, with the keypress
        stuck = [c for c in proxy.connections if c.held]
        assert len(stuck) == 1, "the keypress never left Home Assistant"
        stream = stuck[0]
        await wait_for(lambda: stream.ending is not None, timeout=1.0, what="socket ended")
        assert stream.ending == "reset", "closed normally: queued data is still delivered"
        proxy.release_uplink()                # the link recovers
        await wait_for(lambda: engine.connected, timeout=5.0, what="reconnect")
        await settle(hass, 0.5)
        assert ws_puts(boat) == [] and boat.pilot.keys() == [], "the key arrived late"
        assert round(boat.pilot.locked_deg) == 100
        # the remote works again on the new connection
        await call(hass, "button", "press", {"entity_id": STBD_1})
        assert boat.pilot.keys() == ["+1"]
        warnings = integration_log(caplog, logging.WARNING)
        assert len(warnings) == 1 and (
            "disconnected (a keypress was not acknowledged within 5 s)" in warnings[0]
        ), warnings
    finally:
        await proxy.stop()


async def test_stream_lost_after_a_keypress_never_sends_it_twice(hass: HomeAssistant, boat,
                                                               fast_reconnect) -> None:
    """The key goes out, then the connection dies before the reply.

    Over REST aiohttp would silently re-send the PUT (it counts as idempotent)
    and the pilot would turn twice. Over the stream socket it is sent once and
    the user is told the outcome is unknown.
    """
    in_auto(boat, 100.0)
    live(boat)
    entry = await setup_sk(hass, boat)

    def hook(message: dict) -> bool:
        boat.pilot.cmd_key("+10")             # the plugin transmitted the key ...
        boat.sk.kill_ws()                     # ... and the reply never makes it
        return True

    boat.sk.ws_put_hook = hook
    msg = await call_err(hass, "button", "press", {"entity_id": STBD_10})
    assert msg == (
        "the Signal K stream closed before the keypress was acknowledged; "
        "it may or may not have been sent"
    )
    boat.sk.ws_put_hook = None
    await wait_for(lambda: entry.runtime_data.connected, what="reconnect")
    await settle(hass, 0.5)
    assert boat.pilot.keys() == ["+10"], "the keypress was repeated"
    assert len([m for m in boat.sk.ws_message_log if "put" in m]) == 1
    assert rest_puts(boat) == []
    assert round(boat.pilot.locked_deg) == 110


# --------------------------------------------------------------------------- absolute course


async def test_set_heading_succeeds_when_the_pilot_takes_the_new_course(hass: HomeAssistant,
                                                                       boat) -> None:
    """set_heading 235 against a pilot that reports with N2K resolution.

    The plugin confirms a target change with a strict float === between the
    radians it sent (235 * pi/180 = 4.101523742186674) and what the bus
    reports back (PGN 65360 has 0.0001 rad resolution -> 4.1015), so it
    answers 'Did not receive change confirmation' although the pilot is
    already steering 235°. The pilot's own broadcast is what counts.
    """
    in_auto(boat, 100.0)
    live(boat)
    await setup_sk(hass, boat)
    t0 = time.monotonic()
    await call(hass, DOMAIN, "set_heading", {"heading": 235})
    elapsed = time.monotonic() - t0
    assert rest_puts(boat, PATH_TARGET) == [235.0]
    assert ws_puts(boat) == []
    assert round(boat.pilot.locked_deg) == 235, "the fake pilot did not take the course"
    assert elapsed < 0.5, f"took {elapsed:.1f} s although the pilot answered at once"
    assert st(hass, NUMBER) == "235" and st(hass, LOCKED) == "235"
    # the plugin's wrong verdict arrives 7 s later and must not surface anywhere
    await wait_for(lambda: boat.plugin.verify_results, timeout=9, what="plugin verdict")
    assert boat.plugin.verify_results[-1]["statusCode"] == 400
    assert "Did not receive change confirmation" in boat.plugin.verify_results[-1]["message"]
    assert st(hass, NUMBER) == "235"


@pytest.mark.slow
async def test_set_heading_plugin_gives_up_before_the_pilot_reports(hass: HomeAssistant,
                                                                   boat) -> None:
    """The pilot reports its new lock after 8 s; the plugin said 'no confirmation' at 7 s.

    That verdict is wrong on a real pilot and is ignored: the call keeps
    watching the pilot until its own 10 s are up.
    """
    in_auto(boat, 100.0)
    live(boat)
    await setup_sk(hass, boat)
    boat.pilot.latency = 8.0
    t0 = time.monotonic()
    await call(hass, DOMAIN, "set_heading", {"heading": 235})
    elapsed = time.monotonic() - t0
    assert 7.9 < elapsed < 9.0, elapsed
    assert boat.plugin.verify_results[-1]["statusCode"] == 400
    assert st(hass, NUMBER) == "235"


@pytest.mark.slow
async def test_set_heading_not_confirmed_by_the_pilot(hass: HomeAssistant, boat) -> None:
    """The pilot ignores the course: after 10 s the error says what it still reads."""
    boat.pilot.obeys_heading = False
    in_auto(boat, 100.0)
    live(boat)
    await setup_sk(hass, boat)
    t0 = time.monotonic()
    msg = await call_err(hass, DOMAIN, "set_heading", {"heading": 235})
    elapsed = time.monotonic() - t0
    assert msg == SK_PREFIX + (
        "Autopilot command failed: the pilot did not confirm the new course "
        "(locked heading reads 100°)"
    )
    assert 9.5 < elapsed < 11.5, elapsed
    assert rest_puts(boat, PATH_TARGET) == [235.0], "sent once, never repeated"


async def test_set_heading_to_the_course_already_locked_succeeds(hass: HomeAssistant, boat) -> None:
    """Confirmation needs a report NEWER than the command, not a different value."""
    in_auto(boat, 235.0)
    live(boat)
    await setup_sk(hass, boat)
    await call(hass, DOMAIN, "set_heading", {"heading": 235})
    assert rest_puts(boat, PATH_TARGET) == [235.0]


async def test_set_heading_success_path_with_exact_echo(hass: HomeAssistant, boat) -> None:
    """Same call when the target is echoed bit-exact (what the plugin's own tests assume)."""
    boat.plugin.verify_interval = 0.2
    boat.pilot.echo_exact_target = True
    in_auto(boat, 100.0)
    live(boat)
    await setup_sk(hass, boat)
    await call(hass, DOMAIN, "set_heading", {"heading": 235})
    assert rest_puts(boat, PATH_TARGET) == [235.0]
    assert boat.pilot.commands[-1] == ("locked_heading", 235 * (math.pi / 180.0))
    assert st(hass, NUMBER) == "235"


async def test_set_heading_plugin_success_counts_when_the_mirror_is_silent(
    hass: HomeAssistant, boat
) -> None:
    """The plugin's 200 is believed (only its 'no confirmation' is not)."""
    boat.plugin.verify_interval = 0.2
    boat.pilot.obeys_heading = False
    in_auto(boat, 100.0)
    await setup_sk(hass, boat)
    task = hass.async_create_task(call(hass, DOMAIN, "set_heading", {"heading": 235}))
    await wait_for(lambda: rest_puts(boat, PATH_TARGET) == [235.0], what="PUT sent")
    # Signal K's model has the exact value; no delta reaches the stream
    boat.sk.set_value(PATH_TARGET, 235 * (math.pi / 180.0), pgn=65360, emit=False)
    await asyncio.wait_for(task, 2.0)


async def test_set_heading_refused_by_the_plugin_is_reported(hass: HomeAssistant, boat) -> None:
    in_auto(boat, 100.0)
    await setup_sk(hass, boat)
    boat.sk.set_value(PATH_STATE, "standby", emit=False)
    t0 = time.monotonic()
    msg = await call_err(hass, DOMAIN, "set_heading", {"heading": 235})
    assert 1.0 <= time.monotonic() - t0 < 1.6
    assert msg == SK_PREFIX + (
        "Autopilot command failed: Autopilot not in auto mode "
        "(refused twice; pilot state reads 'auto')"
    )
    assert rest_puts(boat, PATH_TARGET) == [235.0, 235.0], "asked twice, never a third time"
    assert boat.pilot.commands == []


@pytest.mark.parametrize(
    ("heading", "sent", "shown"),
    [
        (0, 0.1, "0"),            # 000.0 would never read back: see below
        (360, 0.1, "0"),
        (359.96, 0.1, "0"),       # rounds to 360.0, which is out of range for the PGN
        (359.97, 0.1, "0"),
        (0.04, 0.1, "0"),
        (0.06, 0.1, "0"),
        (12.34, 12.3, "12"),
        (359.9, 359.9, "0"),
        (359.94, 359.9, "0"),
        (359.4, 359.4, "359"),
        (180, 180.0, "180"),
    ],
)
async def test_set_heading_value_sent_in_degrees(hass: HomeAssistant, boat, heading, sent,
                                                shown) -> None:
    """Degrees on the wire, one decimal, always inside 0.1 .. 359.9, and confirmed.

    n2k-signalk drops a locked-heading readback of exactly raw 0, so a lock on
    000.0 would never be confirmed or shown: 0.1° is sent instead.
    """
    in_auto(boat, 100.0)
    live(boat)
    await setup_sk(hass, boat)
    await call(hass, DOMAIN, "set_heading", {"heading": heading})
    assert rest_puts(boat, PATH_TARGET) == [sent]
    assert 0.0 < rest_puts(boat, PATH_TARGET)[0] < 360.0
    assert st(hass, NUMBER) == shown and st(hass, LOCKED) == shown


async def test_set_heading_never_sends_360(hass: HomeAssistant, boat) -> None:
    """round(359.97 % 360, 1) == 360.0 must not reach the pilot."""
    boat.plugin.verify_interval = 0.05
    boat.pilot.echo_exact_target = True
    in_auto(boat, 100.0)
    await setup_sk(hass, boat)
    await call(hass, DOMAIN, "set_heading", {"heading": 359.97})
    assert rest_puts(boat, PATH_TARGET)[0] < 360.0, rest_puts(boat, PATH_TARGET)


async def test_set_heading_refused_locally_outside_auto(hass: HomeAssistant, boat) -> None:
    await setup_sk(hass, boat)
    msg = await call_err(hass, DOMAIN, "set_heading", {"heading": 200})
    assert msg == SK_PREFIX + "Pilot is in 'standby' — setting a course needs Auto mode"
    assert boat.sk.put_log == []


@pytest.mark.parametrize("mode", ["wind", "route"])
async def test_set_heading_refused_in_wind_and_track(hass: HomeAssistant, boat, mode) -> None:
    in_auto(boat)
    boat.pilot.p70_set_mode(mode)
    await setup_sk(hass, boat)
    msg = await call_err(hass, DOMAIN, "set_heading", {"heading": 200})
    assert msg == SK_PREFIX + f"Pilot is in '{mode}' — setting a course needs Auto mode"
    assert boat.sk.put_log == []


# --------------------------------------------------------------------------- the dial


async def test_dial_changes_the_course_within_thirty_degrees(hass: HomeAssistant, boat) -> None:
    in_auto(boat, 100.0)
    live(boat)
    await setup_sk(hass, boat)
    await call(hass, "number", "set_value", {"entity_id": NUMBER, "value": 125})
    assert rest_puts(boat, PATH_TARGET) == [125.0]
    assert st(hass, NUMBER) == "125"
    await call(hass, "number", "set_value", {"entity_id": NUMBER, "value": 95})   # exactly 30
    assert rest_puts(boat, PATH_TARGET) == [125.0, 95.0]
    assert st(hass, NUMBER) == "95"


async def test_dial_refuses_a_larger_change(hass: HomeAssistant, boat) -> None:
    """The dashboard box commits what has been typed when it loses focus.

    "23" on the way to "235" must not become a 77° turn (or "2" a 98° one).
    """
    in_auto(boat, 100.0)
    live(boat)
    await setup_sk(hass, boat)
    for typed, change in ((2, 98), (23, 77), (235, 135), (131, 31), (69, 31), (280, 180)):
        with pytest.raises(ServiceValidationError) as info:
            await call(hass, "number", "set_value", {"entity_id": NUMBER, "value": typed})
        assert str(info.value) == (
            f"Refusing a {change}° change from the Target heading dial (limit 30° per "
            "entry): use the set_heading service for a larger course change"
        )
    assert boat.sk.put_log == [] and boat.pilot.commands == []
    assert st(hass, NUMBER) == "100"
    # the service is the deliberate, uncapped way
    await call(hass, DOMAIN, "set_heading", {"heading": 235})
    assert st(hass, NUMBER) == "235"


async def test_dial_limit_is_measured_the_short_way_round(hass: HomeAssistant, boat) -> None:
    in_auto(boat, 350.0)
    live(boat)
    await setup_sk(hass, boat)
    await call(hass, "number", "set_value", {"entity_id": NUMBER, "value": 15})   # 25° across north
    assert rest_puts(boat, PATH_TARGET) == [15.0]
    with pytest.raises(ServiceValidationError):
        await call(hass, "number", "set_value", {"entity_id": NUMBER, "value": 330})  # 45° back
    assert rest_puts(boat, PATH_TARGET) == [15.0]


async def test_dial_is_refused_while_the_locked_heading_is_unknown(hass: HomeAssistant, boat) -> None:
    """In Auto, but the pilot has not reported a lock: the limit cannot be checked."""
    await setup_sk(hass, boat)
    boat.pilot.state = "auto"
    boat.pilot.publish_state()
    await wait_for(lambda: st(hass, NUMBER) == "unknown", what="the dial available, with no value")
    await settle(hass, 0.1)
    assert st(hass, NUMBER) == "unknown"
    with pytest.raises(ServiceValidationError) as info:
        await call(hass, "number", "set_value", {"entity_id": NUMBER, "value": 120})
    assert str(info.value) == (
        "The locked heading is unknown, so the 30° limit of the Target heading dial "
        "cannot be checked: use the set_heading service"
    )
    assert boat.sk.put_log == []


# --------------------------------------------------------------------------- not-a-number


async def test_non_finite_numbers_never_reach_the_pilot(hass: HomeAssistant, boat) -> None:
    """NaN passes a min/max check (every comparison is false) and is JSON null on
    the wire, which the plugin turns into "steer 000"."""
    in_auto(boat, 100.0)
    live(boat)
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    nan, inf = float("nan"), float("inf")
    # the domain services: refused by their schemas
    for service, data in (("set_heading", {"heading": nan}), ("set_heading", {"heading": inf}),
                          ("set_heading", {"heading": "nan"}), ("set_heading", {"heading": -inf}),
                          ("adjust_heading", {"degrees": nan}), ("adjust_heading", {"degrees": inf}),
                          ("adjust_heading", {"degrees": "NaN"})):
        with pytest.raises(vol.Invalid):
            await hass.services.async_call(DOMAIN, service, data, blocking=True)
    # the number entity: number.set_value itself lets NaN through
    with pytest.raises(ServiceValidationError):
        await call(hass, "number", "set_value", {"entity_id": NUMBER, "value": nan})
    # the engine, called directly
    for bad in (nan, inf, -inf):
        with pytest.raises(ServiceValidationError):
            await engine.async_set_target(bad)
        with pytest.raises(ServiceValidationError):
            await engine.async_set_target(bad, max_delta=30)
        with pytest.raises(ServiceValidationError):
            await engine.async_adjust(bad)
    # the last line of defence, at the wire
    for bad in (None, nan, inf):
        with pytest.raises(ServiceValidationError):
            await engine._async_put(PATH_TARGET, bad)
    assert boat.sk.put_log == [] and boat.pilot.commands == []
    assert subscribes_only(boat)
    assert [e for e in boat.sk.http_log if e["method"] == "PUT"] == []


# --------------------------------------------------------------------------- tack / waypoint


@pytest.mark.parametrize(("direction", "key"), [("port", "-1-10"), ("starboard", "+1+10")])
async def test_tack_sends_the_matching_key_combination(hass: HomeAssistant, boat, direction,
                                                      key) -> None:
    in_auto(boat)
    await setup_sk(hass, boat)
    await call(hass, DOMAIN, "tack", {"direction": direction})
    assert ws_puts(boat, TACK) == [direction]
    assert rest_puts(boat) == []
    assert boat.pilot.keys() == [key]


async def test_tack_refused_in_standby(hass: HomeAssistant, boat) -> None:
    await setup_sk(hass, boat)
    msg = await call_err(hass, DOMAIN, "tack", {"direction": "port"})
    assert msg == SK_PREFIX + "Pilot is in 'standby' — tack needs Auto or Wind mode"
    assert boat.sk.put_log == []


async def test_tack_direction_is_validated_before_anything_is_sent(hass: HomeAssistant, boat) -> None:
    """The plugin answers 200 to any other value and sends nothing: never rely on it."""
    in_auto(boat)
    entry = await setup_sk(hass, boat)
    for bad in ("left", "", "PORT", None, 1):
        with pytest.raises(ServiceValidationError):
            await entry.runtime_data.async_tack(bad)
    assert boat.sk.put_log == [] and boat.pilot.keys() == []


async def test_advance_waypoint(hass: HomeAssistant, boat) -> None:
    """Sent only while the pilot is live in Track; never left to the plugin to refuse.

    (The refusals, and the blind case the plugin would let through, are in
    test_13_refusals.py.)
    """
    in_auto(boat)
    entry = await setup_sk(hass, boat)
    msg = await call_err(hass, DOMAIN, "advance_waypoint")
    assert msg == SK_PREFIX + "Pilot is in 'auto' — advancing a waypoint needs Track mode"
    assert boat.sk.put_log == [] and boat.pilot.commands == []
    boat.pilot.p70_set_mode("route")
    # (the command below is refused for as long as the mirror still reads Auto)
    await wait_for(lambda: entry.runtime_data.pilot_state == "route", what="mirror reads route")
    await settle(hass, 0.1)
    await call(hass, DOMAIN, "advance_waypoint")
    assert ws_puts(boat, ADVANCE) == [1]
    assert rest_puts(boat) == []
    assert boat.pilot.commands == [("advance_waypoint", None)]


# --------------------------------------------------------------------------- server-side outcomes


async def test_no_plugin_installed_gives_405_message(hass: HomeAssistant, boat) -> None:
    """The state of the real Cerbo before the plugin went on: pilot data, no handler."""
    await boat.plugin.stop()
    in_auto(boat)
    await setup_sk(hass, boat)
    # over the stream socket (reply statusCode 405) ...
    msg = await call_err(hass, "button", "press", {"entity_id": STBD_1})
    assert msg == NO_HANDLER
    # ... and over REST (HTTP 405, "PUT not supported for steering.autopilot.state")
    msg = await call_err(hass, "switch", "turn_off", {"entity_id": SWITCH})
    assert msg == NO_HANDLER
    assert boat.pilot.commands == []


async def test_http_500_is_reported(hass: HomeAssistant, boat) -> None:
    in_auto(boat)
    await setup_sk(hass, boat)

    async def hook(request: web.Request):
        if request.method == "PUT":
            return web.Response(status=500, text="handler exploded")
        return None

    boat.sk.http_hook = hook
    msg = await call_err(hass, "switch", "turn_off", {"entity_id": SWITCH})
    assert msg == "Autopilot command failed: HTTP 500"


async def test_keypress_handler_error_is_reported(hass: HomeAssistant, boat) -> None:
    """The plugin's handler throws: Signal K answers the put with a 500 and its text."""
    in_auto(boat)
    await setup_sk(hass, boat)

    def broken(context, path, value, cb):
        raise RuntimeError("canbus write failed")

    boat.sk.register_put_handler(ADJUST, boat.plugin.SOURCE, broken)
    msg = await call_err(hass, "button", "press", {"entity_id": STBD_1})
    assert msg == "Autopilot command failed: canbus write failed"


async def test_connection_dropped_mid_command_is_reported(hass: HomeAssistant, boat) -> None:
    in_auto(boat)
    await setup_sk(hass, boat)

    async def hook(request: web.Request):
        if request.method == "PUT":
            request.transport.abort()
            await asyncio.sleep(0.05)
        return None

    boat.sk.http_hook = hook
    msg = await call_err(hass, "switch", "turn_off", {"entity_id": SWITCH})
    assert msg.startswith("Signal K request failed: "), msg
    assert len(msg) > len("Signal K request failed: ")


@pytest.mark.slow
async def test_put_timeout_message_is_not_empty(hass: HomeAssistant, boat) -> None:
    """Signal K accepts the PUT but does not answer within the 10 s client timeout.

    str(TimeoutError()) is '': the user must still be told what happened, and
    that the command may have gone out anyway (here it did). It is a Standby,
    so the error also says that it is NOT confirmed and to check the p70; and
    the request was withdrawn (its connection reset), so what the error says
    of it stays true: see test_12_withdrawn_put.py.
    """
    in_auto(boat, 100.0)
    live(boat)
    await setup_sk(hass, boat)

    release = asyncio.Event()

    async def hook(request: web.Request):
        if request.method == "PUT":
            # the plugin acts on it, the HTTP response is what never arrives
            boat.pilot.cmd_mode("standby")
            await release.wait()
            return web.json_response({"state": "COMPLETED", "statusCode": 200})
        return None

    boat.sk.http_hook = hook
    t0 = time.monotonic()
    msg = await call_err(hass, "switch", "turn_off", {"entity_id": SWITCH})
    elapsed = time.monotonic() - t0
    release.set()                                  # let the fake server's handler finish
    await asyncio.sleep(0.1)
    assert 9.5 < elapsed < 11.5, elapsed
    assert boat.pilot.state == "standby"           # the pilot did act
    assert msg == (
        "Standby was sent but is NOT confirmed: Signal K gave no answer within 10 s "
        "(timed out); the request was withdrawn: nothing still queued on the Home "
        "Assistant side will be delivered, but what had already left it may still be "
        "carried out, even late, check the p70"
    )
    assert msg.startswith(NOT_CONFIRMED)


async def test_commands_while_disconnected_fail_fast(hass: HomeAssistant, boat) -> None:
    """Signal K is gone altogether. Nothing can be sent; every command says so at once."""
    in_auto(boat)
    entry = await setup_sk(hass, boat)
    port = boat.sk.port
    await boat.sk.stop()
    await wait_for(lambda: not entry.runtime_data.connected, what="disconnect")
    expected = {
        # the pilot state is unknown without the stream
        "engage": SK_PREFIX + STATE_UNKNOWN,
        "adjust_heading": SK_PREFIX + STATE_UNKNOWN,
        "set_heading": SK_PREFIX + STATE_UNKNOWN,
        "tack": SK_PREFIX + STATE_UNKNOWN,
        "advance_waypoint": SK_PREFIX + STATE_UNKNOWN,
    }
    for service, data in (("engage", {}), ("adjust_heading", {"degrees": 1}),
                          ("set_heading", {"heading": 10}), ("tack", {"direction": "port"}),
                          ("advance_waypoint", {})):
        t0 = time.monotonic()
        msg = await call_err(hass, DOMAIN, service, data)
        assert msg == expected[service], (service, msg)
        assert time.monotonic() - t0 < 0.5
    # Standby is attempted regardless, and reports the real reason
    t0 = time.monotonic()
    msg = await call_err(hass, DOMAIN, "disengage")
    assert msg.startswith(SK_PREFIX + "Signal K request failed: "), msg
    assert len(msg) > len(SK_PREFIX + "Signal K request failed: ")
    assert time.monotonic() - t0 < 0.5


async def test_service_schemas_reject_out_of_range(hass: HomeAssistant, boat) -> None:
    await setup_sk(hass, boat)
    for service, data in (("set_heading", {"heading": 361}), ("set_heading", {"heading": -1}),
                          ("adjust_heading", {"degrees": 181}), ("tack", {"direction": "left"}),
                          ("adjust_heading", {"degrees": -181}),
                          ("adjust_heading", {"degrees": "ten"}), ("adjust_heading", {}),
                          ("set_heading", {"heading": None}),
                          ("engage", {"heading": 10}),
                          # (disengage alone accepts anything: see
                          # test_disengage_is_never_rejected_for_its_data)
                          ("advance_waypoint", {"x": 1}),
                          ("set_heading", {}), ("tack", {})):
        with pytest.raises(vol.Invalid):
            await hass.services.async_call(DOMAIN, service, data, blocking=True)
    assert boat.sk.put_log == []


async def test_services_without_a_loaded_entry(hass: HomeAssistant, boat) -> None:
    entry = await setup_sk(hass, boat)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    with pytest.raises(ServiceValidationError) as info:
        await hass.services.async_call(DOMAIN, "engage", {}, blocking=True)
    assert "No autopilot remote is configured and loaded" in str(info.value)
