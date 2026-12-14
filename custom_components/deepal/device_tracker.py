"""Vehicle location tracker for the Changan Deepal integration.

The tracker is opt-in (`enable_location`, off by default): the platform is only
set up when the user enables it. Not every server exposes a position, so the
entity may stay unknown.
"""

from __future__ import annotations

import math
import time
from typing import Any

from homeassistant.components.device_tracker import SourceType, TrackerEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_ENABLE_LOCATION
from .coordinator import DeepalDataUpdateCoordinator
from .entity import DeepalEntity, remove_entity_registry_entries
from .entry_platform import is_international
from .runtime_data import DeepalConfigEntry
from .vehicle_model import VEHICLE_PARKED

# Registry key of the tracker entity; the unique id is ``deepal_<car>_location``.
LOCATION_KEY = "location"

#: A move faster than this is a bad fix, not a drive.
_MAX_MOVE_KMH = 300.0
#: While the car is parked, any move over this needs confirming.
_PARKED_HOLD_KM = 1.0
#: A held place is believed after fixes there that span a minute of GPS time.
_CONFIRM_SECONDS = 60.0
_CONFIRM_KM = 0.2
#: One fix that is all the car sends is believed after this long. It outlasts the
#: half hour a parked S07 sleeps between wake-ups, when a bad fix is replaced.
_UNCHANGED_FIX_SECONDS = 3600.0
#: This long without a reading allows a big move without confirmation.
_LONG_GAP_SECONDS = 600.0


def _distance_km(
    first: tuple[float, float], second: tuple[float, float]
) -> float:
    """Return the great-circle distance between two coordinates in km."""
    lat1, lon1 = map(math.radians, first)
    lat2, lon2 = map(math.radians, second)
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    value = (
        math.sin(dlat / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    )
    return 6371.0088 * 2 * math.asin(math.sqrt(min(1.0, value)))


class _JumpFilter:
    """Hold implausible or parked location jumps until they are confirmed.

    The S07 can put its first fix about 74 km away when it wakes parked (the
    latitude off by 40 arc-minutes). A move faster than ``_MAX_MOVE_KMH`` is
    held; a move over ``_PARKED_HOLD_KM`` while parked needs a minute of
    agreeing fixes. A real drive (moving or in use) is accepted at once, and so
    is a drive nobody saw when the odometer covers the distance.

    ``at`` is when the position was fixed and ``read_at`` when it was read. A
    sleeping car keeps serving its last fix, so only new fixes confirm a jump,
    and the time the car slept does not make a jump plausible. A fix older than
    the accepted one never replaces it.
    """

    def __init__(self) -> None:
        self._last: tuple[float, float] | None = None
        self._last_at = 0.0
        self._last_read_at = 0.0
        self._last_odometer: float | None = None
        self._candidate: tuple[float, float] | None = None
        self._candidate_at = 0.0
        self._candidate_read_at = 0.0

    @property
    def last(self) -> tuple[float, float] | None:
        """Return the last accepted position."""
        return self._last

    def update(
        self,
        latitude: float,
        longitude: float,
        at: float,
        *,
        read_at: float,
        parked: bool,
        moving: bool,
        odometer: float | None = None,
    ) -> tuple[float, float]:
        """Return the position to publish for this reading."""
        position = (latitude, longitude)
        elapsed = max(0.0, read_at - self._last_read_at)
        self._last_read_at = read_at
        if self._last is None:
            return self._accept(position, at, odometer)
        if at < self._last_at:
            return self._last
        distance = _distance_km(self._last, position)
        if moving or self._odometer_covers(distance, odometer):
            return self._accept(position, at, odometer)
        if parked:
            allowed = _PARKED_HOLD_KM
        elif elapsed >= _LONG_GAP_SECONDS:
            allowed = math.inf
        else:
            allowed = max(_PARKED_HOLD_KM, elapsed / 3600.0 * _MAX_MOVE_KMH)
        if distance <= allowed:
            return self._accept(position, at, odometer)
        if (
            self._candidate is None
            or _distance_km(self._candidate, position) > _CONFIRM_KM
        ):
            self._candidate = position
            self._candidate_at = at
            self._candidate_read_at = read_at
        elif (
            at - self._candidate_at >= _CONFIRM_SECONDS
            or read_at - self._candidate_read_at >= _UNCHANGED_FIX_SECONDS
        ):
            return self._accept(position, at, odometer)
        return self._last

    def _odometer_covers(self, distance: float, odometer: float | None) -> bool:
        """Return whether the car drove far enough to be at the new position."""
        if odometer is None or self._last_odometer is None:
            return False
        driven = odometer - self._last_odometer
        # The odometer can come in whole kilometres.
        return driven > 0 and driven >= distance - 1.0

    def _accept(
        self, position: tuple[float, float], at: float, odometer: float | None
    ) -> tuple[float, float]:
        if self._last_odometer is None or (
            odometer is not None and at != self._last_at
        ):
            # An old fix read again says nothing about where the car drove
            # since, so it keeps the odometer it was first seen with.
            self._last_odometer = odometer
        self._last = position
        self._last_at = at
        self._candidate = None
        return position


def remove_location_trackers(
    hass: HomeAssistant,
    entry: DeepalConfigEntry,
    coordinator: DeepalDataUpdateCoordinator,
) -> None:
    """Remove location trackers an entry can no longer create.

    SDA entries are not forwarded to this platform, so a tracker created while
    the platform gate was missing would stay in the registry forever as an
    unavailable entity. Only the entity-registry entry is removed: the vehicle
    device and the rest of its entities are untouched.
    """
    if is_international(entry):
        return
    registry = er.async_get(hass)
    for vehicle in coordinator.vehicles:
        remove_entity_registry_entries(
            registry, vehicle, "device_tracker", (LOCATION_KEY,)
        )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: DeepalConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the location tracker for international entries with the option on."""
    if not is_international(entry):
        return
    if not entry.options.get(CONF_ENABLE_LOCATION, False):
        return
    coordinator: DeepalDataUpdateCoordinator = entry.runtime_data.coordinator
    entities = [
        DeepalLocationTracker(coordinator, vehicle)
        for vehicle in coordinator.vehicles
    ]
    if entities:
        async_add_entities(entities)


class DeepalLocationTracker(DeepalEntity, TrackerEntity):
    """Last known vehicle position, kept across reports without coordinates."""

    _attr_source_type = SourceType.GPS
    _attr_translation_key = "location"

    def __init__(
        self, coordinator: DeepalDataUpdateCoordinator, vehicle: Any
    ) -> None:
        """Initialize the location tracker."""
        super().__init__(coordinator, vehicle)
        self._attr_unique_id = f"deepal_{vehicle.car_id}_{LOCATION_KEY}"
        self._jumps = _JumpFilter()
        self._position_for: Any = None
        self._position_cache: tuple[float | None, float | None] = (
            None,
            None,
        )

    def _position(self) -> tuple[float | None, float | None]:
        """Return the filtered position for the current condition."""
        cond = self.condition
        if cond is None:
            return (None, None)
        key = (
            id(cond),
            cond.latitude,
            cond.longitude,
            cond.location_timestamp,
            cond.vehicle_status,
            cond.speed_kmh,
            cond.last_updated_timestamp,
        )
        if key == self._position_for:
            return self._position_cache
        self._position_for = key
        if cond.latitude is None or cond.longitude is None:
            # The coordinator already keeps the last position when a report
            # omits the coordinates; an explicit clear must clear the tracker.
            self._position_cache = (None, None)
            return self._position_cache
        moving = (
            (cond.speed_kmh is not None and cond.speed_kmh > 0)
            or cond.vehicle_status == 1
        )
        fixed_at = cond.location_timestamp or cond.last_updated_timestamp
        self._position_cache = self._jumps.update(
            cond.latitude,
            cond.longitude,
            float(fixed_at or time.time()),
            read_at=time.monotonic(),
            parked=cond.vehicle_status == VEHICLE_PARKED,
            moving=moving,
            odometer=cond.total_odometer_km,
        )
        return self._position_cache

    @property
    def latitude(self) -> float | None:
        """Return the filtered vehicle latitude."""
        return self._position()[0]

    @property
    def longitude(self) -> float | None:
        """Return the filtered vehicle longitude."""
        return self._position()[1]
