"""Persistence helpers for the last known vehicle condition.

After a Home Assistant restart the coordinator has no previous condition, so
every value the car did not report in the first poll (dashboard warning
lights, the last position, ...) would be unknown until the car wakes up again.
The last published condition is stored and used only as the *previous* state
of the existing merge rules, so a value is kept until the car reports a new
one and is never presented as a fresh report.

The module has no Home Assistant imports so it can be tested on its own.
"""

from __future__ import annotations

import logging
from typing import Any

_LOGGER = logging.getLogger(__name__)

#: Fields that are not state: identifiers and bulky diagnostics payloads.
SNAPSHOT_EXCLUDE = frozenset(
    {"car_id", "vin", "raw_data", "mqtt_raw_data", "mqtt_variants", "sda_plan"}
)

#: Opt-in location fields, persisted only while the option is enabled.
SNAPSHOT_LOCATION = frozenset({"latitude", "longitude", "location_timestamp"})

#: Key of the S07 unplugged holds. Without them a restart would believe the old
#: REST charge block again and show an unplugged car as charging.
SNAPSHOT_UNPLUGGED_HOLDS = "s07_unplugged"

#: Key of the S07 states that were really received, as opposed to the parser
#: defaults an earlier version stored in the same fields.
SNAPSHOT_REPORTED_STATES = "s07_reported_states"

SNAPSHOT_VERSION = 1


def snapshot_store_key(entry_id: str) -> str:
    """Return the storage key of a config entry's stored condition."""
    return f"deepal.{entry_id}.last_condition"


def conditions_to_snapshot(
    conditions: dict[str, Any] | None, *, include_location: bool = True
) -> dict[str, Any]:
    """Return the JSON-serializable snapshot of the published conditions.

    ``include_location`` lets the integration keep the coordinates out of disk
    storage while the opt-in vehicle location is disabled.
    """
    exclude = (
        SNAPSHOT_EXCLUDE
        if include_location
        else SNAPSHOT_EXCLUDE | SNAPSHOT_LOCATION
    )
    return {
        "conditions": {
            car_id: condition.model_dump(mode="json", exclude=exclude)
            for car_id, condition in (conditions or {}).items()
        }
    }


def conditions_from_snapshot(model: Any, stored: Any) -> dict[str, Any]:
    """Rebuild the stored conditions; an unreadable entry is skipped."""
    restored: dict[str, Any] = {}
    if not isinstance(stored, dict):
        return restored
    conditions = stored.get("conditions")
    if not isinstance(conditions, dict):
        return restored
    for car_id, payload in conditions.items():
        if not isinstance(payload, dict):
            continue
        try:
            restored[car_id] = model(
                **{
                    key: value
                    for key, value in payload.items()
                    if key not in SNAPSHOT_EXCLUDE
                },
                car_id=car_id,
                vin="",
            )
        except (ValueError, TypeError) as err:
            _LOGGER.debug("Deepal stored condition for a vehicle ignored: %s", err)
    return restored


def unplugged_holds_from_snapshot(stored: Any) -> dict[str, dict[str, Any]]:
    """Return the stored S07 unplugged holds; an unreadable entry is skipped."""
    holds = stored.get(SNAPSHOT_UNPLUGGED_HOLDS) if isinstance(stored, dict) else None
    restored: dict[str, dict[str, Any]] = {}
    for car_id, hold in (holds if isinstance(holds, dict) else {}).items():
        if not isinstance(hold, dict):
            continue
        remaining = hold.get("before_remaining")
        rest_charge = hold.get("rest_charge")
        restored[car_id] = {
            "before_remaining": remaining if isinstance(remaining, int) else None,
            # JSON turns the tuple into a list, which would never compare equal.
            "rest_charge": (
                tuple(rest_charge) if isinstance(rest_charge, list | tuple) else None
            ),
            "estimate_refreshed": hold.get("estimate_refreshed") is True,
        }
    return restored


def reported_states_from_snapshot(stored: Any) -> dict[str, set[str]]:
    """Return the stored received S07 states; an unreadable entry is skipped."""
    states = stored.get(SNAPSHOT_REPORTED_STATES) if isinstance(stored, dict) else None
    return {
        car_id: {field for field in fields if isinstance(field, str)}
        for car_id, fields in (states if isinstance(states, dict) else {}).items()
        if isinstance(fields, list)
    }
