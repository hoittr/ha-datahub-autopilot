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
    checksum_ok,
    format_bearing,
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


def with_checksum(body: str) -> str:
    """A sentence as a talker sends it: ``$body*hh`` with the real checksum."""
    return ref_sen(body)


def test_parse_rmc():
    line = with_checksum(
        "GPRMC,012345.00,A,4057.430,N,07305.282,W,5.3,214.0,060826,,,A"
    )
    update = parse_line(line)
    assert update is not None and update["type"] == "RMC"
    assert update["lat"] == pytest.approx(40.95717, abs=0.0001)
    assert update["lon"] == pytest.approx(-73.08803, abs=0.0001)
    assert update["sog"] == "5.3"
    assert update["cog"] == pytest.approx(214.0)


def test_parse_rmc_void_fix_rejected():
    # Correct checksum: rejected because the fix is void, not for the checksum.
    assert parse_line(with_checksum("GPRMC,012345.00,V,,,,,,,060826,,,N")) is None


def test_parse_rmc_empty_sog_defaults():
    line = with_checksum(
        "GPRMC,012345.00,A,4057.430,N,07305.282,W,,214.0,060826,,,A"
    )
    update = parse_line(line)
    assert update is not None and update["sog"] == "0.0"


def test_parse_hdt_and_rsa():
    assert parse_line(with_checksum("HEHDT,136.6,T")) == {
        "type": "HDT",
        "heading": 136.6,
    }
    assert parse_line(with_checksum("ERRSA,-3.5,A,,")) == {
        "type": "RSA",
        "rudder": -3.5,
    }


def test_parse_garbage_is_ignored():
    for junk in ["", "$", "!AIVDM,1,1,,A,13aG?N0P00PD;88MD5MTDww@2D7k,0*46",
                 "$GPGGA,,,,,,0,,,,,,,,*00", "not nmea at all", "$GPRMC,bad"]:
        assert parse_line(junk) is None


def test_parse_accepts_a_line_without_checksum():
    # Some talkers omit the checksum: such a line is still parsed.
    assert parse_line("$HEHDT,136.6,T") == {"type": "HDT", "heading": 136.6}
    assert parse_line("$ERRSA,-3.5,A,,") == {"type": "RSA", "rudder": -3.5}


def test_parse_rejects_a_wrong_checksum():
    """A sentence with a checksum that does not match must not become boat state.

    Line noise, or two sentences merged by a lost newline, would otherwise be
    parsed into a position, a heading or a rudder angle.
    """
    good = with_checksum("HEHDT,136.6,T")
    assert parse_line(good) == {"type": "HDT", "heading": 136.6}
    # one digit of the heading flipped in transit, checksum unchanged
    assert parse_line(good.replace("136.6", "186.6")) is None
    # wrong, malformed and truncated checksums
    assert parse_line("$HEHDT,136.6,T*00") is None
    assert parse_line("$HEHDT,136.6,T*ZZ") is None
    assert parse_line("$HEHDT,136.6,T*2") is None
    assert parse_line("$HEHDT,136.6,T*") is None
    rmc = "GPRMC,012345.00,A,4057.430,N,07305.282,W,5.3,214.0,060826,,,A"
    assert parse_line(with_checksum(rmc)) is not None
    assert parse_line(f"${rmc}*00") is None
    assert parse_line("$ERRSA,-3.5,A,,*00") is None


def test_checksum_ok():
    assert checksum_ok(with_checksum("HEHDT,136.6,T"))
    assert checksum_ok("$HEHDT,136.6,T")                 # no checksum at all
    assert checksum_ok(with_checksum("HEHDT,136.6,T").lower().replace("$hehdt", "$HEHDT")
                       .replace(",t*", ",T*"))           # hex digits in lower case
    assert not checksum_ok("$HEHDT,136.6,T*00")
    assert not checksum_ok("$HEHDT,136.6,T*")
    assert not checksum_ok("$HEHDT,136.6,T*1")
    assert not checksum_ok("$HEHDT,136.6,T*123")
    assert not checksum_ok("$HEHDT,136.6,T*GG")
    # every sentence we generate ourselves passes
    for sentence in build_route_sentences(40.95717, -73.08803, 280.0, "5.3", 3.0, 12.0):
        assert checksum_ok(sentence)


# --- Bearings never read 360 -------------------------------------------------------


def test_format_bearing_wraps_after_rounding():
    assert format_bearing(0) == "0.0"
    assert format_bearing(359.94) == "359.9"
    assert format_bearing(359.95) in ("359.9", "0.0")    # binary float tie
    assert format_bearing(359.96) == "0.0"
    assert format_bearing(359.99999999999994) == "0.0"
    assert format_bearing(360.0) == "0.0"
    assert format_bearing(-0.04) == "0.0"
    assert format_bearing(-12.0) == "348.0"
    assert format_bearing(372.04) == "12.0"
    for tenth in range(0, 7200):
        text = format_bearing(tenth / 20.0 - 0.02)
        assert 0.0 <= float(text) < 360.0, text


def bearings_of(sentences: list[str]) -> list[float]:
    """Every bearing field of the route sentences (RMB, APB x2 each, BOD x2)."""
    out: list[float] = []
    for sentence in sentences:
        fields = sentence.split("*")[0].split(",")
        kind = fields[0][3:]
        if kind == "RMB":
            out.append(float(fields[11]))
        elif kind == "APB":
            out += [float(fields[8]), float(fields[11]), float(fields[13])]
        elif kind == "BOD":
            out += [float(fields[1]), float(fields[3])]
    return out


@pytest.mark.parametrize(
    ("heading", "variation"),
    [(359.96, 0.0), (359.99999999999994, 0.0), (360.0, 0.0), (0.0, 0.0),
     (11.96, 12.0), (12.0, 12.0), (359.96, 12.0), (5.0, -5.04), (0.0, -0.04)],
)
def test_route_never_carries_bearing_360(heading: float, variation: float):
    """No sentence ever carries the out-of-range bearing 360.0."""
    sentences = build_route_sentences(40.95717, -73.08803, heading, "5.3", 3.0, variation)
    bearings = bearings_of(sentences)
    assert len(bearings) == 6
    for bearing in bearings:
        assert 0.0 <= bearing < 360.0, sentences
    for sentence in sentences:
        assert ",360.0," not in sentence, sentence
        assert checksum_ok(sentence)


def test_ramp_lands_exactly_on_target():
    """The last ramp step lands ON the target: no float residue, never 360."""
    assert ramp_toward(358.0, 0.0, 3.0) == 0.0
    assert ramp_toward(2.0, 0.0, 3.0) == 0.0
    assert ramp_toward(359.99999999999994, 0.0, 3.0) == 0.0
    assert ramp_toward(1.0, 360.0, 3.0) == 0.0
    assert ramp_toward(100.0, 102.5, 3.0) == 102.5
    assert ramp_toward(0.3, 359.7, 3.0) == 359.7
    # a full ramp across north ends on exactly 0.0 and never leaves [0, 360)
    current = 340.0
    for _ in range(40):
        current = ramp_toward(current, 0.0, 3.0)
        assert 0.0 <= current < 360.0
    assert current == 0.0
    # ... and from the other side, with a step that does not divide the distance
    current = 17.3
    for _ in range(40):
        current = ramp_toward(current, 0.0, 2.7)
        assert 0.0 <= current < 360.0
    assert current == 0.0


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
