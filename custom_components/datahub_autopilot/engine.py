"""Asyncio streaming engine for the DataHub Track-mode autopilot method.

Ported from the field-tested ``streamer.py``: reads live NMEA0183 (RMC/HDT/RSA)
from the DataHub's TCP feed, and while engaged emits an OpenCPN-style synthetic
route (XTE + RMB + APB + BOD) at 1 Hz to the DataHub's UDP input, ramping heading
changes at <= ramp_rate deg/sec so commanded course changes stay smooth. The
DataHub converts the route to N2K PGNs 129283/129284/129285 which a Raymarine
Evolution pilot in TRACK mode follows. Note: ramping does NOT suppress the p70's
Track confirmation prompts — see the README's Known issues for that saga.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import time
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util

from .const import (
    CONF_COG_FALLBACK,
    CONF_COG_MIN_SOG,
    CONF_GPS_STALE_TIMEOUT,
    CONF_MAGNETIC_VARIATION,
    CONF_MAX_RUNTIME,
    CONF_RAMP_RATE,
    CONF_TCP_PORT,
    CONF_UDP_PORT,
    CONF_WAYPOINT_DISTANCE,
    DEFAULT_OPTIONS,
    DOMAIN,
    EVENT_DISENGAGED,
    EVENT_ENGAGED,
    MAX_RAMP_RATE,
    SIGNAL_REFRESH,
    SIGNAL_UPDATE,
)
from .convert import round_half_away
from .nmea import build_route_sentences, parse_line, ramp_toward, shortest_delta

_LOGGER = logging.getLogger(__name__)

# If no NMEA line arrives for this long the TCP link is considered dead
# (the DataHub normally emits several sentences per second).
RECV_TIMEOUT = 15.0
RECONNECT_DELAY = 2.0
# A true heading (HDT) older than this is not trusted when locking a heading.
HDT_MAX_AGE = 5.0
STREAM_INTERVAL = 1.0


class AutopilotEngine:
    """Owns the DataHub connections and the streaming state machine."""

    backend = "datahub"
    # Capability flags used by the entity platforms
    supports_streamed_heading = True
    supports_pilot_state = False
    # Engaged state is owned locally (we ARE the streamer), never stale.
    state_is_mirrored = False
    # Pilot mode is unknowable over the DataHub (it only converts route data)
    pilot_state: str | None = None
    # The Signal K backend reports whether its mirror of the pilot is fresh
    # (pilot_live), whether credentials were refused (auth_error) and whether
    # the connection may send commands (write_access). This engine owns its
    # engaged state, so for the shared entity code it is always "live".
    pilot_live = True
    auth_error: str | None = None
    write_access = True

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.entry_id = entry.entry_id
        self.name = entry.title
        self.host: str = entry.data[CONF_HOST]

        opts = {**DEFAULT_OPTIONS, **entry.options}
        self.udp_port: int = int(opts[CONF_UDP_PORT])
        self.tcp_port: int = int(opts[CONF_TCP_PORT])
        self.ramp_rate: float = min(float(opts[CONF_RAMP_RATE]), MAX_RAMP_RATE)
        self.waypoint_distance: float = float(opts[CONF_WAYPOINT_DISTANCE])
        self.max_runtime: float = float(opts[CONF_MAX_RUNTIME]) * 60.0
        self.gps_stale_timeout: float = float(opts[CONF_GPS_STALE_TIMEOUT])
        self.magnetic_variation: float = float(opts[CONF_MAGNETIC_VARIATION])
        self.cog_fallback: bool = bool(opts[CONF_COG_FALLBACK])
        self.cog_min_sog: float = float(opts[CONF_COG_MIN_SOG])

        self.signal_refresh = SIGNAL_REFRESH.format(self.entry_id)
        self.signal_update = SIGNAL_UPDATE.format(self.entry_id)

        # Live boat state (fed by the TCP reader)
        self.connected = False
        self.lat: float | None = None
        self.lon: float | None = None
        self.sog_str: str = "0.0"
        self.cog: float | None = None
        self.heading: float | None = None  # boat HDT, deg true
        self.rudder: float | None = None
        self._last_fix: float | None = None
        self._last_hdt: float | None = None
        self._last_cog: float | None = None

        # Steering state
        self.engaged = False
        self.target: int | None = None  # locked heading, whole deg true
        self.streamed: float | None = None  # ramped heading actually on the wire
        self.heading_source: str | None = None
        self.engaged_at = None
        self.last_disengage_reason: str | None = None
        self._engaged_mono: float | None = None

        self._reader_task: asyncio.Task | None = None
        self._stream_task: asyncio.Task | None = None
        self._tcp_writer: asyncio.StreamWriter | None = None
        self._udp_transport: asyncio.DatagramTransport | None = None
        self._last_dispatch = 0.0
        self._last_udp_warn: float | None = None
        self._stopping = False

    # ------------------------------------------------------------------ lifecycle

    async def async_start(self) -> None:
        """Start the background reader and streaming loops."""
        self._reader_task = self.entry.async_create_background_task(
            self.hass, self._reader_loop(), name=f"{DOMAIN} reader {self.host}"
        )
        self._stream_task = self.entry.async_create_background_task(
            self.hass, self._stream_loop(), name=f"{DOMAIN} streamer {self.host}"
        )

    async def async_stop(self) -> None:
        """Stop streaming and close all connections."""
        self._stopping = True
        if self.engaged:
            # auto=True: streaming stopped by a reload/shutdown, not by the
            # user disengaging — warn loudly (moot but harmless at shutdown).
            self.disengage("integration stopped or reloaded", auto=True)
        for task in (self._reader_task, self._stream_task):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self._reader_task = None
        self._stream_task = None
        if self._udp_transport is not None:
            self._udp_transport.close()
            self._udp_transport = None

    async def async_on_ha_stop(self, _event: Any) -> None:
        """Disengage cleanly when Home Assistant is shutting down."""
        await self.async_stop()

    # ------------------------------------------------------------------ properties

    @property
    def fix_age(self) -> float | None:
        """Seconds since the last valid GPS fix, or None if never seen."""
        if self._last_fix is None:
            return None
        return time.monotonic() - self._last_fix

    @property
    def sog(self) -> float | None:
        try:
            return float(self.sog_str)
        except ValueError:
            return None

    @property
    def runtime_remaining(self) -> float | None:
        """Seconds until the max-runtime watchdog fires, or None."""
        if not self.engaged or not self.max_runtime or self._engaged_mono is None:
            return None
        return max(0.0, self.max_runtime - (time.monotonic() - self._engaged_mono))

    @property
    def can_nudge(self) -> bool:
        return self.connected and self.engaged

    @property
    def can_set_target(self) -> bool:
        return self.connected and self.engaged

    def one_instant(self) -> contextlib.AbstractContextManager[None]:
        """Nothing to hold still: this engine owns its state, it mirrors none.

        The Signal K engine judges a mirrored value by its age, so an entity
        has to take its reading there at one instant (SignalKEngine.one_instant).
        The entities do the same here, and it changes nothing.
        """
        return contextlib.nullcontext()

    # ------------------------------------------------------------------ control
    # Async facade shared with the Signal K backend.

    async def async_engage(self) -> None:
        self.engage()

    async def async_disengage(self, reason: str = "user", auto: bool = False) -> None:
        self.disengage(reason, auto)

    async def async_adjust(self, delta: float) -> None:
        """Nudge the locked heading; rounded like the Signal K backend does."""
        if not math.isfinite(delta):
            raise ServiceValidationError("The adjustment must be a finite number")
        whole = round_half_away(delta)
        if whole == 0 and delta != 0:
            raise ServiceValidationError(
                f"An adjustment of {delta:g}° is less than half a degree: the "
                "locked heading moves in whole degrees, so nothing was changed"
            )
        self.adjust(whole)

    async def async_set_target(
        self, heading: float, max_delta: float | None = None
    ) -> None:
        """Set the locked heading; ``max_delta`` caps the change (number entity)."""
        if not math.isfinite(heading):
            raise ServiceValidationError("The heading must be a finite number")
        if max_delta is not None:
            self._require_engaged()
            assert self.target is not None
            change = abs(shortest_delta(round(heading) % 360, self.target))
            if change > max_delta:
                raise ServiceValidationError(
                    f"Refusing a {change:.0f}° change from the Target heading "
                    f"dial (limit {max_delta:.0f}° per entry): use the "
                    "set_heading service for a larger course change"
                )
        self.set_target(heading)

    async def async_tack(self, direction: str) -> None:
        raise HomeAssistantError(
            "Tack is only available with the Signal K backend"
        )

    async def async_advance_waypoint(self) -> None:
        raise HomeAssistantError(
            "Waypoint advance is only available with the Signal K backend"
        )

    @callback
    def engage(self) -> None:
        """Lock the current heading and start streaming (HOLD)."""
        if self.engaged:
            return
        if not self.connected:
            raise HomeAssistantError(
                f"Cannot engage: not connected to the DataHub at {self.host}"
            )
        if self.fix_age is None or self.fix_age > self.gps_stale_timeout:
            raise HomeAssistantError(
                "Cannot engage: no fresh GPS fix from the DataHub"
            )
        heading, source = self._heading_for_lock()
        if heading is None:
            raise HomeAssistantError(
                "Cannot engage: no usable heading (no recent HDT, and COG "
                "fallback unavailable — is the boat moving?)"
            )
        self.target = round(heading) % 360
        self.streamed = float(heading) % 360
        self.heading_source = source
        self.engaged = True
        self.last_disengage_reason = None
        self._engaged_mono = time.monotonic()
        self.engaged_at = dt_util.utcnow()
        _LOGGER.info(
            "Engaged: locked heading %d°T (from %s); streaming to %s:%d",
            self.target,
            source,
            self.host,
            self.udp_port,
        )
        self._refresh_entities()
        self.hass.bus.async_fire(
            EVENT_ENGAGED,
            {"entry_id": self.entry_id, "heading": self.target, "source": source},
        )
        # A standing "stopped streaming: take the helm" alert from an earlier
        # auto-disengage is no longer true once the stream is running again.
        # (Dismissing an id that does not exist is harmless.)
        persistent_notification.async_dismiss(
            self.hass, f"{DOMAIN}_{self.entry_id}_auto_disengage"
        )
        self.async_dispatch()

    @callback
    def disengage(self, reason: str, auto: bool = False) -> None:
        """Stop streaming. The pilot drops back out of following on stale data."""
        if not self.engaged:
            return
        self.engaged = False
        self.last_disengage_reason = reason
        last_target = self.target
        self.target = None
        self.streamed = None
        self.heading_source = None
        self.engaged_at = None
        self._engaged_mono = None
        _LOGGER.info("Disengaged (%s); last locked heading %s", reason, last_target)
        self._refresh_entities()
        self.hass.bus.async_fire(
            EVENT_DISENGAGED,
            {
                "entry_id": self.entry_id,
                "reason": reason,
                "auto": auto,
                "last_heading": last_target,
            },
        )
        if auto:
            persistent_notification.async_create(
                self.hass,
                f"Autopilot remote stopped streaming: {reason}. The pilot will "
                "drop out of Track following on stale data — take the helm or "
                "re-engage.",
                title="Autopilot remote disengaged",
                notification_id=f"{DOMAIN}_{self.entry_id}_auto_disengage",
            )
        self.async_dispatch()

    @callback
    def adjust(self, delta: int) -> None:
        """Nudge the locked heading by delta degrees (port negative)."""
        self._require_engaged()
        assert self.target is not None
        self.target = (self.target + round(delta)) % 360
        _LOGGER.info("Heading adjusted %+d° -> %d°T", delta, self.target)
        self.async_dispatch()

    @callback
    def set_target(self, heading: float) -> None:
        """Set the locked heading directly (degrees true)."""
        self._require_engaged()
        self.target = round(heading) % 360
        _LOGGER.info("Heading set -> %d°T", self.target)
        self.async_dispatch()

    def _require_engaged(self) -> None:
        if not self.engaged:
            raise HomeAssistantError(
                "Steering is not engaged — turn on the Steering switch first"
            )

    def _heading_for_lock(self) -> tuple[float, str] | tuple[None, None]:
        """Best current heading to lock: fresh HDT, else COG when moving."""
        now = time.monotonic()
        if (
            self.heading is not None
            and self._last_hdt is not None
            and now - self._last_hdt <= HDT_MAX_AGE
        ):
            return self.heading, "heading sensor (HDT)"
        if (
            self.cog_fallback
            and self.cog is not None
            and self._last_cog is not None
            and now - self._last_cog <= HDT_MAX_AGE
            and (sog := self.sog) is not None
            and sog >= self.cog_min_sog
        ):
            return self.cog, "COG"
        return None, None

    # ------------------------------------------------------------------ dispatch

    @callback
    def async_dispatch(self) -> None:
        """Push state to all entities."""
        self._last_dispatch = time.monotonic()
        # In two steps: every entity takes its reading, then every entity is
        # written (see _refresh_entities).
        self._refresh_entities()
        async_dispatcher_send(self.hass, self.signal_update)

    @callback
    def _refresh_entities(self) -> None:
        """Have every entity take its reading of this engine; nothing is written.

        The first half of a push, and on its own before the engaged and the
        disengaged event are fired. An automation can act on the entities
        from inside the event, and from inside the first state change of a
        push; Home Assistant delivers an action by the entity's reading, so
        by then every entity must have the new one. (Steering has just been
        engaged: the nudge buttons must already be available to an
        automation that answers the engaged event with a nudge.)
        """
        async_dispatcher_send(self.hass, self.signal_refresh)

    @callback
    def _dispatch_throttled(self) -> None:
        if time.monotonic() - self._last_dispatch >= 1.0:
            self.async_dispatch()

    @callback
    def _set_connected(self, connected: bool) -> None:
        if self.connected != connected:
            self.connected = connected
            (_LOGGER.info if connected else _LOGGER.warning)(
                "DataHub NMEA feed at %s:%d %s",
                self.host,
                self.tcp_port,
                "connected" if connected else "disconnected",
            )
            self.async_dispatch()

    # ------------------------------------------------------------------ TCP reader

    async def _reader_loop(self) -> None:
        """Maintain the TCP connection to the DataHub and parse live NMEA."""
        while not self._stopping:
            writer: asyncio.StreamWriter | None = None
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(self.host, self.tcp_port), timeout=10
                )
                self._tcp_writer = writer
                self._set_connected(True)
                while True:
                    line = await asyncio.wait_for(
                        reader.readline(), timeout=RECV_TIMEOUT
                    )
                    if not line:
                        break
                    self._handle_line(line.decode("ascii", "replace"))
            except asyncio.CancelledError:
                raise
            except (OSError, TimeoutError, asyncio.TimeoutError, ValueError) as err:
                # ValueError: StreamReader.readline() on >64 KiB with no newline
                # (e.g. the port is pointed at a non-line-oriented service).
                _LOGGER.debug("DataHub feed error: %s", err)
            except Exception:  # noqa: BLE001 - the reader must never die for good
                _LOGGER.exception("Unexpected DataHub feed error; reconnecting")
            finally:
                self._tcp_writer = None
                self._set_connected(False)
                if writer is not None:
                    writer.close()
                    with contextlib.suppress(Exception):
                        await writer.wait_closed()
            await asyncio.sleep(RECONNECT_DELAY)

    @callback
    def _handle_line(self, line: str) -> None:
        update = parse_line(line)
        if update is None:
            return
        kind = update["type"]
        if kind == "RMC":
            self.lat = update["lat"]
            self.lon = update["lon"]
            self.sog_str = update["sog"]
            if update["cog"] is not None:
                self.cog = update["cog"]
                self._last_cog = time.monotonic()
            self._last_fix = time.monotonic()
        elif kind == "HDT":
            self.heading = update["heading"]
            self._last_hdt = time.monotonic()
        elif kind == "RSA":
            self.rudder = update["rudder"]
        self._dispatch_throttled()

    # ------------------------------------------------------------------ streamer

    async def _stream_loop(self) -> None:
        """While engaged, emit the ramped synthetic route at 1 Hz.

        Any unexpected error disengages loudly rather than silently killing the
        loop with the Steering switch still showing on.
        """
        while not self._stopping:
            await asyncio.sleep(STREAM_INTERVAL)
            try:
                self._stream_tick_checks()
                if self.engaged:
                    await self._stream_tick_send()
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - safety net for the watchdogs
                _LOGGER.exception("Stream loop error")
                if self.engaged:
                    self.disengage(f"internal streaming error: {err}", auto=True)

    def _stream_tick_checks(self) -> None:
        """Run the per-tick safety watchdogs."""
        if not self.engaged:
            return
        if self.max_runtime and self._engaged_mono is not None:
            if time.monotonic() - self._engaged_mono >= self.max_runtime:
                self.disengage(
                    f"maximum runtime of {self.max_runtime / 60:.0f} min "
                    "reached (safety watchdog)",
                    auto=True,
                )
                return
        if (
            self.fix_age is None
            or self.fix_age > self.gps_stale_timeout
            or self.lat is None
            or self.lon is None
        ):
            self.disengage("GPS position from the DataHub went stale", auto=True)

    async def _stream_tick_send(self) -> None:
        """Ramp the streamed heading and put one route update on the wire."""
        assert self.target is not None
        assert self.lat is not None and self.lon is not None
        if self.streamed is None:
            self.streamed = float(self.target)
        # Ramp <= ramp_rate deg per 1 s tick: keeps the commanded course
        # change smooth instead of a step.
        self.streamed = ramp_toward(self.streamed, self.target, self.ramp_rate)
        sentences = build_route_sentences(
            self.lat,
            self.lon,
            self.streamed,
            self.sog_str,
            self.waypoint_distance,
            self.magnetic_variation,
        )
        await self._send_route(sentences)
        self.async_dispatch()

    async def _ensure_udp(self) -> asyncio.DatagramTransport | None:
        if self._udp_transport is not None and not self._udp_transport.is_closing():
            return self._udp_transport
        self._udp_transport = None
        try:
            transport, _ = await self.hass.loop.create_datagram_endpoint(
                asyncio.DatagramProtocol,
                remote_addr=(self.host, self.udp_port),
            )
        except OSError as err:
            now = time.monotonic()
            if self._last_udp_warn is None or now - self._last_udp_warn >= 60:
                self._last_udp_warn = now
                _LOGGER.warning(
                    "Could not open UDP to %s:%d: %s", self.host, self.udp_port, err
                )
            else:
                _LOGGER.debug(
                    "Could not open UDP to %s:%d: %s", self.host, self.udp_port, err
                )
            return None
        self._udp_transport = transport
        return transport

    async def _send_route(self, sentences: list[str]) -> None:
        """Send each sentence via UDP, mirrored on the TCP link (proven method)."""
        udp = await self._ensure_udp()
        writer = self._tcp_writer
        for sentence in sentences:
            payload = (sentence + "\r\n").encode("ascii")
            if udp is not None:
                udp.sendto(payload)
            if writer is not None and not writer.is_closing():
                writer.write(payload)
        if writer is not None and not writer.is_closing():
            with contextlib.suppress(Exception):
                await asyncio.wait_for(writer.drain(), timeout=1.0)

    # ------------------------------------------------------------------ diagnostics

    def state_snapshot(self) -> dict[str, Any]:
        """Snapshot for the diagnostics platform."""
        return {
            "backend": self.backend,
            "connected": self.connected,
            "engaged": self.engaged,
            "target": self.target,
            "streamed": self.streamed,
            "heading_source": self.heading_source,
            "boat_heading": self.heading,
            "cog": self.cog,
            "sog": self.sog_str,
            "rudder": self.rudder,
            "fix_age_s": self.fix_age,
            "runtime_remaining_s": self.runtime_remaining,
            "last_disengage_reason": self.last_disengage_reason,
        }
