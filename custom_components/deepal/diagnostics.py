"""Diagnostics support for the Deepal Alternative integration.

The report is meant to make telemetry discovery possible from Home Assistant
alone: it contains the mapped telemetry, the raw payloads the vehicle sent and
the MQTT parameters no entity consumes yet. Credentials, personal identifiers
and location-like values are redacted case-insensitively at any depth with the
shared SDK redaction key model (`deepal.redact`), the device segment of MQTT
topics is masked, and vehicle ids and VINs are replaced with a per-report alias.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from homeassistant.components.diagnostics import REDACTED
from homeassistant.core import HomeAssistant

from .deepal import VehicleCondition
from .deepal.mqtt import unmapped_s05_keys, unmapped_s07_keys
from .vehicle_model import is_s07
from .deepal.redact import is_sensitive_key, redact_identifier_field
from .diagnostics_capture import async_capture_summary
from .runtime_data import DeepalConfigEntry

#: `$vdp/<did>/...` MQTT topic strings: the device segment is masked wherever a
#: topic appears in the report.
_VDP_TOPIC = re.compile(r"^\$vdp/[^/]+")

#: Shorter identifiers would match unrelated text and numbers, so they are only
#: replaced when they are a whole dictionary key.
_MIN_IDENTIFIER_LENGTH = 5


def _redact_string(value: str) -> str:
    """Mask the device segment of an MQTT topic string, leaving other text intact."""
    if _VDP_TOPIC.match(value):
        return _VDP_TOPIC.sub(f"$vdp/{REDACTED}", value, count=1)
    return value


def _vehicle_aliases(
    vehicles: list[Any], conditions: dict[str, VehicleCondition]
) -> dict[str, str]:
    """Map every vehicle id and VIN to the alias of its vehicle."""
    car_ids = dict.fromkeys([*(vehicle.car_id for vehicle in vehicles), *conditions])
    aliases = {
        car_id: f"vehicle_{number}" for number, car_id in enumerate(car_ids, start=1)
    }
    vins = [(vehicle.vin, vehicle.car_id) for vehicle in vehicles]
    vins += [(condition.vin, car_id) for car_id, condition in conditions.items()]
    for vin, car_id in vins:
        if vin:
            aliases.setdefault(vin, aliases[car_id])
    return aliases


def _redactor(aliases: dict[str, str]) -> Callable[[Any], Any]:
    """Return the function that makes a report-safe copy of a value.

    It runs over the finished report, so a new section cannot expose an
    identifier by using it as a key or by quoting it in an error text.
    """
    searchable = {
        identifier: alias
        for identifier, alias in aliases.items()
        if len(identifier) >= _MIN_IDENTIFIER_LENGTH
    }
    # Longest first: an identifier can be the beginning of another one. Without
    # identifiers the pattern must match nothing, not the empty text.
    longest_first = sorted(searchable, key=len, reverse=True)
    pattern = re.compile("|".join(map(re.escape, longest_first)) or r"(?!)")

    def _text(value: str) -> str:
        return pattern.sub(
            lambda match: searchable[match[0]], _redact_string(value)
        )

    def _key(key: Any) -> Any:
        if not isinstance(key, str):
            return key
        return aliases.get(key) or _text(key)

    def _redact(value: Any) -> Any:
        if isinstance(value, dict):
            return {
                _key(key): (
                    REDACTED
                    if is_sensitive_key(key)
                    else _redact(redact_identifier_field(key, item))
                )
                for key, item in value.items()
            }
        if isinstance(value, (list, tuple)):
            return [_redact(item) for item in value]
        if isinstance(value, str):
            return _text(value)
        if isinstance(value, int):
            return searchable.get(str(value), value)
        return value

    return _redact


def _vehicle_data(vehicle: Any, alias: str) -> dict[str, Any]:
    """Serialize one vehicle summary."""
    return {
        "alias": alias,
        "car_id": vehicle.car_id,
        "vin": vehicle.vin,
        "series_name": vehicle.series_name,
        "series_code": vehicle.series_code,
        "model_name": vehicle.model_name,
        "model_code": vehicle.model_code,
        "car_name": vehicle.car_name,
        "license_plate": vehicle.license_plate,
        "thumbnail_url": vehicle.thumbnail_url,
        "car_platform": vehicle.car_platform,
        "protocol_type": vehicle.protocol_type,
    }


def _condition_dump(condition: VehicleCondition) -> dict[str, Any]:
    """Serialize a condition without duplicating the raw payload sections."""
    return condition.model_dump(
        mode="json", exclude={"raw_data", "mqtt_raw_data", "mqtt_variants", "sda_plan"}
    )


def _unmapped_mqtt_keys(
    conditions: dict[str, Any], vehicles: list[Any]
) -> dict[str, list[str]]:
    """Return the raw MQTT keys no entity reads, with the model-specific set."""
    by_id = {vehicle.car_id: vehicle for vehicle in vehicles}
    report: dict[str, list[str]] = {}
    for car_id, condition in conditions.items():
        raw = condition.mqtt_raw_data
        if not raw:
            continue
        vehicle = by_id.get(car_id)
        report[car_id] = sorted(
            unmapped_s07_keys(raw)
            if vehicle is not None and is_s07(vehicle)
            else unmapped_s05_keys(raw)
        )
    return report


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: DeepalConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a Deepal config entry."""
    coordinator = entry.runtime_data.coordinator
    conditions: dict[str, VehicleCondition] = coordinator.data or {}
    aliases = _vehicle_aliases(coordinator.vehicles, conditions)

    capabilities: dict[str, Any] = {}
    for vehicle in coordinator.vehicles:
        vehicle_capabilities = coordinator.vehicle_capabilities(vehicle.car_id)
        capabilities[vehicle.car_id] = (
            vehicle_capabilities.model_dump(mode="json")
            if vehicle_capabilities is not None
            else None
        )

    wake_result_lookup = getattr(coordinator, "wake_result", None)
    wake_results: dict[str, Any] = {}
    if callable(wake_result_lookup):
        for vehicle in coordinator.vehicles:
            result = wake_result_lookup(vehicle.car_id)
            if result is not None:
                wake_results[vehicle.car_id] = result

    last_exchange = getattr(
        getattr(coordinator, "client", None), "last_mqtt_exchange", None
    )
    live_session_lookup = getattr(coordinator, "mqtt_session_stats", None)
    live_session = live_session_lookup() if callable(live_session_lookup) else None

    report = {
        "vehicles": [
            _vehicle_data(vehicle, aliases[vehicle.car_id])
            for vehicle in coordinator.vehicles
        ],
        "config_entry_data": dict(entry.data),
        "config_entry_options": dict(entry.options),
        "capabilities": capabilities,
        "mapped_telemetry": {
            car_id: _condition_dump(condition)
            for car_id, condition in conditions.items()
        },
        "raw_rest": {
            car_id: condition.raw_data for car_id, condition in conditions.items()
        },
        "raw_mqtt": {
            car_id: condition.mqtt_raw_data
            for car_id, condition in conditions.items()
        },
        "raw_sda": {
            car_id: condition.mqtt_raw_data
            for car_id, condition in conditions.items()
            if condition.condition_source == "sda-rest"
        },
        "condition_sources": {
            car_id: condition.condition_source
            for car_id, condition in conditions.items()
        },
        "raw_mqtt_variants": {
            car_id: condition.mqtt_variants
            for car_id, condition in conditions.items()
            if condition.mqtt_variants is not None
        },
        "sda_plans": {
            car_id: condition.sda_plan
            for car_id, condition in conditions.items()
            if condition.sda_plan is not None
        },
        "mqtt_attempts": {
            vehicle.car_id: coordinator.mqtt_attempt(vehicle.car_id)
            for vehicle in coordinator.vehicles
            if coordinator.mqtt_attempt(vehicle.car_id) is not None
        },
        "mqtt_last_exchange": (
            {
                "source": last_exchange.source,
                "model_code": last_exchange.model_code,
                "qos": last_exchange.qos,
                "keepalive": last_exchange.keepalive,
                "connect_timeout": last_exchange.connect_timeout,
                "server_keep_alive": last_exchange.server_keep_alive,
                "maximum_qos": last_exchange.maximum_qos,
                "effective_qos": last_exchange.effective_qos,
                "effective_keepalive": last_exchange.effective_keepalive,
                "logout_sent": last_exchange.logout_sent,
                "logout_error": last_exchange.logout_error,
                "plan": (
                    last_exchange.plan.as_dict()
                    if last_exchange.plan is not None
                    else None
                ),
                "variants": last_exchange.variants,
            }
            if last_exchange is not None
            else None
        ),
        "mqtt_live_session": live_session,
        "wake_results": wake_results,
        "unmapped_mqtt_keys": _unmapped_mqtt_keys(
            conditions, coordinator.vehicles
        ),
    }
    if (probe := getattr(coordinator, "latam_probe", None)) is not None:
        report["latam_remote_control_probe"] = probe
    report["diagnostics_capture"] = await async_capture_summary(hass, entry)
    return _redactor(aliases)(report)
