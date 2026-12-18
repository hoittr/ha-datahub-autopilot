"""A REST command that was given up on must never be carried out later.

The mode and course commands travel as REST PUTs. On a stalled link a PUT
that Home Assistant has "sent" is still on its way; when Home Assistant gives
up on it and merely closes the connection, the network delivers it when the
link recovers: the pilot engages, or turns, long after the user was told that
the command had failed, and after a Standby given in between.

So the connection is reset (RST) before anything closes it: what Home
Assistant's side has not delivered is thrown away. ``TcpProxy`` plays the
stalled link and records how each connection ended.

What the reset cannot do is recall bytes that have left Home Assistant's
host (held by a hop further on, or by a server that hangs): those arrive when
that recovers. So the error texts promise the first and warn of the second.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import struct
import time

import aiohttp
from aiohttp import web
import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.datahub_autopilot import signalk
from fake_signalk import PATH_STATE, PATH_TARGET
from helpers import (
    DOMAIN, LOCKED, SK_PREFIX, STANDBY, SWITCH, in_auto, integration_log, live, rest_puts,
    setup_sk, settle, st, wait_for, ws_puts,
)
from tcp_proxy import ProxiedConnection, TcpProxy

# The client timeout of a REST command, shortened from 10 s for these tests.
TIMEOUT = 2.0

WITHDRAWN = (
    "the request was withdrawn: nothing still queued on the Home Assistant side will be "
    "delivered, but what had already left it may still be carried out, even late"
)
TIMED_OUT = f"Signal K request failed: no answer within 2 s (timed out); {WITHDRAWN}"
STANDBY_TIMED_OUT = (
    "Standby was sent but is NOT confirmed: Signal K gave no answer within 2 s "
    f"(timed out); {WITHDRAWN}, check the p70"
)
BY_DISENGAGE = f"stopped by a disengage command: {WITHDRAWN}"
# What a timeout said before, and still says when the connection is unknown.
NOT_WITHDRAWN = (
    "Signal K request failed: no answer within 2 s (timed out); "
    "the command may or may not have reached the pilot"
)
UNPROTECTED = "Late delivery protection is unavailable with this aiohttp version"
# Given up on while it was still waiting for a connection: nothing was written.
NO_CONNECTION = "Signal K request failed: no connection within 2 s (timed out); nothing was sent"
STANDBY_NO_CONNECTION = (
    "Standby could NOT be sent: Signal K gave no connection within 2 s (timed out), "
    "check the p70"
)
ABORTED = "stopped by a disengage command; nothing was sent"
# Stopped by a disengage where the connection cannot be reset.
BY_DISENGAGE_UNPROTECTED = (
    "stopped by a disengage command: the request could not be withdrawn from its "
    "connection and may still reach the pilot"
)
USERS = {"ha": {"password": "s3cret", "type": "readwrite"}}
ADJUST = "steering.autopilot.actions.adjustHeading"
STREAM_CLOSED = (
    "the Signal K stream closed before the keypress was acknowledged; it may or may not "
    "have been sent"
)


@pytest.fixture
def short_timeout(monkeypatch: pytest.MonkeyPatch) -> float:
    monkeypatch.setattr(signalk, "HTTP_TIMEOUT", TIMEOUT)
    return TIMEOUT


@pytest.fixture
async def proxy(boat):
    """The fake boat behind a link that can stall."""
    relay = TcpProxy(boat.sk.host, boat.sk.port)
    await relay.start()
    yield relay
    await relay.stop()


def held_puts(proxy: TcpProxy) -> list[ProxiedConnection]:
    """Connections on which a PUT is stuck on (or was lost with) the link."""
    return [c for c in proxy.connections if c.held.startswith(b"PUT ")]


async def call_err(hass: HomeAssistant, domain: str, service: str, data: dict | None = None) -> str:
    with pytest.raises(HomeAssistantError) as info:
        await hass.services.async_call(domain, service, data or {}, blocking=True)
    return str(info.value)


def start(hass: HomeAssistant, domain: str, service: str, data: dict | None = None) -> asyncio.Task:
    """Call a service without waiting for it."""
    return hass.async_create_task(
        hass.services.async_call(domain, service, data or {}, blocking=True)
    )


async def error_of(task: asyncio.Task, within: float) -> str:
    with pytest.raises(HomeAssistantError) as info:
        await asyncio.wait_for(task, within)
    return str(info.value)


async def ended(conn: ProxiedConnection) -> str:
    await wait_for(lambda: conn.ending is not None, timeout=1.0, what="connection ended")
    return conn.ending


async def link_recovers(hass: HomeAssistant, proxy: TcpProxy) -> None:
    proxy.release_uplink()
    await settle(hass, 0.6)


# --------------------------------------------------------------------------- timeout


async def test_engage_that_timed_out_cannot_arrive_late(hass: HomeAssistant, boat, proxy,
                                                        short_timeout) -> None:
    """Probe P3, first half: engage on a stalled link, then the link recovers."""
    live(boat)
    entry = await setup_sk(hass, boat, port=proxy.port)
    assert st(hass, SWITCH) == "off"
    proxy.hold_uplink()
    t0 = time.monotonic()
    msg = await call_err(hass, "switch", "turn_on", {"entity_id": SWITCH})
    elapsed = time.monotonic() - t0
    assert msg == TIMED_OUT
    assert TIMEOUT - 0.1 < elapsed < TIMEOUT + 0.6, elapsed
    stuck = held_puts(proxy)
    assert len(stuck) == 1, "the PUT never left Home Assistant, or was sent twice"
    assert await ended(stuck[0]) == "reset", "closed normally: the PUT is still delivered"
    assert entry.runtime_data._puts == set()
    # (the connection may have carried an earlier, answered request: keep-alive)
    passed_on = stuck[0].forwarded
    await link_recovers(hass, proxy)
    assert stuck[0].forwarded == passed_on, "the relay delivered the PUT after all"
    assert rest_puts(boat) == [] and boat.pilot.commands == [], "the engage arrived late"
    assert boat.pilot.state == "standby" and st(hass, SWITCH) == "off"
    assert len(held_puts(proxy)) == 1, "aiohttp sent the request again"
    # the remote works again
    await hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True)
    assert boat.pilot.commands == [("mode", "auto")]


async def test_set_heading_that_timed_out_cannot_arrive_late(hass: HomeAssistant, boat, proxy,
                                                             short_timeout) -> None:
    in_auto(boat, 100.0)
    live(boat)
    await setup_sk(hass, boat, port=proxy.port)
    assert st(hass, LOCKED) == "100"
    proxy.hold_uplink()
    msg = await call_err(hass, DOMAIN, "set_heading", {"heading": 140})
    assert msg == SK_PREFIX + TIMED_OUT
    stuck = held_puts(proxy)
    assert len(stuck) == 1
    assert await ended(stuck[0]) == "reset", "closed normally: the PUT is still delivered"
    await link_recovers(hass, proxy)
    assert rest_puts(boat) == [] and boat.pilot.commands == [], "the turn arrived late"
    assert round(boat.pilot.locked_deg) == 100 and st(hass, LOCKED) == "100"
    assert boat.pilot.state == "auto"


async def test_standby_that_timed_out_is_not_confirmed_and_cannot_arrive_late(
    hass: HomeAssistant, boat, proxy, short_timeout
) -> None:
    """Standby is withdrawn like any other: what the user was told stays true.

    "NOT confirmed, check the p70" and the pilot still steering is a state the
    crew can act on. A Standby that lets go of the helm a minute later, when
    nobody expects it any more, is not.
    """
    in_auto(boat, 100.0)
    live(boat)
    await setup_sk(hass, boat, port=proxy.port)
    assert st(hass, SWITCH) == "on"
    proxy.hold_uplink()
    msg = await call_err(hass, "switch", "turn_off", {"entity_id": SWITCH})
    assert msg == STANDBY_TIMED_OUT
    assert msg.startswith("Standby was sent but is NOT confirmed: ")
    assert msg.endswith(", check the p70")
    stuck = held_puts(proxy)
    assert len(stuck) == 1
    assert await ended(stuck[0]) == "reset", "closed normally: the PUT is still delivered"
    await link_recovers(hass, proxy)
    assert rest_puts(boat) == [] and boat.pilot.commands == [], "the Standby arrived late"
    assert boat.pilot.state == "auto" and st(hass, SWITCH) == "on"


async def test_engage_then_standby_on_a_stalled_link_deliver_nothing(hass: HomeAssistant, boat,
                                                                    proxy, short_timeout) -> None:
    """Probe P3 as measured: engage times out, Standby times out, the link recovers.

    Before, both arrived then, Standby first and Auto 20 ms after it: the pilot
    ended in Auto although Standby was the last thing the user asked for.
    """
    live(boat)
    await setup_sk(hass, boat, port=proxy.port)
    proxy.hold_uplink()
    assert await call_err(hass, "switch", "turn_on", {"entity_id": SWITCH}) == TIMED_OUT
    assert await call_err(hass, DOMAIN, "disengage") == SK_PREFIX + STANDBY_TIMED_OUT
    stuck = held_puts(proxy)
    assert len(stuck) == 2
    assert [await ended(c) for c in stuck] == ["reset", "reset"]
    await link_recovers(hass, proxy)
    assert rest_puts(boat) == [] and boat.pilot.commands == []
    assert boat.pilot.state == "standby" and st(hass, SWITCH) == "off"


async def test_what_had_left_home_assistant_is_not_recalled_and_the_error_says_so(
    hass: HomeAssistant, boat, short_timeout
) -> None:
    """Probe P3 as it was measured on the real server: the bytes are held further on.

    A hop that terminates TCP, or the kernel of a server whose process hangs,
    already has the request. Resetting the connection does not reach back to
    it: the engage is carried out when the link recovers, after the user was
    told that it failed. Nothing on the client's side can prevent that, so
    the error must say it, and must not say that nothing arrives late.
    """
    relay = TcpProxy(boat.sk.host, boat.sk.port, store_and_forward=True)
    await relay.start()
    try:
        live(boat)
        await setup_sk(hass, boat, port=relay.port)
        relay.hold_uplink()
        msg = await call_err(hass, "switch", "turn_on", {"entity_id": SWITCH})
        assert msg == TIMED_OUT
        assert msg.endswith("what had already left it may still be carried out, even late")
        assert "will not be delivered late" not in msg and "cannot arrive" not in msg
        stuck = held_puts(relay)
        assert len(stuck) == 1 and await ended(stuck[0]) == "reset"
        relay.release_uplink()
        await wait_for(lambda: boat.pilot.state == "auto", timeout=2.0,
                       what="the engage that the hop already had")
        assert rest_puts(boat) == ["auto"]
    finally:
        await relay.stop()


async def test_a_connection_that_aiohttp_drops_by_itself_is_reset_too(hass: HomeAssistant, boat,
                                                                     proxy, short_timeout) -> None:
    """The far end hangs up on the connection the PUT is stuck on.

    A real Signal K server does that to a keep-alive connection after 5 s
    (seen in probe P3). aiohttp then closes the connection itself, in the
    ordinary way, before this engine hears of anything; from 3.10 on it sends
    the PUT again on a new connection, 3.9 reports the failure. Either way the
    PUT on the first connection must not be delivered when the link recovers:
    from the moment a command is written until it is answered, whatever closes
    its connection resets it.
    """
    live(boat)
    await setup_sk(hass, boat, port=proxy.port)
    proxy.hold_uplink()
    engage = start(hass, "switch", "turn_on", {"entity_id": SWITCH})
    await wait_for(lambda: held_puts(proxy), what="the engage on the link")
    first = held_puts(proxy)[0]
    proxy.server_closes(first)
    assert await ended(first) == "reset", "closed normally: the PUT is still delivered"
    msg = await error_of(engage, TIMEOUT + 1.0)
    stuck = held_puts(proxy)
    if len(stuck) == 2:
        # sent again, on a connection that stalled like the first
        assert msg == TIMED_OUT
        assert await ended(stuck[1]) == "reset"
    else:
        assert len(stuck) == 1 and msg.startswith("Signal K request failed: "), msg
        assert WITHDRAWN not in msg
    await link_recovers(hass, proxy)
    assert rest_puts(boat) == [] and boat.pilot.commands == [], "the engage arrived late"
    assert boat.pilot.state == "standby" and st(hass, SWITCH) == "off"


# --------------------------------------------------------------------------- disengage


async def test_disengage_withdraws_an_engage_that_is_on_its_way(hass: HomeAssistant, boat,
                                                                proxy, monkeypatch) -> None:
    """Engage is stuck on the link; a second later the user asks for Standby.

    The engage is withdrawn before the Standby goes out and fails at once.
    When the link recovers the Standby is the only command that arrives.
    """
    monkeypatch.setattr(signalk, "HTTP_TIMEOUT", 5.0)
    live(boat)
    await setup_sk(hass, boat, port=proxy.port)
    proxy.hold_uplink()
    engage = start(hass, "switch", "turn_on", {"entity_id": SWITCH})
    await wait_for(lambda: held_puts(proxy), what="the engage on the link")
    auto = held_puts(proxy)[0]
    await asyncio.sleep(1.0)
    assert not engage.done()
    t0 = time.monotonic()
    standby = start(hass, DOMAIN, "disengage")
    assert await error_of(engage, 0.5) == BY_DISENGAGE
    assert time.monotonic() - t0 < 0.3, "the engage did not fail at once"
    assert await ended(auto) == "reset", "closed normally: the engage is still delivered"
    await asyncio.sleep(0.3)
    assert not standby.done() and len(held_puts(proxy)) == 2
    passed_on = auto.forwarded
    proxy.release_uplink()
    await asyncio.wait_for(standby, 3.0)       # delivered, and the pilot confirmed it
    await settle(hass, 0.5)
    assert auto.forwarded == passed_on, "the relay delivered the engage after all"
    assert rest_puts(boat) == ["standby"], "something else than the Standby arrived"
    assert boat.pilot.commands == [("mode", "standby")]
    assert boat.pilot.state == "standby" and st(hass, SWITCH) == "off"


async def test_disengage_withdraws_a_course_change_that_is_on_its_way(hass: HomeAssistant, boat,
                                                                      proxy, monkeypatch) -> None:
    monkeypatch.setattr(signalk, "HTTP_TIMEOUT", 5.0)
    in_auto(boat, 100.0)
    live(boat)
    await setup_sk(hass, boat, port=proxy.port)
    proxy.hold_uplink()
    turn = start(hass, DOMAIN, "set_heading", {"heading": 140})
    await wait_for(lambda: held_puts(proxy), what="the course change on the link")
    course = held_puts(proxy)[0]
    standby = start(hass, "switch", "turn_off", {"entity_id": SWITCH})
    assert await error_of(turn, 0.5) == SK_PREFIX + BY_DISENGAGE
    assert await ended(course) == "reset"
    proxy.release_uplink()
    await asyncio.wait_for(standby, 3.0)
    await settle(hass, 0.5)
    assert rest_puts(boat) == ["standby"], "the turn arrived after all"
    assert boat.pilot.commands == [("mode", "standby")]
    assert boat.pilot.state == "standby"


async def test_a_standby_is_never_withdrawn_by_another_disengage(hass: HomeAssistant, boat,
                                                                 proxy, monkeypatch) -> None:
    """Two Standby commands overlap: both stay on the link and both arrive."""
    monkeypatch.setattr(signalk, "HTTP_TIMEOUT", 5.0)
    in_auto(boat, 100.0)
    live(boat)
    await setup_sk(hass, boat, port=proxy.port)
    proxy.hold_uplink()
    first = start(hass, "switch", "turn_off", {"entity_id": SWITCH})
    await wait_for(lambda: len(held_puts(proxy)) == 1, what="the first Standby on the link")
    second = start(hass, DOMAIN, "disengage")
    await wait_for(lambda: len(held_puts(proxy)) == 2, what="the second Standby on the link")
    await asyncio.sleep(0.3)
    assert not first.done() and not second.done()
    assert [c.ending for c in held_puts(proxy)] == [None, None]
    proxy.release_uplink()
    await asyncio.wait_for(asyncio.gather(first, second), 3.0)
    await settle(hass, 0.3)
    assert rest_puts(boat) == ["standby", "standby"]
    assert boat.pilot.state == "standby" and st(hass, SWITCH) == "off"


@pytest.mark.parametrize("command", ["engage", "set_heading"])
async def test_disengage_stops_a_command_that_is_still_logging_in(hass: HomeAssistant, boat,
                                                                 command) -> None:
    """The token is gone, the command logs in first, and a Standby comes meanwhile.

    The Standby has returned by the time the login completes. The command
    must not follow it out: the pilot would end up steering (or turning)
    although Standby was the last thing asked for.
    """
    boat.plugin.verify_interval = 0.2
    boat.sk.enable_security(users=USERS)
    if command == "set_heading":
        in_auto(boat, 100.0)
    live(boat)
    entry = await setup_sk(hass, boat, username="ha", password="s3cret")
    engine = entry.runtime_data
    engine._token = None                           # as after an expired or revoked token
    release = asyncio.Event()
    logins: list[int] = []

    async def hook(request: web.Request):
        if request.method == "POST" and request.path == "/signalk/v1/auth/login":
            logins.append(1)
            if len(logins) == 1:
                await release.wait()               # the first login is slow
        return None

    boat.sk.http_hook = hook
    data = {} if command == "engage" else {"heading": 140}
    task = start(hass, DOMAIN, command, data)
    await wait_for(lambda: logins, what="the command logging in")
    await hass.services.async_call(DOMAIN, "disengage", {}, blocking=True)
    assert rest_puts(boat) == ["standby"] and boat.pilot.state == "standby"
    release.set()
    assert await error_of(task, 3.0) == SK_PREFIX + ABORTED
    await settle(hass, 0.5)
    assert rest_puts(boat) == ["standby"], "the command followed the Standby out"
    assert boat.pilot.commands == [("mode", "standby")] and boat.pilot.state == "standby"
    assert engine._puts == set()


async def test_a_put_can_be_withdrawn_from_the_moment_it_is_issued(hass: HomeAssistant,
                                                                  boat) -> None:
    """The same, for the REST command on its own (no caller's check behind it).

    A command is on the engine's list of commands to withdraw before it logs
    in, and it looks at that list's verdict before it writes anything.
    """
    boat.plugin.verify_interval = 0.2
    boat.sk.enable_security(users=USERS)
    live(boat)
    entry = await setup_sk(hass, boat, username="ha", password="s3cret")
    engine = entry.runtime_data
    engine._token = None
    release = asyncio.Event()
    logins: list[int] = []

    async def hook(request: web.Request):
        if request.method == "POST" and request.path == "/signalk/v1/auth/login":
            logins.append(1)
            if len(logins) == 1:
                await release.wait()
        return None

    boat.sk.http_hook = hook
    put = hass.async_create_task(engine._async_put(PATH_STATE, "auto"))
    await wait_for(lambda: logins, what="the PUT logging in")
    assert len(engine._puts) == 1, "not yet known to a disengage"
    await hass.services.async_call(DOMAIN, "disengage", {}, blocking=True)
    release.set()
    assert await error_of(put, 3.0) == ABORTED
    await settle(hass, 0.5)
    assert rest_puts(boat) == ["standby"] and boat.pilot.state == "standby"
    assert engine._puts == set()


def stall_connect(monkeypatch: pytest.MonkeyPatch, engine, only_first: bool = False) -> list:
    """A stalled link with no REST connection warm: a PUT never gets its connection.

    (The usual case: a command opens a new connection unless one was used
    seconds before.) Returns the list of PUTs that are waiting for one.
    """
    connector = engine._session.connector
    real_connect = type(connector).connect
    waiting: list[str] = []

    async def connect(self, req, *args, **kwargs):
        if req.method == "PUT" and not (only_first and waiting):
            waiting.append(req.method)
            await asyncio.Event().wait()
        return await real_connect(self, req, *args, **kwargs)

    monkeypatch.setattr(type(connector), "connect", connect)
    return waiting


async def test_disengage_stops_a_command_that_is_still_waiting_for_a_connection(
    hass: HomeAssistant, boat, monkeypatch, caplog
) -> None:
    """Nothing of the engage was written: it is dropped, and reported as not sent."""
    monkeypatch.setattr(signalk, "HTTP_TIMEOUT", 5.0)
    monkeypatch.setattr(signalk, "_unprotected_warned", False)
    live(boat)
    entry = await setup_sk(hass, boat)
    waiting = stall_connect(monkeypatch, entry.runtime_data, only_first=True)
    caplog.clear()
    engage = start(hass, "switch", "turn_on", {"entity_id": SWITCH})
    await wait_for(lambda: waiting, what="the engage waiting for a connection")
    await hass.services.async_call(DOMAIN, "disengage", {}, blocking=True)
    assert await error_of(engage, 0.5) == ABORTED
    # nothing was written, so no protection was missing
    assert integration_log(caplog, logging.WARNING) == []
    assert signalk._unprotected_warned is False
    await settle(hass, 0.3)
    assert rest_puts(boat) == ["standby"] and boat.pilot.commands == [("mode", "standby")]
    assert entry.runtime_data._puts == set()


@pytest.mark.parametrize("why", ["send-not-called", "socket-option-fails"])
async def test_without_protection_a_disengage_does_not_call_the_engage_withdrawn(
    hass: HomeAssistant, boat, proxy, monkeypatch, caplog, why
) -> None:
    """The fallback: the engage's connection cannot be reset when Standby is asked for.

    It is closed in the ordinary way and the engage is delivered when the
    link recovers, on a connection of its own, so possibly after the Standby.
    The error says so, and so does the log.
    """
    monkeypatch.setattr(signalk, "HTTP_TIMEOUT", 5.0)
    monkeypatch.setattr(signalk, "_unprotected_warned", False)
    if why == "send-not-called":
        monkeypatch.setattr(signalk._CommandRequest, "send", aiohttp.ClientRequest.send)
        # (an aiohttp that does not call send() never has)
        monkeypatch.setattr(signalk, "_send_hook_works", False)
    else:
        monkeypatch.setattr(signalk, "_reset_on_close", lambda transport, on=True: False)
    live(boat)
    entry = await setup_sk(hass, boat, port=proxy.port)
    engine = entry.runtime_data
    proxy.hold_uplink()
    engage = start(hass, "switch", "turn_on", {"entity_id": SWITCH})
    await wait_for(lambda: held_puts(proxy), what="the engage on the link")
    auto = held_puts(proxy)[0]
    standby = start(hass, DOMAIN, "disengage")
    assert await error_of(engage, 0.5) == BY_DISENGAGE_UNPROTECTED
    assert engine.put_protected is False
    warnings = integration_log(caplog, logging.WARNING)
    assert len(warnings) == 1 and warnings[0].startswith(UNPROTECTED), warnings
    assert (
        "aiohttp did not hand the request its connection" if why == "send-not-called"
        else "the connection's socket cannot be set to reset"
    ) in warnings[0]
    assert await ended(auto) == "eof"              # an ordinary close
    proxy.release_uplink()
    await asyncio.wait({standby}, timeout=5.0)
    assert standby.done()
    standby.cancelled() or standby.exception()     # (either order of arrival is possible)
    await settle(hass, 0.5)
    assert sorted(rest_puts(boat)) == ["auto", "standby"], "what the error said did not happen"
    assert engine._puts == set()


# --------------------------------------------------------------------------- a key on the stream


async def test_disengage_does_not_leave_a_key_on_a_stalled_stream(
    hass: HomeAssistant, boat, proxy, fast_reconnect, monkeypatch
) -> None:
    """A +10 is stuck on the stream when Standby is asked for.

    Left alone it had the rest of its 5 s. On a real server it was carried
    out when the stream recovered: after the Standby, and when the pilot had
    been engaged again in between, on the new course. From the disengage on
    it gets KEYPRESS_RECALL; then the stream is reset and the key is gone.
    The Standby does not wait for any of this.
    """
    monkeypatch.setattr(signalk, "HTTP_TIMEOUT", 5.0)
    boat.plugin.verify_interval = 0.2
    in_auto(boat, 100.0)
    live(boat)
    await setup_sk(hass, boat, port=proxy.port)
    proxy.hold_uplink()
    nudge = start(hass, DOMAIN, "adjust_heading", {"degrees": 10})
    await wait_for(lambda: [c for c in proxy.connections if c.held], what="the key on the link")
    key = [c for c in proxy.connections if c.held][0]
    await asyncio.sleep(1.0)
    assert not nudge.done() and key.ending is None
    t0 = time.monotonic()
    standby = start(hass, DOMAIN, "disengage")
    await wait_for(lambda: held_puts(proxy), timeout=0.3, what="the Standby on the link")
    assert key.ending is None                      # not at once: see the next test
    assert await error_of(nudge, signalk.KEYPRESS_RECALL + 0.5) == SK_PREFIX + STREAM_CLOSED
    elapsed = time.monotonic() - t0
    assert signalk.KEYPRESS_RECALL - 0.1 < elapsed < signalk.KEYPRESS_RECALL + 0.4, elapsed
    assert await ended(key) == "reset", "closed normally: the key is still delivered"
    assert not standby.done() and len(held_puts(proxy)) == 1
    proxy.release_uplink()
    await asyncio.wait_for(standby, 5.0)           # delivered, and the pilot confirmed it
    await settle(hass, 0.6)
    assert ws_puts(boat) == [] and boat.pilot.keys() == [], "the key arrived after all"
    assert rest_puts(boat) == ["standby"] and boat.pilot.commands == [("mode", "standby")]
    assert boat.pilot.state == "standby"


async def test_disengage_leaves_a_stream_alone_whose_key_is_acknowledged_in_time(
    hass: HomeAssistant, boat, caplog
) -> None:
    """A healthy link: the key's acknowledgement is 0.2 s away when Standby is asked for.

    Resetting the stream there would blind the mirror for a reconnect just
    when the Standby is waiting for the pilot's answer.
    """
    boat.plugin.verify_interval = 0.2
    in_auto(boat, 100.0)
    live(boat)
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    real = boat.sk.put_handlers[ADJUST][boat.plugin.SOURCE]

    def slow(context, path, value, cb):
        done = real(context, path, value, cb)      # the key goes out on the bus at once
        asyncio.get_running_loop().call_later(0.2, cb, done)
        return {"state": "PENDING", "statusCode": 202}

    boat.sk.register_put_handler(ADJUST, boat.plugin.SOURCE, slow)
    stream = engine._ws
    caplog.clear()
    nudge = start(hass, DOMAIN, "adjust_heading", {"degrees": 10})
    await wait_for(lambda: ws_puts(boat) == [10], what="the key at the server")
    assert not nudge.done() and len(engine._put_waiters) == 1
    standby = start(hass, DOMAIN, "disengage")
    await asyncio.sleep(0)
    await wait_for(lambda: engine._recall_timers, timeout=0.2, what="the key given its moment")
    await asyncio.wait_for(nudge, 1.0)             # acknowledged: the press is reported as sent
    await asyncio.wait_for(standby, 5.0)
    await settle(hass, signalk.KEYPRESS_RECALL + 0.2)
    assert engine._recall_timers == set()
    assert engine._ws is stream and engine.connected, "the stream was reset"
    assert integration_log(caplog, logging.WARNING) == []
    assert boat.pilot.keys() == ["+10"] and boat.pilot.state == "standby"


async def test_unload_cancels_the_moment_given_to_a_key(hass: HomeAssistant, boat) -> None:
    """Nothing of it is left on the loop (`verify_cleanup` fails the test for a timer)."""
    boat.plugin.verify_interval = 0.2
    in_auto(boat, 100.0)
    live(boat)
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    boat.sk.ws_put_hook = lambda message: True     # swallowed: never answered
    nudge = start(hass, DOMAIN, "adjust_heading", {"degrees": 1})
    await wait_for(lambda: engine._put_waiters, what="the key on the stream")
    standby = start(hass, DOMAIN, "disengage")
    await wait_for(lambda: engine._recall_timers, timeout=0.2, what="the key given its moment")
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert engine._recall_timers == set()
    assert await error_of(nudge, 1.0) == SK_PREFIX + STREAM_CLOSED
    await asyncio.wait({standby}, timeout=5.0)
    assert standby.done()
    standby.cancelled() or standby.exception()
    assert boat.pilot.keys() == []


# --------------------------------------------------------------------------- the mechanism


async def test_the_connection_of_a_command_is_identified(hass: HomeAssistant, boat,
                                                         monkeypatch, caplog) -> None:
    """THE CANARY: fails when a new aiohttp no longer says which connection it uses.

    Withdrawing a request needs its socket, and aiohttp has no public way
    from a request to its connection: the engine learns it in
    ``ClientRequest.send(conn)``, through the session's ``request_class``. If
    this test fails after an aiohttp or Home Assistant upgrade, commands still
    work, but a command that times out can again be delivered late (and the
    integration logs a warning saying so). Fix ``_CommandRequest``.
    """
    boat.plugin.verify_interval = 0.2
    live(boat)
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    assert engine._session._request_class is signalk._CommandRequest
    assert issubclass(signalk._CommandRequest, aiohttp.ClientRequest)
    assert engine.put_protected is None            # nothing sent yet
    seen: list[tuple[bool, bool, bool]] = []
    reset = signalk._reset_connection
    resets: list[object] = []
    monkeypatch.setattr(signalk, "_reset_connection",
                        lambda conn: resets.append(conn) or reset(conn))
    reset_closing = signalk._reset_closing
    monkeypatch.setattr(signalk, "_reset_closing",
                        lambda call: resets.append(call) or reset_closing(call))
    # (asked for, done, SO_LINGER on the socket afterwards)
    linger: list[tuple[bool, bool, tuple[int, int]]] = []
    reset_on_close = signalk._reset_on_close

    def spy_linger(transport, on=True):
        done = reset_on_close(transport, on)
        sock = transport.get_extra_info("socket")
        option = sock.getsockopt(socket.SOL_SOCKET, socket.SO_LINGER, 8)
        onoff, seconds = struct.unpack("ii", option)
        linger.append((on, done, (bool(onoff), seconds)))
        return done

    monkeypatch.setattr(signalk, "_reset_on_close", spy_linger)

    original = signalk.SignalKEngine._async_put_send

    async def spy(self, call, url, value):
        result = await original(self, call, url, value)
        # the request is answered and its connection is back in the pool:
        # nothing of this command's may be reset any more
        seen.append((call.seen, call.conn is not None,
                     reset(call.conn) or reset_closing(call)))
        return result

    monkeypatch.setattr(signalk.SignalKEngine, "_async_put_send", spy)
    await hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True)
    # (the plugin's own idea of the state lags the pilot's by its echo: asked before
    # it reads Auto it would refuse the course change and be asked a second time,
    # a fourth request that is no fault of aiohttp's)
    await wait_for(lambda: boat.plugin._state() == "auto" and not boat.plugin._echo_timers,
                   what="the plugin's view of the pilot")
    await hass.services.async_call(DOMAIN, "set_heading", {"heading": 120}, blocking=True)
    await hass.services.async_call("switch", "turn_off", {"entity_id": SWITCH}, blocking=True)
    assert seen == [(True, True, False)] * 3
    assert engine.put_protected is True
    # a command that is answered is left alone: nothing was reset ...
    assert resets == []
    # ... and its connection, set to be reset by whatever closes it for as long
    # as the request is unanswered, went back to the pool with its ordinary close
    assert linger == [(True, True, (True, 0)), (False, True, (False, 0))] * 3
    assert rest_puts(boat) == ["auto", 120.0, "standby"]
    assert signalk._unprotected_warned is False and signalk._send_hook_works is True
    assert integration_log(caplog, logging.WARNING) == []
    assert engine._puts == set()


async def test_without_the_connection_a_timeout_behaves_as_before_and_warns_once(
    hass: HomeAssistant, boat, proxy, short_timeout, monkeypatch, caplog
) -> None:
    """An aiohttp that does not hand the request its connection: the fallback.

    Commands work as before, the timeout says what it said before (nothing
    is promised about late delivery) and the log says once what is missing.
    """
    monkeypatch.setattr(signalk._CommandRequest, "send", aiohttp.ClientRequest.send)
    monkeypatch.setattr(signalk, "_unprotected_warned", False)
    boat.plugin.verify_interval = 0.2
    live(boat)
    entry = await setup_sk(hass, boat, port=proxy.port)
    engine = entry.runtime_data
    await hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True)
    await hass.services.async_call("switch", "turn_off", {"entity_id": SWITCH}, blocking=True)
    assert rest_puts(boat) == ["auto", "standby"]
    assert engine.put_protected is False
    warnings = integration_log(caplog, logging.WARNING)
    assert len(warnings) == 1 and warnings[0].startswith(UNPROTECTED), warnings
    assert aiohttp.__version__ in warnings[0]

    proxy.hold_uplink()
    msg = await call_err(hass, "switch", "turn_on", {"entity_id": SWITCH})
    assert msg == NOT_WITHDRAWN
    stuck = held_puts(proxy)
    assert len(stuck) == 1
    assert await ended(stuck[0]) == "eof"          # an ordinary close, as before
    assert len(integration_log(caplog, logging.WARNING)) == 1
    await link_recovers(hass, proxy)
    assert engine._puts == set()


async def test_a_command_that_never_got_a_connection_was_not_sent_and_says_so(
    hass: HomeAssistant, boat, short_timeout, monkeypatch, caplog
) -> None:
    """A timeout before aiohttp had a connection for the request: nothing was written.

    That is not the fallback: no protection was missing, the log stays quiet,
    and the user is told that nothing was sent (for Standby: that it could
    NOT be sent), not that it "may or may not have reached the pilot".
    """
    monkeypatch.setattr(signalk, "_unprotected_warned", False)
    in_auto(boat, 100.0)
    live(boat)
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    assert signalk._send_hook_works is True        # the stream's own request came through
    waiting = stall_connect(monkeypatch, engine)
    caplog.clear()
    t0 = time.monotonic()
    msg = await call_err(hass, "button", "press", {"entity_id": STANDBY})
    assert TIMEOUT - 0.1 < time.monotonic() - t0 < TIMEOUT + 0.6
    assert msg == STANDBY_NO_CONNECTION
    assert msg.startswith("Standby could NOT be sent: ") and msg.endswith(", check the p70")
    assert await call_err(hass, DOMAIN, "set_heading", {"heading": 140}) == (
        SK_PREFIX + NO_CONNECTION
    )
    assert waiting == ["PUT", "PUT"]
    assert integration_log(caplog, logging.WARNING) == []
    assert signalk._unprotected_warned is False and engine.put_protected is None
    assert engine._puts == set()
    await settle(hass, 0.3)
    assert rest_puts(boat) == [] and boat.pilot.commands == [] and boat.pilot.state == "auto"


async def test_a_socket_that_cannot_be_set_to_reset_warns_and_falls_back(
    hass: HomeAssistant, boat, proxy, short_timeout, monkeypatch, caplog
) -> None:
    """The connection is known, but its socket does not take the option.

    Without it an abort is one more ordinary close: nothing may be claimed.
    """
    monkeypatch.setattr(signalk, "_reset_on_close", lambda transport, on=True: False)
    monkeypatch.setattr(signalk, "_unprotected_warned", False)
    boat.plugin.verify_interval = 0.2
    live(boat)
    entry = await setup_sk(hass, boat, port=proxy.port)
    engine = entry.runtime_data
    await hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True)
    await hass.services.async_call("switch", "turn_off", {"entity_id": SWITCH}, blocking=True)
    assert rest_puts(boat) == ["auto", "standby"]
    assert engine.put_protected is False
    warnings = integration_log(caplog, logging.WARNING)
    assert len(warnings) == 1 and warnings[0].startswith(UNPROTECTED), warnings
    assert "the connection's socket cannot be set to reset" in warnings[0]

    proxy.hold_uplink()
    msg = await call_err(hass, "switch", "turn_on", {"entity_id": SWITCH})
    assert msg == NOT_WITHDRAWN
    stuck = held_puts(proxy)
    assert len(stuck) == 1
    assert await ended(stuck[0]) == "eof"          # an ordinary close: no reset was possible
    assert engine.put_protected is False
    assert len(integration_log(caplog, logging.WARNING)) == 1
    await link_recovers(hass, proxy)
    assert engine._puts == set()


async def test_a_connection_that_cannot_get_its_ordinary_close_back_is_not_reused(
    hass: HomeAssistant, boat, monkeypatch
) -> None:
    """An answered command's connection that is still set to reset is closed, not pooled.

    Back in the pool as it is, it would be reset by whatever closes it next,
    with somebody else's request on it.
    """
    boat.plugin.verify_interval = 0.2
    live(boat)
    await setup_sk(hass, boat)
    reset_on_close = signalk._reset_on_close
    monkeypatch.setattr(signalk, "_reset_on_close",
                        lambda transport, on=True: reset_on_close(transport, on) and on)
    used: list = []
    note = signalk._note_connection

    def spy(call, conn) -> None:
        note(call, conn)
        used.append(call.transport)

    monkeypatch.setattr(signalk, "_note_connection", spy)
    await hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True)
    await hass.services.async_call("switch", "turn_off", {"entity_id": SWITCH}, blocking=True)
    assert rest_puts(boat) == ["auto", "standby"]
    assert len(used) == 2 and None not in used
    assert used[0] is not used[1], "the connection was used again"
    assert used[0].is_closing() and used[1].is_closing()


async def test_a_session_that_takes_no_request_class_still_works_and_warns_once(
    hass: HomeAssistant, boat, proxy, short_timeout, monkeypatch, caplog
) -> None:
    """A Home Assistant whose session factory does not pass ``request_class`` on."""
    create = signalk.async_create_clientsession

    def old_style(hass, *args, **kwargs):
        if "request_class" in kwargs:
            raise TypeError("got an unexpected keyword argument 'request_class'")
        return create(hass, *args, **kwargs)

    monkeypatch.setattr(signalk, "async_create_clientsession", old_style)
    monkeypatch.setattr(signalk, "_unprotected_warned", False)
    boat.plugin.verify_interval = 0.2
    live(boat)
    entry = await setup_sk(hass, boat, port=proxy.port)
    engine = entry.runtime_data
    assert engine._session._request_class is aiohttp.ClientRequest
    warnings = integration_log(caplog, logging.WARNING)
    assert len(warnings) == 1 and warnings[0].startswith(UNPROTECTED), warnings
    assert "the HTTP session does not take a request class" in warnings[0]
    await hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True)
    await hass.services.async_call("switch", "turn_off", {"entity_id": SWITCH}, blocking=True)
    assert rest_puts(boat) == ["auto", "standby"]
    assert engine.put_protected is False

    proxy.hold_uplink()
    msg = await call_err(hass, "switch", "turn_on", {"entity_id": SWITCH})
    assert msg == NOT_WITHDRAWN
    stuck = held_puts(proxy)
    assert len(stuck) == 1 and await ended(stuck[0]) == "eof"
    assert len(integration_log(caplog, logging.WARNING)) == 1
    await link_recovers(hass, proxy)
    assert engine._puts == set()


async def test_a_connection_that_cannot_be_read_warns_and_falls_back(
    hass: HomeAssistant, boat, proxy, short_timeout, monkeypatch, caplog
) -> None:
    """aiohttp calls send(), but what it passes has no transport any more."""

    class Opaque:
        """Stands in for a Connection without a ``transport``."""

        def __init__(self, conn) -> None:
            self._conn = conn

        def __getattr__(self, name: str):
            if name == "transport":
                raise AttributeError(name)
            return getattr(self._conn, name)

    note = signalk._note_connection
    monkeypatch.setattr(signalk, "_note_connection",
                        lambda call, conn: note(call, Opaque(conn)))
    monkeypatch.setattr(signalk, "_unprotected_warned", False)
    live(boat)
    entry = await setup_sk(hass, boat, port=proxy.port)
    proxy.hold_uplink()
    msg = await call_err(hass, "switch", "turn_on", {"entity_id": SWITCH})
    assert msg == NOT_WITHDRAWN
    assert entry.runtime_data.put_protected is False
    warnings = integration_log(caplog, logging.WARNING)
    assert len(warnings) == 1 and warnings[0].startswith(UNPROTECTED), warnings
    proxy.release_uplink()
    await settle(hass, 0.3)


# --------------------------------------------------------------------------- cancel, unload, stop


async def test_a_cancelled_command_is_withdrawn(hass: HomeAssistant, boat, proxy,
                                                monkeypatch) -> None:
    """The caller is cancelled (a restarted script): its request must not outlive it."""
    monkeypatch.setattr(signalk, "HTTP_TIMEOUT", 5.0)
    live(boat)
    entry = await setup_sk(hass, boat, port=proxy.port)
    proxy.hold_uplink()
    engage = start(hass, "switch", "turn_on", {"entity_id": SWITCH})
    await wait_for(lambda: held_puts(proxy), what="the engage on the link")
    engage.cancel()
    with pytest.raises(asyncio.CancelledError):
        await engage
    stuck = held_puts(proxy)
    assert await ended(stuck[0]) == "reset", "closed normally: the PUT is still delivered"
    assert entry.runtime_data._puts == set()
    assert [t for t in asyncio.all_tasks() if DOMAIN + " signalk put" in t.get_name()] == []
    await link_recovers(hass, proxy)
    assert rest_puts(boat) == [] and boat.pilot.state == "standby"


async def test_unload_while_a_command_is_stuck_on_the_link(hass: HomeAssistant, boat, proxy,
                                                          short_timeout) -> None:
    """The entry is unloaded with a PUT on a stalled link.

    The command keeps its session until it returns, gives up after its
    timeout as usual and withdraws the request. `verify_cleanup` fails this
    test for any task, timer or thread that is left behind.
    """
    live(boat)
    entry = await setup_sk(hass, boat, port=proxy.port)
    engine = entry.runtime_data
    proxy.hold_uplink()
    engage = start(hass, "switch", "turn_on", {"entity_id": SWITCH})
    await wait_for(lambda: held_puts(proxy), what="the engage on the link")
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert not engage.done()
    assert not engine._session.closed, "the session was taken from under a running command"
    assert await error_of(engage, TIMEOUT + 1.0) == TIMED_OUT
    stuck = held_puts(proxy)
    assert len(stuck) == 1 and await ended(stuck[0]) == "reset"
    await asyncio.sleep(0)
    assert engine._puts == set()
    assert engine._session.closed
    assert [t for t in asyncio.all_tasks() if DOMAIN in t.get_name() and not t.done()] == []
    await wait_for(lambda: all(c.ending is not None for c in proxy.connections),
                   timeout=2.0, what="every socket closed")
    await link_recovers(hass, proxy)
    assert rest_puts(boat) == [] and boat.pilot.state == "standby"


async def test_ha_stop_while_a_command_is_stuck_on_the_link(hass: HomeAssistant, boat, proxy,
                                                           short_timeout) -> None:
    """Home Assistant stops with a PUT on a stalled link: withdrawn, nothing left over.

    Home Assistant cancels a service call that is still running when it has
    finished its own shutdown stages. Left to aiohttp, that cancellation is an
    ordinary close, and the engage would go out after Home Assistant is gone.
    """
    live(boat)
    entry = await setup_sk(hass, boat, port=proxy.port)
    engine = entry.runtime_data
    proxy.hold_uplink()
    engage = start(hass, "switch", "turn_on", {"entity_id": SWITCH})
    await wait_for(lambda: held_puts(proxy), what="the engage on the link")
    await hass.async_stop()
    assert engage.done()
    if not engage.cancelled():
        # a slow shutdown: the command reached its own timeout first
        assert str(engage.exception()) == TIMED_OUT
    stuck = held_puts(proxy)
    assert len(stuck) == 1 and await ended(stuck[0]) == "reset"
    assert engine._puts == set() and engine._session.closed
    assert [t for t in asyncio.all_tasks() if DOMAIN in t.get_name() and not t.done()] == []
    await wait_for(lambda: all(c.ending is not None for c in proxy.connections),
                   timeout=2.0, what="every socket closed")
    proxy.release_uplink()
    await asyncio.sleep(0.5)
    assert rest_puts(boat) == [] and boat.pilot.state == "standby"
