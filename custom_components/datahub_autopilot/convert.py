"""Pure unit-conversion and Signal K delta helpers (no Home Assistant imports).

Kept free of dependencies so they can be unit tested standalone, like nmea.py.
"""

from __future__ import annotations

import math
from typing import Any

MS_TO_KNOTS = 1.9438444924406046


def rad_to_deg(value: float | None) -> float | None:
    """Radians to degrees, normalized to [0, 360)."""
    if value is None:
        return None
    return (math.degrees(value)) % 360


def deg_to_rad(value: float) -> float:
    """Degrees to radians, normalized to [0, 2*pi)."""
    return math.radians(value % 360)


def ms_to_knots(value: float | None) -> float | None:
    if value is None:
        return None
    return value * MS_TO_KNOTS


def rad_to_deg_signed(value: float | None) -> float | None:
    """Radians to degrees keeping sign (for rudder angle)."""
    if value is None:
        return None
    return math.degrees(value)


def extract_deltas(message: dict[str, Any]) -> dict[str, Any]:
    """Flatten a Signal K delta message into {path: value}.

    Handles the standard shape:
    {"updates": [{"values": [{"path": "...", "value": ...}, ...]}, ...]}
    Entries without a path (or with context other than self, if provided by the
    caller unfiltered) are ignored by virtue of the subscription being scoped
    to vessels.self.
    """
    out: dict[str, Any] = {}
    for update in message.get("updates") or []:
        for item in update.get("values") or []:
            path = item.get("path")
            if path:
                out[path] = item.get("value")
    return out
