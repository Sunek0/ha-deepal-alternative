"""Sensor platform for Changan Deepal integration."""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    MATCH_ALL,
    EntityCategory,
    UnitOfDensity,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfLength,
    UnitOfPower,
    UnitOfRatio,
    UnitOfSpeed,
    UnitOfTemperature,
    UnitOfTime,
    UnitOfVolume,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    DEFAULT_MODEL,
    DOMAIN,
    MANUFACTURER,
    CORNER_POSITIONS,
    POWER_STATUS_ON_VALUES,
)
from .coordinator import DeepalDataUpdateCoordinator
from .deepal import DeepalIntlClient
from .deepal.mqtt import (
    CHARGE_STATE_AC_CHARGING,
    CHARGE_STATE_AC_CONNECTED,
    CHARGE_STATE_CHARGE_STOPPED,
    CHARGE_STATE_DC_CHARGING,
    CHARGE_STATE_DC_CONNECTED,
    CHARGE_STATE_NOT_CHARGING,
    CHARGE_STATE_WAITING_SCHEDULE,
    charge_is_active,
    charge_state,
    unmapped_s05_keys,
    unmapped_s07_keys,
)
from .deepal.redact import redact_for_log
from .entity import remove_entity_registry_entries
from .values import as_number
from .runtime_data import DeepalConfigEntry
from .vehicle_model import (
    VEHICLE_PARKED,
    is_s05,
    is_s05_phev,
    is_s07,
    seat_function_supported,
    supports_charge_limit,
    supports_fuel,
)

_LOGGER = logging.getLogger(__name__)

# Coordinator is used to centralize the data updates
PARALLEL_UPDATES = 0

#: Charging-state enum options (translated under entity.sensor.charge_status.state).
CHARGE_STATUS_OPTIONS = (
    "not_charging",
    "connected_ac",
    "connected_dc",
    "charging_ac",
    "charging_dc",
    "charge_stopped",
    "waiting_schedule",
)
CHARGE_STATUS_OPTION_BY_STATE = {
    CHARGE_STATE_NOT_CHARGING: "not_charging",
    CHARGE_STATE_AC_CONNECTED: "connected_ac",
    CHARGE_STATE_DC_CONNECTED: "connected_dc",
    CHARGE_STATE_AC_CHARGING: "charging_ac",
    CHARGE_STATE_DC_CHARGING: "charging_dc",
    CHARGE_STATE_CHARGE_STOPPED: "charge_stopped",
    CHARGE_STATE_WAITING_SCHEDULE: "waiting_schedule",
}

#: Power-state enum options: `0` is off and the verified on-values (`2` ready,
#: `3` the 0.1 s power-cycle transition) are on.
POWER_STATUS_OPTIONS = ("off", "on")
POWER_STATUS_OPTION_BY_VALUE = {0: "off"} | {
    value: "on" for value in POWER_STATUS_ON_VALUES
}


VEHICLE_STATUS_OPTION_BY_VALUE = {1: "in_use", VEHICLE_PARKED: "parked"}


# Sensors the S05 does not report (verified live on a C857-EU): the MQTT
# payload has no speed, gear, PM2.5, air quality, charge limit, parking brake,
# outside temperature or vehicle status fields, so the entities would stay
# unknown forever.
S05_UNSUPPORTED_SENSOR_KEYS = frozenset(
    {
        "air_quality_level",
        "charge_limit",
        "epb_status",
        "gear",
        "inside_pm25",
        "outside_temperature",
        "speed",
        "vehicle_status",
    }
)

# The S05 has no rear seat heating hardware (the app disables those controls).
S05_UNSUPPORTED_SEAT_POSITIONS = ("rear_left", "rear_right")

# Sensors the S05 gets from a typed enum class instead of the raw description,
# because its wire values (the ChrgSts states) are verified for that model only.
S05_ENUM_SENSOR_KEYS = frozenset({"charge_status"})

# Fuel sensors exist only for fuel vehicles (see supports_fuel).
FUEL_SENSOR_KEYS = frozenset(
    {"fuel_level", "fuel_range", "fuel_volume", "fuel_tank_capacity"}
)

# The S05 PHEV reports the fuel level, range and litres left over MQTT but never
# a fuel tank capacity (the entity stayed unknown on a live car), so it does not
# get that sensor.
S05_PHEV_UNSUPPORTED_SENSOR_KEYS = frozenset({"fuel_tank_capacity"})

# Pack voltage/current come from the S07 live telemetry only. Other models keep
# the entity set they already had.
S07_SENSOR_KEYS = frozenset({"battery_current", "battery_voltage"})

# Keys retired from the platform. Their entity-registry entries are removed on
# setup so they do not linger as orphaned entities.
REMOVED_SENSOR_KEYS = frozenset(
    {"steering_wheel_heater_level", "mileage_yesterday", "trip_mileage"}
)


def _remove_sensor_entities(registry: Any, vehicle: Any, keys: Any) -> None:
    """Remove the entity-registry entries of the given sensor keys."""
    remove_entity_registry_entries(registry, vehicle, "sensor", keys)


def _remove_retired_entities(registry: Any, vehicle: Any) -> None:
    """Remove entity-registry entries for keys retired from this platform."""
    _remove_sensor_entities(registry, vehicle, REMOVED_SENSOR_KEYS)


def format_hours_minutes(minutes: int | None) -> str | None:
    """Format reported minutes as ``H:MM``, or None when there is no estimate.

    The API reports the remaining charge time in whole minutes; the duration
    sensor exposes them for statistics while this text form is what dashboards
    show without the seconds the frontend adds to duration values.
    """
    if minutes is None:
        return None
    total = max(0, int(minutes))
    return f"{total // 60}:{total % 60:02d}"


def format_clock_time(value: Any) -> str | None:
    """Format a charge-schedule time as ``HH:MM``.

    The API reports the time as four digits (``"0100"``); an unreadable value
    is unknown instead of being shown as it came.
    """
    if value is None:
        return None
    text = str(value).strip().replace(":", "")
    if len(text) == 3:
        text = text.zfill(4)
    if len(text) != 4 or not text.isdigit():
        return None
    hour, minute = int(text[:2]), int(text[2:])
    if hour > 23 or minute > 59:
        return None
    return f"{hour:02d}:{minute:02d}"


#: Shown by the H:MM sensor when the S05 reports that it is not charging.
NOT_CHARGING_TEXT = "Not charging"


def remaining_charge_time_text(cond: Any, vehicle: Any) -> str | None:
    """Return ``H:MM``, ``Not charging`` or None when the estimate is unknown.

    Only the S05 charging-state enum is known to mean "not charging" (0 not
    charging, 1/2 cable connected, 5 stopped); while charging without an
    estimate, or for any other state or vehicle, the value stays unknown.
    """
    if is_s05(vehicle) and charge_is_active(cond.battery.charging_status) is False:
        return NOT_CHARGING_TEXT
    return format_hours_minutes(cond.battery.remaining_charge_time_min)


def build_sensors(
    coordinator: DeepalDataUpdateCoordinator, vehicle: Any
) -> list[SensorEntity]:
    """Build the sensors for one vehicle, skipping what its model does not report."""
    entities: list[SensorEntity] = [
        DeepalBatterySocSensor(coordinator, vehicle),
        DeepalRemainingRangeSensor(coordinator, vehicle),
        DeepalOdometerSensor(coordinator, vehicle),
        DeepalVinSensor(coordinator, vehicle),
    ]

    s05 = is_s05(vehicle)
    s07 = is_s07(vehicle)

    if isinstance(coordinator.client, DeepalIntlClient):
        entities.append(DeepalPowerStatusSensor(coordinator, vehicle))
        if s05:
            entities.append(DeepalChargeStatusSensor(coordinator, vehicle))
            entities.append(DeepalChargeModeSensor(coordinator, vehicle))
        if s07:
            entities.append(DeepalVehicleStatusSensor(coordinator, vehicle))
            entities.append(DeepalBatteryPowerSensor(coordinator, vehicle))
            entities.append(DeepalChargingPowerSensor(coordinator, vehicle))
        if s05 or s07:
            entities.append(DeepalMqttDataSensor(coordinator, vehicle))

        for key in CORNER_POSITIONS:
            entities.append(DeepalTirePressureSensor(coordinator, vehicle, key))

        capabilities = coordinator.vehicle_capabilities(vehicle.car_id)
        for position in CORNER_POSITIONS:
            if s05 and position in S05_UNSUPPORTED_SEAT_POSITIONS:
                continue
            if not seat_function_supported(capabilities, position, "heating"):
                continue
            entities.append(
                DeepalSeatLevelSensor(coordinator, vehicle, position, "heating_level")
            )
        for position in ("front_left", "front_right"):
            if not seat_function_supported(capabilities, position, "ventilation"):
                continue
            entities.append(
                DeepalSeatLevelSensor(coordinator, vehicle, position, "ventilation_level")
            )

        fuel = supports_fuel(vehicle, capabilities)
        charge_limit = supports_charge_limit(vehicle, capabilities)

        def supported(description: DeepalSensorDescription) -> bool:
            if description.key in FUEL_SENSOR_KEYS and not fuel:
                return False
            if description.key in S07_SENSOR_KEYS and not s07:
                return False
            if description.key == "vehicle_status" and s07:
                # Replaced by the named DeepalVehicleStatusSensor.
                return False
            if description.key in S05_PHEV_UNSUPPORTED_SENSOR_KEYS and is_s05_phev(
                vehicle
            ):
                return False
            if not s05:
                return True
            if description.key in S05_ENUM_SENSOR_KEYS:
                return False
            if description.key not in S05_UNSUPPORTED_SENSOR_KEYS:
                return True
            # The S05 EV has no charge-limit telemetry. The PHEV advertises the
            # capability but the condition never returns maxSocPercent, so its
            # charge-limit entities stay disabled until a readable source is
            # verified (see supports_charge_limit).
            return description.key == "charge_limit" and charge_limit

        entities.extend(
            DeepalSensor(coordinator, vehicle, description)
            for description in SENSORS
            if supported(description)
        )

    return entities


async def async_setup_entry(
    hass: HomeAssistant,
    entry: DeepalConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Deepal sensors based on a config entry."""
    coordinator: DeepalDataUpdateCoordinator = entry.runtime_data.coordinator
    registry = er.async_get(hass)

    entities: list[SensorEntity] = []

    for vehicle in coordinator.vehicles:
        _remove_retired_entities(registry, vehicle)
        if is_s05(vehicle):
            removed = {"outside_temperature"}
            if is_s05_phev(vehicle):
                removed.add("charge_limit")
                removed.update(S05_PHEV_UNSUPPORTED_SENSOR_KEYS)
            _remove_sensor_entities(registry, vehicle, removed)
        entities.extend(build_sensors(coordinator, vehicle))

    async_add_entities(entities)


class DeepalBaseSensor(CoordinatorEntity[DeepalDataUpdateCoordinator], SensorEntity):
    """Base class for Deepal sensors."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: DeepalDataUpdateCoordinator, vehicle: Any) -> None:
        """Initialize base sensor."""
        super().__init__(coordinator)
        self.vehicle = vehicle
        self._car_id = vehicle.car_id

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information for Home Assistant."""
        return DeviceInfo(
            identifiers={(DOMAIN, self.vehicle.car_id)},
            name=self.vehicle.series_name or DEFAULT_MODEL,
            manufacturer=MANUFACTURER,
            model=self.vehicle.series_name or DEFAULT_MODEL,
        )


class DeepalBatterySocSensor(DeepalBaseSensor):
    """Battery State of Charge (%) sensor."""

    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfRatio.PERCENTAGE

    def __init__(self, coordinator: DeepalDataUpdateCoordinator, vehicle: Any) -> None:
        super().__init__(coordinator, vehicle)
        self._attr_unique_id = f"deepal_{vehicle.car_id}_battery_soc"
        self._attr_translation_key = "battery_level"

    @property
    def native_value(self) -> int | None:
        """Return battery SoC %."""
        cond = self.coordinator.data.get(self._car_id)
        return cond.battery.soc_percentage if cond else None


class DeepalRemainingRangeSensor(DeepalBaseSensor):
    """Remaining range (km) sensor."""

    _attr_device_class = SensorDeviceClass.DISTANCE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfLength.KILOMETERS

    def __init__(self, coordinator: DeepalDataUpdateCoordinator, vehicle: Any) -> None:
        super().__init__(coordinator, vehicle)
        self._attr_unique_id = f"deepal_{vehicle.car_id}_remaining_range"
        self._attr_translation_key = "remaining_range"

    @property
    def native_value(self) -> int | None:
        """Return estimated range in km."""
        cond = self.coordinator.data.get(self._car_id)
        return cond.battery.remaining_range_km if cond else None


class DeepalOdometerSensor(DeepalBaseSensor):
    """Total mileage / odometer (km) sensor."""

    _attr_device_class = SensorDeviceClass.DISTANCE
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfLength.KILOMETERS

    def __init__(self, coordinator: DeepalDataUpdateCoordinator, vehicle: Any) -> None:
        super().__init__(coordinator, vehicle)
        self._attr_unique_id = f"deepal_{vehicle.car_id}_total_odometer"
        self._attr_translation_key = "total_odometer"

    @property
    def native_value(self) -> float | None:
        """Return the total odometer in km."""
        cond = self.coordinator.data.get(self._car_id)
        return cond.total_odometer_km if cond else None


def _clean_vin(value: Any) -> str | None:
    """Return a trimmed VIN, or None when the value carries no text."""
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


class DeepalVinSensor(DeepalBaseSensor):
    """Vehicle Identification Number (VIN) sensor.

    The VIN is static account data from the vehicle list, so the sensor keeps
    reporting it while the car is asleep or the telemetry poll fails.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: DeepalDataUpdateCoordinator, vehicle: Any) -> None:
        super().__init__(coordinator, vehicle)
        self._attr_unique_id = f"deepal_{vehicle.car_id}_vin"
        self._attr_translation_key = "vin"

    @property
    def available(self) -> bool:
        """Return True: the VIN is static account data, not telemetry."""
        return True

    @property
    def native_value(self) -> str | None:
        """Return the account VIN, falling back to the latest condition VIN."""
        condition = (self.coordinator.data or {}).get(self._car_id)
        return _clean_vin(getattr(self.vehicle, "vin", None)) or _clean_vin(
            getattr(condition, "vin", None)
        )


class DeepalTirePressureSensor(DeepalBaseSensor):
    """Tire pressure (bar) sensor for international vehicles."""

    _attr_device_class = SensorDeviceClass.PRESSURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "bar"

    def __init__(self, coordinator: DeepalDataUpdateCoordinator, vehicle: Any, key: str) -> None:
        super().__init__(coordinator, vehicle)
        self._key = key
        self._attr_unique_id = f"deepal_{vehicle.car_id}_tire_{key}_pressure"
        self._attr_translation_key = f"tire_pressure_{key}"

    @property
    def native_value(self) -> float | None:
        """Return tire pressure in bar."""
        cond = self.coordinator.data.get(self._car_id)
        if not cond:
            return None
        return getattr(cond.tires, self._key).pressure_bar


class DeepalSeatLevelSensor(DeepalBaseSensor):
    """Seat heating or ventilation level sensor for international vehicles."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        coordinator: DeepalDataUpdateCoordinator,
        vehicle: Any,
        position: str,
        kind: str,
    ) -> None:
        super().__init__(coordinator, vehicle)
        self._position = position
        self._kind = kind
        self._attr_unique_id = f"deepal_{vehicle.car_id}_seat_{position}_{kind}"
        self._attr_translation_key = f"seat_{kind}_{position}"

    @property
    def native_value(self) -> int | None:
        """Return the seat level."""
        cond = self.coordinator.data.get(self._car_id)
        if not cond:
            return None
        return getattr(getattr(cond.seats, self._position), self._kind)


class DeepalChargeStatusSensor(DeepalBaseSensor):
    """S05 charging-state sensor with the app's translated states.

    The wire values are the ``ChrgSts`` enum: 0 not charging, 1 AC gun
    connected, 2 DC gun connected, 3 AC charging, 4 DC charging, 5 charging
    stopped/finished with the cable still connected and 8 AC cable connected,
    waiting for the scheduled charge window. A value outside the enum is
    unknown, logged once per distinct value and kept visible through the raw
    attribute; it is never translated into a state.
    """

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(CHARGE_STATUS_OPTIONS)
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: DeepalDataUpdateCoordinator, vehicle: Any) -> None:
        super().__init__(coordinator, vehicle)
        self._attr_unique_id = f"deepal_{vehicle.car_id}_charge_status"
        self._attr_translation_key = "charge_status"
        self._last_unrecognized: str | None = None

    @property
    def native_value(self) -> str | None:
        """Return the translated charging state, unknown when unrecognized."""
        cond = self.coordinator.data.get(self._car_id)
        raw = cond.battery.charging_status if cond else None
        if raw is None:
            return None
        state = charge_state(raw)
        if state is None:
            if raw != self._last_unrecognized:
                _LOGGER.warning(
                    "Deepal: unrecognized charging state %r for %s; "
                    "reporting unknown",
                    raw,
                    self._car_id,
                )
                self._last_unrecognized = raw
            return None
        self._last_unrecognized = None
        return CHARGE_STATUS_OPTION_BY_STATE[state]

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Expose the raw charging-state value the enum was derived from."""
        cond = self.coordinator.data.get(self._car_id)
        raw = cond.battery.charging_status if cond else None
        return {"raw_charge_status": raw} if raw is not None else None


class DeepalPowerStatusSensor(DeepalBaseSensor):
    """Power-state sensor: 0 off, 2 on, any other value unknown and logged.

    Only the two values verified on a live car are translated; anything else
    (for example an accessory state another model may report) stays unknown
    instead of being published as a number, and remains visible through the
    raw attribute.
    """

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(POWER_STATUS_OPTIONS)
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: DeepalDataUpdateCoordinator, vehicle: Any) -> None:
        super().__init__(coordinator, vehicle)
        self._attr_unique_id = f"deepal_{vehicle.car_id}_power_status"
        self._attr_translation_key = "power_status"
        self._last_unrecognized: int | None = None

    @property
    def native_value(self) -> str | None:
        """Return the translated power state, unknown when unrecognized."""
        cond = self.coordinator.data.get(self._car_id)
        status = cond.power_status if cond else None
        if status is None:
            return None
        option = POWER_STATUS_OPTION_BY_VALUE.get(status)
        if option is None:
            if status != self._last_unrecognized:
                _LOGGER.warning(
                    "Deepal: unrecognized power state %r for %s; "
                    "reporting unknown",
                    status,
                    self._car_id,
                )
                self._last_unrecognized = status
            return None
        self._last_unrecognized = None
        return option

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Expose the raw power-state value the enum was derived from."""
        cond = self.coordinator.data.get(self._car_id)
        status = cond.power_status if cond else None
        return {"raw_power_status": status} if status is not None else None


class DeepalVehicleStatusSensor(DeepalBaseSensor):
    """S07 vehicle status, in use or parked.

    Keeps the unique id of the raw numeric sensor the other models use.
    """

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(VEHICLE_STATUS_OPTION_BY_VALUE.values())
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: DeepalDataUpdateCoordinator, vehicle: Any) -> None:
        super().__init__(coordinator, vehicle)
        self._attr_unique_id = f"deepal_{vehicle.car_id}_vehicle_status"
        self._attr_translation_key = "vehicle_status"

    @property
    def native_value(self) -> str | None:
        """Return the named status, unknown for any other code."""
        cond = self.coordinator.data.get(self._car_id)
        status = cond.vehicle_status if cond else None
        return VEHICLE_STATUS_OPTION_BY_VALUE.get(status)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Expose the raw code the state was derived from."""
        cond = self.coordinator.data.get(self._car_id)
        status = cond.vehicle_status if cond else None
        return {"raw_vehicle_status": status} if status is not None else None


class DeepalChargeModeSensor(DeepalBaseSensor):
    """Charging type (AC/DC) derived from the S05 charging state.

    States 1/3 and the schedule waiting state 8 report AC, and states 2/4
    report DC. The not-charging states 0 and 5 do not carry a gun type, so the
    gun flags the SDK resolved from the raw fields are used as the fallback; the
    type stays unknown when no gun is connected.
    """

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["ac", "dc"]
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: DeepalDataUpdateCoordinator, vehicle: Any) -> None:
        super().__init__(coordinator, vehicle)
        self._attr_unique_id = f"deepal_{vehicle.car_id}_charge_mode"
        self._attr_translation_key = "charge_mode"

    @property
    def native_value(self) -> str | None:
        """Return ``ac``/``dc`` while connected or charging, else unknown."""
        cond = self.coordinator.data.get(self._car_id)
        state = charge_state(cond.battery.charging_status) if cond else None
        if state in (
            CHARGE_STATE_AC_CONNECTED,
            CHARGE_STATE_AC_CHARGING,
            CHARGE_STATE_WAITING_SCHEDULE,
        ):
            return "ac"
        if state in (CHARGE_STATE_DC_CONNECTED, CHARGE_STATE_DC_CHARGING):
            return "dc"
        if state in (CHARGE_STATE_NOT_CHARGING, CHARGE_STATE_CHARGE_STOPPED):
            if cond.battery.ac_gun_connected:
                return "ac"
            # ``None`` means the SDK could not confirm a DC gun (for example an
            # S07 AC session with ambiguous REST DC fields), so it is not DC.
            if cond.battery.dc_gun_connected is True:
                return "dc"
        return None


def _pack_readings(condition: Any) -> tuple[float | None, float | None]:
    """Return the S07 traction-pack voltage and current."""
    battery = condition.battery
    return (
        as_number(battery.battery_voltage_v),
        as_number(battery.battery_current_a),
    )


def _s07_plugged_in(condition: Any) -> bool | None:
    """Return whether an S07 charging gun is connected, or None when unknown."""
    battery = condition.battery
    if battery.ac_gun_connected is False and battery.dc_gun_connected is False:
        return False
    if battery.ac_gun_connected is True or battery.dc_gun_connected is True:
        return True
    if battery.charging_active is not None:
        return battery.charging_active
    return None


class DeepalBatteryPowerSensor(DeepalBaseSensor):
    """Power in or out of the traction battery, from the S07 live pack values.

    ``totalVoltage × totalCurrent``: positive while the battery supplies power
    (driving or the car just being on), negative while power goes in
    (regenerative braking or charging). Reads 0 when the car is parked, off and
    not charging and the live readings have stopped.
    """

    _attr_translation_key = "battery_power"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.KILO_WATT
    _attr_suggested_display_precision = 1

    def __init__(self, coordinator: DeepalDataUpdateCoordinator, vehicle: Any) -> None:
        super().__init__(coordinator, vehicle)
        self._attr_unique_id = f"deepal_{vehicle.car_id}_battery_power"

    @property
    def native_value(self) -> float | None:
        """Return the signed pack power in kW."""
        cond = self.coordinator.data.get(self._car_id)
        if not cond:
            return None
        voltage, current = _pack_readings(cond)
        if voltage is not None and current is not None:
            return round(voltage * current / 1000, 2)
        if (
            cond.vehicle_status == VEHICLE_PARKED
            and cond.power_status == 0
            and (
                _s07_plugged_in(cond) is False
                or cond.battery.charging_active is False
            )
        ):
            return 0.0
        return None


class DeepalChargingPowerSensor(DeepalBaseSensor):
    """Power going into the traction battery, from the S07 live pack values.

    ``totalVoltage × totalCurrent``: the pack current is negative while
    charging. Reads 0 when the car has no gun connected or is moving, so
    regenerative braking cannot look like charging, and when the live charge
    flag says the car is not charging. The signed pack power is available on
    the Battery Power sensor.
    """

    _attr_translation_key = "charging_power"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_suggested_display_precision = 0

    def __init__(self, coordinator: DeepalDataUpdateCoordinator, vehicle: Any) -> None:
        super().__init__(coordinator, vehicle)
        self._attr_unique_id = f"deepal_{vehicle.car_id}_charging_power"

    @property
    def native_value(self) -> float | None:
        """Return the charging power in watts, 0 when not charging."""
        cond = self.coordinator.data.get(self._car_id)
        if not cond:
            return None
        if _s07_plugged_in(cond) is False:
            return 0.0
        if cond.battery.charging_active is False:
            return 0.0
        speed = as_number(cond.speed_kmh)
        if speed is not None and speed > 0:
            return 0.0
        voltage, current = _pack_readings(cond)
        if voltage is None or current is None:
            return None
        return round(max(-voltage * current, 0.0))

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Expose the pack readings behind the power value."""
        cond = self.coordinator.data.get(self._car_id)
        if not cond:
            return None
        voltage, current = _pack_readings(cond)
        return {
            "battery_voltage": voltage,
            "battery_current": current,
            "battery_power": (
                None
                if voltage is None or current is None
                else round(-voltage * current)
            ),
            "plugged_in": _s07_plugged_in(cond),
        }


class DeepalMqttDataSensor(DeepalBaseSensor):
    """Raw MQTT signals no entity reads yet, one flat attribute per signal.

    The state is the number of unmapped signals. The attributes change with
    every report and can be large, so they stay out of the recorder; the
    credentials and location-like keys are redacted.
    """

    _attr_translation_key = "mqtt_data"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_native_unit_of_measurement = "signals"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _unrecorded_attributes = frozenset({MATCH_ALL})

    def __init__(self, coordinator: DeepalDataUpdateCoordinator, vehicle: Any) -> None:
        super().__init__(coordinator, vehicle)
        self._s07 = is_s07(vehicle)
        self._attr_unique_id = f"deepal_{vehicle.car_id}_mqtt_data"
        self._signals_for: Any = None
        self._signals_cache: dict[str, Any] = {}

    def _signals(self) -> dict[str, Any]:
        cond = self.coordinator.data.get(self._car_id)
        raw = cond.mqtt_raw_data if cond else None
        if not isinstance(raw, dict):
            return {}
        if self._signals_for is raw:
            return self._signals_cache
        keys = (
            unmapped_s07_keys(raw) if self._s07 else unmapped_s05_keys(raw)
        )
        self._signals_for = raw
        self._signals_cache = redact_for_log(
            {key: raw[key] for key in sorted(keys)}
        )
        return self._signals_cache

    @property
    def native_value(self) -> int | None:
        """Return how many raw signals no entity reads."""
        cond = self.coordinator.data.get(self._car_id)
        if cond is None or not isinstance(cond.mqtt_raw_data, dict):
            return None
        return len(self._signals())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the redacted unmapped signals."""
        return self._signals()


@dataclass(frozen=True, kw_only=True)
class DeepalSensorDescription(SensorEntityDescription):
    """Description of an extended international sensor."""

    value_fn: Callable[[Any, Any], Any]
    enabled_default: bool = True


SENSORS: tuple[DeepalSensorDescription, ...] = (
    DeepalSensorDescription(
        key="speed",
        name="Speed",
        value_fn=lambda cond, vehicle: cond.speed_kmh,
        device_class=SensorDeviceClass.SPEED,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfSpeed.KILOMETERS_PER_HOUR,
    ),
    DeepalSensorDescription(
        key="inside_temperature",
        name="Inside Temperature",
        value_fn=lambda cond, vehicle: cond.climate.inside_temperature_c,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
    ),
    DeepalSensorDescription(
        key="outside_temperature",
        name="Outside Temperature",
        value_fn=lambda cond, vehicle: cond.climate.outside_temperature_c,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
    ),
    DeepalSensorDescription(
        key="cabin_humidity",
        name="Cabin Humidity",
        value_fn=lambda cond, vehicle: cond.climate.relative_humidity,
        device_class=SensorDeviceClass.HUMIDITY,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfRatio.PERCENTAGE,
    ),
    DeepalSensorDescription(
        key="absolute_humidity",
        name="Absolute Humidity",
        value_fn=lambda cond, vehicle: cond.climate.absolute_humidity,
        device_class=SensorDeviceClass.ABSOLUTE_HUMIDITY,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfDensity.GRAMS_PER_CUBIC_METER,
    ),
    DeepalSensorDescription(
        key="inside_pm25",
        name="Inside PM2.5",
        value_fn=lambda cond, vehicle: cond.climate.inside_pm25,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfDensity.MICROGRAMS_PER_CUBIC_METER,
    ),
    DeepalSensorDescription(
        key="air_quality_level",
        name="Air Quality Level",
        value_fn=lambda cond, vehicle: cond.climate.air_quality_level,
        device_class=None,
        state_class=None,
        native_unit_of_measurement=None,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    DeepalSensorDescription(
        key="charge_status",
        name="Charge Status",
        value_fn=lambda cond, vehicle: cond.battery.charging_status,
        device_class=None,
        state_class=None,
        native_unit_of_measurement=None,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    DeepalSensorDescription(
        key="charge_current",
        name="Charge Current",
        value_fn=lambda cond, vehicle: cond.battery.charge_current_a,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
    ),
    DeepalSensorDescription(
        key="ac_charge_current",
        name="AC Charge Current",
        value_fn=lambda cond, vehicle: cond.battery.ac_charge_current_a,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
    ),
    DeepalSensorDescription(
        key="dc_charge_current",
        name="DC Charge Current",
        value_fn=lambda cond, vehicle: cond.battery.dc_charge_current_a,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
    ),
    DeepalSensorDescription(
        key="battery_voltage",
        name="Battery Voltage",
        value_fn=lambda cond, vehicle: cond.battery.battery_voltage_v,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    DeepalSensorDescription(
        key="battery_current",
        name="Battery Current",
        value_fn=lambda cond, vehicle: cond.battery.battery_current_a,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    DeepalSensorDescription(
        key="remaining_charge_time",
        name="Remaining Charge Time",
        value_fn=lambda cond, vehicle: cond.battery.remaining_charge_time_min,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTime.MINUTES,
    ),
    DeepalSensorDescription(
        key="remaining_charge_time_formatted",
        name="Remaining Charge Time (H:MM)",
        value_fn=remaining_charge_time_text,
        device_class=None,
        state_class=None,
        native_unit_of_measurement=None,
    ),
    DeepalSensorDescription(
        key="charge_limit",
        name="Charge Limit",
        value_fn=lambda cond, vehicle: cond.battery.charge_limit_percent,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfRatio.PERCENTAGE,
    ),
    DeepalSensorDescription(
        key="charge_schedule_start",
        name="Charge Schedule Start",
        value_fn=lambda cond, vehicle: format_clock_time(
            cond.battery.charge_schedule_start
        ),
        device_class=None,
        state_class=None,
        native_unit_of_measurement=None,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    DeepalSensorDescription(
        key="charge_schedule_end",
        name="Charge Schedule End",
        value_fn=lambda cond, vehicle: format_clock_time(
            cond.battery.charge_schedule_end
        ),
        device_class=None,
        state_class=None,
        native_unit_of_measurement=None,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    DeepalSensorDescription(
        key="fuel_level",
        name="Fuel Level",
        value_fn=lambda cond, vehicle: cond.fuel.level_percent,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfRatio.PERCENTAGE,
    ),
    DeepalSensorDescription(
        key="fuel_range",
        name="Fuel Range",
        value_fn=lambda cond, vehicle: cond.fuel.remaining_range_km,
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
    ),
    DeepalSensorDescription(
        key="fuel_volume",
        name="Fuel Volume",
        value_fn=lambda cond, vehicle: cond.fuel.volume_l,
        device_class=SensorDeviceClass.VOLUME_STORAGE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfVolume.LITERS,
    ),
    DeepalSensorDescription(
        key="fuel_tank_capacity",
        name="Fuel Tank Capacity",
        value_fn=lambda cond, vehicle: cond.fuel.tank_capacity_l,
        device_class=SensorDeviceClass.VOLUME_STORAGE,
        state_class=None,
        native_unit_of_measurement=UnitOfVolume.LITERS,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    DeepalSensorDescription(
        key="vehicle_status",
        name="Vehicle Status",
        value_fn=lambda cond, vehicle: cond.vehicle_status,
        device_class=None,
        state_class=None,
        native_unit_of_measurement=None,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    DeepalSensorDescription(
        key="gear",
        name="Gear",
        value_fn=lambda cond, vehicle: cond.gear,
        device_class=None,
        state_class=None,
        native_unit_of_measurement=None,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    DeepalSensorDescription(
        key="epb_status",
        name="Electronic Parking Brake",
        value_fn=lambda cond, vehicle: cond.epb_status,
        device_class=None,
        state_class=None,
        native_unit_of_measurement=None,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    DeepalSensorDescription(
        key="last_updated",
        name="Last Updated",
        value_fn=lambda cond, vehicle: (
            datetime.fromtimestamp(cond.last_updated_timestamp, tz=UTC)
            if cond.last_updated_timestamp is not None
            else None
        ),
        device_class=SensorDeviceClass.TIMESTAMP,
        state_class=None,
        native_unit_of_measurement=None,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    DeepalSensorDescription(
        key="climate_target_temperature",
        name="Climate Target Temperature",
        value_fn=lambda cond, vehicle: cond.climate.target_temperature_c,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
    ),
    DeepalSensorDescription(
        key="fan_level",
        name="Climate Fan Level",
        value_fn=lambda cond, vehicle: cond.climate.fan_level,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=None,
    ),
    DeepalSensorDescription(
        key="license_plate",
        name="License Plate",
        value_fn=lambda cond, vehicle: vehicle.license_plate,
        device_class=None,
        state_class=None,
        native_unit_of_measurement=None,
    ),
    # Window opening degrees. The scale is not confirmed on a real car yet
    # (ventilation around 20, half open around 92), so they ship disabled by
    # default and only pass the reported number through.
    DeepalSensorDescription(
        key="window_opening_front_left",
        name="Front Left Window Opening",
        value_fn=lambda cond, vehicle: cond.window_openings.front_left,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfRatio.PERCENTAGE,
        enabled_default=False,
    ),
    DeepalSensorDescription(
        key="window_opening_front_right",
        name="Front Right Window Opening",
        value_fn=lambda cond, vehicle: cond.window_openings.front_right,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfRatio.PERCENTAGE,
        enabled_default=False,
    ),
    DeepalSensorDescription(
        key="window_opening_rear_left",
        name="Rear Left Window Opening",
        value_fn=lambda cond, vehicle: cond.window_openings.rear_left,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfRatio.PERCENTAGE,
        enabled_default=False,
    ),
    DeepalSensorDescription(
        key="window_opening_rear_right",
        name="Rear Right Window Opening",
        value_fn=lambda cond, vehicle: cond.window_openings.rear_right,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfRatio.PERCENTAGE,
        enabled_default=False,
    ),
)


class DeepalSensor(DeepalBaseSensor):
    """Extended international sensor driven by a description."""

    entity_description: DeepalSensorDescription

    def __init__(
        self,
        coordinator: DeepalDataUpdateCoordinator,
        vehicle: Any,
        description: DeepalSensorDescription,
    ) -> None:
        super().__init__(coordinator, vehicle)
        self.entity_description = description
        self._attr_unique_id = f"deepal_{vehicle.car_id}_{description.key}"
        self._attr_translation_key = description.key
        self._attr_entity_registry_enabled_default = description.enabled_default
        if description.device_class is not None:
            self._attr_device_class = description.device_class
        if description.state_class is not None:
            self._attr_state_class = description.state_class
        if description.native_unit_of_measurement is not None:
            self._attr_native_unit_of_measurement = (
                description.native_unit_of_measurement
            )
        if description.entity_category is not None:
            self._attr_entity_category = description.entity_category

    @property
    def native_value(self) -> Any:
        """Return the described value."""
        cond = self.coordinator.data.get(self._car_id)
        if not cond:
            return None
        return self.entity_description.value_fn(cond, self.vehicle)
