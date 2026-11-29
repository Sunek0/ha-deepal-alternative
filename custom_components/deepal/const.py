"""Constants for the Deepal Alternative Home Assistant integration."""

import json
from pathlib import Path

try:  # Home Assistant 2026.4 and later expose the density unit enum.
    from homeassistant.const import UnitOfDensity

    DENSITY_MICROGRAMS_PER_CUBIC_METER = (
        UnitOfDensity.MICROGRAMS_PER_CUBIC_METER
    )
    DENSITY_GRAMS_PER_CUBIC_METER = UnitOfDensity.GRAMS_PER_CUBIC_METER
except ImportError:  # Home Assistant 2026.3 only ships the legacy constant.
    from homeassistant.const import (
        CONCENTRATION_GRAMS_PER_CUBIC_METER,
        CONCENTRATION_MICROGRAMS_PER_CUBIC_METER,
    )

    DENSITY_MICROGRAMS_PER_CUBIC_METER = CONCENTRATION_MICROGRAMS_PER_CUBIC_METER
    DENSITY_GRAMS_PER_CUBIC_METER = CONCENTRATION_GRAMS_PER_CUBIC_METER

try:  # Home Assistant 2026.7 and later expose the ratio unit enum.
    from homeassistant.const import UnitOfRatio

    PERCENTAGE_UNIT = UnitOfRatio.PERCENTAGE
except ImportError:  # Home Assistant 2026.3-2026.6 only ship the string.
    from homeassistant.const import PERCENTAGE

    PERCENTAGE_UNIT = PERCENTAGE

DOMAIN = "deepal"

#: Raw power states that the power-status sensor displays as on. The reference
#: S05 reports `2` while ready and `3` for about 0.1 s during a power cycle
#: (live capture 2026-11-21). The warning-light ready window deliberately keeps
#: requiring `2`: at `3` the airbag register glitched on the reference car
#: (2026-11-12), which is also why the SDK's REST subsystem rule rejects it.
POWER_STATUS_ON_VALUES = frozenset({2, 3})

#: Vehicle corner positions shared by the tire and seat entities and the
#: coordinator retention rules.
CORNER_POSITIONS = ("front_left", "front_right", "rear_left", "rear_right")

PLATFORM_SDA = "sda"
PLATFORM_INTL = "intl"

CONF_PLATFORM = "platform"
CONF_PHONE = "phone"
CONF_EMAIL = "email"
CONF_LOGIN_METHOD = "login_method"
CONF_COUNTRY = "country"
CONF_ACCESS_TOKEN = "access_token"
CONF_REFRESH_TOKEN = "refresh_token"
CONF_CAC_TOKEN = "cac_token"
CONF_USER_ID = "user_id"
CONF_VEHICLE_ID = "vehicle_id"
CONF_PRIVATE_KEY = "private_key"
CONF_PUBLIC_KEY = "public_key"
CONF_CONTROL_PIN = "control_pin"
CONF_DEVICE_ID = "device_id"
CONF_ENVIRONMENT = "environment"
CONF_SCAN_INTERVAL = "scan_interval"
CONF_ENABLE_DIAGNOSTICS_CAPTURE = "enable_diagnostics_capture"
CONF_DIAGNOSTICS_ACTION = "diagnostics_action"
CONF_DIAGNOSTICS_CONFIRM_DELETE = "diagnostics_confirm_delete"
CONF_ENABLE_LOCATION = "enable_location"
CONF_WAKE = "wake"
CONF_MQTT_LIVE_SESSION = "mqtt_live_session"

DEFAULT_COUNTRY = "ES"
DEFAULT_SCAN_INTERVAL = 300  # seconds (5 minutes)
DEFAULT_ENVIRONMENT = "release_eu"
DEFAULT_WAKE = True
DEFAULT_MQTT_LIVE_SESSION = True

#: Sentinel meaning "derive the regional gateway from the sales country".
ENVIRONMENT_AUTO = "auto"
#: Regional gateway each sales country belongs to. Countries not listed use the
#: European production environment; the login/options selectors still allow an
#: explicit override for edge cases. Mirrors the public register list of
#: POST /intl-app-auth/api/country/register-list/v2 on m.mx.changanauto.link.
COUNTRY_ENVIRONMENTS = {
    "BR": "release_znm",
    "CL": "release_znm",
    "CO": "release_znm",
    "CR": "release_znm",
    "EC": "release_znm",
    "MX": "release_znm",
    "PE": "release_znm",
    "AU": "release_ase",
}


def environment_for_country(country: str) -> str:
    """Return the regional environment that serves a sales country."""
    return COUNTRY_ENVIRONMENTS.get((country or "").upper(), DEFAULT_ENVIRONMENT)


def resolve_environment(country: str, environment: str | None) -> str:
    """Resolve an automatic environment from the sales country.

    An explicit environment always wins; ``auto`` and an absent value fall back
    to the country mapping, and an unknown country keeps the European default.
    """
    if not environment or environment == ENVIRONMENT_AUTO:
        return environment_for_country(country)
    return environment


# Vehicle location: opt-in and off by default (European vehicles currently do
# not report a position; the option targets servers that expose it).
DEFAULT_ENABLE_LOCATION = False

# Vehicle wake (MQTT): an explicit refresh wakes a stale car, throttled so
# repeated refreshes cannot drain the 12 V battery.
WAKE_STALE_AFTER = 120  # seconds since the last report before waking
WAKE_COOLDOWN = 300  # seconds between wakes per vehicle
WAKE_REPORT_TIMEOUT = 60  # seconds to wait for the fresh report after a wake
WAKE_BEFORE_COMMAND_TIMEOUT = 30  # seconds to wait before a PIN command

# Full diagnostics capture
DIAGNOSTICS_ACTION_NONE = "none"
DIAGNOSTICS_ACTION_NEW = "new"
DIAGNOSTICS_ACTION_DELETE = "delete"
DIAGNOSTICS_ACTION_DOWNLOAD = "download"
DIAGNOSTICS_ACTIONS = (
    DIAGNOSTICS_ACTION_NONE,
    DIAGNOSTICS_ACTION_NEW,
    DIAGNOSTICS_ACTION_DELETE,
    DIAGNOSTICS_ACTION_DOWNLOAD,
)
DIAGNOSTICS_DIR = "deepal_diagnostics"
DIAGNOSTICS_SCHEMA_VERSION = 1
DIAGNOSTICS_MAX_FILE_BYTES = 10 * 1024 * 1024
DIAGNOSTICS_MAX_FILES = 5
DIAGNOSTICS_MAX_STRING_LENGTH = 20_000
DIAGNOSTICS_MAX_EVENT_BYTES = 512 * 1024
DIAGNOSTICS_RECENT_EVENTS = 200
#: Total serialized size of the in-memory recent events (200 maximum-size
#: events would fit ~100 MiB; the budget keeps the summary and the diagnostics
#: payload proportional to what a support session needs).
DIAGNOSTICS_RECENT_BYTES = 2 * 1024 * 1024
DIAGNOSTICS_DOWNLOAD_URL = "/api/deepal/diagnostics"
DIAGNOSTICS_DOWNLOAD_TTL_MINUTES = 10

# Device Info
MANUFACTURER = "Changan Auto"
DEFAULT_MODEL = "Deepal S05 Max"

# Bundled dashboard card
FRONTEND_JS_FILE = "deepal-frontend.js"
FRONTEND_URL_PATH = "/deepal/frontend"
FRONTEND_JS_URL = f"{FRONTEND_URL_PATH}/{FRONTEND_JS_FILE}"
FRONTEND_ASSETS_URL = f"{FRONTEND_URL_PATH}/assets"

INTEGRATION_DIR = Path(__file__).parent


def _read_manifest_version() -> str:
    """Return the integration version from the bundled manifest."""
    try:
        manifest = json.loads(
            (INTEGRATION_DIR / "manifest.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return "0"
    version = manifest.get("version")
    return version if isinstance(version, str) else "0"


VERSION = _read_manifest_version()
