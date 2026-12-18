"""Unload / reload / remove, several entries at once, server restarts and hangs.

`verify_cleanup` (pytest-homeassistant-custom-component) fails any test here
that leaves a task, timer or thread behind, so a pass also means "no leak".
"""

from __future__ import annotations

import asyncio
import logging
import time

import pytest
from aiohttp import web
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from ha_plugin import MockConfigEntry

from fake_signalk import PATH_STATE, Boat
from helpers import (
    DOMAIN, LINK, PILOT_STATE, SK_PREFIX, STBD_1, SWITCH, all_states, capture_events,
    in_auto, integration_log, rest_puts, setup_sk, settle, sk_entry, st, wait_for,
)

# One Signal K engine runs two tasks: the stream reader and the 1 s watchdog.
ENGINE_TASKS = 2


def engine_tasks() -> list[asyncio.Task]:
    return [t for t in asyncio.all_tasks() if DOMAIN in t.get_name() and not t.done()]


# --------------------------------------------------------------------------- unload / reload


async def test_unload_closes_the_socket_and_never_touches_the_pilot(hass: HomeAssistant,
                                                                   boat) -> None:
    """Unloading while the pilot is steering must leave it steering."""
    disengaged = capture_events(hass, "datahub_autopilot_disengaged")
    in_auto(boat)
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    assert len(boat.sk.ws_clients) == 1 and len(engine_tasks()) == ENGINE_TASKS
    assert sorted(t.get_name() for t in engine_tasks()) == [
        "datahub_autopilot signalk watchdog 127.0.0.1",
        "datahub_autopilot signalk ws 127.0.0.1",
    ]

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    await wait_for(lambda: not boat.sk.ws_clients, what="server sees the socket close")

    assert entry.state is ConfigEntryState.NOT_LOADED
    assert engine_tasks() == []
    assert boat.sk.put_log == [] and boat.pilot.state == "auto"
    assert disengaged == []
    assert set(all_states(hass).values()) == {"unavailable"}
    # the engine's own HTTP session is released (detached: the connector is HA's)
    assert engine._session.closed


async def test_reload_three_times_keeps_exactly_one_socket(hass: HomeAssistant, boat,
                                                          caplog) -> None:
    in_auto(boat)
    entry = await setup_sk(hass, boat)
    for _ in range(3):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        await wait_for(lambda: entry.runtime_data.connected, what="reconnected after reload")
        # (`connected` flips before the engine has subscribed: the pilot's
        # state is replayed after it)
        await wait_for(lambda: st(hass, SWITCH) == "on", what="pilot state replayed after reload")
        await settle(hass, 0.1)
        assert len(boat.sk.ws_clients) == 1
        assert len(engine_tasks()) == ENGINE_TASKS
        assert st(hass, SWITCH) == "on"
    assert boat.sk.max_concurrent_ws == 1
    assert len(boat.sk.ws_connect_log) == 4
    assert boat.sk.put_log == []
    # a deliberate unload / reload is not an outage: nothing to warn about
    assert integration_log(caplog, logging.WARNING) == []


async def test_reload_fires_no_engage_or_disengage_event(hass: HomeAssistant, boat) -> None:
    engaged = capture_events(hass, "datahub_autopilot_engaged")
    disengaged = capture_events(hass, "datahub_autopilot_disengaged")
    in_auto(boat)
    entry = await setup_sk(hass, boat)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await wait_for(lambda: entry.runtime_data.connected, what="reconnected")
    await settle(hass, 0.2)
    assert engaged == [] and disengaged == []


async def test_unload_while_waiting_to_reconnect(hass: HomeAssistant, boat) -> None:
    """Server down, engine sitting in its 5 s reconnect sleep (production delay)."""
    entry = sk_entry(boat)
    await boat.sk.stop()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await settle(hass, 0.3)
    t0 = time.monotonic()
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert time.monotonic() - t0 < 1.0
    assert engine_tasks() == []


async def test_unload_during_a_hanging_handshake(hass: HomeAssistant, boat) -> None:
    """TCP connects, the HTTP upgrade is never answered."""
    release = asyncio.Event()

    async def hook(request: web.Request):
        if request.path == "/signalk/v1/stream":
            await release.wait()
        return None

    boat.sk.http_hook = hook
    entry = await setup_sk(hass, boat, wait_connected=False)
    await wait_for(lambda: any(h["path"] == "/signalk/v1/stream" for h in boat.sk.http_log),
                   what="handshake started")
    t0 = time.monotonic()
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert time.monotonic() - t0 < 1.0
    assert engine_tasks() == []
    release.set()
    await asyncio.sleep(0.05)


async def test_unload_while_a_command_is_waiting_for_confirmation(hass: HomeAssistant,
                                                                 boat) -> None:
    """A command waiting for its confirmation survives the unload and still reports.

    After the unload the mirror is gone, so the plugin's verdict (polled over
    the engine's own session, which is kept until the command returns) decides.
    """
    boat.plugin.verify_interval = 0.3
    boat.pilot.latency = 0.6                  # the pilot takes its time
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    call = hass.async_create_task(
        hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True)
    )
    await wait_for(lambda: boat.sk.put_log, what="PUT sent")
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert not call.done()
    assert not engine._session.closed, "the session was taken from under a running command"
    await asyncio.wait_for(call, 5)          # completes (pilot confirmed), no hang
    assert boat.pilot.state == "auto"
    await asyncio.sleep(0)
    assert engine_tasks() == []
    assert engine._session.closed
    # a new command on the unloaded engine is refused, not sent
    with pytest.raises(HomeAssistantError):
        await engine.async_disengage()
    assert rest_puts(boat, PATH_STATE) == ["auto"]


async def test_setup_failure_in_a_platform_stops_the_engine(hass: HomeAssistant, boat,
                                                           monkeypatch) -> None:
    """Home Assistant does not unload an entry whose setup failed: nothing may be left
    running (stream, watchdog, session) for an entry that is not loaded."""
    in_auto(boat)
    engines = []
    from custom_components.datahub_autopilot import signalk

    original = signalk.SignalKEngine.async_start

    async def start(self) -> None:
        engines.append(self)
        await original(self)

    async def boom(entry, platforms) -> None:
        await wait_for(lambda: engines and engines[0].connected, what="engine connected")
        raise RuntimeError("platform import failed")

    monkeypatch.setattr(signalk.SignalKEngine, "async_start", start)
    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", boom)
    entry = sk_entry(boat)
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    await wait_for(lambda: not boat.sk.ws_clients, what="socket closed")
    assert engine_tasks() == []
    assert engines[0]._session.closed


async def test_remove_entry_cleans_registry_and_socket(hass: HomeAssistant, boat) -> None:
    from homeassistant.helpers import device_registry as dr, entity_registry as er

    entry = await setup_sk(hass, boat)
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    await wait_for(lambda: not boat.sk.ws_clients, what="socket closed")
    assert er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id) == []
    assert dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id) == []
    assert all_states(hass) == {}
    assert engine_tasks() == []


async def test_ha_stop_closes_the_socket(hass: HomeAssistant, boat) -> None:
    in_auto(boat)
    await setup_sk(hass, boat)
    await hass.async_stop()
    await wait_for(lambda: not boat.sk.ws_clients, what="socket closed at shutdown")
    assert boat.sk.put_log == [] and boat.pilot.state == "auto"


async def test_unload_after_the_stop_event_logs_no_error(hass: HomeAssistant, boat,
                                                        caplog) -> None:
    """Home Assistant stops, then the entry is unloaded (a reload during shutdown).

    The stop listener is a one-shot: once the stop event has fired it is gone,
    and removing it again made Home Assistant log "Unable to remove unknown
    job listener" with a traceback.
    """
    from homeassistant.const import EVENT_HOMEASSISTANT_STOP

    in_auto(boat)
    entry = await setup_sk(hass, boat)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    await wait_for(lambda: not boat.sk.ws_clients, what="socket closed on the stop event")
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    errors = [f"{r.name}: {r.getMessage()}" for r in caplog.records
              if r.levelno >= logging.ERROR]
    assert errors == [], errors
    assert boat.sk.put_log == [] and boat.pilot.state == "auto"


async def test_unload_after_the_stop_event_logs_no_error_on_the_datahub_backend(
    hass: HomeAssistant, datahub, caplog
) -> None:
    from homeassistant.const import EVENT_HOMEASSISTANT_STOP

    legacy = await legacy_entry(hass, datahub)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(legacy.entry_id)
    await hass.async_block_till_done()
    errors = [f"{r.name}: {r.getMessage()}" for r in caplog.records
              if r.levelno >= logging.ERROR]
    assert errors == [], errors


async def test_unload_removes_the_stop_listener(hass: HomeAssistant, boat, monkeypatch) -> None:
    """Without a stop event the listener is still there at unload, and must go."""
    from homeassistant.const import EVENT_HOMEASSISTANT_STOP

    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    calls: list = []

    async def spy(event) -> None:
        calls.append(event)

    monkeypatch.setattr(engine, "async_on_ha_stop", spy)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    assert calls == [], "the unloaded entry still listens for the stop event"


# --------------------------------------------------------------------------- server behaviour


async def test_server_restart_reconnects_and_resubscribes(hass: HomeAssistant, boat,
                                                         fast_reconnect, caplog) -> None:
    in_auto(boat)
    boat.pilot.start_broadcast(0.25)          # live bus traffic (see MIR-3 for why it matters)
    entry = await setup_sk(hass, boat)
    await boat.sk.restart()
    await wait_for(lambda: not entry.runtime_data.connected, what="disconnect seen")
    assert st(hass, SWITCH) == "unavailable" and st(hass, LINK) == "off"
    await wait_for(lambda: entry.runtime_data.connected, what="reconnect")
    await wait_for(lambda: st(hass, SWITCH) == "on", what="pilot state replayed after the restart")
    await settle(hass, 0.2)
    assert st(hass, SWITCH) == "on" and st(hass, LINK) == "on"
    boat.pilot.p70_set_mode("standby")
    await wait_for(lambda: st(hass, PILOT_STATE) == "standby", what="live after restart")
    subs = [m for m in boat.sk.ws_message_log if isinstance(m, dict) and "subscribe" in m]
    assert len(subs) == 2
    assert integration_log(caplog, logging.ERROR) == []


async def test_reconnect_delay_is_five_seconds(hass: HomeAssistant, boat) -> None:
    """Observation with the production constant: a dropped socket is back ~5 s later."""
    in_auto(boat)
    entry = await setup_sk(hass, boat)
    await boat.sk.drop_ws()
    t0 = time.monotonic()
    await wait_for(lambda: not entry.runtime_data.connected, what="disconnect")
    await wait_for(lambda: entry.runtime_data.connected, timeout=8, what="reconnect")
    assert 4.5 < time.monotonic() - t0 < 6.5


@pytest.mark.slow
@pytest.mark.timeout(90)
async def test_silently_dead_link_is_noticed_within_a_minute(hass: HomeAssistant,
                                                             socket_enabled) -> None:
    """Boat Wi-Fi drops without FIN/RST: neither data nor pongs arrive any more.

    The pilot's data is 10 s old first: the entities stop showing it. The link
    itself is found dead by aiohttp's heartbeat=30 (ping after 30 s idle, then
    15 s for the pong).
    """
    boat = Boat()
    boat.sk.ws_autoping = False               # the dead peer answers no pings
    await boat.start()
    try:
        in_auto(boat)
        entry = await setup_sk(hass, boat)
        assert st(hass, SWITCH) == "on"
        t0 = time.monotonic()                 # from here on: total silence
        await wait_for(lambda: st(hass, SWITCH) == "unavailable", timeout=12, interval=0.1,
                       what="stale pilot data no longer shown")
        assert time.monotonic() - t0 < 11.5
        assert st(hass, LINK) == "on", "the link itself is not known to be dead yet"
        await wait_for(lambda: not entry.runtime_data.connected, timeout=70, interval=0.25,
                       what="dead link detected")
        took = time.monotonic() - t0
        await hass.async_block_till_done()
        assert st(hass, SWITCH) == "unavailable" and st(hass, LINK) == "off"
        assert 25 < took < 60, took
        assert await hass.config_entries.async_unload(entry.entry_id)
    finally:
        await boat.stop()


async def test_backoff_doubles_to_its_cap_and_resets_after_a_hello(
    hass: HomeAssistant, boat, fast_reconnect, monkeypatch, caplog
) -> None:
    """Reconnect delay: first 5 s, doubling to 60 s; back to 5 s once a hello arrived.

    (Scaled here: 0.2 s doubling to 0.8 s.) One WARNING for the whole outage,
    DEBUG for the repeats, INFO when it is over.
    """
    from custom_components.datahub_autopilot import signalk

    monkeypatch.setattr(signalk, "RECONNECT_MAX", 0.8)
    caplog.set_level(logging.DEBUG, logger="custom_components.datahub_autopilot")
    in_auto(boat)
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    attempts: list[float] = []

    async def refuse(request: web.Request):
        if request.path == "/signalk/v1/stream":
            attempts.append(time.monotonic())
            return web.Response(status=503, text="starting")
        return None

    boat.sk.http_hook = refuse
    await boat.sk.drop_ws()
    t0 = time.monotonic()
    await wait_for(lambda: len(attempts) >= 6, timeout=8, what="six refused attempts")
    gaps = [b - a for a, b in zip([t0] + attempts, attempts)]
    for gap, expected in zip(gaps, [0.2, 0.4, 0.8, 0.8, 0.8, 0.8]):
        assert expected - 0.03 <= gap <= expected + 0.2, (gaps, expected)
    warnings = integration_log(caplog, logging.WARNING)
    assert len(warnings) == 1 and "disconnected" in warnings[0], warnings
    repeats = [r.getMessage() for r in caplog.records
               if r.levelno == logging.DEBUG and "Cannot reach Signal K" in r.getMessage()]
    assert len(repeats) >= 5 and all("503" in m for m in repeats), repeats

    boat.sk.http_hook = None                  # the server is back
    await wait_for(lambda: engine.connected, timeout=3, what="reconnected")
    assert any("reconnected" in m for m in integration_log(caplog, logging.INFO))
    assert len(integration_log(caplog, logging.WARNING)) == 1
    # the hello reset the backoff: the next drop is retried after the FIRST delay
    await boat.sk.drop_ws()
    t1 = time.monotonic()
    await wait_for(lambda: not engine.connected, what="dropped")
    await wait_for(lambda: engine.connected, timeout=3, what="reconnected again")
    assert time.monotonic() - t1 < 0.2 + 0.25
    # ... and that second outage gets its own single warning
    assert len(integration_log(caplog, logging.WARNING)) == 2


async def test_hanging_handshake_times_out_and_is_retried(hass: HomeAssistant, boat,
                                                         fast_reconnect, monkeypatch) -> None:
    """TCP connects, the HTTP upgrade is never answered: give up after the connect
    timeout (15 s in production) instead of waiting forever."""
    from custom_components.datahub_autopilot import signalk

    monkeypatch.setattr(signalk, "CONNECT_TIMEOUT", 0.4)
    release = asyncio.Event()
    hanging = {"on": True, "count": 0}

    async def hook(request: web.Request):
        if request.path == "/signalk/v1/stream" and hanging["on"]:
            hanging["count"] += 1
            await release.wait()
        return None

    boat.sk.http_hook = hook
    in_auto(boat)
    entry = await setup_sk(hass, boat, wait_connected=False)
    await wait_for(lambda: hanging["count"] >= 3, timeout=5, what="three timed-out attempts")
    assert not entry.runtime_data.connected
    hanging["on"] = False
    await wait_for(lambda: entry.runtime_data.connected, timeout=3, what="connected")
    await wait_for(lambda: st(hass, SWITCH) == "on", what="pilot state replayed")
    await settle(hass, 0.2)
    assert st(hass, SWITCH) == "on"
    release.set()
    await asyncio.sleep(0.05)


# --------------------------------------------------------------------------- several entries


async def test_two_signalk_entries_are_independent_for_entities(hass: HomeAssistant, boat) -> None:
    other = Boat()
    await other.start()
    try:
        in_auto(boat)
        in_auto(other, 200.0)
        other.pilot.start_broadcast(0.25)     # live bus traffic (see MIR-3 for why it matters)
        first = await setup_sk(hass, boat)
        second = await setup_sk(hass, other, title="Tender pilot")
        assert first.state is second.state is ConfigEntryState.LOADED
        assert st(hass, SWITCH) == "on" and st(hass, "switch.tender_pilot_steering") == "on"

        await hass.services.async_call("button", "press", {"entity_id": STBD_1}, blocking=True)
        assert boat.pilot.keys() == ["+1"] and other.pilot.keys() == []

        # unloading one leaves the other alive
        assert await hass.config_entries.async_unload(first.entry_id)
        await hass.async_block_till_done()
        other.pilot.p70_set_mode("standby")
        await wait_for(lambda: st(hass, "switch.tender_pilot_steering") == "off",
                       what="second entry still live")
        assert st(hass, SWITCH) == "unavailable"
        assert await hass.config_entries.async_unload(second.entry_id)
    finally:
        await other.stop()


async def two_boats(hass: HomeAssistant, boat, other):
    """Two Signal K remotes, both loaded, both pilots live in Standby."""
    boat.plugin.verify_interval = other.plugin.verify_interval = 0.2
    boat.pilot.start_broadcast(0.25)
    other.pilot.start_broadcast(0.25)
    first = await setup_sk(hass, boat)
    second = await setup_sk(hass, other, title="Tender pilot")
    return first, second


def nothing_sent(*boats) -> bool:
    return all(b.sk.put_log == [] and b.pilot.commands == [] for b in boats)


async def test_services_refuse_to_guess_between_several_remotes(hass: HomeAssistant, boat) -> None:
    """Two remotes loaded and no config_entry_id: every service but Disengage refuses,
    before anything is sent anywhere."""
    other = Boat()
    await other.start()
    try:
        first, second = await two_boats(hass, boat, other)
        for service, data in (("engage", {}), ("set_heading", {"heading": 120}),
                              ("adjust_heading", {"degrees": 10}), ("tack", {"direction": "port"}),
                              ("advance_waypoint", {})):
            with pytest.raises(ServiceValidationError) as info:
                await hass.services.async_call(DOMAIN, service, data, blocking=True)
            message = str(info.value)
            assert "config_entry_id" in message, message
            assert "Autopilot remote (Signal K)" in message, message
            assert "Tender pilot (Signal K)" in message, message
            assert nothing_sent(boat, other), service
        assert [e for e in boat.sk.http_log + other.sk.http_log if e["method"] == "PUT"] == []
        assert boat.pilot.state == other.pilot.state == "standby"
    finally:
        for entry in hass.config_entries.async_entries(DOMAIN):
            await hass.config_entries.async_unload(entry.entry_id)
        await other.stop()


async def test_config_entry_id_selects_the_remote(hass: HomeAssistant, boat) -> None:
    other = Boat()
    await other.start()
    try:
        first, second = await two_boats(hass, boat, other)
        target = {"config_entry_id": second.entry_id}
        await hass.services.async_call(DOMAIN, "engage", target, blocking=True)
        assert (boat.pilot.state, other.pilot.state) == ("standby", "auto")
        await hass.services.async_call(DOMAIN, "adjust_heading", {"degrees": 10, **target},
                                       blocking=True)
        await hass.services.async_call(DOMAIN, "set_heading", {"heading": 150, **target},
                                       blocking=True)
        await hass.services.async_call(DOMAIN, "tack", {"direction": "starboard", **target},
                                       blocking=True)
        assert other.pilot.keys() == ["+10", "+1+10"]
        assert round(other.pilot.locked_deg) == 150
        assert nothing_sent(boat)
        # errors name the remote they come from
        with pytest.raises(HomeAssistantError) as info:
            await hass.services.async_call(DOMAIN, "advance_waypoint", target, blocking=True)
        assert str(info.value) == (
            "Tender pilot (Signal K): Pilot is in 'auto' — advancing a waypoint needs "
            "Track mode"
        )
        with pytest.raises(HomeAssistantError) as info:
            await hass.services.async_call(
                DOMAIN, "adjust_heading", {"degrees": 1, "config_entry_id": first.entry_id},
                blocking=True,
            )
        assert str(info.value) == SK_PREFIX + (
            "Pilot is in 'standby' — nudges need Auto or Wind mode (engage first)"
        )
        await hass.services.async_call(DOMAIN, "disengage", target, blocking=True)
        assert other.pilot.state == "standby"
        assert nothing_sent(boat), "a targeted disengage went to the other remote too"
    finally:
        for entry in hass.config_entries.async_entries(DOMAIN):
            await hass.config_entries.async_unload(entry.entry_id)
        await other.stop()


async def test_config_entry_id_must_name_a_loaded_remote(hass: HomeAssistant, boat) -> None:
    other = Boat()
    await other.start()
    try:
        first, second = await two_boats(hass, boat, other)
        foreign = MockConfigEntry(domain="other_integration", title="Something else")
        foreign.add_to_hass(hass)
        # every service but Disengage (which never refuses for its target: see
        # test_13_refusals.py) refuses an id that names no loaded remote
        services = (("engage", {}), ("set_heading", {"heading": 120}),
                    ("adjust_heading", {"degrees": 10}), ("tack", {"direction": "port"}),
                    ("advance_waypoint", {}))
        for bad in ("no-such-entry", foreign.entry_id):
            for service, data in services:
                with pytest.raises(ServiceValidationError) as info:
                    await hass.services.async_call(
                        DOMAIN, service, {**data, "config_entry_id": bad}, blocking=True
                    )
                assert str(info.value) == (
                    f"config_entry_id '{bad}' is not an autopilot remote"
                ), service
        assert await hass.config_entries.async_unload(second.entry_id)
        await hass.async_block_till_done()
        for service, data in services:
            with pytest.raises(ServiceValidationError) as info:
                await hass.services.async_call(
                    DOMAIN, service, {**data, "config_entry_id": second.entry_id},
                    blocking=True,
                )
            assert str(info.value) == "Autopilot remote 'Tender pilot' is not loaded", service
        assert nothing_sent(boat, other)
        # with only one remote LOADED there is nothing to guess
        await hass.services.async_call(DOMAIN, "engage", {}, blocking=True)
        assert boat.pilot.state == "auto" and other.pilot.state == "standby"
    finally:
        for entry in hass.config_entries.async_entries(DOMAIN):
            await hass.config_entries.async_unload(entry.entry_id)
        await other.stop()


async def test_disengage_without_a_target_goes_to_every_remote(hass: HomeAssistant, boat) -> None:
    """Stopping is the safe direction: Standby is sent to all of them, and one remote's
    failure does not keep it from another."""
    other = Boat()
    await other.start()
    try:
        in_auto(boat)
        in_auto(other, 200.0)
        first, second = await two_boats(hass, boat, other)
        await hass.services.async_call(DOMAIN, "disengage", {}, blocking=True)
        assert boat.pilot.state == "standby" and other.pilot.state == "standby"

        # again, with the first server unable to take the command
        boat.pilot.p70_set_mode("auto")
        other.pilot.p70_set_mode("auto")
        await settle(hass, 0.2)
        await boat.plugin.stop()
        with pytest.raises(HomeAssistantError) as info:
            await hass.services.async_call(DOMAIN, "disengage", {}, blocking=True)
        assert str(info.value) == SK_PREFIX + (
            "Signal K has no handler for this command: is the signalk-autopilot plugin "
            "installed and enabled?"
        )
        assert other.pilot.state == "standby", "the second remote did not get its Standby"
        assert boat.pilot.state == "auto"
    finally:
        for entry in hass.config_entries.async_entries(DOMAIN):
            await hass.config_entries.async_unload(entry.entry_id)
        await other.stop()


async def legacy_entry(hass: HomeAssistant, datahub) -> MockConfigEntry:
    """The migrated v1 DataHub entry an upgrader still has."""
    legacy = MockConfigEntry(domain=DOMAIN, version=1, title="Autopilot remote",
                             data={"host": datahub.host}, unique_id=datahub.host)
    legacy.add_to_hass(hass)
    assert await hass.config_entries.async_setup(legacy.entry_id)
    await hass.async_block_till_done()
    return legacy


async def test_engage_service_with_legacy_entry_still_loaded_reports_the_pilot_result(
    hass: HomeAssistant, boat, datahub
) -> None:
    """The upgrade path: the migrated v1 DataHub entry is still there, Signal K was added.

    An un-targeted engage used to run on BOTH engines: the pilot went to Auto
    through Signal K, the legacy engine could not lock a heading (DataHub off,
    or no GPS fix at the dock), and the caller got an error for a command that
    did engage the pilot. Now the call is refused before anything happens, and
    with config_entry_id it reports exactly what the named remote did.
    """
    boat.plugin.verify_interval = 0.2
    datahub.send_fix = False                   # no RMC: 'no fresh GPS fix'
    legacy = await legacy_entry(hass, datahub)
    entry = await setup_sk(hass, boat, title="Autopilot remote")

    with pytest.raises(ServiceValidationError) as info:
        await hass.services.async_call(DOMAIN, "engage", {}, blocking=True)
    assert "config_entry_id" in str(info.value)
    assert "Autopilot remote (DataHub)" in str(info.value)
    assert "Autopilot remote (Signal K)" in str(info.value)
    assert boat.pilot.state == "standby" and boat.sk.put_log == [], (
        "an error was reported for a command that was carried out"
    )

    await hass.services.async_call(DOMAIN, "engage", {"config_entry_id": entry.entry_id},
                                   blocking=True)
    assert boat.pilot.state == "auto"
    assert legacy.runtime_data.engaged is False

    # the legacy remote's own failure is its own, and says which remote it is
    with pytest.raises(HomeAssistantError) as info:
        await hass.services.async_call(DOMAIN, "engage", {"config_entry_id": legacy.entry_id},
                                       blocking=True)
    assert str(info.value).startswith("Autopilot remote (DataHub): ")
    # Signal K-only services say so for the legacy remote
    with pytest.raises(ServiceValidationError) as info:
        await hass.services.async_call(
            DOMAIN, "tack", {"direction": "port", "config_entry_id": legacy.entry_id},
            blocking=True,
        )
    assert str(info.value) == "This service requires the Signal K backend"


async def test_engage_service_with_legacy_entry_does_not_start_a_second_control_path(
    hass: HomeAssistant, boat, datahub
) -> None:
    """Same layout with the DataHub healthy: one 'engage' must not drive the pilot twice
    (Auto through Signal K AND the legacy synthetic route on the DataHub at 1 Hz)."""
    boat.plugin.verify_interval = 0.2
    legacy = await legacy_entry(hass, datahub)
    await wait_for(lambda: legacy.runtime_data.connected and legacy.runtime_data.fix_age is not None
                   and legacy.runtime_data.heading is not None, what="datahub feed live")
    entry = await setup_sk(hass, boat, title="Autopilot remote")

    def streamed() -> list[str]:
        return [s for s in datahub.udp_received if s[3:6] in ("APB", "RMB", "XTE", "BOD")]

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "engage", {}, blocking=True)
    await settle(hass, 1.3)                    # one legacy stream tick
    assert boat.pilot.state == "standby" and not streamed()

    await hass.services.async_call(DOMAIN, "engage", {"config_entry_id": entry.entry_id},
                                   blocking=True)
    await settle(hass, 1.3)
    assert boat.pilot.state == "auto"
    assert not streamed(), f"one engage call also started DataHub route streaming: {streamed()[:2]}"
    # an un-targeted disengage reaches both and leaves both idle
    await hass.services.async_call(DOMAIN, "disengage", {}, blocking=True)
    assert boat.pilot.state == "standby" and legacy.runtime_data.engaged is False


async def test_same_server_added_under_two_addresses_does_not_double_a_nudge(
    hass: HomeAssistant, boat
) -> None:
    """'venus.local' plus the Cerbo's IP can both exist as entries (the duplicate guard
    keys on the typed host). A domain service that ran once per entry would press
    +10 twice for one adjust_heading +10.

    (The second address is emulated with a second listening port on the same
    fake server; name resolution is not available inside the test.)
    """
    in_auto(boat, 100.0)
    first = await setup_sk(hass, boat)                           # first address
    site = web.TCPSite(boat.sk._runner, boat.sk.host, 0)         # same server, second address
    await site.start()
    second_port = site._server.sockets[0].getsockname()[1]
    again = MockConfigEntry(
        domain=DOMAIN, version=2, title="Autopilot remote 2",
        data={"backend": "signalk", "host": boat.sk.host, "port": second_port, "ssl": False,
              "username": "", "password": ""},
        unique_id=f"signalk-{boat.sk.host}:{second_port}",
    )
    again.add_to_hass(hass)
    assert await hass.config_entries.async_setup(again.entry_id)
    await hass.async_block_till_done()
    await wait_for(lambda: again.runtime_data.connected, what="second entry connected")
    await settle(hass, 0.2)

    with pytest.raises(ServiceValidationError) as info:
        await hass.services.async_call(DOMAIN, "adjust_heading", {"degrees": 10}, blocking=True)
    assert "config_entry_id" in str(info.value)
    await settle(hass, 0.1)
    assert boat.pilot.keys() == [], f"keys sent to the pilot: {boat.pilot.keys()}"

    await hass.services.async_call(
        DOMAIN, "adjust_heading", {"degrees": 10, "config_entry_id": first.entry_id},
        blocking=True,
    )
    await settle(hass, 0.1)
    assert boat.pilot.keys() == ["+10"], f"keys sent to the pilot: {boat.pilot.keys()}"
