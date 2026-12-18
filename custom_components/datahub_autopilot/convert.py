"""Pure unit-conversion and Signal K delta helpers (no Home Assistant imports).

Kept free of dependencies so they can be unit tested standalone, like nmea.py.
"""

from __future__ import annotations

import calendar
import math
import re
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


def round_half_away(value: float) -> int:
    """Round to the nearest whole number, halves away from zero.

    The built-in round() rounds halves to the even neighbour (0.5 -> 0,
    2.5 -> 2): for a course nudge that turns "half a degree" into no key at
    all and makes 1.5 and 2.5 the same two presses.
    """
    return int(math.copysign(math.floor(abs(value) + 0.5), value))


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


# 2026-12-15T23:54:20.445Z, with the fraction optional and either "Z" or a
# numeric UTC offset. Signal K always writes the "Z" form; the offset is
# tolerated so a proxy or another server flavour does not blind the mirror.
_ISO_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[Tt ](\d{2}):(\d{2}):(\d{2})(?:[.,](\d+))?"
    r"\s*(?:([Zz])|([+-])(\d{2}):?(\d{2}))?$"
)


def parse_timestamp(value: Any) -> float | None:
    """Parse a Signal K ISO-8601 timestamp to epoch seconds (UTC).

    Pure python (no datetime.fromisoformat: its accepted grammar differs
    between Python versions). Returns None for anything that is not a
    well-formed timestamp, so a caller can treat "no usable timestamp" in one
    place. A timestamp without a zone designator is read as UTC, which is what
    Signal K means by it.
    """
    if not isinstance(value, str):
        return None
    match = _ISO_RE.match(value.strip())
    if match is None:
        return None
    year, month, day, hour, minute, second = (int(match.group(i)) for i in range(1, 7))
    if not (1 <= month <= 12 and 1 <= day <= 31 and hour <= 23 and minute <= 59):
        return None
    if second > 60:  # 60 == leap second, folded into the next minute by timegm
        return None
    try:
        if day > calendar.monthrange(year, month)[1]:
            return None
        epoch = float(calendar.timegm((year, month, day, hour, minute, second)))
    except (ValueError, OverflowError):
        return None
    fraction = match.group(7)
    if fraction:
        epoch += float(f"0.{fraction}")
    if match.group(9):
        offset = int(match.group(10)) * 3600 + int(match.group(11)) * 60
        epoch -= offset if match.group(9) == "+" else -offset
    return epoch


def extract_updates(message: Any) -> list[dict[str, Any]]:
    """Flatten a Signal K delta into one item per value, in arrival order.

    Each item is ``{path, value, source_type, source_ref, pgn, timestamp}``:

    - ``source_type``: ``source.type`` ("NMEA2000" for bus data), or None. The
      signalk-autopilot plugin re-emits the pilot state WITHOUT a ``source``
      object, which is how the mirror tells the echo from the pilot.
    - ``source_ref``: ``$source`` (e.g. "N2K.c1a2b3c4d5e6f708"), or None.
    - ``pgn``: ``source.pgn``, or None.
    - ``timestamp``: epoch seconds parsed from the update, or None.

    Unlike extract_deltas this keeps every value of every source, and it never
    raises on junk: members that are not objects, values without a path and
    unparsable timestamps are skipped or reported as None.
    """
    out: list[dict[str, Any]] = []
    if not isinstance(message, dict):
        return out
    updates = message.get("updates")
    if not isinstance(updates, list):
        return out
    for update in updates:
        if not isinstance(update, dict):
            continue
        values = update.get("values")
        if not isinstance(values, list):
            continue
        source = update.get("source")
        if not isinstance(source, dict):
            source = {}
        source_type = source.get("type")
        source_ref = update.get("$source")
        pgn = source.get("pgn")
        timestamp = parse_timestamp(update.get("timestamp"))
        for item in values:
            if not isinstance(item, dict):
                continue
            path = item.get("path")
            if not isinstance(path, str) or not path:
                continue
            out.append(
                {
                    "path": path,
                    "value": item.get("value"),
                    "source_type": source_type if isinstance(source_type, str) else None,
                    "source_ref": source_ref if isinstance(source_ref, str) else None,
                    "pgn": pgn
                    if isinstance(pgn, int) and not isinstance(pgn, bool)
                    else None,
                    "timestamp": timestamp,
                }
            )
    return out
