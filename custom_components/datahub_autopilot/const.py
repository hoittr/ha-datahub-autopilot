"""Constants for the DataHub Autopilot Remote integration."""

from __future__ import annotations

from typing import Any

DOMAIN = "datahub_autopilot"

# --- Backends ---
CONF_BACKEND = "backend"
BACKEND_SIGNALK = "signalk"
BACKEND_DATAHUB = "datahub"

# --- Config entry data ---
DEFAULT_NAME = "Autopilot remote"
DEFAULT_HOST = "10.10.10.1"

# --- Signal K backend ---
CONF_PORT = "port"
CONF_USERNAME = "username"
CONF_PASSWORD = "password"
CONF_SSL = "ssl"
# Verify the server certificate when SSL is on. Signal K's built-in SSL uses a
# self-signed certificate, so this must be switchable off for it to work.
CONF_VERIFY_SSL = "verify_ssl"
DEFAULT_SK_HOST = "venus.local"
DEFAULT_SK_PORT = 3000
# Pilot states reported by signalk-autopilot (from Raymarine PGN 65379)
PILOT_STATES = ["standby", "auto", "wind", "route"]
# Mirrored pilot data older than this (seconds, by the server's own timestamps)
# is not shown: Signal K replays its cache on subscribe and never expires it,
# so without this a pilot that was switched off yesterday still reads "Auto".
STALE_AFTER = 10.0
# Largest change (degrees, shortest way round) the Target heading number entity
# may command in one entry. The dashboard box commits a partly typed value when
# it loses focus ("23" on the way to "235"); the set_heading service is the
# deliberate, uncapped way to make a big course change.
MAX_DIAL_STEP = 30

# --- Options (all tunable after setup via Configure) ---
CONF_UDP_PORT = "udp_port"
CONF_TCP_PORT = "tcp_port"
CONF_RAMP_RATE = "ramp_rate"
CONF_WAYPOINT_DISTANCE = "waypoint_distance"
CONF_MAX_RUNTIME = "max_runtime"
CONF_GPS_STALE_TIMEOUT = "gps_stale_timeout"
CONF_MAGNETIC_VARIATION = "magnetic_variation"
CONF_COG_FALLBACK = "cog_fallback"
CONF_COG_MIN_SOG = "cog_min_sog"

DEFAULT_UDP_PORT = 11101
DEFAULT_TCP_PORT = 11102
# Max deg/sec change of the STREAMED heading — keeps commanded course changes
# smooth (a 90° turn executes as a ~30 s swing instead of a step).
DEFAULT_RAMP_RATE = 3.0
MAX_RAMP_RATE = 3.0
MIN_RAMP_RATE = 0.5
# Distance (nm) the synthetic waypoint is projected ahead of the live GPS fix.
DEFAULT_WAYPOINT_DISTANCE = 3.0
# Safety watchdog: auto-disengage after this many minutes of continuous streaming.
# 0 disables the watchdog (not recommended).
DEFAULT_MAX_RUNTIME = 60
# Auto-disengage if no valid GPS fix has arrived from the DataHub for this many seconds.
DEFAULT_GPS_STALE_TIMEOUT = 10
# Local magnetic variation in degrees, East positive (used only for the cosmetic
# magnetic bearing in the BOD sentence). -12.0 == 12 degrees West.
DEFAULT_MAGNETIC_VARIATION = -12.0
# If no fresh true heading (HDT) is available when engaging, fall back to COG from
# the GPS — but only above this SOG (knots), because COG is noise when stationary.
DEFAULT_COG_FALLBACK = True
DEFAULT_COG_MIN_SOG = 1.0

DEFAULT_OPTIONS: dict[str, Any] = {
    CONF_UDP_PORT: DEFAULT_UDP_PORT,
    CONF_TCP_PORT: DEFAULT_TCP_PORT,
    CONF_RAMP_RATE: DEFAULT_RAMP_RATE,
    CONF_WAYPOINT_DISTANCE: DEFAULT_WAYPOINT_DISTANCE,
    CONF_MAX_RUNTIME: DEFAULT_MAX_RUNTIME,
    CONF_GPS_STALE_TIMEOUT: DEFAULT_GPS_STALE_TIMEOUT,
    CONF_MAGNETIC_VARIATION: DEFAULT_MAGNETIC_VARIATION,
    CONF_COG_FALLBACK: DEFAULT_COG_FALLBACK,
    CONF_COG_MIN_SOG: DEFAULT_COG_MIN_SOG,
}

# --- Services ---
SERVICE_ENGAGE = "engage"
SERVICE_DISENGAGE = "disengage"
SERVICE_SET_HEADING = "set_heading"
SERVICE_ADJUST_HEADING = "adjust_heading"
SERVICE_TACK = "tack"
SERVICE_ADVANCE_WAYPOINT = "advance_waypoint"

ATTR_HEADING = "heading"
ATTR_DEGREES = "degrees"
ATTR_DIRECTION = "direction"
ATTR_CONFIG_ENTRY_ID = "config_entry_id"

# --- Events ---
EVENT_ENGAGED = f"{DOMAIN}_engaged"
EVENT_DISENGAGED = f"{DOMAIN}_disengaged"

# --- Dispatcher ---
# A push to the entities is two signals, one after the other: on the first
# every entity takes its reading of the engine, on the second every entity
# writes its state. An engine also sends the first one alone, before it
# fires an event. See AutopilotEntity for why.
SIGNAL_REFRESH = f"{DOMAIN}_refresh_{{}}"
SIGNAL_UPDATE = f"{DOMAIN}_update_{{}}"
