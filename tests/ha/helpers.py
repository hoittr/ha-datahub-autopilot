"""Shared helpers for the Home Assistant tests."""

from __future__ import annotations

import asyncio
from pathlib import Path
import time
from typing import Any, Callable

from homeassistant.core import Event, HomeAssistant, callback
from ha_plugin import MockConfigEntry

from fake_signalk import Boat

DOMAIN = "datahub_autopilot"
REPO = Path(__file__).resolve().parent.parent.parent
DOCS = REPO / "docs"
DOC_FILES = [REPO / "README.md", *sorted(DOCS.glob("*.md"))]


def doc_text(path: Path) -> str:
    """A documentation page as one line of text, whitespace collapsed."""
    return " ".join(path.read_text().split())


SWITCH = "switch.autopilot_remote_steering"
PORT_10 = "button.autopilot_remote_port_10"
PORT_1 = "button.autopilot_remote_port_1"
STBD_1 = "button.autopilot_remote_starboard_1"
STBD_10 = "button.autopilot_remote_starboard_10"
STANDBY = "button.autopilot_remote_standby"
LOCKED = "sensor.autopilot_remote_locked_heading"
PILOT_STATE = "sensor.autopilot_remote_pilot_state"
BOAT_HEADING = "sensor.autopilot_remote_boat_heading"
SOG = "sensor.autopilot_remote_speed_over_ground"
RUDDER = "sensor.autopilot_remote_rudder_angle"
LINK = "binary_sensor.autopilot_remote_data_link"
NUMBER = "number.autopilot_remote_target_heading"

# How the domain services name the remote in an error (entry title + backend).
SK_PREFIX = "Autopilot remote (Signal K): "

README_ENTITY_IDS = {
    SWITCH, PORT_10, PORT_1, STBD_1, STBD_10, STANDBY, LOCKED, PILOT_STATE, BOAT_HEADING,
    SOG, RUDDER, LINK, NUMBER,
}


async def wait_for(cond: Callable[[], Any], timeout: float = 5.0, interval: float = 0.01,
                   what: str = "condition") -> Any:
    """Poll in real time until cond() is truthy; raise AssertionError on timeout."""
    deadline = time.monotonic() + timeout
    while True:
        value = cond()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out after {timeout}s waiting for {what}")
        await asyncio.sleep(interval)


async def settle(hass: HomeAssistant, seconds: float = 0.1) -> None:
    await asyncio.sleep(seconds)
    await hass.async_block_till_done()


def sk_entry(boat: Boat, *, title: str = "Autopilot remote", username: str = "",
             password: str = "", **extra: Any) -> MockConfigEntry:
    data = {
        "backend": "signalk",
        "host": boat.sk.host,
        "port": boat.sk.port,
        "ssl": False,
        "username": username,
        "password": password,
    }
    data.update(extra)
    return MockConfigEntry(
        domain=DOMAIN,
        version=2,
        title=title,
        data=data,
        unique_id=f"signalk-{boat.sk.host}:{boat.sk.port}",
    )


async def setup_sk(hass: HomeAssistant, boat: Boat, *, wait_connected: bool = True,
                   **kwargs: Any) -> MockConfigEntry:
    entry = sk_entry(boat, **kwargs)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    if wait_connected:
        await wait_for(lambda: entry.runtime_data.connected, what="engine.connected")
        # the subscribe replay (the mirror's seed) arrives right after connected flips:
        # within milliseconds on an idle machine, later on a loaded one, where a test
        # would otherwise find the entities still unavailable
        await seeded(entry.runtime_data, boat)
        await settle(hass, 0.15)
    return entry


async def seeded(engine: Any, boat: Boat, timeout: float = 3.0) -> None:
    """Wait until the engine has been given the pilot state Signal K holds, if any.

    Best effort, and no assertion: a test may be about a state that never arrives.
    """
    if boat.sk.get_self_path("steering.autopilot.state.value") is None:
        return
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        paths = getattr(engine, "_paths", None)
        if paths is None or paths["steering.autopilot.state"].seen:
            return
        await asyncio.sleep(0.01)


def in_auto(boat: Boat, heading_deg: float = 100.0) -> None:
    """Pilot steering in Auto on heading_deg, as last broadcast on the bus."""
    import math

    boat.pilot.heading = math.radians(heading_deg)
    boat.pilot.state = "auto"
    boat.pilot.locked = boat.pilot.quantize(math.radians(heading_deg))
    boat.pilot.publish_all()


def live(boat: Boat, period: float = 0.25) -> None:
    """Background N2K traffic, like a powered bus: keeps the pilot data fresh."""
    boat.pilot.start_broadcast(period)


def rest_puts(boat: Boat, path: str | None = None) -> list:
    return [p["value"] for p in boat.sk.put_log
            if p["via"] == "rest" and (path is None or p["path"] == path)]


def ws_puts(boat: Boat, path: str | None = None) -> list:
    return [p["value"] for p in boat.sk.put_log
            if p["via"] == "ws" and (path is None or p["path"] == path)]


def assert_keys_paced(key_sends: list[tuple[float, float]], count: int) -> None:
    """``count`` keys were sent, each KEYPRESS_GAP after the one before.

    ``key_sends`` is the fixture of that name. Two checks that together bound
    what goes out on the wire:

    - every key is stamped at least KEYPRESS_GAP after the previous stamp.
      That is the pacing itself, on the integration's own clock, so it is
      exact: the slack only covers the event loop's timer resolution;
    - every key is handed to the socket as it is stamped. Nothing awaits in
      between, so the allowance is only for a pause of the whole process.
    """
    from custom_components.datahub_autopilot.signalk import KEYPRESS_GAP

    assert len(key_sends) == count
    stamps = [stamped for stamped, _ in key_sends]
    if count > 1:
        assert min(b - a for a, b in zip(stamps, stamps[1:])) >= KEYPRESS_GAP - 0.001
    assert all(0 <= sent - stamped < 0.1 for stamped, sent in key_sends), key_sends


def st(hass: HomeAssistant, entity_id: str) -> str | None:
    state = hass.states.get(entity_id)
    return None if state is None else state.state


def all_states(hass: HomeAssistant) -> dict[str, str]:
    return {s.entity_id: s.state for s in hass.states.async_all() if "autopilot" in s.entity_id}


def capture_events(hass: HomeAssistant, event_type: str) -> list:
    """Every event of this type from now on, in the order it is fired.

    The listener is a ``@callback``, so Home Assistant runs it inside the
    fire. A plain function would be handed to the executor instead: the event
    would reach the list a thread hop later, after whatever fired it has
    returned, and two events in no guaranteed order.
    """
    events: list = []

    @callback
    def record(event: Event) -> None:
        events.append(event)

    hass.bus.async_listen(event_type, record)
    return events


def integration_log(caplog, level: int) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= level and r.name.startswith("custom_components.datahub_autopilot")
    ]
