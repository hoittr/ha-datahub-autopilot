"""Signal K backend: drive the Raymarine pilot via signalk-autopilot on the Cerbo GX.

The pilot itself is the source of truth. This engine mirrors its state over the
Signal K WebSocket stream (state, target heading, boat heading, SOG, rudder) and
sends commands as Signal K PUT requests, which signalk-autopilot translates into
the Raymarine proprietary N2K messages (PGN 126720 keystrokes, PGN 126208 group
functions) on the backbone.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from typing import Any

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util

from .const import (
    BACKEND_SIGNALK,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_SSL,
    CONF_USERNAME,
    DEFAULT_SK_PORT,
    DOMAIN,
    EVENT_DISENGAGED,
    EVENT_ENGAGED,
    SIGNAL_UPDATE,
)
from .convert import extract_deltas, ms_to_knots, rad_to_deg, rad_to_deg_signed

_LOGGER = logging.getLogger(__name__)

RECONNECT_DELAY = 5.0
API_ROOT = "/signalk/v1/api/vessels/self"
STREAM_PATH = "/signalk/v1/stream?subscribe=none"
LOGIN_PATH = "/signalk/v1/auth/login"

PATH_STATE = "steering.autopilot.state"
PATH_TARGET = "steering.autopilot.target.headingMagnetic"
PATH_HEADING = "navigation.headingMagnetic"
PATH_SOG = "navigation.speedOverGround"
PATH_RUDDER = "steering.rudderAngle"

SUBSCRIBE_PATHS = [PATH_STATE, PATH_TARGET, PATH_HEADING, PATH_SOG, PATH_RUDDER]

# Pilot states in which heading nudges are accepted by signalk-autopilot.
NUDGE_STATES = ("auto", "wind")
ENGAGED_STATES = ("auto", "wind", "route")


class SignalKEngine:
    """Remote control of the pilot through a Signal K server."""

    backend = BACKEND_SIGNALK
    # Capability flags used by the entity platforms
    supports_streamed_heading = False
    supports_pilot_state = True
    # Engaged/target are a MIRROR of the pilot's state: while disconnected the
    # mirror is stale, so entities must go unavailable rather than lie.
    state_is_mirrored = True

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.entry_id = entry.entry_id
        self.name = entry.title
        self.host: str = entry.data[CONF_HOST]
        self.port: int = int(entry.data.get(CONF_PORT, DEFAULT_SK_PORT))
        self.ssl: bool = bool(entry.data.get(CONF_SSL, False))
        self._username: str | None = entry.data.get(CONF_USERNAME) or None
        self._password: str | None = entry.data.get(CONF_PASSWORD) or None

        scheme = "https" if self.ssl else "http"
        ws_scheme = "wss" if self.ssl else "ws"
        self._base = f"{scheme}://{self.host}:{self.port}"
        self._ws_url = f"{ws_scheme}://{self.host}:{self.port}{STREAM_PATH}"
        self._session = async_get_clientsession(hass)
        self._token: str | None = None

        self.signal_update = SIGNAL_UPDATE.format(self.entry_id)

        # Mirrored pilot / boat state
        self.connected = False
        self.pilot_state: str | None = None
        self.target: float | None = None  # locked heading, deg magnetic
        self.heading: float | None = None  # boat heading, deg magnetic
        self.sog: float | None = None  # knots
        self.rudder: float | None = None  # deg, signed
        self.engaged_at = None
        self.last_disengage_reason: str | None = None

        self._ws_task: asyncio.Task | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._last_dispatch = 0.0
        self._stopping = False

    # ------------------------------------------------------------------ props

    @property
    def engaged(self) -> bool:
        """True when the pilot is actively steering (not standby)."""
        return self.pilot_state in ENGAGED_STATES

    @property
    def can_nudge(self) -> bool:
        return self.connected and self.pilot_state in NUDGE_STATES

    @property
    def can_set_target(self) -> bool:
        # signalk-autopilot only accepts an absolute target in Auto mode.
        return self.connected and self.pilot_state == "auto"

    @property
    def heading_source(self) -> str | None:
        return f"pilot ({self.pilot_state})" if self.pilot_state else None

    @property
    def runtime_remaining(self) -> None:
        """No watchdog: the pilot steers autonomously; HA is only a remote."""
        return None

    # ------------------------------------------------------------------ lifecycle

    async def async_start(self) -> None:
        self._ws_task = self.entry.async_create_background_task(
            self.hass, self._ws_loop(), name=f"{DOMAIN} signalk ws {self.host}"
        )

    async def async_stop(self) -> None:
        """Stop mirroring. Never touches the pilot: it keeps steering."""
        self._stopping = True
        if self._ws is not None and not self._ws.closed:
            with contextlib.suppress(Exception):
                await self._ws.close()
        if self._ws_task is not None and not self._ws_task.done():
            self._ws_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._ws_task
        self._ws_task = None

    async def async_on_ha_stop(self, _event: Any) -> None:
        await self.async_stop()

    # ------------------------------------------------------------------ auth

    async def _async_login(self) -> str | None:
        """Fetch a JWT token when credentials are configured."""
        if not self._username:
            return None
        try:
            resp = await self._session.post(
                f"{self._base}{LOGIN_PATH}",
                json={"username": self._username, "password": self._password},
                timeout=aiohttp.ClientTimeout(total=10),
            )
        except (aiohttp.ClientError, TimeoutError, asyncio.TimeoutError) as err:
            raise HomeAssistantError(f"Signal K login failed: {err}") from err
        if resp.status != 200:
            raise HomeAssistantError(
                f"Signal K login rejected (HTTP {resp.status}) — check username/password"
            )
        data = await resp.json()
        self._token = data.get("token")
        return self._token

    def _auth_headers(self) -> dict[str, str]:
        if self._token:
            return {"Authorization": f"JWT {self._token}"}
        return {}

    # ------------------------------------------------------------------ websocket

    async def _ws_loop(self) -> None:
        while not self._stopping:
            try:
                if self._username and not self._token:
                    await self._async_login()
                async with self._session.ws_connect(
                    self._ws_url,
                    headers=self._auth_headers(),
                    heartbeat=30,
                ) as ws:
                    self._ws = ws
                    await ws.send_json(
                        {
                            "context": "vessels.self",
                            "subscribe": [
                                {"path": path, "period": 1000}
                                for path in SUBSCRIBE_PATHS
                            ],
                        }
                    )
                    self._set_connected(True)
                    await self._async_fetch_initial()
                    async for msg in ws:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            self._handle_message(msg.data)
                        elif msg.type in (
                            aiohttp.WSMsgType.CLOSED,
                            aiohttp.WSMsgType.ERROR,
                        ):
                            break
            except asyncio.CancelledError:
                raise
            except HomeAssistantError as err:
                _LOGGER.warning("%s; retrying in %ss", err, RECONNECT_DELAY)
            except (aiohttp.ClientError, TimeoutError, asyncio.TimeoutError) as err:
                _LOGGER.debug("Signal K stream error: %s", err)
                # A rejected/expired token surfaces as a client error on connect.
                self._token = None
            except Exception:  # noqa: BLE001 - mirror loop must never die
                _LOGGER.exception("Unexpected Signal K stream error; reconnecting")
            finally:
                self._ws = None
                self._set_connected(False)
            await asyncio.sleep(RECONNECT_DELAY)

    async def _async_fetch_initial(self) -> None:
        """Seed state via REST so entities are live before the first delta."""
        for path in SUBSCRIBE_PATHS:
            url = f"{self._base}{API_ROOT}/" + path.replace(".", "/") + "/value"
            try:
                resp = await self._session.get(
                    url,
                    headers=self._auth_headers(),
                    timeout=aiohttp.ClientTimeout(total=5),
                )
                if resp.status == 200:
                    self._apply(path, json.loads(await resp.text()))
            except (aiohttp.ClientError, TimeoutError, asyncio.TimeoutError, ValueError):
                continue
        self.async_dispatch()

    @callback
    def _handle_message(self, raw: str) -> None:
        try:
            message = json.loads(raw)
        except ValueError:
            return
        if not isinstance(message, dict):
            return
        values = extract_deltas(message)
        if not values:
            return
        for path, value in values.items():
            self._apply(path, value)
        if time.monotonic() - self._last_dispatch >= 1.0:
            self.async_dispatch()

    @callback
    def _apply(self, path: str, value: Any) -> None:
        if path == PATH_STATE:
            self._apply_state(value if isinstance(value, str) else None)
        elif path == PATH_TARGET:
            self.target = rad_to_deg(value) if isinstance(value, (int, float)) else None
        elif path == PATH_HEADING:
            if isinstance(value, (int, float)):
                self.heading = rad_to_deg(value)
        elif path == PATH_SOG:
            if isinstance(value, (int, float)):
                self.sog = ms_to_knots(value)
        elif path == PATH_RUDDER:
            if isinstance(value, (int, float)):
                self.rudder = rad_to_deg_signed(value)

    @callback
    def _apply_state(self, new_state: str | None) -> None:
        prev = self.pilot_state
        self.pilot_state = new_state
        if prev is None:
            # First state seen after startup: a seed, not a transition — do not
            # fire engage/disengage events for whatever the pilot already was.
            return
        old_engaged = prev in ENGAGED_STATES
        if self.engaged and not old_engaged:
            self.engaged_at = dt_util.utcnow()
            self.last_disengage_reason = None
            self.hass.bus.async_fire(
                EVENT_ENGAGED,
                {
                    "entry_id": self.entry_id,
                    "heading": round(self.target) if self.target is not None else None,
                    "source": f"pilot state -> {new_state}",
                },
            )
        elif old_engaged and not self.engaged:
            self.engaged_at = None
            self.last_disengage_reason = f"pilot state -> {new_state}"
            self.hass.bus.async_fire(
                EVENT_DISENGAGED,
                {
                    "entry_id": self.entry_id,
                    "reason": f"pilot state -> {new_state}",
                    "auto": False,
                    "last_heading": round(self.target)
                    if self.target is not None
                    else None,
                },
            )

    @callback
    def _set_connected(self, connected: bool) -> None:
        if self.connected != connected:
            self.connected = connected
            (_LOGGER.info if connected else _LOGGER.warning)(
                "Signal K at %s:%d %s",
                self.host,
                self.port,
                "connected" if connected else "disconnected",
            )
            self.async_dispatch()

    @callback
    def async_dispatch(self) -> None:
        self._last_dispatch = time.monotonic()
        async_dispatcher_send(self.hass, self.signal_update)

    # ------------------------------------------------------------------ commands

    async def _async_put(self, path: str, value: Any) -> None:
        """Send a Signal K PUT and surface the real outcome as errors.

        signalk-autopilot returns failures as state COMPLETED with a
        statusCode >= 400, and state/target commands come back 202 PENDING
        with an href that must be polled for the confirmed result.
        """
        if not self.connected:
            raise HomeAssistantError(
                f"Not connected to Signal K at {self.host}:{self.port}"
            )
        if self._username and not self._token:
            await self._async_login()
        url = f"{self._base}{API_ROOT}/" + path.replace(".", "/")
        try:
            resp = await self._session.put(
                url,
                json={"value": value},
                headers=self._auth_headers(),
                timeout=aiohttp.ClientTimeout(total=10),
            )
        except (aiohttp.ClientError, TimeoutError, asyncio.TimeoutError) as err:
            raise HomeAssistantError(f"Signal K request failed: {err}") from err
        if resp.status in (401, 403):
            self._token = None
            raise HomeAssistantError(
                "Signal K rejected the command (auth) — check credentials and that "
                "the user has write permission"
            )
        body: dict[str, Any] = {}
        with contextlib.suppress(ValueError, aiohttp.ClientError):
            body = await resp.json(content_type=None) or {}
        _LOGGER.debug("PUT %s = %s -> %s %s", path, value, resp.status, body)
        if str(body.get("state", "")).upper() == "PENDING" or resp.status == 202:
            href = body.get("href")
            if not href:
                return  # accepted but untrackable
            body = await self._async_poll_request(href)
        status_code = body.get("statusCode", resp.status)
        try:
            status_code = int(status_code)
        except (TypeError, ValueError):
            status_code = resp.status
        if resp.status >= 400 or status_code >= 400:
            message = body.get("message") or f"HTTP {resp.status}"
            raise HomeAssistantError(f"Autopilot command failed: {message}")

    async def _async_poll_request(self, href: str) -> dict[str, Any]:
        """Poll a Signal K request href until it completes (~10 s budget)."""
        for _ in range(10):
            await asyncio.sleep(1.0)
            try:
                resp = await self._session.get(
                    f"{self._base}{href}",
                    headers=self._auth_headers(),
                    timeout=aiohttp.ClientTimeout(total=5),
                )
                body = await resp.json(content_type=None) or {}
            except (aiohttp.ClientError, TimeoutError, asyncio.TimeoutError, ValueError):
                continue
            if str(body.get("state", "")).upper() == "COMPLETED":
                return body
        raise HomeAssistantError(
            "Autopilot command was not confirmed by the pilot (timeout)"
        )

    async def async_engage(self) -> None:
        """Engage the pilot in Auto (it locks the current heading itself)."""
        await self._async_put(PATH_STATE, "auto")

    async def async_disengage(self, reason: str = "user", auto: bool = False) -> None:
        """Put the pilot in Standby. The helm must be attended."""
        await self._async_put(PATH_STATE, "standby")

    async def async_adjust(self, delta: int) -> None:
        """Nudge the course — real Raymarine keypresses on the bus.

        signalk-autopilot only accepts exactly ±1 and ±10, so arbitrary deltas
        are decomposed into a sequence of keypresses, the way a human would
        press the p70 keys.
        """
        if self.pilot_state not in NUDGE_STATES:
            raise HomeAssistantError(
                f"Pilot is in '{self.pilot_state or 'unknown'}' — nudges need Auto "
                "or Wind mode (engage first)"
            )
        delta = round(delta)
        if delta == 0:
            return
        sign = 1 if delta > 0 else -1
        presses = [sign * 10] * (abs(delta) // 10) + [sign] * (abs(delta) % 10)
        for index, step in enumerate(presses):
            await self._async_put("steering.autopilot.actions.adjustHeading", step)
            if index < len(presses) - 1:
                await asyncio.sleep(0.3)

    async def async_set_target(self, heading: float) -> None:
        """Set the locked heading to an absolute course, degrees magnetic.

        Note: signalk-autopilot expects this PUT in DEGREES (it converts to
        radians itself), even though the same path READS back in radians.
        """
        if self.pilot_state != "auto":
            raise HomeAssistantError(
                f"Pilot is in '{self.pilot_state or 'unknown'}' — setting a course "
                "needs Auto mode"
            )
        await self._async_put(PATH_TARGET, round(heading % 360, 1))

    async def async_tack(self, direction: str) -> None:
        """Tack (Auto or Wind mode).

        Current signalk-autopilot versions send the EV-1 a native tack command
        that turns through the wind from the current tack — the direction value
        is honored by older plugin versions and ignored by newer ones.
        """
        if self.pilot_state not in NUDGE_STATES:
            raise HomeAssistantError(
                f"Pilot is in '{self.pilot_state or 'unknown'}' — tack needs Auto "
                "or Wind mode"
            )
        await self._async_put("steering.autopilot.actions.tack", direction)

    async def async_advance_waypoint(self) -> None:
        """Confirm a waypoint advance (Track/route mode)."""
        await self._async_put("steering.autopilot.actions.advanceWaypoint", 1)

    # ------------------------------------------------------------------ diagnostics

    def state_snapshot(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "connected": self.connected,
            "pilot_state": self.pilot_state,
            "engaged": self.engaged,
            "target": self.target,
            "boat_heading": self.heading,
            "sog_kn": self.sog,
            "rudder": self.rudder,
            "authenticated": self._token is not None,
        }
