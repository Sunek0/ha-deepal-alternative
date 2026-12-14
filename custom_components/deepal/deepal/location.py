"""Vehicle position extraction from condition payloads.

Ported from dec_deepal v2.5.1 (MIT, https://github.com/manuelem1984/dec_deepal):
the position keys are searched case-insensitively at any nesting depth, the
latitude is paired with the longitude of the same object, and `(0, 0)` or
out-of-range readings are discarded.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any, Optional

_LATITUDE_KEYS = frozenset({"lat", "latitude"})
_LONGITUDE_KEYS = frozenset({"lng", "lon", "longitude"})
_FIX_TIME_KEYS = frozenset({"gpstime"})
_MAX_DEPTH = 6
#: The car sends a year-2000 date while the receiver has no fix yet.
_FIRST_VALID_FIX_TIME = datetime(2001, 1, 1, tzinfo=timezone.utc).timestamp()
#: A fix dated later than its report by more than any time zone is a bad clock.
_MAX_FIX_AHEAD_SECONDS = 86400


def find_location(*sources: Any) -> Optional[tuple[float, float]]:
    """Return the first valid ``(latitude, longitude)`` found in the sources."""
    found = _find(sources)
    return None if found is None else found[0]


def apply_location(condition: Any, *sources: Any) -> None:
    """Set the position of a condition from the payloads that carry it.

    ``location_timestamp`` is the time of the GPS fix (``gpsTime``, UTC), so a
    later report that repeats an old fix can be told apart from a new one. The
    report time is the fallback for a vehicle that sends no usable fix time.
    """
    found = _find(sources)
    if found is None:
        return
    (condition.latitude, condition.longitude), fix_time = found
    reported_at = condition.last_updated_timestamp
    if fix_time is None or (
        reported_at is not None and fix_time > reported_at + _MAX_FIX_AHEAD_SECONDS
    ):
        fix_time = reported_at
    condition.location_timestamp = fix_time


def _find(
    sources: tuple[Any, ...],
) -> Optional[tuple[tuple[float, float], Optional[int]]]:
    for source in sources:
        found = _search(source, _MAX_DEPTH)
        if found is not None:
            return found
    return None


def _search(
    node: Any, depth: int
) -> Optional[tuple[tuple[float, float], Optional[int]]]:
    if depth < 0:
        return None
    if isinstance(node, dict):
        latitude = None
        longitude = None
        fix_time = None
        for key, value in node.items():
            name = str(key).lower()
            if name in _LATITUDE_KEYS:
                latitude = _coerce(value)
            elif name in _LONGITUDE_KEYS:
                longitude = _coerce(value)
            elif name in _FIX_TIME_KEYS:
                fix_time = _fix_time(value)
        if (
            latitude is not None
            and longitude is not None
            and _valid(latitude, longitude)
            # Coordinates sent before the receiver has a fix are not a position.
            and (fix_time is None or fix_time >= _FIRST_VALID_FIX_TIME)
        ):
            return (latitude, longitude), fix_time
        for value in node.values():
            found = _search(value, depth - 1)
            if found is not None:
                return found
    elif isinstance(node, (list, tuple)):
        for item in node:
            found = _search(item, depth - 1)
            if found is not None:
                return found
    return None


def _fix_time(value: Any) -> Optional[int]:
    """Return a GPS time in Unix seconds, or ``None`` when it is not a time.

    It comes as UTC text or as Unix seconds/milliseconds. The year-2000
    placeholder is returned as it is; the caller discards that position.
    """
    seconds = _coerce(value)
    if seconds is None:
        try:
            parsed = datetime.fromisoformat(str(value).strip())
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        seconds = parsed.timestamp()
    elif seconds > 1e11:
        seconds /= 1000
    return int(seconds) if math.isfinite(seconds) else None


def _coerce(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _valid(latitude: float, longitude: float) -> bool:
    if not (-90.0 <= latitude <= 90.0 and -180.0 <= longitude <= 180.0):
        return False
    return not (latitude == 0.0 and longitude == 0.0)
