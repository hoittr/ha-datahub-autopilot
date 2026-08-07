"""Unit tests for the pure NMEA helpers.

Includes a golden differential test against the sentence-generation code copied
verbatim from the proven on-boat ``streamer.py``, so any drift from the
verified wire format fails loudly.

Run from the repo root:  python3 -m pytest tests/ -v
"""

from __future__ import annotations

import math
import sys
from functools import reduce
from operator import xor
from pathlib import Path

import pytest

# Import nmea.py directly (not via the package) so these tests run with plain
# pytest — the package __init__.py imports Home Assistant.
sys.path.insert(
    0,
    str(
        Path(__file__).resolve().parent.parent
        / "custom_components"
        / "datahub_autopilot"
    ),
)

from nmea import (  # noqa: E402
    build_route_sentences,
    format_coord,
    nmea_sentence,
    parse_line,
    project_waypoint,
    ramp_toward,
    shortest_delta,
)

# --- Reference implementation, copied verbatim from the proven streamer.py ---


def ref_sen(b):
    return f"${b}*{reduce(xor, map(ord, b), 0):02X}"


def ref_nl(x, lon=False):
    h = ("E" if x >= 0 else "W") if lon else ("N" if x >= 0 else "S")
    x = abs(x)
    d = int(x)
    return f"{d:0{3 if lon else 2}d}{(x - d) * 60:06.3f}", h


def ref_route(lat, lon, cmd, sog):
    """Sentence set exactly as built by the proven streamer.py (3 nm, +12 mag)."""
    wlat = lat + 3 * math.cos(math.radians(cmd)) / 60
    wlon = lon + 3 * math.sin(math.radians(cmd)) / (60 * math.cos(math.radians(lat)))
    wla, wlaH = ref_nl(wlat)
    wlo, wloH = ref_nl(wlon, True)
    return [
        ref_sen("ECXTE,A,A,0.000,R,N,A"),
        ref_sen(
            f"ECRMB,A,0.000,R,ORIG,AITGT,{wla},{wlaH},{wlo},{wloH},3.0,{cmd:.1f},{sog},V,A"
        ),
        ref_sen(
            f"ECAPB,A,A,0.000,R,N,V,V,{cmd:.1f},T,AITGT,{cmd:.1f},T,{cmd:.1f},T"
        ),
        ref_sen(f"ECBOD,{cmd:.1f},T,{(cmd + 12) % 360:.1f},M,AITGT,ORIG"),
    ]


# --- Golden differential tests -------------------------------------------------


def test_route_matches_proven_streamer_exactly():
    """Byte-for-byte identical to the on-boat-verified generator."""
    cases = [
        (40.95717, -73.08803, 160.0, "0.1"),   # the boat's actual anchorage
        (40.95717, -73.08803, 0.0, "5.3"),
        (40.95717, -73.08803, 359.9, "12.0"),
        (-33.85, 151.21, 45.5, "6.1"),          # southern/eastern hemispheres
        (0.0001, -0.0001, 270.0, "0.0"),        # near the equator/prime meridian
        (59.9, -140.0, 88.8, "8.8"),            # high latitude
    ]
    for lat, lon, cmd, sog in cases:
        # magnetic_variation of -12°E == the original's hardcoded (cmd + 12) % 360
        ours = build_route_sentences(lat, lon, cmd, sog, 3.0, -12.0)
        assert ours == ref_route(lat, lon, cmd, sog), f"drift at {lat},{lon},{cmd}"


def test_checksum_framing():
    assert nmea_sentence("ECXTE,A,A,0.000,R,N,A") == ref_sen("ECXTE,A,A,0.000,R,N,A")
    # Independently computed: XOR of the body chars.
    body = "ECBOD,160.0,T,172.0,M,AITGT,ORIG"
    check = 0
    for ch in body:
        check ^= ord(ch)
    assert nmea_sentence(body) == f"${body}*{check:02X}"


def test_coord_formatting():
    for value, lon in [(40.95717, False), (-73.08803, True), (0.0, False), (-0.5, True)]:
        assert format_coord(value, lon) == ref_nl(value, lon)


def test_coord_formatting_carries_at_whole_degree():
    # The original nl() emits an out-of-spec "60.000" minutes field when the
    # value rounds up to a whole degree; format_coord must carry instead.
    assert ref_nl(40.9999999) == ("4060.000", "N")  # documents the original bug
    assert format_coord(40.9999999) == ("4100.000", "N")
    assert format_coord(-73.9999999, True) == ("07400.000", "W")
    # Just below the rounding window, both agree byte-for-byte.
    assert format_coord(40.99999, False) == ref_nl(40.99999, False)


# --- Ramp behavior ---------------------------------------------------------------


def test_ramp_matches_original_step():
    """Original: d=(tgt-cmd+540)%360-180; cmd=(cmd+clamp(d,±RAMP))%360."""
    for cmd, tgt in [(160.0, 235.0), (350.0, 10.0), (10.0, 350.0), (0.0, 180.0)]:
        d = (tgt - cmd + 540) % 360 - 180
        expected = (cmd + max(-3.0, min(3.0, d))) % 360
        assert ramp_toward(cmd, tgt, 3.0) == expected


def test_ramp_never_exceeds_rate_and_converges():
    cmd, tgt = 160.0, 235.0
    steps = 0
    while abs(shortest_delta(tgt, cmd)) > 0.001 and steps < 100:
        nxt = ramp_toward(cmd, tgt, 3.0)
        assert abs(shortest_delta(nxt, cmd)) <= 3.0 + 1e-9
        cmd = nxt
        steps += 1
    assert cmd == tgt
    assert steps == 25  # 75° at 3°/s

def test_ramp_takes_shortest_way_around_north():
    # 350 -> 10 must go through 353, not down through 347.
    assert ramp_toward(350.0, 10.0, 3.0) == 353.0
    # 10 -> 350 must go through 7.
    assert ramp_toward(10.0, 350.0, 3.0) == 7.0


def test_waypoint_projection():
    wlat, wlon = project_waypoint(40.95717, -73.08803, 160.0, 3.0)
    # 3 nm at 160°T from the fix: south and slightly east.
    assert wlat < 40.95717
    assert wlon > -73.08803
    # Distance back-check (small-angle, same math as generator).
    dlat_nm = (wlat - 40.95717) * 60
    dlon_nm = (wlon - (-73.08803)) * 60 * math.cos(math.radians(40.95717))
    assert math.hypot(dlat_nm, dlon_nm) == pytest.approx(3.0, abs=0.01)


# --- Inbound parsing -------------------------------------------------------------


def test_parse_rmc():
    line = "$GPRMC,012345.00,A,4057.430,N,07305.282,W,5.3,214.0,060826,,,A*00"
    update = parse_line(line)
    assert update is not None and update["type"] == "RMC"
    assert update["lat"] == pytest.approx(40.95717, abs=0.0001)
    assert update["lon"] == pytest.approx(-73.08803, abs=0.0001)
    assert update["sog"] == "5.3"
    assert update["cog"] == pytest.approx(214.0)


def test_parse_rmc_void_fix_rejected():
    assert parse_line("$GPRMC,012345.00,V,,,,,,,060826,,,N*00") is None


def test_parse_rmc_empty_sog_defaults():
    line = "$GPRMC,012345.00,A,4057.430,N,07305.282,W,,214.0,060826,,,A*00"
    update = parse_line(line)
    assert update is not None and update["sog"] == "0.0"


def test_parse_hdt_and_rsa():
    assert parse_line("$HEHDT,136.6,T*00") == {"type": "HDT", "heading": 136.6}
    assert parse_line("$ERRSA,-3.5,A,,*00") == {"type": "RSA", "rudder": -3.5}


def test_parse_garbage_is_ignored():
    for junk in ["", "$", "!AIVDM,1,1,,A,13aG?N0P00PD;88MD5MTDww@2D7k,0*46",
                 "$GPGGA,,,,,,0,,,,,,,,*00", "not nmea at all", "$GPRMC,bad"]:
        assert parse_line(junk) is None


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
