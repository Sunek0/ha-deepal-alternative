// Constants shared by the card modules. The build script prepends the
// PANEL_VERSION constant before this file.
const CARD_TAG = "deepal-card";
const PANEL_BASE_LANGUAGE = "en";
// Languages that borrow another language's texts verbatim.
const PANEL_BORROWED_LANGUAGES = { ca: "es", gl: "es", eu: "es" };
// Native names of the shipped card languages, shown in the settings selector.
const PANEL_LANGUAGE_NAMES = {
  en: "English",
  es: "Español",
  de: "Deutsch",
  fr: "Français",
  it: "Italiano",
  pl: "Polski",
  pt: "Português",
};
const PANEL_ASSETS_URL = "/deepal/frontend/assets";
const PANEL_MODEL_BRAND = "Deepal";

// Model profiles detected from the registry model plus the entities: the S05
// family splits into EV and PHEV, the S07 has its own artwork, and anything
// else keeps the generic rendering (the vehicle image entity).
const PANEL_PROFILE_S05_EV = "s05_ev";
const PANEL_PROFILE_S05_PHEV = "s05_phev";
const PANEL_PROFILE_S07 = "s07";
const PANEL_PROFILE_GENERIC = "generic";
// The same rules as the integration's S05 and S07 classifiers (SDK
// `is_s05_model` / `is_s07_model`): series names and series codes anywhere in
// the text, model codes as a prefix (the E07 `SC6501` matches neither).
const PANEL_S05_MODEL_TOKENS = ["S05", "C857"];
const PANEL_S05_MODEL_PREFIXES = ["SC646"];
const PANEL_S07_MODEL_TOKENS = ["S07", "C673"];
const PANEL_S07_MODEL_PREFIXES = ["SC6471"];
// The integration creates the fuel sensors only for fuel vehicles (PHEV /
// range extender), so their presence is the EV/PHEV discriminator.
const PANEL_FUEL_ENTITY_KEYS = ["fuel_level", "fuel_range"];

// Per-model artwork, keyed by model family. Every file in `status`, `compact`,
// `climate`, `charging` and `seats` shares the canvas size of its base image,
// so the card only stacks them in order. `compact` is the state-aware 3/4
// artwork; `hero` is the static fallback when the vehicle image is missing;
// `animations` maps a transition key to the clip played when that transition
// happens, always over the matching static layer.
const PANEL_MODEL_LAYOUTS = {
  s05: {
    status: {
      // The base is the bare body: hood, trunk and doors are separate pieces
      // that must always be drawn, closed or open, like the original panel.
      base: "s05/estado_planta/Ocar1.png",
      layers: {
        hood_closed: "s05/estado_planta/Ohood0.png",
        hood_open: "s05/estado_planta/Ohood1.png",
        trunk_closed: "s05/estado_planta/Otrunk0.png",
        trunk_open: "s05/estado_planta/Otrunk1.png",
        door_front_left_closed: "s05/estado_planta/OLF0.png",
        door_front_left_open: "s05/estado_planta/OLF1.png",
        door_front_right_closed: "s05/estado_planta/ORF0.png",
        door_front_right_open: "s05/estado_planta/ORF1.png",
        door_rear_left_closed: "s05/estado_planta/OLB0.png",
        door_rear_left_open: "s05/estado_planta/OLB1.png",
        door_rear_right_closed: "s05/estado_planta/ORB0.png",
        door_rear_right_open: "s05/estado_planta/ORB1.png",
        window_front_left_open: "s05/estado_planta/OwindowsLF1.png",
        window_front_right_open: "s05/estado_planta/OwindowsRF1.png",
        window_rear_left_open: "s05/estado_planta/OwindowsLB1.png",
        window_rear_right_open: "s05/estado_planta/OwindowsRB1.png",
        door_window_front_left_open: "s05/estado_planta/OopenDoor-windowsLF1.png",
        door_window_front_right_open: "s05/estado_planta/OopenDoor-windowsRF1.png",
        door_window_rear_left_open: "s05/estado_planta/OopenDoor-windowsLB1.png",
        door_window_rear_right_open: "s05/estado_planta/OopenDoor-windowsRB1.png",
        lights_on: "s05/estado_planta/OlowBeam1.png",
      },
    },
    // The compact card's 3/4 isometric view. The base is the bare body; the
    // doors, hood and trunk are separate pieces drawn in the order below.
    compact: {
      base: "s05/estado_isometrico/car1.png",
      layers: {
        hood_closed: "s05/estado_isometrico/hood0.png",
        hood_open: "s05/estado_isometrico/hood1.png",
        trunk_closed: "s05/estado_isometrico/trunk0.png",
        trunk_open: "s05/estado_isometrico/trunk1.png",
        door_front_left_closed: "s05/estado_isometrico/LF0.png",
        door_front_left_open: "s05/estado_isometrico/LF1.png",
        door_front_left_outline: "s05/estado_isometrico/LF0-outline.png",
        door_front_right_closed: "s05/estado_isometrico/RF0.png",
        door_front_right_open: "s05/estado_isometrico/RF1.png",
        door_front_right_outline: "s05/estado_isometrico/RF0-outline.png",
        door_rear_left_closed: "s05/estado_isometrico/LB0.png",
        door_rear_left_open: "s05/estado_isometrico/LB1.png",
        door_rear_left_outline: "s05/estado_isometrico/LB0-outline.png",
        door_rear_right_closed: "s05/estado_isometrico/RB0.png",
        door_rear_right_open: "s05/estado_isometrico/RB1.png",
        door_rear_right_outline: "s05/estado_isometrico/RB0-outline.png",
        window_front_left_closed: "s05/estado_isometrico/windowsLF0.png",
        window_front_left_closed_door_open:
          "s05/estado_isometrico/openDoor-windowsLF0.png",
        window_front_right_closed: "s05/estado_isometrico/windowsRF0.png",
        window_front_right_closed_door_open:
          "s05/estado_isometrico/openDoor-windowsRF0.png",
        window_rear_left_closed: "s05/estado_isometrico/windowsLB0.png",
        window_rear_left_closed_door_open:
          "s05/estado_isometrico/openDoor-windowsLB0.png",
        window_rear_right_closed: "s05/estado_isometrico/windowsRB0.png",
        window_rear_right_closed_door_open:
          "s05/estado_isometrico/openDoor-windowsRB0.png",
        lights_on: "s05/estado_isometrico/lowBeam1.png",
      },
    },
    climate: {
      base: "s05/aa/carAc.png",
      layers: { climate_on: "s05/aa/carAcOpen.png" },
    },
    charging: {
      base: "s05/bateria/carBattery.png",
      layers: {
        plugged: "s05/bateria/chargingLineOff.png",
        charging: "s05/bateria/chargingLineOn.png",
      },
    },
    seats: {
      base: "s05/asientos/carSeat.png",
      crop: { x: 190, y: 300, w: 745, h: 560 },
      spots: [
        { key: "seat_heating_front_left", icon: "seat_heating", x: 32, y: 57.5 },
        { key: "seat_ventilation_front_left", icon: "seat_ventilation", x: 20.5, y: 57.5 },
        { key: "steering_wheel_heating", icon: "steering", x: 26, y: 31 },
        { key: "seat_ventilation_front_right", icon: "seat_ventilation", x: 66, y: 57.5 },
        { key: "seat_heating_front_right", icon: "seat_heating", x: 77.5, y: 57.5 },
      ],
    },
    hero: null,
    animations: {},
  },
  s07: {
    status: {
      base: "s07/overlook/Ocar1.png",
      layers: {
        hood_closed: "s07/overlook/Ohood0.png",
        hood_open: "s07/overlook/Ohood1.png",
        trunk_closed: "s07/overlook/Otrunk0.png",
        trunk_open: "s07/overlook/Otrunk1.png",
        door_front_left_closed: "s07/overlook/OLF0.png",
        door_front_left_open: "s07/overlook/OLF1.png",
        door_front_right_closed: "s07/overlook/ORF0.png",
        door_front_right_open: "s07/overlook/ORF1.png",
        door_rear_left_closed: "s07/overlook/OLB0.png",
        door_rear_left_open: "s07/overlook/OLB1.png",
        door_rear_right_closed: "s07/overlook/ORB0.png",
        door_rear_right_open: "s07/overlook/ORB1.png",
        window_front_left_open: "s07/overlook/OwindowsLF1.png",
        window_front_right_open: "s07/overlook/OwindowsRF1.png",
        window_rear_left_open: "s07/overlook/OwindowsLB1.png",
        window_rear_right_open: "s07/overlook/OwindowsRB1.png",
        door_window_front_left_open: "s07/overlook/OopenDoor-windowsLF1.png",
        door_window_front_right_open: "s07/overlook/OopenDoor-windowsRF1.png",
        door_window_rear_left_open: "s07/overlook/OopenDoor-windowsLB1.png",
        door_window_rear_right_open: "s07/overlook/OopenDoor-windowsRB1.png",
        lights_on: "s07/overlook/OlowBeam1.png",
      },
    },
    climate: {
      base: "s07/aa/carAc.png",
      layers: { climate_on: "s07/aa/carAcOpen.png" },
    },
    charging: {
      base: "s07/bateria/carBattery.png",
      layers: {
        plugged: "s07/bateria/chargingLineOff.png",
        charging: "s07/bateria/chargingLineOn.png",
      },
    },
    seats: {
      base: "s07/asientos/carSeat.png",
      crop: { x: 190, y: 300, w: 745, h: 560 },
      spots: [
        { key: "seat_heating_front_left", icon: "seat_heating", x: 32, y: 58 },
        { key: "seat_ventilation_front_left", icon: "seat_ventilation", x: 20.5, y: 58 },
        { key: "steering_wheel_heating", icon: "steering", x: 27, y: 31 },
        { key: "seat_ventilation_front_right", icon: "seat_ventilation", x: 66, y: 58 },
        { key: "seat_heating_front_right", icon: "seat_heating", x: 77.5, y: 58 },
      ],
    },
    hero: "s07/side/carDefault.png",
    animations: {
      climate_on: "s07/anim/anim_air_start_left.webm",
      charging_on: "s07/anim/anim_battery_capacity.webm",
    },
  },
};

// Entity keys (translation_key) the card looks up, grouped by platform.
// Optional keys are skipped when the vehicle does not expose them.
const PANEL_KEYS = {
  sensor: {
    battery: "battery_level",
    range: "remaining_range",
    odometer: "total_odometer",
    speed: "speed",
    gear: "gear",
    epb_status: "epb_status",
    vehicle_status: "vehicle_status",
    charge_status: "charge_status",
    charge_mode: "charge_mode",
    charge_current: "charge_current",
    ac_charge_current: "ac_charge_current",
    dc_charge_current: "dc_charge_current",
    remaining_time: "remaining_charge_time",
    remaining_time_formatted: "remaining_charge_time_formatted",
    charge_limit_sensor: "charge_limit",
    inside_temperature: "inside_temperature",
    outside_temperature: "outside_temperature",
    cabin_humidity: "cabin_humidity",
    license_plate: "license_plate",
    inside_pm25: "inside_pm25",
    air_quality_level: "air_quality_level",
    updated: "last_updated",
    fuel_level: "fuel_level",
    fuel_range: "fuel_range",
    fuel_volume: "fuel_volume",
    fuel_tank_capacity: "fuel_tank_capacity",
    climate_target_temperature: "climate_target_temperature",
    fan_level: "fan_level",
    tire_front_left: "tire_pressure_front_left",
    tire_front_right: "tire_pressure_front_right",
    tire_rear_left: "tire_pressure_rear_left",
    tire_rear_right: "tire_pressure_rear_right",
  },
  binary_sensor: {
    charging: "charging",
    charger_plugged: "charger_plugged",
    connected: "connected",
    engine: "engine",
    doors_locked: "doors_lock_state",
    door_front_left: "door_front_left",
    door_front_right: "door_front_right",
    door_rear_left: "door_rear_left",
    door_rear_right: "door_rear_right",
    window_front_left: "window_open_front_left",
    window_front_right: "window_open_front_right",
    window_rear_left: "window_open_rear_left",
    window_rear_right: "window_open_rear_right",
    trunk: "trunk",
    hood: "hood",
    low_beam: "low_beam",
    high_beam: "high_beam",
    position_lamp: "position_lamp",
    rear_fog_lamp: "rear_fog_lamp",
    tire_alarm_front_left: "tire_alarm_front_left",
    tire_alarm_front_right: "tire_alarm_front_right",
    tire_alarm_rear_left: "tire_alarm_rear_left",
    tire_alarm_rear_right: "tire_alarm_rear_right",
    warning_12v_battery: "warning_12v_battery",
    warning_tpms: "warning_tpms",
    warning_airbag: "warning_airbag",
    warning_coolant_temperature: "warning_coolant_temperature",
    warning_abs: "warning_abs",
    warning_brake_fluid: "warning_brake_fluid",
    warning_brake: "warning_brake",
    warning_eps: "warning_eps",
    warning_power_limit: "warning_power_limit",
    warning_power_system: "warning_power_system",
    warning_traction_battery_low: "warning_traction_battery_low",
    key_battery_low: "key_battery_low",
  },
  lock: { doors: "doors" },
  cover: { windows: "windows", trunk: "trunk" },
  climate: { cabin: "cabin_climate" },
  number: {
    charge_limit: "charge_limit",
    seat_heating_front_left: "seat_heating_level_front_left",
    seat_heating_front_right: "seat_heating_level_front_right",
    seat_ventilation_front_left: "seat_ventilation_level_front_left",
    seat_ventilation_front_right: "seat_ventilation_level_front_right",
    seat_heating_rear_left: "seat_heating_level_rear_left",
    seat_heating_rear_right: "seat_heating_level_rear_right",
    seat_ventilation_rear_left: "seat_ventilation_level_rear_left",
    seat_ventilation_rear_right: "seat_ventilation_level_rear_right",
  },
  switch: {
    steering_wheel_heating: "steering_wheel_heating",
    charge_schedule: "charge_schedule",
  },
  time: {
    schedule_start: "charge_schedule_start",
    schedule_end: "charge_schedule_end",
  },
  button: {
    refresh: "refresh_vehicle_data",
    flash_lights: "flash_lights",
    honk_horn: "honk_horn",
    flash_and_honk: "flash_and_honk",
  },
  image: { vehicle_image: "vehicle_image" },
};

// Binary sensors that report something open: doors, windows, trunk and hood.
const PANEL_OPENING_KEYS = [
  "door_front_left",
  "door_front_right",
  "door_rear_left",
  "door_rear_right",
  "window_front_left",
  "window_front_right",
  "window_rear_left",
  "window_rear_right",
  "trunk",
  "hood",
];

// Health warnings, in the order the card lists them, with their icons. The
// warnings section only renders while at least one of them is active.
const PANEL_WARNINGS = [
  ["warning_12v_battery", "mdi:car-battery"],
  ["warning_tpms", "mdi:car-tire-alert"],
  ["warning_airbag", "mdi:airbag"],
  ["warning_coolant_temperature", "mdi:coolant-temperature"],
  ["warning_abs", "mdi:car-brake-abs"],
  ["warning_brake_fluid", "mdi:car-brake-fluid-level"],
  ["warning_brake", "mdi:car-brake-alert"],
  ["warning_eps", "mdi:steering"],
  ["warning_power_limit", "mdi:speedometer-slow"],
  ["warning_power_system", "mdi:engine"],
  ["warning_traction_battery_low", "mdi:battery-alert"],
  ["key_battery_low", "mdi:key-alert"],
];
