"""Vehicle telematics data models."""

from typing import Any, Literal, Optional
from pydantic import BaseModel, Field

S05_TRIM_MAX = "max"
S05_TRIM_PRO = "pro"
S05_TRIM_UNKNOWN = "unknown"

# Function codes used by the app for the seat comfort capabilities
# (FunctionConfigManager.SeatHeatType / SeatVentType in the 1.12.0 DEX).
SEAT_HEAT_FUNCTION_CODES = {
    "front_left": "#driverSeatHeat",
    "front_right": "#passengerSeatHeat",
    "rear_left": "#LeftRearSeatHeat",
    "rear_right": "#RightRearSeatHeat",
}
SEAT_VENT_FUNCTION_CODES = {
    "front_left": "#driverSeatVent",
    "front_right": "#passengerSeatVent",
    "rear_left": "#LeftRearSeatVent",
    "rear_right": "#RightRearSeatVent",
}

# The S07 gateway spells the front-seat functions with its own code family:
# ``DriverSeatHeater*``/``FronSeatHeater*`` for heating and
# ``DriverSeatVentilator*``/``FronSeatVentilation*`` for ventilation. The
# ``SW`` and ``Level`` suffixes both mean the function exists. ``Driver`` is the
# front-left position and ``Fron`` (a gateway typo) the front-right one. The
# rear ``#heat3``/``#vent3`` codes stay unmapped because their position is not
# verified.
S07_FRONT_SEAT_FUNCTION_PREFIXES = {
    ("front_left", "heating"): "DriverSeatHeater",
    ("front_right", "heating"): "FronSeatHeater",
    ("front_left", "ventilation"): "DriverSeatVentilator",
    ("front_right", "ventilation"): "FronSeatVentilation",
}

# Charge-limit function codes: the S05 PHEV reports them (its AC charge limit
# can be set) while the S05 EV does not. The backend serves them with and
# without a leading ``#``, so they are matched normalized.
CHARGE_LIMIT_FUNCTION_CODES = ("BatteryMaxSoc", "#chargeSet")


def _normalized_code(code: str) -> str:
    """Upper-case alphanumerics of a function code, without its ``#`` prefix."""
    return "".join(character for character in str(code).upper() if character.isalnum())


class Vehicle(BaseModel):
    """Deepal Vehicle Summary model."""
    car_id: str = Field(..., description="Unique vehicle ID")
    vin: str = Field(..., description="Vehicle Identification Number (VIN)")
    series_name: Optional[str] = Field(default="Deepal S05", description="Vehicle series/model name")
    series_code: Optional[str] = Field(default=None, description="Vehicle series code (for example CD701)")
    model_name: Optional[str] = Field(default=None, description="Vehicle model name reported by the API")
    model_code: Optional[str] = Field(default=None, description="Vehicle model code reported by the API")
    car_name: Optional[str] = Field(default=None, description="Custom vehicle nickname")
    license_plate: Optional[str] = Field(default=None, description="License plate number")
    thumbnail_url: Optional[str] = Field(default=None, description="Image URL of the vehicle model")
    car_platform: Optional[int] = Field(
        default=None,
        description="Backend car platform value used by the model-asset and manual endpoints",
    )
    protocol_type: Optional[str] = Field(
        default=None, description="Backend telemetry protocol, 'MQTT' for MQTT-backed vehicles"
    )
    drive_seat_position: Optional[str] = Field(
        default=None,
        description=(
            "Driver side reported by the vehicle list (RHD/LHD); used to place "
            "role-based live door signals"
        ),
    )


class VehicleModelAsset(BaseModel):
    """Official layered vehicle-model archive descriptor."""

    model_url: str = Field(..., description="HTTPS URL of the layered model ZIP")
    md5: Optional[str] = Field(
        default=None, description="MD5 checksum advertised by the gateway"
    )


class SeatCapabilities(BaseModel):
    """Heating and ventilation availability of one seat position."""

    heating: bool = False
    ventilation: bool = False


class VehicleCapabilities(BaseModel):
    """Per-vehicle function configuration reported by the app backend."""

    raw_codes: list[str] = Field(default_factory=list, description="Raw function codes")
    seats: dict[str, SeatCapabilities] = Field(
        default_factory=dict, description="Seat capabilities by position"
    )
    has_fuel: bool = Field(
        default=False,
        description="Vehicle reports a fuel tank capability (PHEV / range extender)",
    )
    has_charge_limit: bool = Field(
        default=False,
        description=(
            "Vehicle reports a settable AC charge limit (charge-limit function "
            "codes present)"
        ),
    )
    trim_hint: Literal["max", "pro", "unknown"] = Field(
        default=S05_TRIM_UNKNOWN,
        description="S05 trim hint derived from the capabilities, never from telemetry",
    )

    @classmethod
    def from_codes(cls, codes: list[str]) -> "VehicleCapabilities":
        """Build the typed capabilities from the raw function code list."""
        known = {str(code) for code in codes}
        normalized = {_normalized_code(code) for code in codes}

        def supports_s07_seat_function(position: str, function: str) -> bool:
            raw_prefix = S07_FRONT_SEAT_FUNCTION_PREFIXES.get((position, function))
            if raw_prefix is None:
                return False
            prefix = _normalized_code(raw_prefix)
            return any(code.startswith(prefix) for code in normalized)

        seats = {
            position: SeatCapabilities(
                heating=(
                    heat_code in known
                    or supports_s07_seat_function(position, "heating")
                ),
                ventilation=(
                    SEAT_VENT_FUNCTION_CODES[position] in known
                    or supports_s07_seat_function(position, "ventilation")
                ),
            )
            for position, heat_code in SEAT_HEAT_FUNCTION_CODES.items()
        }
        # ``trim_hint`` is S05-only: derive it from the original S05 ventilation
        # codes so an S07 alias never flips the S05 trim.
        front_ventilation = any(
            SEAT_VENT_FUNCTION_CODES[position] in known
            for position in ("front_left", "front_right")
        )
        return cls(
            raw_codes=[str(code) for code in codes],
            seats=seats,
            has_fuel="#oilMileage" in known,
            has_charge_limit=any(
                _normalized_code(code) in normalized
                for code in CHARGE_LIMIT_FUNCTION_CODES
            ),
            trim_hint=S05_TRIM_MAX if front_ventilation else S05_TRIM_PRO,
        )


class TireStatus(BaseModel):
    """Tire Pressure & Temperature."""
    pressure_bar: Optional[float] = None
    temperature_c: Optional[float] = None
    alarm: bool = False


class TiresCondition(BaseModel):
    """Four tires condition."""
    front_left: Optional[TireStatus] = None
    front_right: Optional[TireStatus] = None
    rear_left: Optional[TireStatus] = None
    rear_right: Optional[TireStatus] = None


class BatteryCondition(BaseModel):
    """EV Battery telemetry."""
    soc_percentage: Optional[int] = Field(default=None, ge=0, le=100, description="Battery State of Charge (%)")
    remaining_range_km: Optional[int] = Field(default=None, description="Estimated remaining range in km")
    charging_status: Optional[str] = Field(default=None, description="Charging / Discharging / Idle")
    charger_connected: bool = Field(default=False, description="Is charging cable plugged in")
    dc_gun_connected: Optional[bool] = Field(
        default=False,
        description=(
            "Is the DC charging gun connected; None when an S07 reported an "
            "unrecognized connection code"
        ),
    )
    ac_gun_connected: Optional[bool] = Field(
        default=None,
        description="Is the AC charging gun connected; None when the vehicle did not report it",
    )
    charge_current_a: Optional[float] = Field(default=None, description="Charging current in amperes")
    ac_charge_current_a: Optional[float] = Field(default=None, description="AC charging current in amperes")
    dc_charge_current_a: Optional[float] = Field(default=None, description="DC charging current in amperes")
    remaining_charge_time_min: Optional[int] = Field(default=None, description="Remaining charge time in minutes")
    charge_limit_percent: Optional[int] = Field(default=None, ge=0, le=100, description="Maximum charge percentage")
    charge_schedule_enabled: bool = Field(default=False, description="Is the charging schedule enabled")
    charge_plan_valid: Optional[bool] = Field(default=None, description="Whether the charging plan is active")
    charge_plans: list[dict[str, Any]] = Field(default_factory=list, description="Raw charge plan list")
    charge_schedule_start: Optional[str] = Field(default=None, description="Charging schedule start time")
    charge_schedule_end: Optional[str] = Field(default=None, description="Charging schedule end time")
    charge_plan_id: Optional[str] = Field(default=None, description="Charging plan identifier")
    charge_plan_type: Optional[int] = Field(default=None, description="Charging plan type")
    charge_plan_time_format: Optional[int] = Field(default=None, description="Charging plan time format")
    charge_plan_time_zone: Optional[str] = Field(default=None, description="Charging plan time zone")
    battery_voltage_v: Optional[float] = Field(
        default=None,
        description="Traction-pack voltage in volts from the S07 live telemetry",
    )
    battery_current_a: Optional[float] = Field(
        default=None,
        description=(
            "Traction-pack current in amperes from the S07 live telemetry; "
            "positive while discharging, negative while charging"
        ),
    )
    charging_active: Optional[bool] = Field(
        default=None,
        description=(
            "Live charging state derived from the plug and pack-current "
            "evidence; None means charging_status is the only source"
        ),
    )


class FuelCondition(BaseModel):
    """Fuel tank telemetry of a PHEV / range-extender vehicle."""
    level_percent: Optional[int] = Field(default=None, description="Fuel level (%)")
    volume_l: Optional[float] = Field(default=None, description="Fuel volume in litres")
    tank_capacity_l: Optional[float] = Field(default=None, description="Tank capacity in litres")
    remaining_range_km: Optional[int] = Field(default=None, description="Fuel remaining range in km")
    temperature_c: Optional[float] = Field(default=None, description="Fuel temperature in Celsius")


class DoorsCondition(BaseModel):
    """Vehicle doors and trunk status."""
    locked: bool = Field(default=True, description="Are doors locked")
    driver_locked: Optional[bool] = Field(default=None, description="Is the driver door locked")
    passenger_locked: Optional[bool] = Field(default=None, description="Is the passenger door locked")
    driver_door_open: bool = False
    passenger_door_open: bool = False
    rear_left_door_open: bool = False
    rear_right_door_open: bool = False
    trunk_open: bool = False
    hood_open: Optional[bool] = Field(
        default=False, description="Unknown on an S07 whose report has no hood signal"
    )
    front_trunk_open: Optional[bool] = Field(
        default=None,
        description="Front boot / frunk open; None when the vehicle did not report it",
    )


class WindowsCondition(BaseModel):
    """Vehicle window positions."""
    front_left_open: bool = False
    front_right_open: bool = False
    rear_left_open: bool = False
    rear_right_open: bool = False


class SeatStatus(BaseModel):
    """Heating and ventilation level of one seat."""
    heating_level: Optional[int] = Field(
        default=None, description="0-3 level, None when the vehicle did not report it"
    )
    ventilation_level: Optional[int] = Field(
        default=None, description="0-3 level, None when the vehicle did not report it"
    )


class SeatsCondition(BaseModel):
    """Per-position seat comfort status."""
    front_left: SeatStatus = Field(default_factory=SeatStatus)
    front_right: SeatStatus = Field(default_factory=SeatStatus)
    rear_left: SeatStatus = Field(default_factory=SeatStatus)
    rear_right: SeatStatus = Field(default_factory=SeatStatus)


class ClimateCondition(BaseModel):
    """AC and Climate status."""
    power_on: Optional[bool] = Field(
        default=None, description="AC power state; None when the vehicle did not report it"
    )
    target_temperature_c: Optional[float] = None
    inside_temperature_c: Optional[float] = None
    outside_temperature_c: Optional[float] = None
    absolute_humidity: Optional[float] = Field(
        default=None,
        description="Cabin absolute humidity in g/m³ (the API fixed point divided by ten)",
    )
    relative_humidity: Optional[float] = Field(
        default=None,
        description=(
            "Cabin relative humidity in percent, derived from the absolute humidity "
            "and the cabin temperature; the S07 reports it directly"
        ),
    )
    inside_pm25: Optional[float] = None
    air_quality_level: Optional[int] = None
    defrost_on: Optional[bool] = Field(
        default=None, description="Front defrost state; None when not reported"
    )
    fan_level: Optional[int] = None
    steering_wheel_heater_on: Optional[bool] = Field(
        default=None, description="Steering wheel heater state; None when not reported"
    )
    steering_wheel_heater_level: Optional[int] = Field(
        default=None, description="Steering wheel heater level; None when not reported"
    )


class WindowOpeningsCondition(BaseModel):
    """Per-window opening degrees reported over MQTT (scale unconfirmed)."""
    front_left: Optional[int] = None
    front_right: Optional[int] = None
    rear_left: Optional[int] = None
    rear_right: Optional[int] = None


class WarningLightsCondition(BaseModel):
    """Dashboard warning lights; None when the vehicle did not report them."""
    battery_12v: Optional[bool] = None
    tpms: Optional[bool] = None
    abs: Optional[bool] = None
    airbag: Optional[bool] = None
    brake_fluid: Optional[bool] = None
    brake: Optional[bool] = None
    eps: Optional[bool] = None
    power_limit: Optional[bool] = None
    power_system: Optional[bool] = None
    traction_battery_low: Optional[bool] = None
    coolant_temperature: Optional[bool] = None


class LampsCondition(BaseModel):
    """Exterior lamp status; ``None`` when the vehicle reports no reading."""
    high_beam: Optional[bool] = False
    low_beam: Optional[bool] = False
    position_lamp: Optional[bool] = False
    front_fog: Optional[bool] = False
    rear_fog: Optional[bool] = False
    left_turn: Optional[bool] = False
    right_turn: Optional[bool] = False


class VehicleCondition(BaseModel):
    """Full Vehicle Status / Telemetry snapshot."""
    car_id: str
    vin: str
    latitude: Optional[float] = Field(
        default=None, description="Vehicle latitude in decimal degrees (when reported)"
    )
    longitude: Optional[float] = Field(
        default=None, description="Vehicle longitude in decimal degrees (when reported)"
    )
    location_timestamp: Optional[int] = Field(
        default=None,
        description=(
            "Unix timestamp of the position: the GPS fix time, or the report time "
            "when the vehicle sends none"
        ),
    )
    total_odometer_km: Optional[float] = Field(default=None, description="Total odometer in km")
    speed_kmh: Optional[float] = Field(default=None, description="Vehicle speed in km/h")
    gear: Optional[str] = Field(default=None, description="Raw gear signal value")
    epb_status: Optional[int] = Field(default=None, description="Raw electronic parking brake status")
    power_status: Optional[int] = Field(default=None, description="Raw power status value")
    vehicle_status: Optional[int] = Field(default=None, description="Raw vehicle status value")
    engine_on: bool = Field(default=False, description="Is the engine/drivetrain running")
    connected: Optional[bool] = Field(default=None, description="Is the vehicle connected to the cloud")
    battery: BatteryCondition = Field(default_factory=BatteryCondition)
    fuel: FuelCondition = Field(default_factory=FuelCondition)
    doors: DoorsCondition = Field(default_factory=DoorsCondition)
    windows: WindowsCondition = Field(default_factory=WindowsCondition)
    seats: SeatsCondition = Field(default_factory=SeatsCondition)
    climate: ClimateCondition = Field(default_factory=ClimateCondition)
    tires: TiresCondition = Field(default_factory=TiresCondition)
    lamps: LampsCondition = Field(default_factory=LampsCondition)
    warnings: WarningLightsCondition = Field(default_factory=WarningLightsCondition)
    key_battery_low: Optional[bool] = Field(
        default=None, description="Key fob battery low; None when not reported"
    )
    air_recirculation: Optional[bool] = Field(
        default=None, description="AC air recirculation state; None when not reported"
    )
    window_openings: WindowOpeningsCondition = Field(
        default_factory=WindowOpeningsCondition
    )
    last_updated_timestamp: Optional[int] = Field(default=None, description="Unix timestamp of last report")
    raw_data: Optional[dict[str, Any]] = Field(default=None, description="Raw JSON telemetry response")
    mqtt_raw_data: Optional[dict[str, Any]] = Field(
        default=None,
        description="Original decrypted S05 MQTT parameters, kept for diagnostics",
    )
    condition_source: Optional[str] = Field(
        default=None,
        description=(
            "Service that produced the snapshot: sda-mqtt, sda-mqtt-signal-list, "
            "legacy-mqtt, mqtt-push or rest"
        ),
    )
    mqtt_variants: Optional[dict[str, Any]] = Field(
        default=None,
        description=(
            "Raw parameters of every MQTT condition variant attempted in the last "
            "exchange, empty entries included (diagnostics)"
        ),
    )
    sda_plan: Optional[dict[str, Any]] = Field(
        default=None,
        description=(
            "SDA condition plan derived from the vehicle function tree: device DID, "
            "service/command codes and probe property/strategy codes"
        ),
    )
