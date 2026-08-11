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
    ms_to_knots,
    rad_to_deg,
    rad_to_deg_signed,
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


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
