"""Pure NMEA0183 helpers for the DataHub Track-mode autopilot method.

These functions are a faithful port of the proven ``streamer.py`` that was
verified end-to-end on the boat (Mac -> DataHub -> N2K -> EV pilot -> rudder).
They are deliberately kept free of Home Assistant imports so they can be unit
tested standalone and diffed against the original script.
"""

from __future__ import annotations

import math
from functools import reduce
from operator import xor
from typing import Any


def nmea_sentence(body: str) -> str:
    """Wrap a sentence body in $...*checksum framing."""
    return f"${body}*{reduce(xor, map(ord, body), 0):02X}"


def format_coord(value: float, lon: bool = False) -> tuple[str, str]:
    """Format a decimal-degrees coordinate as NMEA ddmm.mmm / dddmm.mmm plus hemisphere."""
    hemi = ("E" if value >= 0 else "W") if lon else ("N" if value >= 0 else "S")
    value = abs(value)
    deg = int(value)
    minutes = f"{(value - deg) * 60:06.3f}"
    if minutes == "60.000":  # rounding carry just below a whole degree
        deg += 1
        minutes = "00.000"
    return f"{deg:0{3 if lon else 2}d}{minutes}", hemi


def shortest_delta(target: float, current: float) -> float:
    """Signed shortest angular distance from current to target, in (-180, 180]."""
    return (target - current + 540) % 360 - 180


def ramp_toward(current: float, target: float, max_step: float) -> float:
    """Move current toward target by at most max_step degrees (shortest way around)."""
    delta = shortest_delta(target, current)
    if abs(delta) <= max_step:
        # Land exactly on the target. Adding the remaining delta instead can
        # leave 360.0 (or 359.99999999999994) through float residue when the
        # ramp settles on 000, which then went on the wire as bearing 360.0.
        return float(target) % 360
    return (current + max(-max_step, min(max_step, delta))) % 360


def format_bearing(value: float) -> str:
    """Format a bearing with one decimal, always inside 000.0-359.9.

    Rounding happens BEFORE the wrap: 359.96 formats as 0.0, never the
    out-of-range 360.0.
    """
    return f"{round(value, 1) % 360:.1f}"


def project_waypoint(
    lat: float, lon: float, heading: float, distance_nm: float
) -> tuple[float, float]:
    """Project a waypoint distance_nm ahead of (lat, lon) on a true heading."""
    wlat = lat + distance_nm * math.cos(math.radians(heading)) / 60
    wlon = lon + distance_nm * math.sin(math.radians(heading)) / (
        60 * math.cos(math.radians(lat))
    )
    return wlat, wlon


def build_route_sentences(
    lat: float,
    lon: float,
    heading: float,
    sog: str,
    distance_nm: float,
    magnetic_variation: float,
) -> list[str]:
    """Build the XTE + RMB + APB + BOD set the DataHub converts to N2K nav PGNs.

    The sentence set mimics an OpenCPN active route: zero cross-track error and a
    waypoint distance_nm ahead of the live fix on the commanded heading, so a pilot
    in TRACK mode steers that heading. ``magnetic_variation`` is degrees East
    positive and only feeds the cosmetic magnetic bearing in BOD.
    """
    wlat, wlon = project_waypoint(lat, lon, heading, distance_nm)
    wla, wla_h = format_coord(wlat)
    wlo, wlo_h = format_coord(wlon, lon=True)
    # The waypoint is projected on the unrounded heading; only the bearing
    # FIELDS are rounded and wrapped (they must never read 360.0).
    true = format_bearing(heading)
    magnetic = format_bearing(heading - magnetic_variation)
    return [
        nmea_sentence("ECXTE,A,A,0.000,R,N,A"),
        nmea_sentence(
            f"ECRMB,A,0.000,R,ORIG,AITGT,{wla},{wla_h},{wlo},{wlo_h},"
            f"{distance_nm:.1f},{true},{sog},V,A"
        ),
        nmea_sentence(
            f"ECAPB,A,A,0.000,R,N,V,V,{true},T,AITGT,{true},T,{true},T"
        ),
        nmea_sentence(f"ECBOD,{true},T,{magnetic},M,AITGT,ORIG"),
    ]


def checksum_ok(line: str) -> bool:
    """True unless the line carries a checksum that does not match its body.

    A line WITHOUT a ``*hh`` suffix is accepted (as before): some talkers
    omit it. A line with a wrong or malformed one is line noise or a
    truncated/merged sentence and must not be parsed into boat state.
    """
    body, star, given = line.partition("*")
    if not star:
        return True
    given = given.strip()
    if len(given) != 2:
        return False
    try:
        expected = int(given, 16)
    except ValueError:
        return False
    return reduce(xor, map(ord, body[1:]), 0) == expected


def parse_line(line: str) -> dict[str, Any] | None:
    """Parse one inbound NMEA0183 line from the DataHub into a state-update dict.

    Recognizes RMC (position / SOG / COG), HDT (true heading), and RSA (rudder
    angle) from any talker. Returns None for anything else, for malformed
    input, and for a line whose checksum is present but wrong.
    """
    line = line.strip()
    if len(line) < 7 or not line.startswith("$"):
        return None
    if not checksum_ok(line):
        return None
    kind = line[3:6]
    fields = line.split(",")
    try:
        if kind == "RMC" and len(fields) > 7 and fields[2] == "A":
            lat = float(fields[3][:2]) + float(fields[3][2:]) / 60
            if fields[4] != "N":
                lat = -lat
            lon = float(fields[5][:3]) + float(fields[5][3:]) / 60
            if fields[6] == "W":
                lon = -lon
            cog = None
            if len(fields) > 8 and fields[8]:
                cog = float(fields[8])
            return {
                "type": "RMC",
                "lat": lat,
                "lon": lon,
                "sog": fields[7] or "0.0",
                "cog": cog,
            }
        if kind == "HDT" and len(fields) > 1 and fields[1]:
            return {"type": "HDT", "heading": float(fields[1])}
        if kind == "RSA" and len(fields) > 1 and fields[1]:
            return {"type": "RSA", "rudder": float(fields[1])}
    except (ValueError, IndexError):
        return None
    return None
