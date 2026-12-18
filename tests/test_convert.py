"""Unit tests for the Signal K conversion/delta helpers."""

from __future__ import annotations

import math
import sys
from pathlib import Path

import pytest

sys.path.insert(
    0,
    str(
        Path(__file__).resolve().parent.parent
        / "custom_components"
        / "datahub_autopilot"
    ),
)

from convert import (  # noqa: E402
    deg_to_rad,
    extract_deltas,
    extract_updates,
    ms_to_knots,
    parse_timestamp,
    rad_to_deg,
    rad_to_deg_signed,
    round_half_away,
)


def test_rad_deg_roundtrip():
    for deg in [0, 1, 90, 179.9, 180, 266, 359, 359.9]:
        assert rad_to_deg(deg_to_rad(deg)) == pytest.approx(deg % 360, abs=1e-9)


def test_rad_to_deg_normalizes():
    assert rad_to_deg(0) == 0
    assert rad_to_deg(2 * math.pi) == pytest.approx(0)
    assert rad_to_deg(-math.pi / 2) == pytest.approx(270)
    assert rad_to_deg(None) is None


def test_rad_to_deg_signed_keeps_sign():
    # Rudder: -3.5 degrees stays negative (port).
    assert rad_to_deg_signed(math.radians(-3.5)) == pytest.approx(-3.5)
    assert rad_to_deg_signed(None) is None


def test_ms_to_knots():
    assert ms_to_knots(1.0) == pytest.approx(1.9438, abs=1e-3)
    # 5.3 kn boat speed as seen all through the sea trials
    assert ms_to_knots(2.7267) == pytest.approx(5.3, abs=0.01)
    assert ms_to_knots(None) is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, 0), (0.0, 0), (-0.0, 0), (0.4, 0), (-0.4, 0), (0.49, 0),
        (0.5, 1), (-0.5, -1), (0.6, 1), (1.4, 1), (-1.4, -1),
        (1.5, 2), (-1.5, -2), (2.5, 3), (-2.5, -3), (10.5, 11), (-10.5, -11),
        (10, 10), (10.0, 10), (-180.0, -180), (179.5, 180), (-179.5, -180),
    ],
)
def test_round_half_away(value, expected):
    """Halves go away from zero (round() sends 0.5 and 2.5 to the even side)."""
    result = round_half_away(value)
    assert result == expected
    assert type(result) is int


def test_extract_deltas_standard_shape():
    msg = {
        "context": "vessels.self",
        "updates": [
            {
                "source": {"label": "n2k-on-ve.can-socket"},
                "values": [
                    {"path": "steering.autopilot.state", "value": "auto"},
                    {
                        "path": "steering.autopilot.target.headingMagnetic",
                        "value": 4.6425,
                    },
                ],
            },
            {"values": [{"path": "navigation.speedOverGround", "value": 2.7}]},
        ],
    }
    out = extract_deltas(msg)
    assert out["steering.autopilot.state"] == "auto"
    assert out["navigation.speedOverGround"] == 2.7
    assert len(out) == 3


def test_extract_deltas_tolerates_junk():
    assert extract_deltas({}) == {}
    assert extract_deltas({"updates": None}) == {}
    assert extract_deltas({"updates": [{"values": None}]}) == {}
    assert extract_deltas({"updates": [{"values": [{"value": 1}]}]}) == {}
    # Hello message from the server on connect
    assert extract_deltas({"name": "signalk-server", "version": "2.0.0"}) == {}


# --- parse_timestamp -------------------------------------------------------------


def test_parse_timestamp_signalk_form():
    # 2026-12-15T23:54:20.445Z, cross-checked with `date -u -r 1797378860`
    assert parse_timestamp("2026-12-15T23:54:20.445Z") == pytest.approx(
        1797378860.445, abs=1e-6
    )
    assert parse_timestamp("1970-01-01T00:00:00Z") == 0.0
    assert parse_timestamp("1970-01-01T00:00:00.000Z") == 0.0
    assert parse_timestamp("2000-02-29T12:00:00Z") == 951825600.0   # leap day


def test_parse_timestamp_fraction_is_optional_and_of_any_length():
    base = parse_timestamp("2026-12-15T23:54:20Z")
    assert base == 1797378860.0
    assert parse_timestamp("2026-12-15T23:54:20.4Z") == pytest.approx(base + 0.4)
    assert parse_timestamp("2026-12-15T23:54:20.445123Z") == pytest.approx(
        base + 0.445123, abs=1e-6
    )


def test_parse_timestamp_offsets_and_missing_zone():
    base = parse_timestamp("2026-12-15T23:54:20Z")
    # an explicit offset: local time ahead of UTC is EARLIER in UTC
    assert parse_timestamp("2026-12-16T01:54:20+02:00") == base
    assert parse_timestamp("2026-12-15T18:54:20-05:00") == base
    assert parse_timestamp("2026-12-16T01:54:20+0200") == base
    assert parse_timestamp("2026-12-15T23:54:20+00:00") == base
    # no zone designator: read as UTC
    assert parse_timestamp("2026-12-15T23:54:20") == base
    assert parse_timestamp("2026-12-15T23:54:20.000") == base


def test_parse_timestamp_orders_like_the_clock():
    earlier = parse_timestamp("2026-12-15T23:59:59.999Z")
    later = parse_timestamp("2026-12-16T00:00:00.000Z")
    assert later - earlier == pytest.approx(0.001, abs=1e-6)


@pytest.mark.parametrize(
    "junk",
    [None, 0, 1797378860, 1797378860.4, True, [], {}, "", "   ", "now", "yesterday",
     "2026-12-15", "23:54:20", "2026-13-15T23:54:20Z", "2026-02-30T23:54:20Z",
     "2026-12-15T24:54:20Z", "2026-12-15T23:60:20Z", "2026-12-15T23:54:61Z",
     "2026-12-15T23:54:20.445Zjunk", "2026-12-15T23:54:20 UTC", "NaN"],
)
def test_parse_timestamp_rejects_junk(junk):
    assert parse_timestamp(junk) is None


# --- extract_updates -------------------------------------------------------------

BUS_UPDATE = {
    "source": {
        "label": "N2K",
        "type": "NMEA2000",
        "pgn": 65379,
        "src": "204",
        "canName": "c1a2b3c4d5e6f708",
    },
    "$source": "N2K.c1a2b3c4d5e6f708",
    "timestamp": "2026-12-15T23:54:20.445Z",
    "values": [{"path": "steering.autopilot.state", "value": "auto"}],
}
# The signalk-autopilot plugin's own re-emission: no "source" object.
ECHO_UPDATE = {
    "$source": "raymarineN2K",
    "timestamp": "2026-12-15T23:54:20.900Z",
    "values": [{"path": "steering.autopilot.state", "value": "standby"}],
}


def test_extract_updates_keeps_source_and_timestamp():
    out = extract_updates({"context": "vessels.self", "updates": [BUS_UPDATE]})
    assert out == [
        {
            "path": "steering.autopilot.state",
            "value": "auto",
            "source_type": "NMEA2000",
            "source_ref": "N2K.c1a2b3c4d5e6f708",
            "pgn": 65379,
            "timestamp": pytest.approx(1797378860.445, abs=1e-6),
        }
    ]


def test_extract_updates_tells_the_plugin_echo_from_the_bus():
    """Both sources of one path survive, in arrival order, and can be told apart.

    extract_deltas would keep only the last one: here the plugin's stale echo.
    """
    msg = {"context": "vessels.self", "updates": [BUS_UPDATE, ECHO_UPDATE]}
    out = extract_updates(msg)
    assert [(u["value"], u["source_type"], u["source_ref"], u["pgn"]) for u in out] == [
        ("auto", "NMEA2000", "N2K.c1a2b3c4d5e6f708", 65379),
        ("standby", None, "raymarineN2K", None),
    ]
    assert out[1]["timestamp"] > out[0]["timestamp"]
    assert extract_deltas(msg) == {"steering.autopilot.state": "standby"}


def test_extract_updates_several_values_share_their_update():
    out = extract_updates(
        {
            "updates": [
                {
                    "$source": "N2K.c1a2b3c4d5e6f708",
                    "source": {"type": "NMEA2000", "pgn": 127250},
                    "timestamp": "2026-12-15T23:54:20Z",
                    "values": [
                        {"path": "navigation.headingMagnetic", "value": 1.0},
                        {"path": "navigation.speedOverGround", "value": 0},
                        {"path": "steering.rudderAngle", "value": None},
                    ],
                }
            ]
        }
    )
    assert [u["path"] for u in out] == [
        "navigation.headingMagnetic",
        "navigation.speedOverGround",
        "steering.rudderAngle",
    ]
    assert [u["value"] for u in out] == [1.0, 0, None]
    assert {u["pgn"] for u in out} == {127250}
    assert {u["timestamp"] for u in out} == {1797378860.0}


def test_extract_updates_missing_metadata_is_none():
    out = extract_updates({"updates": [{"values": [{"path": "a.b", "value": 1}]}]})
    assert out == [
        {
            "path": "a.b",
            "value": 1,
            "source_type": None,
            "source_ref": None,
            "pgn": None,
            "timestamp": None,
        }
    ]
    # metadata of the wrong type is reported as missing, never passed through
    out = extract_updates(
        {
            "updates": [
                {
                    "source": {"type": 7, "pgn": "65379"},
                    "$source": 12,
                    "timestamp": "not a time",
                    "values": [{"path": "a.b", "value": 1}],
                },
                {
                    "source": "N2K",
                    "timestamp": 1797378860,
                    "values": [{"path": "c.d", "value": 2}],
                },
            ]
        }
    )
    assert [(u["source_type"], u["source_ref"], u["pgn"], u["timestamp"]) for u in out] == [
        (None, None, None, None),
        (None, None, None, None),
    ]


@pytest.mark.parametrize(
    "junk",
    [None, [], "x", 3, {}, {"updates": None}, {"updates": "x"}, {"updates": {}},
     {"updates": ["x", 3, None, []]}, {"updates": [{"values": None}]},
     {"updates": [{"values": "x"}]}, {"updates": [{"values": ["x", 3, None]}]},
     {"updates": [{"values": [{"value": 1}]}]},
     {"updates": [{"values": [{"path": "", "value": 1}]}]},
     {"updates": [{"values": [{"path": 5, "value": 1}]}]},
     {"name": "signalk-server", "version": "2.37.0", "timestamp": "2026-12-15T23:54:20Z"},
     {"requestId": "1", "state": "COMPLETED", "statusCode": 200}],
)
def test_extract_updates_tolerates_junk(junk):
    assert extract_updates(junk) == []


def test_extract_updates_skips_junk_members_and_keeps_the_rest():
    out = extract_updates(
        {
            "updates": [
                "x",
                {"values": ["x", {"value": 1}, {"path": "a.b", "value": 2}]},
                None,
                BUS_UPDATE,
            ]
        }
    )
    assert [(u["path"], u["value"]) for u in out] == [
        ("a.b", 2),
        ("steering.autopilot.state", "auto"),
    ]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
