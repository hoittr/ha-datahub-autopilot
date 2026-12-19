"""Signal K backend: drive the Raymarine pilot via signalk-autopilot on the Cerbo GX.

The pilot itself is the source of truth. This engine mirrors its state over the
Signal K WebSocket stream (state, target heading, boat heading, SOG, rudder) and
sends commands to the signalk-autopilot plugin, which translates them into the
Raymarine proprietary N2K messages (PGN 126720 keystrokes, PGN 126208 group
functions) on the backbone.

Two rules shape everything below:

- **The mirror never lies.** Signal K replays its cache on subscribe and never
  expires a value, so every update is judged by its own timestamp against the
  server's clock; anything older than STALE_AFTER is not shown and the
  entities go unavailable. Values from the plugin's own echo of the pilot
  state are ignored once the pilot's NMEA 2000 data has been seen.
- **The mirror is the arbiter of a command's outcome.** The plugin's own
  confirmation is late for mode changes and wrong for course changes (it
  compares floats for exact equality with a readback quantised to 0.0001 rad),
  so a command has worked when the pilot's own broadcast says so. For Standby
  nothing else counts: the plugin confirms from Signal K's cache, which never
  expires, so only a report the pilot made after the command is evidence.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
import contextlib
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
import logging
import math
import socket
import struct
import time
from typing import Any
import uuid

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util

from .const import (
    BACKEND_SIGNALK,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_SSL,
    CONF_USERNAME,
    CONF_VERIFY_SSL,
    DEFAULT_SK_PORT,
    DOMAIN,
    EVENT_DISENGAGED,
    EVENT_ENGAGED,
    PILOT_STATES,
    SIGNAL_REFRESH,
    SIGNAL_UPDATE,
    STALE_AFTER,
)
from .convert import (
    extract_updates,
    ms_to_knots,
    parse_timestamp,
    rad_to_deg,
    rad_to_deg_signed,
    round_half_away,
)

_LOGGER = logging.getLogger(__name__)

# Reconnect: first retry after RECONNECT_DELAY, doubling up to RECONNECT_MAX;
# back to RECONNECT_DELAY once a connection has got as far as the hello.
RECONNECT_DELAY = 5.0
RECONNECT_MAX = 60.0
# After refused credentials, retry slowly: Signal K allows 100 logins per
# 10 minutes per IP (successful ones count) and locks everyone on this host
# out once that is used up.
AUTH_RETRY_DELAY = 60.0
RETRY_AFTER_MAX = 900.0
CONNECT_TIMEOUT = 15.0
HTTP_TIMEOUT = 10.0
WATCHDOG_INTERVAL = 1.0
# Continuous values (heading, SOG, rudder) reach the entities at most this often.
DISPATCH_INTERVAL = 1.0
# An update older than the last one applied is out of order and ignored,
# unless it is older by more than this: then the server's clock was stepped.
CLOCK_STEP = 5.0
# The server clock is read once per connection, from the hello. An update from
# a source that is sending right now should then look no older than the network
# makes it. When RESYNC_AFTER_UPDATES such updates in a row all look older than
# CLOCK_LAG, or are stamped more than CLOCK_STEP ahead of the clock, the server's
# clock and our estimate of it have come apart (two undisciplined clocks
# drifting over days on one connection, or a stepped clock): reconnect to read
# the clock again from a fresh hello. Without this a lag just under STALE_AFTER
# leaves every update live for a fraction of a second and the mirror flaps.
# The clock is never re-based from the data itself: a burst of backlog would
# then pass for fresh. Bounded, and backed off for as long as reconnecting does
# not help, so a server whose data really is stamped late is not hammered.
CLOCK_LAG = 3.0
RESYNC_AFTER_UPDATES = 20
RESYNC_MIN_INTERVAL = 300.0
RESYNC_MAX_INTERVAL = 3600.0
# A session that held a login token and was up at least this long is reopened
# at once when the server closes it (that is how a token expiry looks), without
# the reconnect delay and without a warning. Anything shorter-lived takes the
# normal backoff, so a server that drops every socket is not met with a tight
# loop of logins.
QUICK_RECONNECT_UPTIME = 30.0
# How long the engaged event waits for the pilot to report its new lock.
ENGAGED_EVENT_WAIT = 2.0
MODE_CONFIRM_TIMEOUT = 12.0
MODE_MIRROR_GRACE = 3.0
TARGET_CONFIRM_TIMEOUT = 10.0
TARGET_TOLERANCE = 1.0
KEYPRESS_TIMEOUT = 5.0
KEYPRESS_GAP = 0.3
# What a keypress that is already on the stream when a disengage comes still
# gets for its acknowledgement, instead of the rest of KEYPRESS_TIMEOUT: see
# SignalKEngine._recall_keypresses.
KEYPRESS_RECALL = 0.5
# Longest a course command waits for another one to finish before it gives up
# without sending. A key must go out when it is pressed or not at all: one that
# is transmitted ten seconds later turns the boat at a moment nobody chose.
SEQUENCE_WAIT = 2.0
REQUEST_POLL_INTERVAL = 0.5
# How long to wait before asking the plugin once more after it refused a
# command for a pilot state the pilot is not in: see _async_send_checked.
PLUGIN_RETRY_WAIT = 1.0

API_ROOT = "/signalk/v1/api/vessels/self"
STREAM_PATH = "/signalk/v1/stream?subscribe=none"
LOGIN_PATH = "/signalk/v1/auth/login"
LOGIN_STATUS_PATH = "/skServer/loginStatus"

PATH_STATE = "steering.autopilot.state"
PATH_TARGET = "steering.autopilot.target.headingMagnetic"
PATH_HEADING = "navigation.headingMagnetic"
PATH_SOG = "navigation.speedOverGround"
PATH_RUDDER = "steering.rudderAngle"
PATH_ADJUST = "steering.autopilot.actions.adjustHeading"
PATH_TACK = "steering.autopilot.actions.tack"
PATH_ADVANCE = "steering.autopilot.actions.advanceWaypoint"

SUBSCRIBE_PATHS = [PATH_STATE, PATH_TARGET, PATH_HEADING, PATH_SOG, PATH_RUDDER]
# State and target must arrive as they happen and unbuffered: with a period
# the server delivers one message per SOURCE per path, newest source first,
# so the plugin's stale echo would land after the pilot's fresh value.
INSTANT_PATHS = (PATH_STATE, PATH_TARGET)

# Raymarine pilot mode. On this boat the state is also derived from PGN 126720
# under the same $source; once 65379 has been seen it alone is trusted.
PGN_PILOT_MODE = 65379
SOURCE_TYPE_N2K = "NMEA2000"

# Pilot states in which heading nudges are accepted by signalk-autopilot.
NUDGE_STATES = ("auto", "wind")
ENGAGED_STATES = ("auto", "wind", "route")

MSG_STATE_UNKNOWN = "pilot state unknown (no live data from the pilot)"
MSG_NO_HANDLER = (
    "Signal K has no handler for this command: is the signalk-autopilot plugin "
    "installed and enabled?"
)
MSG_NO_WRITE = (
    "Signal K refused the command: this connection has no write permission. "
    "Give the integration a Signal K user with read/write access (Reconfigure)"
)
# The same finding made locally, before anything went on the wire.
MSG_NO_WRITE_LOCAL = (
    "Nothing was sent: Signal K reports that this connection has no write "
    "permission. Give the integration a Signal K user with read/write access "
    "(Reconfigure)"
)
MSG_BUSY = "another course command is in progress; nothing was sent"
MSG_ABORTED = "stopped by a disengage command; nothing was sent"
# Any other command while a disengage of this engine is still running.
MSG_STANDBY_IN_PROGRESS = "a Standby command is in progress; nothing was sent"
# A REST command that was given up on after its connection was reset. The
# reset discards what Home Assistant's own side had not delivered yet, and no
# more than that: bytes that had left it (held by a hop on the way, or by a
# server that hangs) cannot be recalled and are carried out whenever that
# recovers. Measured on a real server: an Auto and a Standby arrived 20 s
# after both had been given up on. So nothing more is promised.
MSG_WITHDRAWN = (
    "the request was withdrawn: nothing still queued on the Home Assistant "
    "side will be delivered, but what had already left it may still be "
    "carried out, even late"
)
# Given up on by a disengage, and its connection could not be reset.
MSG_NOT_WITHDRAWN = (
    "the request could not be withdrawn from its connection and may still "
    "reach the pilot"
)
# A keypress whose stream ended (or was reset: _abort_stream) before its
# acknowledgement.
MSG_STREAM_CLOSED = (
    "the Signal K stream closed before the keypress was acknowledged; it may "
    "or may not have been sent"
)
MSG_LOGIN_REQUIRED = "Signal K requires a login"
# The plugin's verdict on a course change is unusable on a real pilot: see
# async_set_target.
PLUGIN_NO_CONFIRMATION = "Did not receive change confirmation"
# What signalk-autopilot (raymarinen2k) answers, with status 400, when the
# pilot state IT believes in does not allow the command. It has then sent
# nothing. Exactly these texts, each for its own command, are worth asking
# once more: see _async_send_checked.
PLUGIN_STATE_REFUSALS = {
    PATH_ADJUST: "Autopilot not in auto or wind mode",
    PATH_TACK: "Autopilot not in wind or auto mode",
    PATH_TARGET: "Autopilot not in auto mode",
    PATH_ADVANCE: "Autopilot not in track mode",
}

_NO_DISPATCH = 0
_DISPATCH_THROTTLED = 1
_DISPATCH_NOW = 2


class _StreamError(Exception):
    """The stream cannot be (re)opened right now; ``retry_in`` says when to try."""

    def __init__(self, message: str, retry_in: float | None = None) -> None:
        super().__init__(message)
        self.retry_in = retry_in


class _AuthError(_StreamError):
    """Credentials are missing or refused: retrying quickly cannot help."""


class _NothingToSend(Exception):
    """A command's last look found what it was to bring about already there.

    Raised by async_engage's own precheck and caught there, nowhere else.
    """


class _PluginRefusal(HomeAssistantError):
    """signalk-autopilot refused a command for the pilot state it believes in.

    One of PLUGIN_STATE_REFUSALS: the plugin sent nothing to the pilot. Reads
    like any other failed command to whoever does not ask for the type.
    """


def _command_failed(path: str, code: int, message: str) -> HomeAssistantError:
    """The error for a command that Signal K or the plugin answered with >= 400."""
    text = f"Autopilot command failed: {message}"
    if code == 400 and message == PLUGIN_STATE_REFUSALS.get(path):
        return _PluginRefusal(text)
    return HomeAssistantError(text)


@dataclass(slots=True)
class _PathMirror:
    """What one subscribed path has taught us on the current connection."""

    # Converted value of the last LIVE update. Never set from a stale one.
    value: Any = None
    # Monotonic deadline until which ``value`` counts as live (0.0 = never).
    live_until: float = 0.0
    # Monotonic arrival time of the last live update.
    updated: float = 0.0
    # Monotonic arrival time of the last live update that was news: one from
    # a source that had already sent something older on this connection. The
    # replay of a cached value on subscribe is live when it is recent, but it
    # is not news. 0.0 = none yet.
    news: float = 0.0
    # Server timestamp of the last update applied (the out-of-order guard).
    last_ts: float | None = None
    # Liveness as last told to the entities, to notice the change to stale.
    was_live: bool = False
    # Rounded value last told to the entities.
    shown: Any = None
    # A NMEA 2000 source has been seen for this path on this connection.
    n2k_seen: bool = False
    # PGN 65379 has been seen (state path only).
    pgn_locked: bool = False
    # Last timestamp seen per $source: the liveness fallback when the server
    # clock is unknown.
    seen: dict[str | None, float | None] = field(default_factory=dict)


def _circular_diff(a: float, b: float) -> float:
    """Unsigned shortest angular distance between two bearings, degrees."""
    return abs((a - b + 180.0) % 360.0 - 180.0)


def _describe(err: BaseException) -> str:
    """A never-empty description of an exception (str(TimeoutError()) is '')."""
    if isinstance(err, (TimeoutError, asyncio.TimeoutError)):
        return "timed out"
    return str(err) or type(err).__name__


class _PutCall:
    """One REST command, from the moment it is issued until it returns.

    Kept so that a command that is given up on can be withdrawn from the
    connection it was written to: see SignalKEngine._async_put.
    """

    __slots__ = (
        "standby",
        "task",
        "seen",
        "conn",
        "transport",
        "linger",
        "withdrawn",
        "reset",
        "unsent",
    )

    def __init__(self, standby: bool) -> None:
        # A Standby: never withdrawn by a disengage.
        self.standby = standby
        # The attempt that is on its way (a task of its own), if any.
        self.task: asyncio.Task[tuple[int, Any]] | None = None
        # aiohttp has handed the request to a connection: from here on some
        # or all of it may be on the wire.
        self.seen = False
        # That connection (aiohttp's Connection wrapper), when its transport
        # could be read. Its ``transport`` is None again once aiohttp has
        # released or closed it, so a transport that has gone back to the
        # pool and now carries somebody else's request is never reset on
        # this command's behalf.
        self.conn: Any = None
        # The transport itself, from the moment the request is written until
        # it is answered. Kept to give it its ordinary close back then, and
        # to reset it when something has begun to close it in the ordinary
        # way while the request was still unanswered (see _reset_closing).
        self.transport: Any = None
        # Its socket could be set to reset on close (SO_LINGER {on, 0}).
        self.linger = False
        # Why the command was given up: "timeout", "disengage", "cancelled".
        self.withdrawn: str | None = None
        # Its connection was reset when it was given up.
        self.reset = False
        # Given up on before aiohttp had a connection for it: nothing of it
        # was written anywhere.
        self.unsent = False


# The REST command the current task is sending (set in the task that sends
# it, read by _CommandRequest).
_PUT_IN_FLIGHT: ContextVar[_PutCall | None] = ContextVar(
    "datahub_autopilot_put_in_flight", default=None
)


class _CommandRequest(aiohttp.ClientRequest):
    """Notes which connection a REST command is written to.

    aiohttp has no public way from a request to its socket, and when it gives
    up on a request (a timeout, a cancellation) it closes the connection in
    the ordinary way before the caller hears of it. ``send(conn)`` is where
    every supported aiohttp (3.9 to 3.14) hands the request its connection,
    so the connection is noted there. Requests that are not commands (the
    stream, logins, reads) pass through untouched.
    """

    async def send(self, conn: Any) -> aiohttp.ClientResponse:
        global _send_hook_works  # noqa: PLW0603
        _send_hook_works = True
        call = _PUT_IN_FLIGHT.get()
        if call is not None:
            _note_connection(call, conn)
        return await super().send(conn)


def _note_connection(call: _PutCall, conn: Any) -> None:
    """Remember the connection a REST command is about to be written to.

    And from this moment until the request is answered, whatever closes that
    connection resets it. That covers the closes this engine does not get to
    see first: aiohttp dropping the connection to send the request again on
    another one, Home Assistant closing its connector at shutdown, the
    process ending. (The engine's own giving up does not rely on it: see
    SignalKEngine._withdraw.)
    """
    call.seen = True
    call.conn = None
    call.transport = None
    call.linger = False
    # Guarded: should a later aiohttp pass something else here, the command
    # still goes out and only the protection is lost (and said to be).
    with contextlib.suppress(Exception):
        transport = conn.transport
        if transport is not None:
            call.conn = conn
            call.transport = transport
    if call.transport is not None:
        call.linger = _reset_on_close(call.transport)
        if not call.linger:
            _warn_unprotected(MSG_NO_SOCKET_OPTION)


# aiohttp calls _CommandRequest.send() in this process (set by the first
# request of any kind, the stream's included). Only then does "send() has not
# been called for this command" mean "nothing of it has been written": the
# request was still waiting for a connection. Taken back when a command is
# answered that never came through send().
_send_hook_works = False

_unprotected_warned = False

MSG_NO_SOCKET_OPTION = "the connection's socket cannot be set to reset"


def _warn_unprotected(why: str) -> None:
    """Say once that a command given up on can no longer be withdrawn."""
    global _unprotected_warned  # noqa: PLW0603
    if _unprotected_warned:
        return
    _unprotected_warned = True
    _LOGGER.warning(
        "Late delivery protection is unavailable with this aiohttp version "
        "(%s): %s. A command that Signal K does not answer in time is still "
        "reported as failed, but it cannot be withdrawn from its connection "
        "and may reach the pilot when the link recovers",
        aiohttp.__version__,
        why,
    )


def _reset_on_close(transport: Any, on: bool = True) -> bool:
    """Make whatever closes this connection reset it; True when that was done.

    SO_LINGER {on, 0 s}: on close the kernel answers with a reset and
    discards what it has not delivered. Without the option a close, and an
    abort just the same, leaves the kernel delivering what is queued for as
    long as it takes. ``on=False`` puts the ordinary close back.
    """
    try:
        sock = transport.get_extra_info("socket")
        if sock is None:
            return False
        # struct linger {on, 0 s}
        sock.setsockopt(
            socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1 if on else 0, 0)
        )
    except Exception:  # noqa: BLE001 - private territory; the caller falls back
        return False
    return True


def _reset_connection(conn: Any) -> bool:
    """Reset the connection a request is on, now; True when that was done.

    The linger option first, then abort. An ordinary close, which is all
    aiohttp does when it gives up on a request, delivers the request whenever
    the link recovers. Nothing is claimed unless the option could be set, nor
    when aiohttp has already let go of the connection.
    """
    try:
        transport = conn.transport
        if transport is None or not _reset_on_close(transport):
            return False
        transport.abort()
    except Exception:  # noqa: BLE001 - as above
        return False
    return True


def _keep_out_of_pool(conn: Any, transport: Any) -> None:
    """An answered command's connection is still set to reset: never reuse it.

    Back in the pool as it is, it would be reset by whatever closes it next,
    with somebody else's request on it. When the whole answer has arrived,
    aiohttp has released the connection already; nothing has been able to
    take it from the pool yet, so it is closed here and now. Otherwise aiohttp
    is told to close it when the answer has been read.
    """
    with contextlib.suppress(Exception):
        protocol = conn.protocol
        if protocol is not None:
            protocol.force_close()
        else:
            transport.close()


def _held_by_aiohttp(conn: Any) -> bool:
    """aiohttp still has this connection out for the request it was given."""
    try:
        return conn.transport is not None
    except Exception:  # noqa: BLE001 - as above
        return False


def _reset_closing(call: _PutCall) -> bool:
    """Reset a command's connection that is already being closed; True if done.

    For the case that aiohttp has let go of the connection (its wrapper has
    no transport any more) while the request was still unanswered: Home
    Assistant closes its connector at shutdown BEFORE it cancels the calls
    that are still running. Over TLS such a close is not the end of the
    socket: asyncio first waits for the far end's TLS goodbye, 30 s by
    default, with the request still queued on a stalled link, and the reset
    that _note_connection has armed happens only when the socket is finally
    closed. So the transport itself is aborted.

    Only a transport that is closing: one that is not has gone back to the
    pool and may be carrying somebody else's request. And only when the
    socket was set to reset, or the abort would be one more ordinary close.
    """
    try:
        transport = call.transport
        if transport is None or not call.linger or not transport.is_closing():
            return False
        transport.abort()
    except Exception:  # noqa: BLE001 - as above
        return False
    return True


class SignalKEngine:
    """Remote control of the pilot through a Signal K server."""

    backend = BACKEND_SIGNALK
    # Capability flags used by the entity platforms
    supports_streamed_heading = False
    supports_pilot_state = True
    # Engaged/target are a MIRROR of the pilot's state: while the mirror is
    # not live, entities must go unavailable rather than lie.
    state_is_mirrored = True

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.entry_id = entry.entry_id
        self.name = entry.title
        self.host: str = entry.data[CONF_HOST]
        self.port: int = int(entry.data.get(CONF_PORT, DEFAULT_SK_PORT))
        self.ssl: bool = bool(entry.data.get(CONF_SSL, False))
        self.verify_ssl: bool = bool(entry.data.get(CONF_VERIFY_SSL, True))
        self._username: str | None = entry.data.get(CONF_USERNAME) or None
        self._password: str | None = entry.data.get(CONF_PASSWORD) or None

        scheme = "https" if self.ssl else "http"
        ws_scheme = "wss" if self.ssl else "ws"
        self._base = f"{scheme}://{self.host}:{self.port}"
        self._ws_url = f"{ws_scheme}://{self.host}:{self.port}{STREAM_PATH}"
        # A session of our own, without a cookie jar. Signal K sets a
        # JAUTHENTICATION cookie at login and prefers it over the Authorization
        # header, so with Home Assistant's shared session a stale cookie (or
        # another integration's) would decide who we are.
        # auto_cleanup is off because a command that is waiting for the pilot's
        # confirmation must be able to finish after the entry is unloaded: the
        # engine detaches the session itself (_release_session).
        # request_class: so that a REST command that is given up on can be
        # withdrawn from its connection (see _async_put). The connector stays
        # Home Assistant's: its resolver is what makes .local names work.
        # This session's requests go through _CommandRequest.
        self._request_hook = True
        try:
            self._session = async_create_clientsession(
                hass,
                verify_ssl=self.verify_ssl,
                auto_cleanup=False,
                cookie_jar=aiohttp.DummyCookieJar(),
                request_class=_CommandRequest,
            )
        except TypeError:
            self._request_hook = False
            _warn_unprotected("the HTTP session does not take a request class")
            self._session = async_create_clientsession(
                hass,
                verify_ssl=self.verify_ssl,
                auto_cleanup=False,
                cookie_jar=aiohttp.DummyCookieJar(),
            )
        self._token: str | None = None
        # The server answered the login with 404: security is disabled there,
        # so commands need not ask again before every request.
        self._login_route_missing = False

        self.signal_refresh = SIGNAL_REFRESH.format(self.entry_id)
        self.signal_update = SIGNAL_UPDATE.format(self.entry_id)

        self.connected = False
        # Text when credentials are missing or refused, else None.
        self.auth_error: str | None = None
        # False when this connection is known to be read-only.
        self.write_access = True
        self.engaged_at = None
        self.last_disengage_reason: str | None = None

        self._paths: dict[str, _PathMirror] = {}
        self._reset_mirror()
        # Server clock, from the hello: server_now = ts + (monotonic - mono).
        self._hello_ts: float | None = None
        self._hello_mono = 0.0
        # Monotonic time the current connection was established.
        self._connected_at = 0.0
        # Last LIVE pilot state. Survives gaps and reconnects, and is used for
        # one thing only: telling a real transition from a re-announcement.
        self._last_event_state: str | None = None
        # Last live locked heading of the current engagement (for the
        # disengaged event), degrees.
        self._last_target: float | None = None
        # $source of the pilot's own NMEA 2000 state reports. Survives gaps
        # and reconnects: a Standby sent while the mirror is blind is
        # confirmed against this source's entry in the REST API.
        self._pilot_bus_source: str | None = None
        self._pending_engaged: dict[str, Any] | None = None
        self._pending_engaged_timer: asyncio.TimerHandle | None = None

        self._ws_task: asyncio.Task | None = None
        self._watchdog_task: asyncio.Task | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._put_waiters: dict[str, asyncio.Future[dict[str, Any]]] = {}
        # Timers of _recall_keypresses that have not fired yet.
        self._recall_timers: set[asyncio.TimerHandle] = set()
        # REST commands that have been issued and have not returned yet.
        self._puts: set[_PutCall] = set()
        # Whether the connection of the last REST command that was answered
        # or given up on could be identified and its socket set to reset
        # (None: no such command yet). False means a command that times out
        # cannot be withdrawn: see _async_put.
        self.put_protected: bool | None = None
        self._mirror_waiters: set[asyncio.Future[None]] = set()
        self._last_dispatch = 0.0
        self._dispatch_pending = False
        # The instant freshness is judged at inside one_instant (None outside
        # it: the clock).
        self._instant: float | None = None
        self._stopping = False
        self._commands_running = 0
        # One lock serialises keypress sequences and course changes, so two
        # multi-press nudges cannot interleave. Engage/disengage never wait
        # for it: Standby must always get through at once.
        self._sequence_lock = asyncio.Lock()
        # Bumped by every disengage; a running nudge sequence stops when it
        # sees a new value.
        self._abort_counter = 0
        # Disengage calls that have not returned yet. While there is one,
        # every other command is refused: see _refuse_during_standby.
        self._disengaging = 0
        # Monotonic time of the last keypress sent (any sequence).
        self._last_keypress = 0.0
        self._hello_seen = False
        self._last_resync = -math.inf
        self._resync_interval = RESYNC_MIN_INTERVAL
        self._resync_requested = False
        # Why this engine reset the stream socket itself (see _abort_stream).
        self._abort_reason: str | None = None
        self._outage_warned = False
        self._auth_warned = False
        self._security_off_noted = False
        self._apply_error_logged = False

    # ------------------------------------------------------------------ props

    def _live(self, path: str) -> Any:
        """The mirrored value of a path, or None when it is not live."""
        if not self.connected:
            return None
        mirror = self._paths[path]
        now = time.monotonic() if self._instant is None else self._instant
        return mirror.value if now < mirror.live_until else None

    @contextlib.contextmanager
    def one_instant(self, now: float | None = None) -> Iterator[None]:
        """Judge freshness against a single instant for as long as the block runs.

        _live reads the clock on every call, and what an entity publishes is
        put together from several such calls (is the pilot live, in which
        mode, engaged or not). A deadline that fell between two of them made
        one state out of two different moments: the Steering switch said
        "off", or "unknown", for a pilot that was in Auto the whole time.
        Inside the block every call is judged at one instant: ``now`` if the
        caller has just read the clock, else the moment the block is entered.
        Nested blocks keep the instant of the outermost one, which is how
        all entities come to take their reading at the same instant (see
        _refresh_entities).

        For synchronous code that reads the mirror to show it, and for
        nothing else: never await inside the block, and never run a command
        in it. Commands go by the clock.
        """
        outer = self._instant
        if outer is None:
            self._instant = time.monotonic() if now is None else now
        try:
            yield
        finally:
            self._instant = outer

    @property
    def pilot_live(self) -> bool:
        """True while the pilot's own state is arriving and fresh."""
        return self._live(PATH_STATE) is not None

    @property
    def pilot_state(self) -> str | None:
        """The pilot's mode as it reports it, or None when not live.

        Normally one of PILOT_STATES; a string outside them is passed through
        unchanged (the sensor shows it as unknown, the switch as neither on
        nor off).
        """
        return self._live(PATH_STATE)

    @property
    def _target_raw(self) -> float | None:
        """Live locked heading, unrounded degrees (for confirmations)."""
        return self._live(PATH_TARGET)

    @property
    def target(self) -> int | None:
        """Locked heading, whole degrees magnetic; None in Standby or when stale."""
        if self.pilot_state == "standby":
            return None
        value = self._target_raw
        return None if value is None else round(value) % 360

    @property
    def heading(self) -> int | None:
        """Boat heading, whole degrees magnetic, or None when stale."""
        value = self._live(PATH_HEADING)
        return None if value is None else round(value) % 360

    @property
    def sog(self) -> float | None:
        """Speed over ground, knots to 0.1, or None when stale."""
        value = self._live(PATH_SOG)
        return None if value is None else round(value, 1)

    @property
    def rudder(self) -> float | None:
        """Rudder angle, signed degrees to 0.1, or None when stale."""
        value = self._live(PATH_RUDDER)
        # (+ 0.0: a hair to port rounds to -0.0, which Home Assistant holds
        # to be the same reading as 0.0 and would show as whichever of the
        # two it was given first. Always 0.0.)
        return None if value is None else round(value, 1) + 0.0

    @property
    def engaged(self) -> bool:
        """True when the pilot is known to be steering (Auto, Wind or Track)."""
        return self.pilot_state in ENGAGED_STATES

    @property
    def can_nudge(self) -> bool:
        return self.pilot_state in NUDGE_STATES

    @property
    def can_set_target(self) -> bool:
        # signalk-autopilot only accepts an absolute target in Auto mode.
        return self.pilot_state == "auto"

    @property
    def heading_source(self) -> str | None:
        state = self.pilot_state
        return f"pilot ({state})" if state else None

    @property
    def runtime_remaining(self) -> None:
        """No watchdog: the pilot steers autonomously; HA is only a remote."""
        return None

    # ------------------------------------------------------------------ lifecycle

    async def async_start(self) -> None:
        self._ws_task = self.entry.async_create_background_task(
            self.hass, self._ws_loop(), name=f"{DOMAIN} signalk ws {self.host}"
        )
        self._watchdog_task = self.entry.async_create_background_task(
            self.hass,
            self._watchdog_loop(),
            name=f"{DOMAIN} signalk watchdog {self.host}",
        )

    async def async_stop(self) -> None:
        """Stop mirroring. Never touches the pilot: it keeps steering."""
        self._stopping = True
        if self._pending_engaged_timer is not None:
            self._pending_engaged_timer.cancel()
            self._pending_engaged_timer = None
        self._pending_engaged = None
        for handle in self._recall_timers:
            handle.cancel()
        self._recall_timers.clear()
        if self._ws is not None and not self._ws.closed:
            with contextlib.suppress(Exception):
                await self._ws.close()
        for task in (self._ws_task, self._watchdog_task):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self._ws_task = None
        self._watchdog_task = None
        self._fail_put_waiters()
        self._release_session()

    async def async_on_ha_stop(self, _event: Any) -> None:
        await self.async_stop()

    @callback
    def _release_session(self) -> None:
        """Detach our HTTP session once nothing can use it any more.

        The connector belongs to Home Assistant, so the session is detached,
        never closed. A command still waiting for its confirmation keeps the
        session until it returns.
        """
        if (
            self._stopping
            and self._commands_running == 0
            and not self._session.closed
        ):
            self._session.detach()

    @contextlib.asynccontextmanager
    async def _command(self):
        """Bracket a command so the session outlives it across an unload."""
        if self._stopping and self._session.closed:
            raise HomeAssistantError("The autopilot remote has been unloaded")
        self._commands_running += 1
        try:
            yield
        finally:
            self._commands_running -= 1
            self._release_session()

    # ------------------------------------------------------------------ auth

    def _auth_headers(self) -> dict[str, str]:
        if self._token:
            return {"Authorization": f"JWT {self._token}"}
        return {}

    async def _async_login(self) -> None:
        """Fetch a JWT token; only called when a username is configured.

        404 means security is disabled on the server (it has no login route
        then): carry on without a token. Raises _AuthError for refused
        credentials, _StreamError with a retry time for a rate limit, and the
        aiohttp/timeout errors for a server that cannot be reached.
        """
        async with self._session.post(
            f"{self._base}{LOGIN_PATH}",
            json={"username": self._username, "password": self._password},
            timeout=aiohttp.ClientTimeout(total=HTTP_TIMEOUT),
        ) as resp:
            status = resp.status
            retry_after = resp.headers.get("Retry-After")
            data: Any = None
            if status == 200:
                with contextlib.suppress(ValueError, aiohttp.ClientError):
                    data = await resp.json(content_type=None)
        if status == 200:
            token = data.get("token") if isinstance(data, dict) else None
            if not isinstance(token, str) or not token:
                raise _StreamError("Signal K login returned no token")
            self._token = token
            self._login_route_missing = False
            return
        self._token = None
        self._login_route_missing = status == 404
        if status == 404:
            if not self._security_off_noted:
                self._security_off_noted = True
                _LOGGER.info(
                    "Signal K at %s:%d has security disabled; continuing without "
                    "a login although a username is configured",
                    self.host,
                    self.port,
                )
            return
        if status in (401, 403):
            raise _AuthError("Signal K rejected the username/password")
        if status == 429:
            try:
                delay = float(retry_after) if retry_after else AUTH_RETRY_DELAY
            except ValueError:
                delay = AUTH_RETRY_DELAY
            delay = min(max(delay, 1.0), RETRY_AFTER_MAX)
            raise _StreamError(
                "Signal K is rate-limiting logins from this host (HTTP 429)",
                retry_in=delay,
            )
        raise _StreamError(f"Signal K login failed (HTTP {status})")

    async def _async_login_for_command(self) -> None:
        """Log in on behalf of a command, with errors a user can read."""
        try:
            await self._async_login()
        except _StreamError as err:
            raise HomeAssistantError(str(err)) from err
        except (aiohttp.ClientError, TimeoutError, asyncio.TimeoutError) as err:
            raise HomeAssistantError(
                f"Signal K login failed: {_describe(err)}"
            ) from err

    async def _async_login_status(self) -> dict[str, Any] | None:
        """GET /skServer/loginStatus; None when it cannot be read (best effort)."""
        try:
            async with self._session.get(
                f"{self._base}{LOGIN_STATUS_PATH}",
                headers=self._auth_headers(),
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, asyncio.TimeoutError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    async def _async_check_access(self) -> None:
        """After the hello: is this connection allowed to read, and to write?

        A secured server ACCEPTS a WebSocket without a token, sends the hello
        and then nothing, and drops the socket a minute later: without this
        check that looks like a healthy link to a silent pilot.
        """
        self.write_access = True
        status = await self._async_login_status()
        if status is None:
            return
        if (
            status.get("authenticationRequired")
            and self._token is None
            and not status.get("readOnlyAccess")
        ):
            raise _AuthError(MSG_LOGIN_REQUIRED)
        self.write_access = self._may_write(status)

    def _may_write(self, status: dict[str, Any]) -> bool:
        """Whether a loginStatus answer leaves this connection able to command."""
        if not status.get("authenticationRequired"):
            return True
        if self._token is None:
            return False
        return status.get("userLevel") != "readonly"

    # ------------------------------------------------------------------ websocket

    async def _ws_loop(self) -> None:
        """Keep the stream open; back off between attempts."""
        backoff = RECONNECT_DELAY
        while not self._stopping:
            self._hello_seen = False
            self._resync_requested = False
            self._abort_reason = None
            was_connected = False
            closed_by_server = False
            uptime = 0.0
            held_token = False
            reason = "stream closed by the server"
            retry_in: float | None = None
            try:
                await self._async_stream_once()
                closed_by_server = True
            except asyncio.CancelledError:
                raise
            except _AuthError as err:
                reason = str(err)
                retry_in = max(AUTH_RETRY_DELAY, err.retry_in or 0.0)
                self._set_auth_error(reason)
            except _StreamError as err:
                reason = str(err)
                retry_in = err.retry_in
            except (
                aiohttp.ClientError,
                TimeoutError,
                asyncio.TimeoutError,
                OSError,
            ) as err:
                reason = _describe(err)
            except Exception:  # noqa: BLE001 - mirror loop must never die
                _LOGGER.exception("Unexpected Signal K stream error; reconnecting")
                reason = "unexpected error"
            finally:
                # (_abort_stream has marked the link down already.)
                was_connected = self.connected or self._abort_reason is not None
                if self.connected:
                    uptime = time.monotonic() - self._connected_at
                held_token = self._token is not None
                self._ws = None
                self._fail_put_waiters()
                self._set_connected(False)
            if self._stopping:
                break
            if self._hello_seen:
                backoff = RECONNECT_DELAY
            if self._resync_requested:
                # Our own doing, to re-read the server clock: no outage.
                continue
            if self._abort_reason is not None:
                reason = self._abort_reason
            elif closed_by_server and held_token and uptime >= QUICK_RECONNECT_UPTIME:
                # Signal K re-checks a stream's token once a minute and ends
                # the socket when it has expired. The credentials are still
                # good: log in again right away instead of leaving the remote
                # blind for a reconnect delay every token lifetime. One try
                # only: the session that follows is younger than
                # QUICK_RECONNECT_UPTIME, so whatever ends it (or keeps it
                # from opening) takes the backoff and the warning below.
                _LOGGER.debug(
                    "Signal K at %s:%d closed the stream after %.0f s; "
                    "reconnecting at once",
                    self.host,
                    self.port,
                    uptime,
                )
                continue
            delay = retry_in if retry_in is not None else backoff
            self._log_outage(reason, delay, was_connected)
            if retry_in is None:
                backoff = min(backoff * 2, max(RECONNECT_MAX, RECONNECT_DELAY))
            await asyncio.sleep(delay)

    @callback
    def _log_outage(self, reason: str, delay: float, was_connected: bool) -> None:
        """WARNING once per outage, DEBUG for every further attempt."""
        if was_connected:
            text = "Signal K at %s:%d disconnected (%s); reconnecting in %.0f s"
        else:
            text = "Cannot reach Signal K at %s:%d (%s); next attempt in %.0f s"
        if self._outage_warned:
            _LOGGER.debug(text, self.host, self.port, reason, delay)
        else:
            self._outage_warned = True
            _LOGGER.warning(text, self.host, self.port, reason, delay)

    @callback
    def _set_auth_error(self, text: str | None) -> None:
        if text is not None and not self._auth_warned:
            self._auth_warned = True
            # Counts as this outage's warning: the generic one would only
            # repeat it.
            self._outage_warned = True
            _LOGGER.warning(
                "Signal K at %s:%d: %s. Check the username and password "
                "(Reconfigure); retrying every %.0f s",
                self.host,
                self.port,
                text,
                AUTH_RETRY_DELAY,
            )
        if self.auth_error != text:
            self.auth_error = text
            self._dispatch_now()

    async def _async_stream_once(self) -> None:
        """Log in if needed, open the stream, mirror it until it closes."""
        ws: aiohttp.ClientWebSocketResponse | None = None
        for attempt in (1, 2):
            if self._username and self._token is None:
                await self._async_login()
            try:
                async with asyncio.timeout(CONNECT_TIMEOUT):
                    ws = await self._session.ws_connect(
                        self._ws_url,
                        headers=self._auth_headers(),
                        heartbeat=30,
                    )
                break
            except aiohttp.WSServerHandshakeError as err:
                if err.status not in (401, 403):
                    raise
                if self._token is not None and attempt == 1:
                    # Expired or revoked token: log in again right away
                    # instead of spending a reconnect cycle on it.
                    self._token = None
                    continue
                raise _AuthError(
                    f"Signal K refused the stream (HTTP {err.status})"
                ) from err
        assert ws is not None
        try:
            self._ws = ws
            first = await ws.receive(timeout=CONNECT_TIMEOUT)
            if first.type != aiohttp.WSMsgType.TEXT:
                return
            hello = self._parse_hello(first.data)
            now = time.monotonic()
            if hello is not None:
                self._hello_seen = True
                self._hello_ts = parse_timestamp(hello.get("timestamp"))
            else:
                self._hello_ts = None
            self._hello_mono = now
            await self._async_check_access()
            self._set_auth_error(None)
            self._set_connected(True)
            if hello is None:
                # Not a Signal K hello: treat it as data. Without a server
                # clock a path only becomes live once it visibly advances.
                self._handle_message(first.data)
            await ws.send_json(
                {
                    "context": "vessels.self",
                    "subscribe": [
                        {"path": path, "policy": "instant"}
                        if path in INSTANT_PATHS
                        else {"path": path, "period": 1000}
                        for path in SUBSCRIBE_PATHS
                    ],
                }
            )
            async for msg in ws:
                if self._ws is not ws:
                    break  # reset by _abort_stream: what it still held is void
                if msg.type == aiohttp.WSMsgType.TEXT:
                    self._handle_message(msg.data)
                elif msg.type in (
                    aiohttp.WSMsgType.CLOSED,
                    aiohttp.WSMsgType.ERROR,
                ):
                    break
                if self._resync_requested and not self._commands_running:
                    # (Held while a command runs: closing the stream under a
                    # keypress would leave its outcome unknown.)
                    break
        finally:
            if not ws.closed:
                with contextlib.suppress(Exception):
                    await ws.close()

    @staticmethod
    def _parse_hello(raw: str) -> dict[str, Any] | None:
        """The server's hello ({name, version, self, roles, timestamp, ...})."""
        try:
            message = json.loads(raw)
        except ValueError:
            return None
        if (
            isinstance(message, dict)
            and "updates" not in message
            and "requestId" not in message
            and ("version" in message or "self" in message or "roles" in message)
        ):
            return message
        return None

    # ------------------------------------------------------------------ mirror

    @callback
    def _reset_mirror(self) -> None:
        """Forget everything learned from a connection (values and guards)."""
        self._paths = {path: _PathMirror() for path in SUBSCRIBE_PATHS}
        # $source of the pilot, from the accepted state updates, and until
        # when that source is known to be supplying the boat heading.
        self._pilot_source: str | None = None
        self._pilot_heading_until = 0.0
        # Server timestamp of the latest live out-of-gear state (None while
        # the pilot is engaged): a locked heading stamped at or before it
        # belongs to the leg that ended.
        self._target_floor: float | None = None
        # Updates in a row that contradict our estimate of the server clock.
        self._skew_run = 0

    @callback
    def _set_connected(self, connected: bool) -> None:
        if self.connected == connected:
            return
        # Both ways: nothing mirrored before a gap may be shown after it.
        self._reset_mirror()
        self.connected = connected
        if connected:
            self._connected_at = time.monotonic()
            _LOGGER.info(
                "Signal K at %s:%d %s",
                self.host,
                self.port,
                "reconnected" if self._outage_warned else "connected",
            )
            self._outage_warned = False
            self._auth_warned = False
            self._apply_error_logged = False
        else:
            self._hello_ts = None
        self._notify_mirror()
        self._dispatch_now()

    def _server_now(self, now: float) -> float | None:
        """Estimate of the server's clock, or None if the hello had no timestamp."""
        if self._hello_ts is None:
            return None
        return self._hello_ts + (now - self._hello_mono)

    @callback
    def _handle_message(self, raw: str) -> None:
        try:
            message = json.loads(raw)
        except ValueError:
            return
        if not isinstance(message, dict):
            return
        if "requestId" in message and "updates" not in message:
            self._handle_put_reply(message)
            return
        updates = extract_updates(message)
        if not updates:
            return
        now = time.monotonic()
        dispatch = _NO_DISPATCH
        for update in updates:
            try:
                dispatch = max(dispatch, self._apply(update, now))
            except Exception:  # noqa: BLE001 - one bad value must not stop the mirror
                if not self._apply_error_logged:
                    self._apply_error_logged = True
                    _LOGGER.exception(
                        "Unexpected error applying a Signal K update: %s", update
                    )
        if dispatch == _DISPATCH_NOW:
            self._dispatch_now()
        elif dispatch == _DISPATCH_THROTTLED:
            self._dispatch_throttled()

    @staticmethod
    def _convert(path: str, value: Any) -> Any:
        """Convert a raw Signal K value; None for anything unusable."""
        if path == PATH_STATE:
            return value if isinstance(value, str) and value else None
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
        ):
            return None
        if path == PATH_SOG:
            return ms_to_knots(value)
        if path == PATH_RUDDER:
            return rad_to_deg_signed(value)
        return rad_to_deg(value)

    @staticmethod
    def _display(path: str, value: Any) -> Any:
        """The value as the entities show it (what a change is measured in)."""
        if path == PATH_STATE:
            return value
        if path in (PATH_SOG, PATH_RUDDER):
            return round(value, 1)
        return round(value) % 360

    @callback
    def _apply(self, update: dict[str, Any], now: float) -> int:
        """Apply one value from the stream; return how urgently to dispatch."""
        path = update["path"]
        mirror = self._paths.get(path)
        if mirror is None:
            return _NO_DISPATCH
        # Null / non-string states and non-numeric numbers are ignored
        # entirely: they neither refresh liveness nor fire events.
        value = self._convert(path, update["value"])
        if value is None:
            return _NO_DISPATCH
        source = update["source_ref"]
        timestamp = update["timestamp"]

        # --- whose value is it?
        superseded = False
        if path in INSTANT_PATHS:
            if update["source_type"] == SOURCE_TYPE_N2K:
                if not mirror.n2k_seen:
                    # From here on only the pilot's own bus data counts for
                    # this path: the plugin re-emits the state under its own
                    # source up to 500 ms late, which made the mirror flip
                    # new/old/new and fire false events. Judge the pilot's
                    # data by its own timestamps, and remember that whatever
                    # is shown so far came from somebody else.
                    mirror.n2k_seen = True
                    mirror.last_ts = None
                    superseded = mirror.live_until > 0.0
                if path == PATH_STATE:
                    self._pilot_bus_source = source
            elif mirror.n2k_seen:
                return _NO_DISPATCH
            if path == PATH_STATE:
                if update["pgn"] == PGN_PILOT_MODE:
                    mirror.pgn_locked = True
                elif mirror.pgn_locked:
                    return _NO_DISPATCH
        elif path == PATH_HEADING:
            # The pilot steers by its own heading sensor: while that source
            # supplies the heading, a second compass must not alternate with it.
            if source is not None and source == self._pilot_source:
                if now >= self._pilot_heading_until:
                    # Taking over from another compass, whose timestamps may
                    # be a little ahead of the pilot's in every batch: judge
                    # the pilot's heading by its own timestamps, or the
                    # out-of-order guard would refuse it forever.
                    mirror.last_ts = None
            elif now < self._pilot_heading_until:
                return _NO_DISPATCH

        # --- is it in order?
        if timestamp is not None:
            if (
                path == PATH_TARGET
                and self._target_floor is not None
                and timestamp <= self._target_floor
            ):
                # The lock of the leg that ended: Signal K serves it forever
                # and replays it on every subscribe. No clock-step exception
                # here; the floor follows the state's own timestamps.
                return _NO_DISPATCH
            if (
                mirror.last_ts is not None
                and timestamp < mirror.last_ts
                and mirror.last_ts - timestamp <= CLOCK_STEP
            ):
                return _NO_DISPATCH
            # Newer, or older by so much that the server clock was stepped:
            # re-base the guard on it.
            mirror.last_ts = timestamp

        # --- is it fresh?
        live_until, is_news = self._judge(mirror, source, timestamp, now)
        if live_until is None:
            # A replayed or lagging value is never shown. If it is the
            # pilot's own first word on this path, what the echo said before
            # is not to be trusted either.
            if superseded:
                return self._clear_path(mirror)
            return _NO_DISPATCH

        # Live again as far as the entities can know. That includes a value
        # that had run out before this one came, although the watchdog has
        # not noticed yet: an entity that was written in between has shown it
        # as gone, and must be told that it is back.
        became_live = not mirror.was_live or now >= mirror.live_until
        mirror.value = value
        mirror.live_until = live_until
        mirror.updated = now
        if is_news:
            mirror.news = now
        mirror.was_live = True
        shown = self._display(path, value)
        changed = became_live or shown != mirror.shown
        mirror.shown = shown

        if path == PATH_STATE:
            self._pilot_source = source
            self._on_live_state(value, timestamp)
            self._notify_mirror()
            return _DISPATCH_NOW if changed else _NO_DISPATCH
        if path == PATH_TARGET:
            self._last_target = value
            if self._pending_engaged is not None:
                self._fire_pending_engaged(shown)
            self._notify_mirror()
            return _DISPATCH_NOW if changed else _NO_DISPATCH
        if path == PATH_HEADING and source is not None and source == self._pilot_source:
            self._pilot_heading_until = live_until
        if became_live:
            return _DISPATCH_NOW
        return _DISPATCH_THROTTLED if changed else _NO_DISPATCH

    def _judge(
        self,
        mirror: _PathMirror,
        source: str | None,
        timestamp: float | None,
        now: float,
    ) -> tuple[float | None, bool]:
        """Judge one update's freshness.

        Returns the monotonic deadline until which it is live (None if it is
        stale) and whether it is news: something its source said after an
        older word on this connection, so not the replay of a cached value.
        """
        seen_before = source in mirror.seen
        previous = mirror.seen.get(source)
        if len(mirror.seen) >= 32 and not seen_before:
            mirror.seen.clear()  # a misbehaving server must not grow this forever
        mirror.seen[source] = timestamp
        advanced = (
            seen_before
            and timestamp is not None
            and previous is not None
            and timestamp > previous
        )
        server_now = self._server_now(now)
        if timestamp is not None and server_now is not None:
            age = server_now - timestamp
            if advanced:
                # Its source is sending right now: how old it looks is a
                # reading of how well we know the server's clock.
                self._note_clock(age, now)
            if age < -CLOCK_STEP:
                # Stamped well ahead of the server's own clock: written
                # before that clock was set back (and replayed from the cache
                # ever since, however old it really is), or the clock was
                # stepped forward under this connection. Its age cannot be
                # told, so it is treated as on a server without a clock: live
                # only while its source keeps sending.
                return (now + STALE_AFTER if advanced else None), advanced
            if age <= STALE_AFTER:
                return now + STALE_AFTER - max(age, 0.0), advanced
            return None, advanced
        # No server clock (hello without a timestamp) or no timestamp on the
        # update. A single message may be the replay of a cached value, so a
        # source counts as live only once it has sent something newer on this
        # connection.
        is_news = seen_before if timestamp is None else advanced
        return (now + STALE_AFTER if is_news else None), is_news

    @callback
    def _note_clock(self, age: float, now: float) -> None:
        """Count fresh updates that contradict our estimate of the server clock.

        ``age`` is the apparent age of an update whose source is sending
        right now. See CLOCK_LAG for why a run of them asks for a resync.
        """
        if -CLOCK_STEP <= age <= CLOCK_LAG:
            self._skew_run = 0
            # The estimate is good: if there was a resync, it helped.
            self._resync_interval = RESYNC_MIN_INTERVAL
            return
        self._skew_run += 1
        if (
            self._skew_run < RESYNC_AFTER_UPDATES
            or self._resync_requested
            or now - self._last_resync < self._resync_interval
        ):
            return
        self._last_resync = now
        # Twice as long before the next one, until an update agrees with the
        # clock again: a source that stamps its data late for good must not
        # cost a reconnect every few minutes.
        self._resync_interval = min(self._resync_interval * 2, RESYNC_MAX_INTERVAL)
        self._resync_requested = True
        _LOGGER.info(
            "Signal K at %s:%d: live data is stamped %.0f s %s the server clock "
            "read at connect; reconnecting to read the clock again",
            self.host,
            self.port,
            abs(age),
            "behind" if age > 0 else "ahead of",
        )

    @callback
    def _clear_path(self, mirror: _PathMirror) -> int:
        """Drop a path's visible value; report whether entities must be told."""
        was_live = mirror.was_live
        mirror.value = None
        mirror.live_until = 0.0
        mirror.was_live = False
        mirror.shown = None
        if was_live:
            self._notify_mirror()
            return _DISPATCH_NOW
        return _NO_DISPATCH

    @callback
    def _on_live_state(self, new_state: str, timestamp: float | None) -> None:
        """Fire engaged/disengaged for real transitions of the LIVE pilot state."""
        prev = self._last_event_state
        self._last_event_state = new_state
        new_engaged = new_state in ENGAGED_STATES
        if prev is not None:
            # (prev None: the first live state after Home Assistant started is
            # a seed, not a transition. Going stale never fires anything.)
            old_engaged = prev in ENGAGED_STATES
            if new_engaged and not old_engaged:
                self.engaged_at = dt_util.utcnow()
                self.last_disengage_reason = None
                payload = {
                    "entry_id": self.entry_id,
                    "source": f"pilot state -> {new_state}",
                }
                target = self._target_raw
                if target is not None:
                    # Only a lock reported since the pilot was last seen out
                    # of gear can be here (it is cleared below), so this is
                    # the heading of THIS engagement.
                    self._fire_engaged(payload, round(target) % 360)
                else:
                    # Mode (PGN 65379) and locked heading (PGN 65360) arrive
                    # separately: give the lock a moment to show up.
                    self._flush_pending_engaged()
                    self._pending_engaged = payload
                    self._pending_engaged_timer = self.hass.loop.call_later(
                        ENGAGED_EVENT_WAIT, self._fire_pending_engaged, None
                    )
            elif old_engaged and not new_engaged:
                self._flush_pending_engaged()
                self.engaged_at = None
                reason = f"pilot state -> {new_state}"
                self.last_disengage_reason = reason
                last = self._last_target
                self._refresh_entities()
                self.hass.bus.async_fire(
                    EVENT_DISENGAGED,
                    {
                        "entry_id": self.entry_id,
                        "reason": reason,
                        "auto": False,
                        "last_heading": None if last is None else round(last) % 360,
                    },
                )
        if new_engaged:
            self._target_floor = None
        else:
            # The lock belongs to the engagement that just ended (in Standby
            # the pilot sends none, and the server would serve the old one
            # forever). A straggler stamped before this state is refused in
            # _apply.
            self._clear_path(self._paths[PATH_TARGET])
            self._last_target = None
            self._target_floor = timestamp

    @callback
    def _fire_engaged(self, payload: dict[str, Any], heading: int | None) -> None:
        self._refresh_entities()
        self.hass.bus.async_fire(
            EVENT_ENGAGED,
            {
                "entry_id": payload["entry_id"],
                "heading": heading,
                "source": payload["source"],
            },
        )

    @callback
    def _fire_pending_engaged(self, heading: int | None) -> None:
        """Fire the deferred engaged event: with the new lock, or without one."""
        payload = self._pending_engaged
        if self._pending_engaged_timer is not None:
            self._pending_engaged_timer.cancel()
            self._pending_engaged_timer = None
        self._pending_engaged = None
        if payload is not None and not self._stopping:
            self._fire_engaged(payload, heading)

    @callback
    def _flush_pending_engaged(self) -> None:
        if self._pending_engaged is not None:
            self._fire_pending_engaged(None)

    async def _watchdog_loop(self) -> None:
        """Every second: notice paths that went stale, flush throttled updates."""
        while True:
            await asyncio.sleep(WATCHDOG_INTERVAL)
            try:
                self._watchdog_tick()
            except Exception:  # noqa: BLE001 - the watchdog must never die
                _LOGGER.exception("Unexpected error in the Signal K watchdog")

    @callback
    def _watchdog_tick(self) -> None:
        now = time.monotonic()
        went_stale = False
        for mirror in self._paths.values():
            if mirror.was_live and now >= mirror.live_until:
                mirror.was_live = False
                mirror.shown = None
                went_stale = True
        if went_stale:
            self._notify_mirror()
        if went_stale or self._dispatch_pending:
            # With the instant the paths were judged at just now, so that the
            # entities come to the same verdict as this tick.
            self._dispatch_now(now)

    # ------------------------------------------------------------------ dispatch

    @callback
    def _dispatch_now(self, now: float | None = None) -> None:
        """Push to the entities; ``now`` if the caller has just read the clock."""
        if now is None:
            now = time.monotonic()
        self._last_dispatch = now
        self._dispatch_pending = False
        # In two steps: every entity takes its reading, then every entity is
        # written. The first state that is written can start an automation
        # before this returns, and what that automation does to another
        # entity of ours is delivered by that entity's reading.
        self._refresh_entities(now)
        async_dispatcher_send(self.hass, self.signal_update)

    @callback
    def _refresh_entities(self, now: float | None = None) -> None:
        """Have every entity take its reading of the mirror, all at one instant.

        Nothing is written. This is the first half of a push, and it runs on
        its own before an engaged or disengaged event is fired: an automation
        can act on our entities from inside the event (and from inside the
        first state change of a push), and Home Assistant delivers an action
        by the entity's reading. A switch that still held "the pilot is
        gone" there would have a Standby dropped without a word.

        Only the entities' own _refresh listens to this signal, so nothing
        else runs at the held instant. With one instant for all of them a
        deadline cannot fall between two entities either, which would leave
        one live and the next unavailable until the watchdog's next tick.
        """
        with self.one_instant(now):
            async_dispatcher_send(self.hass, self.signal_refresh)

    @callback
    def _dispatch_throttled(self) -> None:
        """At most one push per DISPATCH_INTERVAL; the watchdog sends the rest."""
        if time.monotonic() - self._last_dispatch >= DISPATCH_INTERVAL:
            self._dispatch_now()
        else:
            self._dispatch_pending = True

    @callback
    def async_dispatch(self) -> None:
        """Push state to all entities now."""
        self._dispatch_now()

    @callback
    def _notify_mirror(self) -> None:
        """Wake commands that are waiting for the pilot's answer."""
        waiters, self._mirror_waiters = self._mirror_waiters, set()
        for waiter in waiters:
            if not waiter.done():
                waiter.set_result(None)

    async def _async_wait_mirror(self, timeout: float) -> None:
        """Sleep until the mirrored state/target changes, at most ``timeout``."""
        waiter: asyncio.Future[None] = self.hass.loop.create_future()
        self._mirror_waiters.add(waiter)
        try:
            async with asyncio.timeout(max(timeout, 0.0)):
                await waiter
        except TimeoutError:
            pass
        finally:
            self._mirror_waiters.discard(waiter)

    # ------------------------------------------------------------------ transport

    async def _async_require_write(self) -> None:
        """Refuse a command here while the connection is known to be read-only.

        ``write_access`` is worked out when the stream connects, but Signal K
        applies a change of a user's permission to the token and the socket
        it has already handed out. So before refusing, the server is asked
        once more (one GET, no login): otherwise the remote would go on
        refusing for as long as the stream stays up, blaming a server that
        was never asked.
        """
        if self.write_access:
            return
        status = await self._async_login_status()
        if status is not None and self._may_write(status):
            self.write_access = True
            return
        raise HomeAssistantError(MSG_NO_WRITE_LOCAL)

    @contextlib.asynccontextmanager
    async def _sequence(self):
        """Hold the sequence lock, having waited at most SEQUENCE_WAIT for it.

        A course command that cannot start within that time is dropped and
        says so. Queued without a limit it would go out whenever the command
        ahead of it finishes: up to 10 s later behind a course change that
        the pilot is slow to confirm, long after whoever pressed the key has
        given up on it and steered some other way.
        """
        try:
            async with asyncio.timeout(SEQUENCE_WAIT):
                await self._sequence_lock.acquire()
        except TimeoutError as err:
            raise HomeAssistantError(MSG_BUSY) from err
        try:
            yield
        finally:
            self._sequence_lock.release()

    def _require_state(self, allowed: tuple[str, ...], need: str) -> str:
        """The live pilot state, which must be one of ``allowed``."""
        state = self.pilot_state
        if state is None:
            raise HomeAssistantError(MSG_STATE_UNKNOWN)
        if state not in allowed:
            raise HomeAssistantError(f"Pilot is in '{state}' — {need}")
        return state

    def _refuse_during_standby(self) -> None:
        """Refuse any other command while a disengage of this engine is running.

        Until the pilot has answered a Standby, the mirror still shows the
        mode it is leaving: an engage would find "already in Auto" and report
        success without sending anything, and a nudge or a course change would
        pass every check and go out behind the Standby. So while a Standby is
        in progress nothing else is sent, and the caller is told. Once the
        disengage has returned (confirmed or not) the live mirror decides
        again. A disengage itself never comes through here.
        """
        if self._disengaging:
            raise HomeAssistantError(MSG_STANDBY_IN_PROGRESS)

    def _check_go(self, abort_mark: int, aborted: str = MSG_ABORTED) -> None:
        """Last look before something is sent: no disengage since ``abort_mark``.

        ``abort_mark`` is the abort counter as the command found it. A
        disengage issued since then has ended the command, whether or not the
        Standby worked; one that is still running refuses it.
        """
        if self._abort_counter != abort_mark:
            raise HomeAssistantError(aborted)
        self._refuse_during_standby()

    async def _async_send_checked(
        self,
        send: Callable[[], Awaitable[Any]],
        check: Callable[[], None],
        allowed: tuple[str, ...],
        abort_mark: int,
        retry: bool = True,
    ) -> tuple[Any, bool]:
        """Run ``check``, then ``send``; ask once more if the plugin lags.

        The plugin judges a command by Signal K's stored pilot state. For up
        to a second after a mode change that can be the plugin's own late echo
        of the previous state, and the plugin then refuses a command the pilot
        would accept (PLUGIN_STATE_REFUSALS). A refusal means that the plugin
        sent nothing, so asking again cannot double anything.

        Only that refusal is retried, only while the live mirror shows a
        state in ``allowed``, and only once: after PLUGIN_RETRY_WAIT, and
        after ``check`` has passed again (it holds everything that was checked
        before the first attempt: disengage, live state). A second refusal is
        reported with the pilot's live state. Every other error, a timeout
        included, is raised as it is.

        Returns (what ``send`` returned, whether the retry was used).
        """
        check()
        try:
            return await send(), False
        except _PluginRefusal as refusal:
            if not retry or self.pilot_state not in allowed:
                # The pilot has left the mode, or is silent: the plugin is right.
                raise
            _LOGGER.debug(
                "The plugin refused (%s) while the pilot reports '%s': asking "
                "once more in %.1f s",
                refusal,
                self.pilot_state,
                PLUGIN_RETRY_WAIT,
            )
        # Not a plain sleep: a disengage ends the wait at once.
        deadline = time.monotonic() + PLUGIN_RETRY_WAIT
        while self._abort_counter == abort_mark and not self._disengaging:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await self._async_wait_mirror(remaining)
        check()
        try:
            return await send(), True
        except _PluginRefusal as again:
            raise HomeAssistantError(
                f"{again} (refused twice; pilot state reads "
                f"'{self.pilot_state or 'unknown'}')"
            ) from again

    async def _async_put(
        self, path: str, value: Any, precheck: Callable[[], None] | None = None
    ) -> dict[str, Any]:
        """Send a Signal K PUT over REST; return the server's reply.

        Used for the mode and course commands. Returns the reply body of an
        accepted request (200, or 202 PENDING with an href to poll) and raises
        HomeAssistantError with a readable reason for everything else.

        ``precheck`` is run right before the request is written, each time:
        a login may have been waited for since the caller last looked at the
        pilot. What it raises ends the command with nothing sent.

        A request that is given up on is WITHDRAWN: its connection is reset
        before anything closes it (see _async_put_attempt), so that what
        Home Assistant's side has not delivered yet is never delivered. (What
        has left it cannot be recalled: see MSG_WITHDRAWN.) That happens when
        Signal K has not answered within HTTP_TIMEOUT, when a disengage comes
        (any command but a Standby: see async_disengage), and when the caller
        is cancelled.

        aiohttp transparently re-sends a PUT once after a dropped connection
        (PUT counts as idempotent). That is harmless for "set mode" and "set
        course" and would double a keypress, which is why keypresses never
        come through here (see _async_ws_put). A withdrawn request is never
        re-sent: it is cancelled in the same breath as its connection is
        reset.
        """
        # Backstop: the plugin coerces null, "" and [] to a heading of 0.
        if value is None or (isinstance(value, float) and not math.isfinite(value)):
            raise ServiceValidationError(
                "Refusing to send an empty or non-finite value to the pilot"
            )
        call = _PutCall(standby=path == PATH_STATE and value == "standby")
        # From here on a disengage can withdraw this command, also while it
        # is still logging in.
        self._puts.add(call)
        try:
            if self._username and self._token is None and not self._login_route_missing:
                await self._async_login_for_command()
            url = f"{self._base}{API_ROOT}/" + path.replace(".", "/")
            status = 0
            body: Any = None
            for attempt in (1, 2):
                if call.withdrawn is not None:
                    # A disengage came while this command was logging in.
                    raise HomeAssistantError(MSG_ABORTED)
                if precheck is not None:
                    precheck()
                try:
                    status, body = await self._async_put_attempt(call, url, value)
                except (TimeoutError, asyncio.TimeoutError) as err:
                    raise HomeAssistantError(
                        "Signal K request failed: no answer within "
                        f"{HTTP_TIMEOUT:.0f} s (timed out); the command may or may "
                        "not have reached the pilot"
                    ) from err
                except (aiohttp.ClientError, OSError, RuntimeError) as err:
                    # RuntimeError: the session was detached by an unload.
                    raise HomeAssistantError(
                        f"Signal K request failed: {_describe(err)}"
                    ) from err
                if status in (401, 403) and attempt == 1 and self._username:
                    # Token expired or revoked (or security was switched on since
                    # we last asked): log in again and retry once.
                    self._token = None
                    await self._async_login_for_command()
                    if self._token is not None:
                        continue
                break
        finally:
            self._puts.discard(call)
        if not isinstance(body, dict):
            body = {}
        _LOGGER.debug("PUT %s = %s -> %s %s", path, value, status, body)
        code = body.get("statusCode", status)
        try:
            code = int(code)
        except (TypeError, ValueError):
            code = status
        if status in (401, 403) or code in (401, 403):
            raise HomeAssistantError(MSG_NO_WRITE)
        if status == 405 or code == 405:
            raise HomeAssistantError(MSG_NO_HANDLER)
        if status >= 400 or code >= 400:
            raise _command_failed(path, code, body.get("message") or f"HTTP {status}")
        return body

    async def _async_put_attempt(
        self, call: _PutCall, url: str, value: Any
    ) -> tuple[int, Any]:
        """Send a REST command once; return (HTTP status, reply body).

        The request runs in a task of its own and aiohttp gets no timeout,
        because of what aiohttp does when it gives up on a request, for a
        timeout or a cancellation alike: it closes the connection in the
        ordinary way. On a stalled link the request is then still in the
        kernel's send queue, and the kernel delivers it when the link
        recovers: the pilot engages, or turns, long after the user was told
        that the command had failed, and after a Standby given in between.
        So the waiting is done here, and giving up means: reset the
        connection first (_withdraw), then cancel the task.
        """
        call.seen = False
        call.conn = None
        call.transport = None
        call.linger = False
        task = self.hass.loop.create_task(
            self._async_put_send(call, url, value), name=f"{DOMAIN} signalk put"
        )
        # Whatever becomes of the task, its exception counts as retrieved.
        task.add_done_callback(lambda done: done.cancelled() or done.exception())
        call.task = task
        try:
            finished, _ = await asyncio.wait({task}, timeout=HTTP_TIMEOUT)
            if not finished:
                self._withdraw(call, "timeout")
                # Cancelled: it ends on its next turn. (Bounded all the same.)
                await asyncio.wait({task}, timeout=1.0)
        except asyncio.CancelledError:
            # The caller was cancelled (a restarted script, Home Assistant
            # stopping): the request must not outlive it on a stalled link.
            self._withdraw(call, "cancelled")
            raise
        finally:
            call.task = None
        if call.withdrawn is not None:
            raise HomeAssistantError(self._withdrawn_message(call))
        return task.result()

    async def _async_put_send(
        self, call: _PutCall, url: str, value: Any
    ) -> tuple[int, Any]:
        """The request itself. Runs as the task that _async_put_attempt owns."""
        global _send_hook_works  # noqa: PLW0603
        _PUT_IN_FLIGHT.set(call)
        async with self._session.put(
            url,
            json={"value": value},
            headers=self._auth_headers(),
            # No timeout of aiohttp's: see _async_put_attempt.
            timeout=aiohttp.ClientTimeout(total=None),
        ) as resp:
            # An answer, so the request went out: by now aiohttp must have
            # said on which connection, and its socket must be set to reset.
            self.put_protected = call.conn is not None and call.linger
            if call.conn is None:
                if not call.seen:
                    # Written without send(): no request can be said to be
                    # unsent for not having come through it.
                    _send_hook_works = False
                _warn_unprotected(
                    "the connection is unknown"
                    if call.seen
                    else "aiohttp did not hand the request its connection"
                )
            elif not call.linger:
                _warn_unprotected(MSG_NO_SOCKET_OPTION)
            # Delivered, so there is nothing left to withdraw: the connection
            # gets its ordinary close back before it returns to the pool.
            pooled = (
                call.transport is None
                or not call.linger
                or _reset_on_close(call.transport, on=False)
            )
            if not pooled:
                _keep_out_of_pool(call.conn, call.transport)
            call.transport = None
            status = resp.status
            body: Any = None
            with contextlib.suppress(ValueError, aiohttp.ClientError):
                body = await resp.json(content_type=None)
            if not pooled:
                resp.close()  # (should aiohttp still hold it)
        return status, body

    @callback
    def _withdraw(self, call: _PutCall, reason: str) -> None:
        """Give up on a REST command, taking back what has not left this side.

        Its connection is reset first: the kernel then discards whatever part
        of the request it has not delivered. Only after that is the task
        cancelled, which makes aiohttp close the connection (by then a no-op)
        and keeps it from sending the request again on a new one. What had
        already left Home Assistant's side cannot be recalled.

        A request that was still waiting for a connection has not been
        written anywhere: cancelling it is all there is to do, and it is
        reported as not sent. That is known only while aiohttp is seen to
        hand every request its connection (_send_hook_works).

        In every other case without a reset (aiohttp never said which
        connection, or its socket cannot be set to reset) the task is
        cancelled all the same, nothing is promised about late delivery, and
        the log says once that the protection is missing.
        """
        if call.withdrawn is not None:
            return
        call.withdrawn = reason
        if call.conn is not None:
            call.reset = _reset_connection(call.conn) or _reset_closing(call)
        if call.reset:
            pass
        elif not call.seen and self._request_hook and _send_hook_works:
            call.unsent = True
        elif call.conn is None:
            self.put_protected = False
            _warn_unprotected(
                "the connection is unknown"
                if call.seen
                else "aiohttp did not hand the request its connection"
            )
        elif not call.linger or _held_by_aiohttp(call.conn):
            self.put_protected = False
            _warn_unprotected(MSG_NO_SOCKET_OPTION)
        # (else: aiohttp has let go of the connection, which is back in the
        # pool. It is left alone, and nothing is claimed.)
        task = call.task
        if task is not None and not task.done():
            task.cancel()

    @staticmethod
    def _withdrawn_message(call: _PutCall) -> str:
        """What the user is told about a REST command that was given up on."""
        if call.withdrawn == "disengage":
            if call.reset:
                return f"stopped by a disengage command: {MSG_WITHDRAWN}"
            if call.unsent:
                return MSG_ABORTED
            return f"stopped by a disengage command: {MSG_NOT_WITHDRAWN}"
        if call.unsent:
            waited = f"no connection within {HTTP_TIMEOUT:.0f} s (timed out)"
            if call.standby:
                return (
                    f"Standby could NOT be sent: Signal K gave {waited}, "
                    "check the p70"
                )
            return f"Signal K request failed: {waited}; nothing was sent"
        waited = f"no answer within {HTTP_TIMEOUT:.0f} s (timed out)"
        if not call.reset:
            return (
                f"Signal K request failed: {waited}; the command may or may not "
                "have reached the pilot"
            )
        if call.standby:
            return (
                f"Standby was sent but is NOT confirmed: Signal K gave {waited}; "
                f"{MSG_WITHDRAWN}, check the p70"
            )
        return f"Signal K request failed: {waited}; {MSG_WITHDRAWN}"

    def _start_verdict(
        self, reply: dict[str, Any]
    ) -> asyncio.Future[tuple[bool, str | None]]:
        """Follow the plugin's own verdict on an accepted request.

        The returned future resolves to (ok, message) when the plugin's
        request completes. It never resolves if the request cannot be
        tracked; the caller always has its own deadline.
        """
        pending = (
            str(reply.get("state", "")).upper() == "PENDING"
            or reply.get("statusCode") == 202
        )
        href = reply.get("href")
        if pending and isinstance(href, str) and href:
            return self.hass.async_create_background_task(
                self._async_poll_request(href), name=f"{DOMAIN} signalk request poll"
            )
        future: asyncio.Future[tuple[bool, str | None]] = (
            self.hass.loop.create_future()
        )
        if not pending:
            future.set_result((True, None))
        return future

    async def _async_poll_request(self, href: str) -> tuple[bool, str | None]:
        """Poll a Signal K request href until the plugin completes it."""
        while True:
            await asyncio.sleep(REQUEST_POLL_INTERVAL)
            try:
                async with self._session.get(
                    f"{self._base}{href}",
                    headers=self._auth_headers(),
                    timeout=aiohttp.ClientTimeout(total=5),
                ) as resp:
                    body = await resp.json(content_type=None)
            except (
                aiohttp.ClientError,
                TimeoutError,
                asyncio.TimeoutError,
                ValueError,
                OSError,
                RuntimeError,
            ):
                continue
            if not isinstance(body, dict):
                continue
            if str(body.get("state", "")).upper() != "COMPLETED":
                continue
            try:
                code = int(body.get("statusCode", 200))
            except (TypeError, ValueError):
                code = 500
            message = body.get("message")
            if code < 400:
                return True, None
            return False, str(message) if message else f"HTTP {code}"

    @callback
    def _handle_put_reply(self, message: dict[str, Any]) -> None:
        """A reply to one of our put requests on the stream socket."""
        waiter = self._put_waiters.get(str(message.get("requestId")))
        if waiter is None or waiter.done():
            return
        if str(message.get("state", "")).upper() == "PENDING":
            return  # interim; the COMPLETED reply follows
        waiter.set_result(message)

    @callback
    def _fail_put_waiters(self) -> None:
        waiters, self._put_waiters = self._put_waiters, {}
        for waiter in waiters.values():
            if not waiter.done():
                waiter.set_exception(HomeAssistantError(MSG_STREAM_CLOSED))

    @callback
    def _abort_stream(self, ws: aiohttp.ClientWebSocketResponse, reason: str) -> None:
        """Reset the stream socket now, dropping whatever is still queued on it.

        A keypress that went unanswered may still be sitting in the send path
        (a stalled Wi-Fi link). Left alone it is delivered when the link
        recovers, and the pilot turns long after the user was told the
        sequence had stopped; every further press would queue up behind it. A
        normal close delivers queued data as well, so the socket is closed
        with SO_LINGER 0: the kernel answers with a reset and discards what
        it has not sent. Only a frame that had already reached the server can
        still be carried out, which is what "may or may not have been sent"
        is left to mean.
        """
        if self._ws is not ws:
            return  # that connection is already gone
        self._abort_reason = reason
        self._ws = None
        with contextlib.suppress(Exception):
            sock = ws.get_extra_info("socket")
            if sock is not None:
                # struct linger {on, 0 s}
                sock.setsockopt(
                    socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
                )
        aborted = False
        with contextlib.suppress(Exception):
            # aiohttp has no public way from a client WebSocket to its
            # transport; should this stop working, the close below still ends
            # the connection (with the linger option set above, if that held).
            ws._response.connection.transport.abort()  # noqa: SLF001
            aborted = True
        if not aborted:
            self.entry.async_create_background_task(
                self.hass,
                self._async_close_ws(ws),
                name=f"{DOMAIN} signalk close {self.host}",
            )
        self._fail_put_waiters()
        self._set_connected(False)

    @callback
    def _recall_keypresses(self) -> None:
        """A disengage has come: do not leave a keypress on a stalled stream.

        A nudge or tack key that is written to the stream and not yet
        acknowledged is normally given KEYPRESS_TIMEOUT. On a stream that has
        stalled it would sit there for the rest of that time, and be carried
        out when the stream recovers: after the Standby, and on a new Auto
        session if the pilot is engaged again meanwhile (measured: a +10 and
        a tack, both on the pilot's new course). So from the disengage on,
        such a key gets KEYPRESS_RECALL more; if it is still unacknowledged
        then, the stream is reset as after a keypress timeout (_abort_stream)
        and what is still queued on this side is discarded.

        On a healthy link the acknowledgement arrives within milliseconds
        and nothing happens. Not at once, because resetting a healthy stream
        would blind the mirror for a reconnect while the Standby is waiting
        for the pilot's answer. The Standby itself never waits for this.
        """
        ws = self._ws
        pending = frozenset(
            request_id
            for request_id, waiter in self._put_waiters.items()
            if not waiter.done()
        )
        if ws is None or not pending:
            return
        handle: asyncio.TimerHandle | None = None

        def recall() -> None:
            self._recall_timers.discard(handle)
            if pending & self._put_waiters.keys():
                self._abort_stream(
                    ws,
                    "a keypress sent before a disengage was not acknowledged "
                    f"within {KEYPRESS_RECALL:.1f} s of it",
                )

        handle = self.hass.loop.call_later(KEYPRESS_RECALL, recall)
        self._recall_timers.add(handle)

    @staticmethod
    async def _async_close_ws(ws: aiohttp.ClientWebSocketResponse) -> None:
        with contextlib.suppress(Exception):
            await ws.close()

    async def _async_ws_put(self, path: str, value: Any) -> None:
        """Send one keypress command as a Signal K ``put`` on the stream socket.

        Keypresses travel over the WebSocket, never over REST: aiohttp
        re-sends a PUT once after ClientOSError/ServerDisconnectedError, and
        for a keypress that doubles the course change. A frame on an open
        socket is sent exactly once. So there is no REST fallback: if the
        stream is down, nothing is sent and the caller is told.

        Returns when the plugin answers 200, which means "the plugin
        transmitted the key on the bus", not "the pilot acted on it".
        """
        ws = self._ws
        if not self.connected or ws is None or ws.closed:
            raise HomeAssistantError(
                f"Not connected to Signal K at {self.host}:{self.port} — "
                "nothing was sent"
            )
        request_id = str(uuid.uuid4())
        waiter: asyncio.Future[dict[str, Any]] = self.hass.loop.create_future()
        self._put_waiters[request_id] = waiter
        try:
            try:
                await ws.send_json(
                    {
                        "context": "vessels.self",
                        "requestId": request_id,
                        "put": {"path": path, "value": value},
                    }
                )
            except (aiohttp.ClientError, OSError, RuntimeError) as err:
                raise HomeAssistantError(
                    f"Signal K request failed: {_describe(err)}"
                ) from err
            try:
                async with asyncio.timeout(KEYPRESS_TIMEOUT):
                    reply = await waiter
            except TimeoutError as err:
                # Nothing more may leave on this socket: see _abort_stream.
                self._abort_stream(
                    ws,
                    f"a keypress was not acknowledged within {KEYPRESS_TIMEOUT:.0f} s",
                )
                raise HomeAssistantError(
                    f"Signal K did not acknowledge the keypress within "
                    f"{KEYPRESS_TIMEOUT:.0f} s (timed out); it may or may not "
                    "have been sent"
                ) from err
        finally:
            self._put_waiters.pop(request_id, None)
        _LOGGER.debug("put %s = %s -> %s", path, value, reply)
        try:
            code = int(reply.get("statusCode", 500))
        except (TypeError, ValueError):
            code = 500
        if code in (401, 403):
            raise HomeAssistantError(MSG_NO_WRITE)
        if code == 405:
            raise HomeAssistantError(MSG_NO_HANDLER)
        if code >= 400:
            raise _command_failed(path, code, reply.get("message") or f"HTTP {code}")

    # ------------------------------------------------------------------ commands

    async def _async_set_mode(
        self, mode: str, precheck: Callable[[], None] | None = None
    ) -> None:
        """PUT the pilot mode, then wait for the pilot itself to confirm it.

        ``precheck``: see _async_put. (Never given for Standby.)

        The mirror is the arbiter: the command has worked the moment the
        pilot's own broadcast shows the requested mode. The plugin's verdict
        (it polls its own model once a second, for up to 7 s) decides only
        when the mirror cannot.

        Engaging: the plugin's failure while the mirror does not match is the
        answer, and so is either verdict while no pilot data is live. (Its
        success then means that Signal K's model went from Standby to Auto
        after the command, which only a report from the pilot can do.)

        Standby is held to a stricter rule, because "the pilot has let go" is
        what the crew acts on: it is confirmed only by a Standby report that
        the pilot made after the command was issued. What the mirror showed
        before does not count, and neither does the plugin's success: the
        plugin compares with Signal K's cache, which never expires, so with a
        silent pilot and an old "standby" in the cache it confirms a command
        that nothing received. While the mirror is blind (stream down, or no
        live pilot data) the pilot's report is looked for in the REST API
        instead. The command is sent in every case; when no such report
        comes, the error says that Standby was sent and is not confirmed.
        """
        strict = mode == "standby"
        started = time.monotonic()
        verdict: asyncio.Future[tuple[bool, str | None]] | None = None
        watch: asyncio.Task[None] | None = None
        # Last thing the pilot was seen to report over REST since the command.
        reported: list[str] = []
        if strict and self.pilot_state is None:
            # Blind already: note what Signal K holds of the pilot while the
            # command goes out. (Never before it: Standby does not wait.)
            watch = self._start_report_watch(mode, reported)
        try:
            reply = await self._async_put(PATH_STATE, mode, precheck)
            deadline = time.monotonic() + MODE_CONFIRM_TIMEOUT
            verdict = self._start_verdict(reply)
            plugin_ok_at: float | None = None
            while True:
                now = time.monotonic()
                state = self.pilot_state
                if state == mode and (
                    not strict or self._paths[PATH_STATE].news > started
                ):
                    return
                if strict:
                    if watch is None and state is None:
                        watch = self._start_report_watch(mode, reported)
                    if watch is not None and watch.done():
                        if not watch.cancelled() and watch.exception() is None:
                            return
                        watch = None  # died of something unexpected: again
                if verdict.done():
                    ok, message = verdict.result()
                    if not ok:
                        raise HomeAssistantError(
                            f"Autopilot command failed: {message}"
                        )
                    if state is None and not strict:
                        return  # mirror blind: the plugin's word is all there is
                    # The plugin saw the change before the stream delivered
                    # it. Give the mirror a moment, so a nudge sent right
                    # after this call is not refused for "pilot in standby".
                    # (Standby: the same moment for the pilot's own report.)
                    if plugin_ok_at is None:
                        plugin_ok_at = now
                    if now - plugin_ok_at >= MODE_MIRROR_GRACE:
                        if not strict:
                            return
                        raise HomeAssistantError(
                            self._standby_unconfirmed(
                                state or (reported[-1] if reported else None),
                                blind=state is None,
                            )
                        )
                if now >= deadline:
                    seen = state or (reported[-1] if reported else None)
                    raise HomeAssistantError(
                        f"Autopilot command failed: '{mode}' was not confirmed "
                        f"within {MODE_CONFIRM_TIMEOUT:.0f} s (pilot state reads "
                        f"'{seen or 'unknown'}')"
                    )
                await self._async_wait_mirror(min(0.25, deadline - now))
        finally:
            for task in (verdict, watch):
                if task is not None:
                    task.cancel()

    @staticmethod
    def _standby_unconfirmed(state: str | None, *, blind: bool) -> str:
        """Why a Standby that was sent cannot be reported as done."""
        if state is not None and state != "standby":
            why = f"the pilot still reports '{state}'"
        elif blind:
            why = "Signal K has no live data from the pilot"
        else:
            why = "the pilot has not reported since the command"
        return f"Standby was sent but is NOT confirmed: {why}, check the p70"

    def _start_report_watch(self, mode: str, reported: list[str]) -> asyncio.Task[None]:
        """Watch the REST API for the pilot reporting ``mode`` (see below)."""
        task = self.hass.async_create_background_task(
            self._async_watch_pilot_report(mode, reported),
            name=f"{DOMAIN} signalk pilot report watch",
        )
        # Wake the command that is waiting on the mirror.
        task.add_done_callback(lambda _task: self._notify_mirror())
        return task

    async def _async_watch_pilot_report(self, mode: str, reported: list[str]) -> None:
        """Return once Signal K's REST API shows a new report of ``mode``.

        For a Standby sent while the mirror is blind. The first reading is
        only the baseline: Signal K serves the last value for ever, so the
        pilot has answered only when its entry carries a newer timestamp than
        that. Newer reports of another mode are appended to ``reported``.
        """
        have_baseline = False
        baseline: float | None = None
        while True:
            report = await self._async_read_pilot_report()
            if report is not None:
                value, stamp = report
                if not have_baseline:
                    have_baseline = True
                    baseline = stamp
                elif stamp is not None and (baseline is None or stamp > baseline):
                    if value == mode:
                        return
                    if isinstance(value, str) and value:
                        reported.append(value)
            await asyncio.sleep(REQUEST_POLL_INTERVAL)

    async def _async_read_pilot_report(self) -> tuple[Any, float | None] | None:
        """The pilot's last state report as Signal K's REST API serves it.

        Returns (state, timestamp), or None when it cannot be read or is not
        the pilot's own. With several sources for the path the leaf carries a
        ``values`` object keyed by $source, and its top level is whoever
        wrote last: usually the plugin's echo of the state, which is not the
        pilot speaking. The pilot's own entry is the one under the $source
        the mirror last took the state from, else the newest that came off
        the bus (those carry a ``pgn``).
        """
        url = f"{self._base}{API_ROOT}/" + PATH_STATE.replace(".", "/")
        try:
            async with self._session.get(
                url,
                headers=self._auth_headers(),
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp:
                if resp.status != 200:
                    return None
                leaf = await resp.json(content_type=None)
        except (
            aiohttp.ClientError,
            TimeoutError,
            asyncio.TimeoutError,
            ValueError,
            OSError,
            RuntimeError,
        ):
            return None
        if not isinstance(leaf, dict):
            return None
        own: Any = None
        values = leaf.get("values")
        if isinstance(values, dict) and values:
            own = values.get(self._pilot_bus_source)
            if not isinstance(own, dict):
                bus = [
                    (parse_timestamp(entry.get("timestamp")) or 0.0, entry)
                    for entry in values.values()
                    if isinstance(entry, dict) and entry.get("pgn") is not None
                ]
                own = max(bus, key=lambda item: item[0])[1] if bus else None
        elif leaf.get("pgn") is not None or (
            self._pilot_bus_source is not None
            and leaf.get("$source") == self._pilot_bus_source
        ):
            own = leaf
        if own is None:
            return None
        return own.get("value"), parse_timestamp(own.get("timestamp"))

    async def async_engage(self) -> None:
        """Engage the pilot in Auto (it locks the current heading itself).

        Only from a known Standby. Already in Auto: nothing to do. Steering in
        Wind or Track: refused, because "turn on" must never kick the pilot
        out of the mode the crew chose. Refused while a disengage is still
        running: until the pilot has answered that one, "already in Auto"
        would be reported as success with nothing sent. All of that is
        looked at again right before the request is written, because the
        server may have been asked about the write permission, or logged in
        to, since the first look.
        """
        abort_mark = self._abort_counter
        self._refuse_during_standby()

        def wanted() -> bool:
            """Whether Auto is to be sent: only to a pilot live in Standby."""
            state = self.pilot_state
            if state is None:
                raise HomeAssistantError(MSG_STATE_UNKNOWN)
            if state == "auto":
                return False
            if state in ENGAGED_STATES:
                raise ServiceValidationError(
                    f"already steering in {state}; mode not changed"
                )
            if state not in PILOT_STATES:
                raise ServiceValidationError(
                    f"pilot reports an unrecognised mode '{state}'; mode not changed"
                )
            return True

        def check() -> None:
            # The last look, after everything that was waited for (the
            # server's word on the write permission, a login): a disengage
            # may have come meanwhile, and the crew may have put the pilot
            # in Wind or Track, or in Auto, at the p70.
            self._check_go(abort_mark)
            if not wanted():
                raise _NothingToSend

        async with self._command():
            if not wanted():
                return
            await self._async_require_write()
            try:
                check()
                await self._async_set_mode("auto", check)
            except _NothingToSend:
                return

    async def async_disengage(self, reason: str = "user", auto: bool = False) -> None:
        """Put the pilot in Standby. The helm must be attended.

        Always sent: whatever the mirror says, whether or not the stream is
        up, and without waiting for a running nudge sequence (which it stops,
        together with every course command that is waiting for its turn).
        An engage or a course change whose request is still on its way is
        withdrawn first (_withdraw): what Home Assistant's side has not
        delivered yet is then never delivered. A key that is on the stream
        and still unacknowledged KEYPRESS_RECALL later is withdrawn the same
        way (_recall_keypresses). What has already left this side cannot be
        recalled by either.

        Returns only when the pilot itself has reported Standby after the
        command. Otherwise it raises, and the error says whether the command
        went out: see _async_set_mode.

        Until it returns, every other command of this engine is refused
        (_refuse_during_standby). Another disengage never is.
        """
        self._abort_counter += 1
        self._disengaging += 1
        try:
            # Before Standby goes out: withdraw every other REST command that
            # is still on its way (engage, set course). Left alone on a
            # stalled link it would be delivered when the link recovers,
            # possibly after the Standby: the pilot would end up steering
            # although Standby was the last thing asked for. A Standby is
            # never withdrawn by another one.
            for call in [put for put in self._puts if not put.standby]:
                self._withdraw(call, "disengage")
            # A key that is on the stream gets a moment for its answer.
            self._recall_keypresses()
            # Wake a course change that is waiting for its confirmation, and
            # a command that is waiting to ask the plugin once more.
            self._notify_mirror()
            async with self._command():
                await self._async_set_mode("standby")
        finally:
            self._disengaging -= 1

    async def _async_keypress_gap(self) -> None:
        """Keep KEYPRESS_GAP between any two keypresses (call with the lock held).

        Between the presses of one sequence, and between two sequences that
        follow each other (two quick taps on a button): keys that arrive
        together can be read by the pilot as one, or as a key combination.
        """
        wait = self._last_keypress + KEYPRESS_GAP - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)

    async def async_adjust(self, delta: float) -> None:
        """Nudge the course — real Raymarine keypresses on the bus.

        signalk-autopilot only accepts exactly ±1 and ±10, so arbitrary deltas
        are decomposed into a sequence of keypresses, the way a human would
        press the p70 keys. Success means the plugin transmitted every key; the
        pilot gives no acknowledgement for a keypress.

        Before every press the pilot must still be live in Auto or Wind and no
        disengage may have been issued; otherwise the sequence stops and the
        error says how much of it was applied. A sequence that cannot start
        within SEQUENCE_WAIT, because another course command is running, is
        dropped: nothing is sent late. Nothing is sent while a disengage is
        running. A key that the plugin refuses for a state the pilot is not in
        is offered once more (_async_send_checked): once per call, not per key.

        The pilot steps in whole degrees: a fractional amount is rounded to
        the nearest one (halves away from zero), and an amount that rounds to
        nothing is refused rather than reported as done.
        """
        if not math.isfinite(delta):
            raise ServiceValidationError("The adjustment must be a finite number")
        requested = delta
        delta = round_half_away(delta)
        if delta == 0:
            if requested != 0:
                raise ServiceValidationError(
                    f"An adjustment of {requested:g}° is less than half a degree: "
                    "the pilot steps in whole degrees, so nothing was sent"
                )
            return
        sign = 1 if delta > 0 else -1
        presses = [sign * 10] * (abs(delta) // 10) + [sign] * (abs(delta) % 10)
        need = "nudges need Auto or Wind mode (engage first)"
        abort_mark = self._abort_counter
        self._refuse_during_standby()

        def check() -> None:
            self._check_go(abort_mark, "stopped by a disengage command")
            self._require_state(NUDGE_STATES, need)

        async with self._command():
            await self._async_require_write()
            self._require_state(NUDGE_STATES, need)
            async with self._sequence():
                applied = 0
                retry = True
                try:
                    for step in presses:

                        async def press(step: int = step) -> None:
                            self._last_keypress = time.monotonic()
                            await self._async_ws_put(PATH_ADJUST, step)

                        await self._async_keypress_gap()
                        _, retried = await self._async_send_checked(
                            press, check, NUDGE_STATES, abort_mark, retry
                        )
                        retry = retry and not retried
                        applied += 1
                except HomeAssistantError as err:
                    if not applied:
                        raise
                    done = sum(presses[:applied])
                    raise HomeAssistantError(
                        f"applied {applied} of {len(presses)} keypresses "
                        f"({done:+d} of {delta:+d} deg): {err}"
                    ) from err

    async def async_set_target(
        self, heading: float, max_delta: float | None = None
    ) -> None:
        """Set the locked heading to an absolute course, degrees magnetic.

        signalk-autopilot expects this PUT in DEGREES (it converts to radians
        itself), even though the same path READS back in radians.

        ``max_delta`` (degrees) refuses a larger change than that from the
        current locked heading, and any change while that heading is unknown;
        the Target heading number passes it, the set_heading service does not.

        Success is the pilot's own broadcast showing the new lock. The
        plugin's verdict cannot be used: it compares the readback with exact
        float equality against the unquantised value it sent, so on a real
        pilot it reports "Did not receive change confirmation" 7 s after the
        pilot turned.

        Nothing is sent if another course command is still running after
        SEQUENCE_WAIT, if a disengage was issued while this one waited, or
        while a disengage is running.
        """
        if not math.isfinite(heading):
            raise ServiceValidationError("The heading must be a finite number")
        # Round BEFORE wrapping, so 359.96 becomes 0.0 and never the
        # out-of-range 360.0.
        requested = round(round(heading, 1) % 360, 1)
        value = requested
        if value == 0.0 or value >= 360.0:
            # n2k-signalk drops a locked-heading readback of exactly raw 0
            # (it filters on truthiness), so a lock of 000.0 would never be
            # confirmed or shown. 0.1 deg reads back, and is below what the
            # pilot can steer to.
            value = 0.1
        need = "setting a course needs Auto mode"
        abort_mark = self._abort_counter
        self._refuse_during_standby()
        started = 0.0

        def check() -> None:
            # Checked with the lock held: a nudge sequence or another course
            # change may have finished while this one waited, and so may a
            # disengage. The mirror still reads Auto for a moment after a
            # Standby (for good if the Standby failed), so the state alone
            # would let a turn ordered BEFORE the Standby go out after it.
            self._check_go(abort_mark)
            self._require_state(("auto",), need)
            if max_delta is None:
                return
            current = self._target_raw
            if current is None:
                raise ServiceValidationError(
                    "The locked heading is unknown, so the "
                    f"{max_delta:.0f}° limit of the Target heading dial "
                    "cannot be checked: use the set_heading service"
                )
            # Measured as the dial shows it: from the whole degree on
            # display, not from the pilot's unrounded readback.
            change = _circular_diff(requested, float(round(current) % 360))
            if change > max_delta:
                raise ServiceValidationError(
                    f"Refusing a {change:.0f}° change from the Target "
                    f"heading dial (limit {max_delta:.0f}° per entry): use "
                    "the set_heading service for a larger course change"
                )

        async def send() -> dict[str, Any]:
            nonlocal started
            started = time.monotonic()
            # (check once more should the request have to log in first)
            return await self._async_put(PATH_TARGET, value, check)

        async with self._command():
            await self._async_require_write()
            self._require_state(("auto",), need)
            async with self._sequence():
                reply, _ = await self._async_send_checked(
                    send, check, ("auto",), abort_mark
                )
                deadline = time.monotonic() + TARGET_CONFIRM_TIMEOUT
                verdict = self._start_verdict(reply)
                try:
                    while True:
                        now = time.monotonic()
                        current = self._target_raw
                        if (
                            current is not None
                            # reported after the command, not the old lock
                            and self._paths[PATH_TARGET].updated > started
                            and _circular_diff(current, value) <= TARGET_TOLERANCE
                        ):
                            return
                        if self._abort_counter != abort_mark:
                            # The pilot is being put in Standby: no new lock
                            # will be reported, and the commands waiting for
                            # this one must get their turn to drop out.
                            raise HomeAssistantError(
                                "stopped by a disengage command: the new course "
                                "was sent to the pilot but not yet confirmed"
                            )
                        if verdict.done():
                            ok, message = verdict.result()
                            if ok:
                                return
                            if PLUGIN_NO_CONFIRMATION not in (message or ""):
                                raise HomeAssistantError(
                                    f"Autopilot command failed: {message}"
                                )
                            # Expected on a real pilot; keep watching the mirror.
                            verdict = self.hass.loop.create_future()
                        if now >= deadline:
                            reads = (
                                "unknown"
                                if current is None
                                else f"{round(current) % 360:03d}°"
                            )
                            raise HomeAssistantError(
                                "Autopilot command failed: the pilot did not "
                                "confirm the new course (locked heading reads "
                                f"{reads})"
                            )
                        await self._async_wait_mirror(min(0.25, deadline - now))
                finally:
                    verdict.cancel()

    async def async_tack(self, direction: str) -> None:
        """Auto-tack (Auto or Wind mode): the p70's two-key tack.

        ``direction`` selects which way the boat turns: "port" sends the -1
        and -10 keys together, "starboard" the +1 and +10 keys. The pilot then
        turns that way through its configured tack angle; nothing here checks
        that the turn goes through the wind. Success means the plugin
        transmitted the keys. Nothing is sent if another course command is
        still running after SEQUENCE_WAIT, if a disengage was issued while
        this one waited, or while a disengage is running.
        """
        if direction not in ("port", "starboard"):
            # The plugin answers 200 to any other value and sends nothing.
            raise ServiceValidationError(
                "The tack direction must be 'port' or 'starboard'"
            )
        await self._async_keypress_command(
            PATH_TACK, direction, NUDGE_STATES, "tack needs Auto or Wind mode"
        )

    async def async_advance_waypoint(self) -> None:
        """Send the Raymarine "advance waypoint" command (Track mode only).

        Only while the pilot itself is live in Track ("route"): the plugin
        would check that too, but against Signal K's stored state, which never
        expires, so with a silent pilot and an old "route" in the cache it
        sends the command blind. Otherwise as a tack: one command at a time,
        nothing after a disengage. Success means the plugin transmitted the
        command.
        """
        await self._async_keypress_command(
            PATH_ADVANCE, 1, ("route",), "advancing a waypoint needs Track mode"
        )

    async def _async_keypress_command(
        self, path: str, value: Any, allowed: tuple[str, ...], need: str
    ) -> None:
        """One keypress command that needs the pilot live in ``allowed``.

        Refused while a disengage is running. Takes the sequence lock (giving
        up after SEQUENCE_WAIT), keeps the keypress gap, and then looks once
        more before it sends: a command ordered before a Standby must not be
        carried out after it (see async_set_target), and the pilot must still
        be live in the mode.
        """
        abort_mark = self._abort_counter
        self._refuse_during_standby()

        def check() -> None:
            self._check_go(abort_mark)
            self._require_state(allowed, need)

        async def press() -> None:
            self._last_keypress = time.monotonic()
            await self._async_ws_put(path, value)

        async with self._command():
            await self._async_require_write()
            self._require_state(allowed, need)
            async with self._sequence():
                await self._async_keypress_gap()
                await self._async_send_checked(press, check, allowed, abort_mark)

    # ------------------------------------------------------------------ diagnostics

    def state_snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        ages: dict[str, float | None] = {}
        for name, path in (
            ("pilot_state", PATH_STATE),
            ("target", PATH_TARGET),
            ("boat_heading", PATH_HEADING),
            ("sog", PATH_SOG),
            ("rudder", PATH_RUDDER),
        ):
            mirror = self._paths[path]
            ages[name] = round(now - mirror.updated, 1) if mirror.updated else None
        # One instant for the whole download, like an entity's reading: or
        # it could say "pilot_live: true" above "pilot_state: null".
        with self.one_instant(now):
            return {
                "backend": self.backend,
                "connected": self.connected,
                "pilot_live": self.pilot_live,
                "pilot_state": self.pilot_state,
                "engaged": self.engaged,
                "target": self.target,
                "boat_heading": self.heading,
                "sog_kn": self.sog,
                "rudder": self.rudder,
                "authenticated": self._token is not None,
                "auth_error": self.auth_error,
                "write_access": self.write_access,
                # Whether a command that gets no answer can be withdrawn from its
                # connection (None: no command has been answered yet).
                "late_delivery_protection": self.put_protected,
                "server_clock_known": self._hello_ts is not None,
                # Seconds since the last LIVE update of each path (None: none yet
                # on this connection).
                "age_s": ages,
            }
