"""Client for the Changan Deepal international gateway (email login)."""

import asyncio
import base64
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime
import hashlib
from ipaddress import ip_address
import json
import logging
import math
import secrets
import socket
import ssl
import time
from typing import TYPE_CHECKING, Any, Optional
from urllib.parse import urlsplit

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from deepal.endpoints import (
    DEFAULT_INTL_ENVIRONMENT,
    INTL_CA_GET_AUTH_TOKEN,
    INTL_CA_GET_CAR_AUTH_LIST,
    INTL_CA_GET_CAR_CONF_FUNC,
    INTL_CA_GET_CONN_CONF,
    INTL_CA_GET_DIGITAL_KEY_SUPPORT,
    INTL_CAR_CONTROL_PREFIX,
    INTL_CHARGE_ADD_PLAN,
    INTL_CHARGE_DELETE_PLAN,
    INTL_CHARGE_MODIFY_PLAN,
    INTL_CHARGE_PERCENTAGE,
    INTL_CHARGE_VALIDITY,
    INTL_CHECK_CONTROL_CODE,
    INTL_CONDITION_INQUIRY,
    INTL_CONTROL_AIR_CONDITIONER,
    INTL_CONTROL_DEFROST,
    INTL_CONTROL_DOORS,
    INTL_CONTROL_FLASHING_HONKING,
    INTL_CONTROL_FOTA_PLAN,
    INTL_CONTROL_RESULT,
    INTL_CONTROL_SEATS_HEAT,
    INTL_CONTROL_SEATS_WIND,
    INTL_CONTROL_STEERING_WHEEL_HEAT,
    INTL_CONTROL_TRUNK,
    INTL_CONTROL_WINDOWS,
    INTL_DEPARTURE_ADD_PLAN,
    INTL_DEPARTURE_DELETE,
    INTL_DEPARTURE_ENABLED,
    INTL_DEPARTURE_MODIFY_PLAN,
    INTL_DEPARTURE_VALIDITY,
    INTL_GET_FUNCTION_CONFIG,
    INTL_GET_MY_CARS,
    INTL_GET_VEHICLE_MODEL,
    INTL_GET_SERIAL_NO,
    INTL_GET_SECURITY_CODE_STATUS,
    INTL_GET_USER_SECURITY_CODE_STATUS,
    INTL_GET_VEHICLE_CONDITION,
    INTL_LOGIN_BY_EMAIL_CODE,
    INTL_LOGIN_BY_EMAIL_PASSWORD,
    INTL_LOGIN_BY_MOBILE_CODE,
    INTL_LOGIN_BY_MOBILE_PASSWORD,
    INTL_LOGOUT,
    INTL_REFRESH_TOKEN,
    LATAM_INTL_ENVIRONMENT,
    INTL_SDA_GET_AUTH_TOKEN,
    INTL_SDA_GET_CAR_CONDITION,
    INTL_SDA_GET_FUNCTION_CONFIG,
    INTL_SDA_GET_MQTT_SERVER_CONFIG,
    INTL_SDA_VOT_FUNCTION_CONFIG,
    INTL_SEND_EMAIL_CODE,
    INTL_SEND_SMS_CODE,
    REQUEST_ENCRYPTION_PUBLIC_KEY,
    get_intl_environment,
)
from deepal.exceptions import (
    DeepalAPIError,
    DeepalAuthError,
    DeepalCommandAuthError,
    DeepalSessionInvalidated,
    DeepalCommandNotReady,
    DeepalConnectionError,
    DeepalError,
    DeepalMqttAuthRejected,
    DeepalRateLimitError,
    DeepalRouteNotFoundError,
    parse_retry_after,
)
from deepal.redact import (
    is_sensitive_key,
    mask_identifier,
    redact_for_log,
    safe_headers,
)
from deepal.location import apply_location
from deepal.timeouts import HTTP_TIMEOUT_SECONDS
from deepal.exchange import error_body, new_exchange_id, rest_event
from deepal.models import (
    AuthToken,
    BatteryCondition,
    ClimateCondition,
    CommandResult,
    DigitalKeySupport,
    DoorsCondition,
    FuelCondition,
    LampsCondition,
    SeatsCondition,
    SeatStatus,
    TiresCondition,
    TireStatus,
    Vehicle,
    VehicleAuthorizations,
    VehicleCapabilities,
    VehicleCondition,
    VehicleModelAsset,
    WarningLightsCondition,
    WindowOpeningsCondition,
    WindowsCondition,
)
from deepal.mqtt import (
    _as_float,
    _as_int,
    AC_GUN_STATES,
    CHARGE_STATE_CHARGE_STOPPED,
    CHARGE_TIME_SENTINEL,
    DC_GUN_STATES,
    MAX_CHARGE_CURRENT_A,
    MAX_PHEV_CHARGE_CURRENT_A,
    MQTT_AUTH_REJECTION_CODES,
    MQTT_CONNACK_REASONS,
    MQTT_DEFAULT_KEEPALIVE,
    MQTT_SDA_PROBE_GRACE,
    MqttBrokerSettings,
    MqttPacketReader,
    MqttTopics,
    S05_SERVICE_CODES,
    SDA_CONDITION_COMMAND,
    SDA_CONDITION_SECTIONS,
    SDA_CONDITION_SERVICE,
    SDA_SERVICE_CODES,
    MqttExchangeResult,
    SdaBrokerConfig,
    SdaConditionPlan,
    SdaSessionResult,
    aes_cbc_decrypt,
    basic_identifiers,
    build_connect_packet,
    build_disconnect_packet,
    build_puback_packet,
    build_publish_packet,
    build_subscribe_packet,
    clean_charge_current_magnitude,
    close_mqtt_writer,
    condition_request_payload,
    condition_request_services,
    config_mqtt_identity,
    device_id_candidates,
    is_condition_service_code,
    is_phev_model,
    is_s05_model,
    is_s07_model,
    login_request_payload,
    logout_request_payload,
    new_request_id,
    normalize_condition_params,
    normalize_s05_params,
    normalize_sda_params,
    parse_connack_info,
    parse_mqtt_broker_settings,
    parse_sda_broker_config,
    parse_suback,
    parse_publish_raw,
    publish_json,
    resolve_mqtt_topics,
    s07_gun_connected,
    s07_relative_humidity,
    s07_rest_charge_is_active,
    sda_broker_session,
    sda_condition_plan,
    sda_condition_request_payload,
    sda_condition_request_services,
    sda_session_topics,
    secret_from_login_payload,
    topic_with_device,
    unmapped_s05_keys,
    wake_request_payload,
    wake_request_services,
)

logger = logging.getLogger("deepal_sdk")

#: S05 ``chargeStatus`` values that mean a cable is connected: the AC and DC gun
#: states (``8``, waiting for the schedule, included) and ``5`` (charge stopped).
S05_PLUGGED_CHARGE_STATES = AC_GUN_STATES | DC_GUN_STATES | {
    CHARGE_STATE_CHARGE_STOPPED
}

if TYPE_CHECKING:
    from deepal.intl_mqtt import DeepalIntlMqttSession

# Charge keys the debug discovery log prints on every S05 report so a session
# can be diagnosed from a log without downloading the diagnostics.
S05_CHARGE_DEBUG_KEYS = (
    "ChrgSts",
    "BattACChrgInCurr",
    "battACChrgInCurr",
    "BattDCChrgInCurr",
    "battDCChrgInCurr",
    "chargDeltMins",
    "acChargeGunConnectionState",
    "dcChargeGunConnectionState",
    "dcDhargeGunConnectionState",
)

INTL_APP_TYPE = "Android"
INTL_APP_VERSION = "V1.12.0"
INTL_DEVICE_TYPE = "samsung"
INTL_OS_VERSION = "9"
INTL_USER_AGENT = "okhttp/4.12.0"
DEFAULT_COUNTRY = "GB"
DEFAULT_LANGUAGE = "en_US"

# Flash/honk action codes (CarContrlConfig.java:12,84-86).
FLASH_HONK_OFF = 0
FLASH_HONK_FLASH = 1
FLASH_HONK_BEE = 2
FLASH_HONK_FLASH_BEE = 3

# Signing canonical source policy; see docs/intl-api.md section 7.1.
SIGNING_POLICY_APP = "app"
SIGNING_POLICY_LEGACY = "legacy"
SIGNING_POLICIES = (SIGNING_POLICY_APP, SIGNING_POLICY_LEGACY)
APP_SIGN_EXCLUDED_KEYS = {"sign", "class", "command"}

# Gateway kick-out codes the app treats as session failures
# (CaErrorCode.java:10-27). Compared as strings so numeric codes match too.
_AUTH_ERROR_CODES = {
    "APP_1_1_02_003",
    "APP_1_1_02_004",
    "APP_1_1_02_005",
    "APP_1_1_02_006",
    "CAC_1_1_01_045",
    "46000",
}

# App session refresh windows: a static LastGetRefreshTokenTime guarded by a lock
# (RefreshTokenInterceptor.java:14-21) with tokenExpireTime = 1800000 for the
# international session (RefreshTokenInterceptorKt.java:9-10) and 55 minutes for
# car control (RefreshTokenIntercetorKt.java:10). The car-control window guards a
# module the SDK does not model yet; it is recorded for the planned
# remote-command change.
INTL_REFRESH_THROTTLE_SECONDS = 1800.0

#: MQTT auth tokens are account level; one is reused within this window so a
#: refresh cycle with several vehicles asks the CA gateway once instead of once
#: per MQTT session.
INTL_MQTT_TOKEN_TTL_SECONDS = 60.0

#: The CA connection configuration is per vehicle and practically static; it is
#: reused within this window so the wake report wait (and its retries) fetches
#: it once and the normal polls amortize the bootstrap across cycles. A
#: rejection drops the cache, so a stale configuration cannot survive the
#: reuse window.
INTL_MQTT_CONFIG_TTL_SECONDS = 660.0

#: The layered model archives are larger than JSON responses, so the explicit
#: download keeps its own bound instead of inheriting the short API timeout.
VEHICLE_MODEL_DOWNLOAD_TIMEOUT = 60.0

#: Gateway result codes the app accepts as a completed vehicle wake when the
#: response's ``success`` flag is missing or false. The upstream dec_deepal
#: 2.5.1 accepts the same set (MIT): the gateway has been observed answering an
#: accepted wake with ``code`` ``000000`` and a falsy ``success``.
WAKE_OK_CODES = frozenset({"000000", "0", "00000"})

#: MQTT timeouts are independent of the HTTP timeout: socket operations keep
#: the connect budget and the exchange/wake deadlines their own value, so
#: raising the HTTP bound never extends a telemetry or wake exchange.
MQTT_SOCKET_TIMEOUT = 15.0
MQTT_EXCHANGE_TIMEOUT = 20.0

#: How long a one-shot call waits for an in-flight live-session connection
#: before falling back to its own exchange. The live session is the only
#: transport while it is connected; this wait only covers the transition.
MQTT_LIVE_FALLBACK_WAIT = 5.0

#: How long a one-shot call waits behind another one-shot exchange. Each
#: exchange is bounded (connect, login, a 20 s read and one retry), so a queued
#: call usually proceeds when the open one closes instead of failing after the
#: short live-session wait. With two account ids that both get no secret key an
#: exchange takes over 40 s: one such exchange fits ahead in the queue, not two.
MQTT_ONESHOT_QUEUE_WAIT = 60.0

#: Account ids the broker refused during the current MQTT exchange. Task local,
#: so a concurrent token request of the live session is not affected.
_REFUSED_MQTT_IDS: ContextVar[frozenset[str]] = ContextVar(
    "deepal_refused_mqtt_ids", default=frozenset()
)


class _MqttToken(str):
    """An MQTT auth token that remembers the account id and login it is for."""

    account_id: str
    login: int

    def __new__(cls, value: str, account_id: str, login: int) -> "_MqttToken":
        token = super().__new__(cls, value)
        token.account_id = account_id
        token.login = login
        return token


@dataclass(frozen=True)
class _S05Logout:
    """The login context needed to release a completed one-shot session."""

    topic: str
    login_did: str
    basic_info: Mapping[str, Any]
    qos: int


@dataclass(frozen=True)
class _S05CloseResult:
    """Outcome of one one-shot session close."""

    logout_sent: bool = False
    logout_error: Optional[str] = None


def _auth_failure_class(code: Any, message: Any = None) -> Optional[type]:
    """Return the authentication error class for a rejection, or ``None``.

    Kick-out codes keep raising ``DeepalAuthError``. A rejection whose code
    matches none of the patterns is classified by its message only when it
    identifies an invalid, invalidated or expired session token (the live
    ``invalided token`` wording) and not the command ``rcToken``, which the
    command flow handles on its own; those message-classified failures raise
    ``DeepalSessionInvalidated`` so the CA-bootstrap fallbacks can recover.
    """
    if code is not None:
        code_str = str(code)
        if (
            "AUTH" in code_str.upper()
            or code_str.startswith("401")
            or code_str in _AUTH_ERROR_CODES
        ):
            return DeepalAuthError
    if message is None:
        return None
    lowered = str(message).lower()
    if "rctoken" in lowered:
        return None
    if "token" in lowered and any(
        marker in lowered for marker in ("invalid", "invalidated", "expired", "caduc")
    ):
        return DeepalSessionInvalidated
    return None


def _normalize_country_code(country_code: str) -> str:
    code = (country_code or "").strip().lstrip("+")
    if not code.isdigit():
        raise ValueError(
            "country_code must be a dial code with digits only, e.g. '34' for Spain."
        )
    return code


def _normalize_phone(phone: str) -> str:
    normalized = (phone or "").strip()
    if not normalized:
        raise ValueError("phone is required.")
    if normalized.startswith("+"):
        raise ValueError(
            "phone must be the national number without the country prefix; "
            "pass the dial code in country_code."
        )
    return normalized


def _path_value(data: Any, path: tuple[Any, ...]) -> Any:
    value: Any = data
    for key in path:
        if isinstance(key, int):
            if not isinstance(value, list) or len(value) <= key:
                return None
            value = value[key]
            continue
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def _first_auth_token(data: Any) -> Optional[str]:
    """Return ``authToken`` of the app's response shape, flat or nested.

    The SDA ``vot-auth`` call answers with the token at the root (live E07
    trace, issue #2); the gateway wrappers used by other routes nest it under
    ``data`` or ``params``, so all three shapes are accepted.
    """
    if not isinstance(data, dict):
        return None
    for candidate in (data, data.get("data"), data.get("params")):
        if isinstance(candidate, dict) and candidate.get("authToken"):
            return str(candidate["authToken"])
    return None


def _percent(value: Any) -> Optional[int]:
    """Return a 0-100 percentage, or None when it is missing or out of range.

    ``BatteryCondition`` validates its percentages, and a ``ValidationError`` is
    not a ``DeepalError``: one out-of-range reading (for example a ``255``
    "invalid" marker) would abort the whole condition parse and fail the
    coordinator refresh for every entity. An impossible percentage is unknown.
    """
    number = _as_int(value)
    return number if number is not None and 0 <= number <= 100 else None


def _text(value: Any) -> Optional[str]:
    """Return a string for a scalar field, or ``None`` when it is unusable."""
    if value is None or isinstance(value, (dict, list, tuple)):
        return None
    return value if isinstance(value, str) else str(value)


def _flag_active(value: Any) -> bool:
    """Return whether a numeric on/off flag is set; absent or unparsable is not.

    Door, window, lamp and lock flags arrive as numbers, but numeric strings
    are accepted too: comparing the raw value with ``0`` reads ``"0"`` as set.
    """
    number = _as_int(value)
    return number is not None and number != 0


def _opening_degrees(value: Any) -> Optional[tuple[int, int, int, int]]:
    """Return four window opening degrees, or ``None`` when the list is malformed.

    The REST ``window.openDegree`` list uses the same order as
    ``window.windows``: front-left, front-right, rear-left, rear-right. A list
    that is not exactly four parseable integers is unusable as a whole, so the
    caller leaves every window opening unknown instead of mixing sources.
    """
    if not isinstance(value, list) or len(value) != 4:
        return None
    parsed = [_as_int(item) for item in value]
    if any(item is None for item in parsed):
        return None
    front_left, front_right, rear_left, rear_right = parsed
    return front_left, front_right, rear_left, rear_right


def _absolute_humidity(value: Any) -> Optional[float]:
    """Return the cabin absolute humidity in g/m³, or None when unknown.

    The API reports ``insideHumidity`` as a fixed-point integer from 1 to 1000
    with one implied decimal: ``111`` means 11.1 g/m³. The value is an absolute
    humidity, not a percentage: the live S05 BEV reported 111-147 while the
    cabin was occupied at 23-26 °C (2026-11-21), which as tenths of a percent
    would be an implausible 11-15 %RH. Values outside that range, or non-numeric
    values, are unknown. ``0`` is a "no reading" placeholder while the body
    module sleeps, not 0 g/m³: the same capture alternated ``0.0`` with real
    readings while the car stayed parked.
    """
    humidity = _as_float(value)
    if humidity is None or not 0 < humidity <= 1000:
        return None
    return round(humidity / 10, 1)


def relative_humidity_from_absolute(
    absolute_humidity: Optional[float], temperature_c: Optional[float]
) -> Optional[float]:
    """Return the cabin relative humidity (%) from the absolute value.

    The car reports absolute humidity and cabin temperature; the percentage is
    derived with the Magnus saturation formula over water:
    ``e_s(T) = 6.112·exp(17.62·T/(243.12+T))`` hPa, ``e = AH·(T+273.15)/216.7``
    hPa and ``RH = 100·e/e_s(T)``. Both inputs are required, so a report without
    one of them leaves the percentage unknown instead of guessing. The result is
    capped at 100 and rounded to one decimal; the cabin temperature arrives
    in 0.5 °C steps, so the percentage carries a few units of uncertainty and is
    a comfort indicator, not a calibrated measurement.
    """
    if absolute_humidity is None or temperature_c is None:
        return None
    if absolute_humidity <= 0 or temperature_c <= -243.12:
        return None
    saturation = 6.112 * math.exp(
        17.62 * temperature_c / (243.12 + temperature_c)
    )
    vapour_pressure = absolute_humidity * (temperature_c + 273.15) / 216.7
    return round(min(100.0, 100.0 * vapour_pressure / saturation), 1)


def _as_bool(value: Any) -> Optional[bool]:
    """Return a boolean for zero/non-zero values, ``None`` when absent."""
    number = _as_int(value)
    return None if number is None else number != 0


def _fuel_range_km(fuel: dict[str, Any]) -> Optional[int]:
    """Return the fuel remaining range, preferring the EU WLTC standard.

    ``remainingRange`` is the unit-agnostic key the MQTT normalization emits for
    ``remainedOilMile``; the REST payload carries the standard suffixes instead.
    """
    for key in (
        "remainingRange",
        "fuelWltcRemainingMileage",
        "fuelNedcRemainingMileage",
        "fuelCltcRemainingMileage",
        "fuelSumRemainingMileage",
    ):
        value = _as_int(fuel.get(key))
        if value is not None:
            return value
    return None


def _is_charge_connection(value: Any) -> bool:
    """Return whether a charge connection state means a connected gun.

    The live S05 reports ``0`` with no gun, ``1`` with the DC gun connected and
    ``3`` with the AC gun connected (2026-10-25 captures); any other reported
    value is also a connected state and an absent value is not connected. The
    old ``0``/``1`` not-connected rule marked a DC session as unplugged.
    """
    return _as_int(value) not in (None, 0)


def _gun_connected(value: Any) -> bool:
    """Return whether a gun value means connected, accepting codes or booleans.

    The normalizers resolve the S05 flags from the charging state and send
    booleans; the raw connection fields use ``0`` for not connected and any
    other reported value for connected.
    """
    if isinstance(value, bool):
        return value
    return _is_charge_connection(value)


def _gun_connected_optional(value: Any) -> Optional[bool]:
    """Return ``None`` when the vehicle did not report a gun value."""
    if value is None:
        return None
    return _gun_connected(value)


def _to_millis(value: Any) -> Optional[int]:
    """Normalize an ISO-8601 string or epoch seconds/milliseconds to epoch ms."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        parsed = int(value)
        return parsed if abs(parsed) >= 100_000_000_000 else parsed * 1000
    if isinstance(value, str) and value:
        text = value.strip()
        try:
            parsed = int(float(text))
        except ValueError:
            pass
        else:
            return parsed if abs(parsed) >= 100_000_000_000 else parsed * 1000
        try:
            parsed_dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed_dt.tzinfo is None:
            parsed_dt = parsed_dt.replace(tzinfo=UTC)
        return int(parsed_dt.timestamp() * 1000)
    return None


def _is_internal_address(value: str) -> bool:
    """Return whether an IP literal is not globally routable."""
    try:
        return not ip_address(value).is_global
    except ValueError:
        return False


def _is_local_hostname(host: str) -> bool:
    """Return whether a hostname names the local machine or network."""
    normalized = host.lower().rstrip(".")
    return (
        not normalized
        or normalized == "localhost"
        or normalized.endswith(".localhost")
        or normalized.endswith(".local")
    )


def _http_status_error(
    response: httpx.Response, failure: Optional[str] = None
) -> Optional[DeepalError]:
    """Map a non-success HTTP status to the SDK error taxonomy.

    Used by the model-archive download so a 429 or an authentication rejection
    keeps its dedicated exception there. ``failure`` replaces the generic
    message of the plain API error; the gateway ``_request`` keeps its own
    status handling because it also emits exchange events per branch.
    """
    if response.status_code == 429:
        return DeepalRateLimitError(
            "Deepal rate limit: HTTP 429.",
            status_code=429,
            retry_after=parse_retry_after(response.headers.get("Retry-After")),
        )
    if response.status_code in (401, 403):
        return DeepalAuthError(
            f"Authentication failed with HTTP {response.status_code}."
        )
    if not response.is_success:
        return DeepalAPIError(
            failure or f"API Error: HTTP {response.status_code}",
            status_code=response.status_code,
        )
    return None


async def _async_host_is_public(host: str, resolver: Any = None) -> bool:
    """Return whether a URL host may be fetched by the SDK."""
    if not host or _is_internal_address(host) or _is_local_hostname(host):
        return False
    try:
        if resolver is None:
            infos = await asyncio.get_running_loop().getaddrinfo(
                host, 443, type=socket.SOCK_STREAM
            )
        else:
            infos = await resolver(host)
    except OSError:
        return False
    addresses = {info[4][0] for info in infos}
    return bool(addresses) and all(
        not _is_internal_address(address) for address in addresses
    )


class DeepalIntlClient:
    """Asynchronous client for the Deepal international email login flow."""

    def __init__(
        self,
        country: str = DEFAULT_COUNTRY,
        language: str = DEFAULT_LANGUAGE,
        app_version: str = INTL_APP_VERSION,
        app_type: str = INTL_APP_TYPE,
        device_type: str = INTL_DEVICE_TYPE,
        os_version: str = INTL_OS_VERSION,
        tsp_token_source: str = "access",
        environment: str = DEFAULT_INTL_ENVIRONMENT,
        mqtt_client_id: Optional[str] = None,
        mqtt_username: Optional[str] = None,
        mqtt_keepalive: Optional[float] = None,
        mqtt_clean_start: bool = True,
        mqtt_tls_insecure: bool = False,
        mqtt_sda_probe_grace: float = MQTT_SDA_PROBE_GRACE,
        mqtt_exchange_timeout: Optional[float] = None,
        mqtt_wake_timeout: Optional[float] = None,
        mqtt_token_ttl: float = INTL_MQTT_TOKEN_TTL_SECONDS,
        mqtt_config_ttl: float = INTL_MQTT_CONFIG_TTL_SECONDS,
        device_id: Optional[str] = None,
        private_key_pem: Optional[str] = None,
        public_key: Optional[str] = None,
        base_url: Optional[str] = None,
        ca_base_url: Optional[str] = None,
        sda_base_url: Optional[str] = None,
        enable_api_logging: bool = False,
        signing_policy: str = SIGNING_POLICY_APP,
        httpx_client: Optional[httpx.AsyncClient] = None,
        on_exchange: Optional[Callable[[dict[str, Any]], None]] = None,
    ):
        if signing_policy not in SIGNING_POLICIES:
            supported = ", ".join(SIGNING_POLICIES)
            raise ValueError(
                f"Unknown signing policy {signing_policy!r}; supported: {supported}."
            )
        environment_config = get_intl_environment(environment)
        self.country = country
        self.language = language
        self.app_version = app_version
        self.app_type = app_type
        self.device_type = device_type
        self.os_version = os_version
        self.tsp_token_source = tsp_token_source
        self.environment = environment_config.id
        self.app_id = environment_config.app_id
        self._intl_path_prefix = environment_config.intl_path_prefix
        self.mqtt_client_id = mqtt_client_id
        self.mqtt_username = mqtt_username
        self.mqtt_keepalive = mqtt_keepalive
        self.mqtt_clean_start = mqtt_clean_start
        self.mqtt_tls_insecure = mqtt_tls_insecure
        self.mqtt_sda_probe_grace = mqtt_sda_probe_grace
        self.mqtt_exchange_timeout = mqtt_exchange_timeout
        self.mqtt_wake_timeout = mqtt_wake_timeout
        self.mqtt_token_ttl = mqtt_token_ttl
        self.mqtt_config_ttl = mqtt_config_ttl
        self._mqtt_token: Optional[_MqttToken] = None
        self._mqtt_token_expires_at = 0.0
        self._mqtt_configs: dict[str, tuple[dict[str, Any], float]] = {}
        # SUBSCRIBE uses packet id 1; publishes start at 2 and must not reuse
        # an identifier within the same session.
        self._mqtt_packet_id = 2
        self.last_mqtt_exchange: Optional[MqttExchangeResult] = None
        self.device_id = device_id or secrets.token_hex(16)
        self.base_url = (base_url or environment_config.intl_base_url).rstrip("/")
        self.ca_base_url = (ca_base_url or environment_config.ca_base_url).rstrip("/")
        self.sda_base_url = (
            sda_base_url or environment_config.sda_base_url
        ).rstrip("/")
        self.enable_api_logging = enable_api_logging
        self.on_exchange = on_exchange
        self.signing_policy = signing_policy
        self.access_token: Optional[str] = None
        self.refresh_token: Optional[str] = None
        self.cac_token: Optional[str] = None
        self.access_token_expires_at: Optional[int] = None
        self.user_id: Optional[str] = None
        self.ca_user_id: Optional[str] = None
        self.cac_user_id: Optional[str] = None
        # Account id the MQTT path uses while the login omits ``userId``.
        self._mqtt_user_id: Optional[str] = None
        self._mqtt_user_id_confirmed = False
        self._mqtt_rejected_user_id: Optional[str] = None
        # ``_mqtt_login`` counts logins; ``_mqtt_identity`` also counts every
        # rejected or confirmed id, to discard token answers that arrive late.
        self._mqtt_login = 0
        self._mqtt_identity = 0
        self.control_pin: Optional[str] = None
        self.location_enabled = False
        self.rc_token: Optional[str] = None
        self.public_key: Optional[str] = public_key
        self.private_key_pem: Optional[str] = private_key_pem
        self._external_client = httpx_client is not None
        self._client: Optional[httpx.AsyncClient] = httpx_client
        self._client_lock = asyncio.Lock()
        self._refresh_lock = asyncio.Lock()
        # Serializes control-PIN exchanges so concurrent commands share one
        # fresh rcToken instead of clearing each other's token.
        self._rc_token_lock = asyncio.Lock()
        # One-shot exchanges queue here before they take the transport lock,
        # so a second one-shot waits for the first one instead of giving up
        # after the short wait meant for a connecting live session.
        self._mqtt_oneshot_lock = asyncio.Lock()
        # The MQTT transport lock: only its holder may open a broker session
        # with the account identity. The live session holds it while it
        # connects and releases it once connected; a one-shot exchange and the
        # TLV probe hold it for their whole session. A one-shot acquires it,
        # checks the live session and delegates instead of opening a second
        # socket.
        self._live_mqtt_lock = asyncio.Lock()
        self.mqtt_session: Optional[Any] = None
        self._mqtt_ssl_context_cached: Optional[ssl.SSLContext] = None
        self._mqtt_ssl_context_insecure: Optional[bool] = None
        self._mqtt_ssl_context_lock = asyncio.Lock()
        self._last_refresh_attempt_at: Optional[float] = None
        self._refresh_attempt_sequence = 0
        self._refresh_attempt_error: Optional[BaseException] = None
        self._last_refresh_kept_token = False

    @property
    def timeout(self) -> float:
        """Return the fixed HTTP timeout bound (30 seconds)."""
        return HTTP_TIMEOUT_SECONDS

    @property
    def mqtt_keepalive(self) -> float:
        """Return the effective MQTT keepalive (50 s when unset)."""
        return self._mqtt_keepalive

    @mqtt_keepalive.setter
    def mqtt_keepalive(self, value: Optional[float]) -> None:
        """Set the keepalive and remember whether it was an explicit override."""
        self._mqtt_keepalive = (
            MQTT_DEFAULT_KEEPALIVE if value is None else float(value)
        )
        self._mqtt_keepalive_override = value is not None

    async def _http_client(self) -> httpx.AsyncClient:
        """Return the managed HTTP client, creating it outside the event loop."""
        if self._client is None:
            async with self._client_lock:
                if self._client is None:
                    self._client = await asyncio.to_thread(
                        httpx.AsyncClient, timeout=HTTP_TIMEOUT_SECONDS
                    )
        return self._client

    async def close(self) -> None:
        """Stop the live MQTT session and close the managed HTTP client."""
        session = self.mqtt_session
        self.mqtt_session = None
        if session is not None:
            try:
                await session.stop()
            except Exception as err:  # noqa: BLE001 - close must continue
                logger.debug("Deepal live MQTT session stop failed: %s", err)
        if self._external_client or self._client is None:
            return
        if not self._client.is_closed:
            await self._client.aclose()

    async def __aenter__(self) -> "DeepalIntlClient":
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        await self.close()

    def _emit_exchange(self, event: dict[str, Any]) -> None:
        """Deliver one structured exchange event to the optional callback."""
        callback = getattr(self, "on_exchange", None)
        if callback is None:
            return
        try:
            callback(event)
        except Exception:  # noqa: BLE001 - diagnostics must never break a call
            logger.exception("Deepal exchange callback failed")

    def _emit_mqtt(self, event: str, **data: Any) -> None:
        """Deliver one MQTT event with the common envelope."""
        self._emit_exchange(
            {
                "ts": datetime.now(UTC).isoformat(),
                "kind": "mqtt",
                "event": event,
                **data,
            }
        )

    @staticmethod
    def _strip_pem_armor(pem: str) -> str:
        """Return a PEM body without its armor marker lines.

        Only lines that start with the ``-----`` marker are removed. Filtering
        by substring would drop random base64 body lines that contain
        ``BEGIN``/``END`` and register a broken login key.
        """
        return "\n".join(
            line for line in pem.splitlines() if not line.startswith("-----")
        ) + "\n"

    @staticmethod
    def _public_body(public_key: rsa.RSAPublicKey) -> str:
        """Render an RSA public key as the app ``pubKey`` body."""
        public_pem = public_key.public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode()
        return DeepalIntlClient._strip_pem_armor(public_pem)

    @staticmethod
    def generate_login_keypair() -> tuple[str, str]:
        """Generate the RSA keypair used for the login pubKey field."""
        key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
        private_pem = key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode()
        return private_pem, DeepalIntlClient._public_body(key.public_key())

    @staticmethod
    def public_key_body_from_private(private_key_pem: str) -> str:
        """Derive the app ``pubKey`` body from a stored login private PEM."""
        private_key = serialization.load_pem_private_key(
            private_key_pem.encode(), password=None
        )
        return DeepalIntlClient._public_body(private_key.public_key())

    def set_login_keypair(
        self, private_key_pem: str, public_key: Optional[str] = None
    ) -> str:
        """Restore the persisted login keypair on this client.

        Stores the private PEM and resolves the app ``pubKey`` body: the
        provided public key when given, otherwise the public key derived from
        the private PEM. The private key is parsed even when the caller brings
        a public key, so an unusable stored key fails here instead of every
        command. The client is only updated once the parse succeeds. Returns
        the resolved public key body.
        """
        if not private_key_pem:
            raise ValueError("private_key_pem is required.")
        derived_public_key = self.public_key_body_from_private(private_key_pem)
        self.private_key_pem = private_key_pem
        self.public_key = public_key or derived_public_key
        return self.public_key

    @staticmethod
    def encrypt_request_value(value: str) -> str:
        """Encrypt a sensitive value with the app RSA public key (PKCS#1 v1.5)."""
        public_key = serialization.load_der_public_key(
            base64.b64decode(REQUEST_ENCRYPTION_PUBLIC_KEY)
        )
        ciphertext = public_key.encrypt(value.encode(), padding.PKCS1v15())
        return base64.b64encode(ciphertext).decode()

    def _get_headers(self) -> dict[str, str]:
        headers = {
            "appid": self.app_id,
            "language": self.language,
            "appversion": self.app_version,
            "apptype": self.app_type,
            "devicetype": self.device_type,
            "deviceid": self.device_id,
            "selectcountry": self.country,
            "x-os-version": self.os_version,
            "accept-language": self.language,
            "content-type": "application/json; charset=UTF-8",
            "user-agent": INTL_USER_AGENT,
        }
        if self.access_token:
            headers["authorization"] = self._authorization_value()
            tsp_value = {
                "access": self.access_token,
                "cac": self.cac_token,
                "cac_user_id": self.cac_user_id,
                "ca_user_id": self.ca_user_id,
            }.get(self.tsp_token_source, self.access_token)
            if tsp_value:
                headers["X-Tsp-User-Token"] = tsp_value
                headers["X-VCS-User-Token"] = tsp_value
        return headers

    def _authorization_value(self) -> str:
        if self.cac_token and "|" not in self.access_token:
            return f"{self.access_token}|{self.cac_token}"
        return self.access_token

    async def _request(
        self,
        path: str,
        json_data: Optional[dict[str, Any]] = None,
        auth_required: bool = False,
        base_url: Optional[str] = None,
        *,
        method: str = "POST",
        query: Optional[dict[str, Any]] = None,
        redact_response: Optional[Callable[[Any], Any]] = None,
    ) -> Any:
        """Perform an HTTP request against the international gateway.

        ``redact_response`` masks the response body before it reaches the
        exchange callback or the API log; the returned data is not affected.
        """
        if auth_required and not self.access_token:
            raise DeepalAuthError("Access token is required for this operation.")

        if self._intl_path_prefix != "/intl-app-gw" and path.startswith(
            "/intl-app-gw"
        ):
            path = self._intl_path_prefix + path[len("/intl-app-gw") :]
        url = f"{base_url or self.base_url}{path}" if path.startswith("/") else path
        body = json.dumps(json_data or {}, separators=(",", ":"), ensure_ascii=False)
        headers = self._get_headers()
        if base_url and base_url.rstrip("/") == self.sda_base_url:
            # The SDA gateway expects the login token without the "Bearer "
            # prefix (verified against the official app; the intl hosts keep
            # the prefixed value in Authorization) and answers with a body that
            # only decodes when compression is disabled.
            sda_token = (self.access_token or "").removeprefix("Bearer ").strip()
            if sda_token:
                headers["X-Tsp-User-Token"] = sda_token
            headers["Accept-Encoding"] = "identity"
        if self.enable_api_logging:
            logger.warning(
                "Deepal API request path=%s headers=%s payload=%s",
                path,
                safe_headers(headers),
                redact_for_log(json_data or {}),
            )

        started = time.monotonic()

        exchange_id = new_exchange_id()
        shown = redact_response or (lambda value: value)

        def _event(event: str, **fields: Any) -> dict[str, Any]:
            return rest_event(
                event,
                "intl",
                exchange_id=exchange_id,
                method=method.upper(),
                path=path,
                url=url,
                query=query,
                request=json_data,
                headers=headers,
                **fields,
            )

        try:
            http_client = await self._http_client()
            if method.upper() == "GET":
                response = await http_client.request(
                    method="GET",
                    url=url,
                    params=query,
                    headers=headers,
                    timeout=HTTP_TIMEOUT_SECONDS,
                )
            else:
                response = await http_client.request(
                    method=method.upper(),
                    url=url,
                    content=body,
                    headers=headers,
                    timeout=HTTP_TIMEOUT_SECONDS,
                )
        except httpx.RequestError as exc:
            self._emit_exchange(
                _event(
                    "error",
                    error=str(exc),
                    duration_ms=round((time.monotonic() - started) * 1000, 1),
                )
            )
            logger.error("Network error requesting %s: %s", url, exc)
            raise DeepalConnectionError(f"Failed to connect to Deepal API: {exc}") from exc

        if response.status_code == 429:
            self._emit_exchange(
                _event(
                    "response",
                    status=response.status_code,
                    response=shown(error_body(response)),
                    duration_ms=round((time.monotonic() - started) * 1000, 1),
                )
            )
            raise DeepalRateLimitError(
                "Deepal rate limit: HTTP 429.",
                status_code=429,
                retry_after=parse_retry_after(response.headers.get("Retry-After")),
            )

        if response.status_code in (401, 403):
            self._emit_exchange(
                _event(
                    "response",
                    status=response.status_code,
                    response=shown(error_body(response)),
                    duration_ms=round((time.monotonic() - started) * 1000, 1),
                )
            )
            raise DeepalAuthError(
                f"Authentication failed with HTTP {response.status_code}."
            )

        try:
            payload: Any = response.json()
            response_body: Any = payload
            invalid_json = False
        except ValueError:
            payload = None
            response_body = error_body(response)
            invalid_json = True

        self._emit_exchange(
            _event(
                "response",
                status=response.status_code,
                response=shown(response_body),
                error="invalid_json" if invalid_json else None,
                duration_ms=round((time.monotonic() - started) * 1000, 1),
            )
        )

        # The PIN status is the first car-control call of a PIN exchange; on
        # Latin America any 404 there, JSON or not, means there is no service.
        if (
            response.status_code == 404
            and self.environment == LATAM_INTL_ENVIRONMENT
            and path == INTL_GET_SECURITY_CODE_STATUS
        ):
            raise DeepalRouteNotFoundError(
                "No remote control route: HTTP 404", status_code=404
            )

        if invalid_json:
            error_type = DeepalAPIError
            if (
                response.status_code == 404
                and self.environment == LATAM_INTL_ENVIRONMENT
                and path.startswith(INTL_CAR_CONTROL_PREFIX)
            ):
                error_type = DeepalRouteNotFoundError
            raise error_type(
                f"Invalid JSON response: {response.text[:200]}",
                status_code=response.status_code,
            )

        if not isinstance(payload, dict):
            raise DeepalAPIError(
                f"Unexpected Deepal response: {type(payload).__name__}",
                status_code=response.status_code,
            )

        if self.enable_api_logging:
            logger.warning(
                "Deepal API response path=%s status=%s body=%s",
                path,
                response.status_code,
                redact_for_log(shown(payload)),
            )

        code = payload.get("code")
        # Error envelopes: ``success: false``, any non-2xx status, or a body
        # without the ``success`` flag (the China SDA convention) whose code is
        # an authentication failure. Other flagless codes are not treated as
        # errors, because the SDA bootstrap answers succeed without the flag.
        flagless_auth_failure = (
            "success" not in payload
            and code is not None
            and _auth_failure_class(code) is not None
        )
        if (
            payload.get("success") is False
            or not response.is_success
            or flagless_auth_failure
        ):
            msg = payload.get("msg") or payload.get("message") or f"HTTP {response.status_code}"
            if str(code) == "CAC_1_1_01_033":
                raise DeepalRateLimitError(
                    f"Deepal rate limit: {code} {msg}",
                    status_code=response.status_code,
                    code=code,
                )
            if str(code) == "HW_1_1_01_047":
                raise DeepalRateLimitError(
                    f"Too many control-code attempts ({code}); wait for the lockout "
                    "to expire or reset the PIN in the My Changan app.",
                    status_code=response.status_code,
                    code=code,
                )
            if str(code) in ("HW_1_1_01_073", "HW_1_1_01_074"):
                state = (
                    "the control code expired"
                    if str(code) == "HW_1_1_01_073"
                    else "no control code is set"
                )
                raise DeepalCommandAuthError(
                    f"Remote control unavailable: {state}; set or reset the PIN in "
                    "the My Changan app."
                )
            if str(code) == "COMMON_1_1_01_001" and path.endswith("/serial-no/get"):
                raise DeepalCommandAuthError(
                    "Remote command signing was rejected; log in again to register "
                    "a new command-signing key."
                )
            auth_error = _auth_failure_class(code, msg)
            if auth_error is not None:
                raise auth_error(f"Authentication failed: {code} {msg}")
            detail = f"{code} {msg}" if code is not None else msg
            raise DeepalAPIError(
                f"API Error: {detail}",
                status_code=response.status_code,
                code=code,
            )


        return payload.get("data")

    def _ensure_pub_key(self, pub_key: Optional[str] = None) -> str:
        """Resolve the login ``pubKey`` without replacing stored key material.

        Order: the caller-provided key for this login, the client's public key,
        the public key derived from a stored private key, and only then a new
        keypair. A stored private key is never replaced while only the public
        half is missing.
        """
        if pub_key:
            return pub_key
        if self.public_key:
            return self.public_key
        if self.private_key_pem:
            self.public_key = self.public_key_body_from_private(self.private_key_pem)
            return self.public_key
        self.private_key_pem, self.public_key = self.generate_login_keypair()
        return self.public_key

    def _store_tokens(self, data: Any) -> AuthToken:
        if not isinstance(data, dict) or not data.get("token"):
            raise DeepalAuthError("Login response did not contain an access token.")

        self.access_token = str(data["token"])
        self.refresh_token = _text(data.get("refreshToken"))
        self.cac_token = _text(data.get("cacToken"))
        self.access_token_expires_at = self._jwt_expiry(self.access_token)
        self.user_id = _text(data.get("userId"))
        self.ca_user_id = _text(data.get("caUserId"))
        self.cac_user_id = _text(data.get("cacUserId"))
        self._mqtt_user_id = None
        self._mqtt_user_id_confirmed = False
        self._mqtt_login += 1
        self._mqtt_identity += 1
        # A login may switch accounts: the command token and the MQTT
        # credentials of the previous session must not be reused.
        self.rc_token = None
        self._invalidate_mqtt_token()
        self._invalidate_mqtt_config()
        self._log_session_fields()

        return AuthToken(
            access_token=self.access_token,
            refresh_token=self.refresh_token,
            cac_token=self.cac_token,
            ca_user_id=self.ca_user_id,
            cac_user_id=self.cac_user_id,
            user_id=self.user_id,
        )

    def _log_session_fields(self) -> None:
        """Log which session fields are present, never their values."""
        logger.debug(
            "Deepal session fields present: token=%s refreshToken=%s cacToken=%s "
            "userId=%s caUserId=%s cacUserId=%s",
            bool(self.access_token),
            bool(self.refresh_token),
            bool(self.cac_token),
            bool(self.user_id),
            bool(self.ca_user_id),
            bool(self.cac_user_id),
        )

    def _current_auth_token(self) -> AuthToken:
        """Return the current session as an ``AuthToken``.

        Omitted fields keep the previous value; ``user_id`` is included so a
        refresh response without ``userId`` does not drop the stored one.
        """
        return AuthToken(
            access_token=self.access_token or "",
            refresh_token=self.refresh_token,
            cac_token=self.cac_token,
            ca_user_id=self.ca_user_id,
            cac_user_id=self.cac_user_id,
            user_id=self.user_id,
        )

    def _refresh_is_throttled(self) -> bool:
        """Return whether the last automatic attempt is inside the app window."""
        if self._last_refresh_attempt_at is None:
            return False
        elapsed = time.monotonic() - self._last_refresh_attempt_at
        return elapsed < INTL_REFRESH_THROTTLE_SECONDS

    async def request_email_code(self, email: str) -> None:
        """Request an email login verification code."""
        await self._request(
            INTL_SEND_EMAIL_CODE,
            json_data={
                "type": "0",
                "email": self.encrypt_request_value(email),
            },
        )

    async def login_with_email_code(
        self,
        email: str,
        code: str,
        sales_country: Optional[str] = None,
        pub_key: Optional[str] = None,
    ) -> AuthToken:
        """Login with an email verification code and return the account tokens."""
        data = await self._request(
            INTL_LOGIN_BY_EMAIL_CODE,
            json_data={
                "authCode": code,
                "salesCountry": sales_country or self.country,
                "email": self.encrypt_request_value(email),
                "pubKey": self._ensure_pub_key(pub_key),
            },
        )
        return self._store_tokens(data)

    async def login_with_email_password(
        self,
        email: str,
        password: str,
        sales_country: Optional[str] = None,
        pub_key: Optional[str] = None,
    ) -> AuthToken:
        """Login with an email and password (experiment E12, unverified body).

        The route is recovered from ``LoginApi.emailLoginByPwd``, but the app
        method body is VMP-extracted, so the request field names are modeled on
        the sibling verification-code flow. The email and password are
        RSA-encrypted with the app public key.
        """
        data = await self._request(
            INTL_LOGIN_BY_EMAIL_PASSWORD,
            json_data={
                "salesCountry": sales_country or self.country,
                "email": self.encrypt_request_value(email),
                "password": self.encrypt_request_value(password),
                "pubKey": self._ensure_pub_key(pub_key),
            },
        )
        return self._store_tokens(data)

    async def request_sms_code(self, phone: str, country_code: str) -> None:
        """Request an SMS login verification code."""
        await self._request(
            INTL_SEND_SMS_CODE,
            json_data={
                "countryCode": _normalize_country_code(country_code),
                "mobile": self.encrypt_request_value(_normalize_phone(phone)),
            },
        )

    async def login_with_sms_code(
        self,
        phone: str,
        code: str,
        country_code: str,
        sales_country: Optional[str] = None,
        pub_key: Optional[str] = None,
    ) -> AuthToken:
        """Login with an SMS verification code and return the account tokens."""
        dial_code = _normalize_country_code(country_code)
        mobile = _normalize_phone(phone)
        data = await self._request(
            INTL_LOGIN_BY_MOBILE_CODE,
            json_data={
                "authCode": code,
                "countryCode": dial_code,
                "mobile": self.encrypt_request_value(mobile),
                "salesCountry": sales_country or self.country,
                "pubKey": self._ensure_pub_key(pub_key),
            },
        )
        return self._store_tokens(data)

    async def login_with_password(
        self,
        phone: str,
        password: str,
        country_code: str,
        sales_country: Optional[str] = None,
        pub_key: Optional[str] = None,
    ) -> AuthToken:
        """Login with a mobile number and password (experiment E13, unverified).

        The route is recovered from ``LoginApi.loginByPwd``, but the app method
        body is VMP-extracted, so the request field names are modeled on the
        sibling verification-code flow. Phone validation is shared with the SMS
        flow; the mobile and password are RSA-encrypted with the app public key.
        """
        dial_code = _normalize_country_code(country_code)
        mobile = _normalize_phone(phone)
        data = await self._request(
            INTL_LOGIN_BY_MOBILE_PASSWORD,
            json_data={
                "countryCode": dial_code,
                "mobile": self.encrypt_request_value(mobile),
                "password": self.encrypt_request_value(password),
                "salesCountry": sales_country or self.country,
                "pubKey": self._ensure_pub_key(pub_key),
            },
        )
        return self._store_tokens(data)

    async def logout(self) -> None:
        """Terminate the session (experiment E14, unverified response).

        Posts to ``INTL_LOGOUT`` with the session headers and clears the local
        access, refresh, CAC and control tokens afterwards, even when the
        remote call fails. Does nothing without an access token.
        """
        if not self.access_token:
            return
        # Holding the refresh lock lets an in-flight refresh finish first, so
        # it cannot store new tokens after the session was cleared.
        async with self._refresh_lock:
            if not self.access_token:
                return
            try:
                await self._request(INTL_LOGOUT, json_data={}, auth_required=True)
            except DeepalError as exc:
                logger.warning(
                    "Deepal logout failed (%s); clearing the local session anyway", exc
                )
            finally:
                self.access_token = None
                self.refresh_token = None
                self.cac_token = None
                self.rc_token = None
                self.access_token_expires_at = None
                self._invalidate_mqtt_token()
                self._invalidate_mqtt_config()

    @staticmethod
    def _jwt_expiry(token: Optional[str]) -> Optional[int]:
        """Return the ``exp`` claim of a JWT access token, if present."""
        if not token or token.count(".") < 2:
            return None
        try:
            payload_b64 = token.split(".")[1]
            payload_b64 += "=" * (-len(payload_b64) % 4)
            payload = json.loads(base64.urlsafe_b64decode(payload_b64))
            exp = payload.get("exp")
            return int(exp) if exp is not None else None
        except (ValueError, TypeError):
            return None

    def access_token_expires_soon(self, margin_seconds: int = 300) -> bool:
        """Return whether the access token expires within the margin."""
        if self.access_token_expires_at is None and self.access_token:
            self.access_token_expires_at = self._jwt_expiry(self.access_token)
        if self.access_token_expires_at is None:
            return False
        return time.time() >= self.access_token_expires_at - margin_seconds

    async def refresh_tokens(
        self, force: bool = False, rejected_token: Optional[str] = None
    ) -> AuthToken:
        """Refresh the international session tokens.

        Periodic attempts are throttled with the app's monotonic 30-minute
        window and serialized with a per-client lock, so concurrent callers
        cause at most one request in flight and share its outcome. A refresh
        justified by the access token JWT ``exp``, or an explicit ``force`` for
        an authentication rejection, bypasses the throttle.

        ``rejected_token`` is the access token the failed call was sent with.
        When the session already holds another token (a concurrent caller
        refreshed it after that call went out), the current session is
        returned without a request, so a late rejection cannot force a second
        refresh of a fresh session. Callers should treat a returned token that
        differs from ``rejected_token`` as refreshed.
        """
        if not self.refresh_token:
            raise DeepalAuthError("No refresh token is available.")

        seen_attempt = self._refresh_attempt_sequence
        async with self._refresh_lock:
            if not self.refresh_token:
                raise DeepalAuthError("No refresh token is available.")
            if (
                rejected_token is not None
                and self.access_token
                and self.access_token != rejected_token
            ):
                return self._current_auth_token()
            if self._refresh_attempt_sequence != seen_attempt:
                if self._refresh_attempt_error is not None:
                    raise self._refresh_attempt_error
                return self._current_auth_token()
            return await self._refresh_tokens_locked(force=force)

    async def _refresh_tokens_locked(self, force: bool = False) -> AuthToken:
        """Run one refresh attempt while holding the per-client lock."""
        if (
            not force
            and self._refresh_is_throttled()
            and (
                not self.access_token_expires_soon()
                or self._last_refresh_kept_token
            )
        ):
            logger.info(
                "Deepal refresh throttled by the app window (%.0f s); keeping the "
                "current session",
                INTL_REFRESH_THROTTLE_SECONDS,
            )
            return self._current_auth_token()

        # The attempt is recorded before the request, so failures occupy the
        # window for reactive attempts too, like the app interceptor does.
        self._last_refresh_attempt_at = time.monotonic()
        self._refresh_attempt_error = None
        previous_access_token = self.access_token
        try:
            data = await self._request(
                INTL_REFRESH_TOKEN,
                json_data={"refreshToken": self.refresh_token},
            )

            if not isinstance(data, dict) or not data.get("token"):
                raise DeepalAuthError(
                    "Refresh response did not contain an access token."
                )

            self.access_token = str(data["token"])
            self.refresh_token = _text(data.get("refreshToken")) or self.refresh_token
            self.cac_token = _text(data.get("cacToken")) or self.cac_token
            self.access_token_expires_at = self._jwt_expiry(self.access_token)
            self.user_id = _text(data.get("userId")) or self.user_id
            self.ca_user_id = _text(data.get("caUserId")) or self.ca_user_id
            self.cac_user_id = _text(data.get("cacUserId")) or self.cac_user_id
            self._log_session_fields()
            self._invalidate_mqtt_token()

            rotated = self.access_token != previous_access_token
            self._last_refresh_kept_token = not rotated
            if data.get("cacToken"):
                logger.info("Deepal token refresh returned a new CAC token")
            elif rotated:
                logger.warning(
                    "Deepal token refresh did not return a new CAC token; the CA/MQTT "
                    "bootstrap keeps the previous one"
                )
            else:
                logger.debug(
                    "Deepal token refresh kept the current access token; keeping "
                    "the session"
                )

            token = self._current_auth_token()
        except Exception as exc:
            self._refresh_attempt_sequence += 1
            self._refresh_attempt_error = exc
            raise
        else:
            self._refresh_attempt_sequence += 1
            return token

    async def get_vehicles(self) -> list[Vehicle]:
        """Fetch the account vehicles from the international gateway.

        An unusable payload returns an empty list and entries without a usable
        vehicle identifier are skipped, so a transient shape change cannot raise
        a non-SDK exception or create a vehicle with an empty id. The
        coordinator keeps the current vehicles when the list is empty.
        """
        data = await self._request(INTL_GET_MY_CARS, auth_required=True)
        if isinstance(data, list):
            items: Any = data
        elif isinstance(data, dict):
            items = data.get("list", [])
        else:
            items = []
        if not isinstance(items, list):
            items = []

        vehicles = []
        for item in items:
            if not isinstance(item, dict):
                continue
            car_id = item.get("carId") or item.get("car_id")
            if not car_id:
                continue
            vehicles.append(
                Vehicle(
                    car_id=str(car_id),
                    vin=_text(item.get("vin")) or "",
                    series_name=_text(
                        item.get("seriesName") or item.get("series_name")
                    ),
                    series_code=_text(
                        item.get("seriesCode") or item.get("series_code")
                    ),
                    model_name=_text(
                        item.get("modelName") or item.get("model_name")
                    ),
                    model_code=_text(
                        item.get("modelCode") or item.get("model_code")
                    ),
                    car_name=_text(item.get("nickName") or item.get("carName")),
                    license_plate=_text(
                        item.get("licensePlate") or item.get("plateNumber")
                    ),
                    thumbnail_url=_text(
                        item.get("imgUrl")
                        or item.get("vehicleImageUrl")
                        or item.get("imageUrl")
                        or item.get("carImageUrl")
                        or item.get("modelImageUrl")
                    ),
                    car_platform=_as_int(
                        item.get("carPlatform")
                        if item.get("carPlatform") is not None
                        else item.get("car_platform")
                    ),
                    protocol_type=_text(
                        item.get("protocolType") or item.get("protocol_type")
                    ),
                    drive_seat_position=_text(
                        item.get("driveSeatPosition")
                        or item.get("drive_seat_position")
                    ),
                )
            )
        return vehicles

    async def get_vehicle_model(
        self, vehicle_id: str, car_platform: Optional[int] = None
    ) -> VehicleModelAsset:
        """Fetch the official layered model descriptor of a vehicle.

        The official app asks ``intl-app-user/api/car/get-vehicle-model`` for a
        ZIP URL and MD5. The app sends the vehicle identifier and the platform
        value it got from the vehicle list. The body was confirmed against a
        live S05 BEV session on 2026-10-21: ``carId`` plus ``carPlatform`` 2 is
        accepted and returns the layered ZIP. When the caller does not know the
        platform, only the vehicle identifier is sent instead of inventing a
        value.
        """
        body: dict[str, Any] = {"carId": vehicle_id}
        if car_platform is not None:
            body["carPlatform"] = car_platform

        data = await self._request(
            INTL_GET_VEHICLE_MODEL, json_data=body, auth_required=True
        )
        if not isinstance(data, dict):
            raise DeepalAPIError(
                "Vehicle model response did not contain a descriptor object."
            )

        model_url = data.get("modelUrl") or data.get("model_url")
        if not isinstance(model_url, str) or not model_url.strip():
            raise DeepalAPIError(
                "Vehicle model response did not contain a modelUrl."
            )

        md5 = data.get("md5") or data.get("MD5")
        return VehicleModelAsset(
            model_url=model_url.strip(),
            md5=str(md5).strip() if md5 else None,
        )

    async def download_vehicle_model_archive(
        self, vehicle_id: str, car_platform: Optional[int] = None
    ) -> bytes:
        """Download the official layered model ZIP and verify its checksum.

        The descriptor URL is treated as untrusted: only HTTPS is accepted,
        redirects are not followed and the bytes must match the advertised MD5
        before they are returned. The archive is returned raw; extracting it is
        the caller's responsibility.
        """
        asset = await self.get_vehicle_model(vehicle_id, car_platform)
        try:
            parsed_url = urlsplit(asset.model_url)
            hostname = parsed_url.hostname
        except ValueError as exc:
            raise DeepalAPIError(
                "Vehicle model URL is malformed; refusing to download it."
            ) from exc
        if parsed_url.scheme != "https" or not hostname:
            raise DeepalAPIError(
                "Vehicle model URL is not HTTPS; refusing to download it."
            )
        if not await _async_host_is_public(hostname):
            raise DeepalAPIError(
                "Vehicle model URL points to a local or internal host; "
                "refusing to download it."
            )

        started = time.monotonic()

        exchange_id = new_exchange_id()

        def _event(event: str, **fields: Any) -> dict[str, Any]:
            return rest_event(
                event,
                "intl",
                exchange_id=exchange_id,
                method="GET",
                path=asset.model_url,
                url=asset.model_url,
                vehicle_id=vehicle_id,
                **fields,
            )

        try:
            http_client = await self._http_client()
            response = await http_client.get(
                asset.model_url,
                timeout=VEHICLE_MODEL_DOWNLOAD_TIMEOUT,
                follow_redirects=False,
                headers={"accept": "application/zip, application/octet-stream, */*"},
            )
        except httpx.RequestError as exc:
            self._emit_exchange(
                _event(
                    "error",
                    error=str(exc),
                    duration_ms=round((time.monotonic() - started) * 1000, 1),
                )
            )
            logger.error(
                "Network error downloading vehicle model for %s: %s",
                mask_identifier(vehicle_id),
                exc,
            )
            raise DeepalConnectionError(
                f"Failed to download the vehicle model archive: {exc}"
            ) from exc

        if response.is_redirect:
            self._emit_exchange(
                _event(
                    "response",
                    status=response.status_code,
                    bytes=len(response.content),
                    error="redirect",
                    duration_ms=round((time.monotonic() - started) * 1000, 1),
                )
            )
            raise DeepalAPIError(
                "Vehicle model download returned a redirect; refusing to follow it."
            )
        status_error = _http_status_error(
            response,
            f"Vehicle model download failed with HTTP {response.status_code}.",
        )
        if status_error is not None:
            self._emit_exchange(
                _event(
                    "response",
                    status=response.status_code,
                    bytes=len(response.content),
                    duration_ms=round((time.monotonic() - started) * 1000, 1),
                )
            )
            raise status_error

        content = response.content
        if asset.md5:
            actual = hashlib.md5(content).hexdigest()
            if actual.lower() != asset.md5.lower():
                self._emit_exchange(
                    _event(
                        "response",
                        status=response.status_code,
                        bytes=len(content),
                        error="checksum_mismatch",
                        duration_ms=round((time.monotonic() - started) * 1000, 1),
                    )
                )
                raise DeepalAPIError(
                    "Vehicle model archive checksum mismatch: "
                    f"expected {asset.md5}, got {actual}."
                )

        self._emit_exchange(
            _event(
                "response",
                status=response.status_code,
                bytes=len(content),
                duration_ms=round((time.monotonic() - started) * 1000, 1),
            )
        )
        return content

    async def get_vehicle_capabilities(
        self, vehicle_id: str, vin: Optional[str] = None
    ) -> Optional[VehicleCapabilities]:
        """Fetch the per-vehicle function configuration, or None when unavailable.

        The app uses this server-side list to decide which controls a vehicle
        supports (seat ventilation, roof, ...). The request body key was not
        recovered from the DEX (the builder is VMP-extracted), so the known
        candidates are tried in order. Any failure is non-fatal: callers fall
        back to their generic behavior.
        """
        candidates: list[dict[str, Any]] = [
            # The Spanish backend answers this body; "carId" is rejected, so
            # it is only a fallback (verified by upstream dec_deepal 2.0.0b3).
            {"vehicleId": vehicle_id},
            {"carId": vehicle_id},
        ]
        if vin:
            candidates.append({"vin": vin})

        for body in candidates:
            try:
                data = await self._request(
                    INTL_GET_FUNCTION_CONFIG, json_data=body, auth_required=True
                )
            except DeepalRateLimitError as exc:
                logger.warning(
                    "Vehicle capabilities request was rate limited; skipping: %s", exc
                )
                return None
            except DeepalAuthError as exc:
                logger.debug("Vehicle capabilities authentication failed: %s", exc)
                return None
            except DeepalAPIError as exc:
                logger.debug(
                    "Vehicle capabilities body %s was rejected: %s",
                    next(iter(body)),
                    exc,
                )
                continue
            except DeepalError as exc:
                logger.debug("Vehicle capabilities unavailable: %s", exc)
                return None

            codes = data.get("confList") if isinstance(data, dict) else None
            if not isinstance(codes, list):
                logger.debug(
                    "Vehicle capabilities response carried no confList: %s",
                    redact_for_log(data),
                )
                return None
            logger.debug(
                "Vehicle capabilities accepted body key=%s", next(iter(body))
            )
            return VehicleCapabilities.from_codes([str(code) for code in codes])

        logger.debug(
            "Vehicle capabilities were rejected for every known body candidate"
        )
        return None

    async def get_digital_key_support(
        self, vehicle_id: Optional[str] = None
    ) -> Optional[DigitalKeySupport]:
        """Check whether the phone is supported for the digital key.

        Read-only: queries the SDA gateway ``query-supported-featured`` endpoint
        with the account user id and the phone identity. The European gateway
        answers with a ``flag`` that selects the key scheme: 0 the Changan (CA)
        BLE key, 1 the ICCE (Huawei wallet) key, 2 the Honor key. Never raises
        for an unavailable feature; a missing user id or any request failure
        logs and returns ``None``.
        """
        if not self.user_id:
            logger.debug("Digital key support requires the account user id.")
            return None

        payload: dict[str, Any] = {
            "userId": self.user_id,
            "deviceInfo": {
                "terminal": self.device_type,
                "romVersion": self.os_version,
                "clientVersion": self.app_version,
            },
        }
        if vehicle_id:
            payload["carId"] = vehicle_id

        try:
            data = await self._request(
                INTL_CA_GET_DIGITAL_KEY_SUPPORT,
                json_data=payload,
                auth_required=True,
                base_url=self.sda_base_url,
            )
        except DeepalRateLimitError as exc:
            logger.warning(
                "Digital key support request was rate limited; skipping: %s", exc
            )
            return None
        except DeepalAuthError as exc:
            logger.debug("Digital key support authentication failed: %s", exc)
            return None
        except DeepalError as exc:
            logger.debug("Digital key support unavailable: %s", exc)
            return None

        flag = data.get("flag") if isinstance(data, dict) else None
        if not isinstance(flag, int) or isinstance(flag, bool):
            logger.debug(
                "Digital key support response carried no flag: %s", redact_for_log(data)
            )
            return None
        logger.debug("Digital key support flag=%s", flag)
        return DigitalKeySupport.from_flag(flag, raw=data)

    async def get_vehicle_authorizations(
        self, car_id: str
    ) -> Optional[VehicleAuthorizations]:
        """Fetch the per-vehicle function authorization list, or None.

        Read-only: the list tells which functions the signed-in account may use
        on the vehicle (``DigitalKey`` among them). The endpoint is not deployed
        in every region — the European SDA gateway answers 404 — in which case
        the SDK returns no authorization. The request body key was not recovered
        from the DEX (the builder is VMP-extracted), so the known candidates are
        tried in order. Any failure is non-fatal: callers fall back to their
        generic behavior.
        """
        candidates: list[dict[str, Any]] = [
            {"carId": car_id},
            {"vehicleId": car_id},
            {"userId": self.user_id, "carId": car_id},
            {"carId": car_id, "userId": self.user_id},
        ]

        empty_result: Optional[VehicleAuthorizations] = None
        for body in candidates:
            try:
                data = await self._request(
                    INTL_CA_GET_CAR_AUTH_LIST,
                    json_data=body,
                    auth_required=True,
                    base_url=self.sda_base_url,
                )
            except DeepalRateLimitError as exc:
                logger.warning(
                    "Vehicle authorization request was rate limited; skipping: %s",
                    exc,
                )
                return None
            except DeepalAuthError as exc:
                logger.debug("Vehicle authorization authentication failed: %s", exc)
                return None
            except DeepalAPIError as exc:
                logger.debug(
                    "Vehicle authorization body %s was rejected: %s",
                    next(iter(body)),
                    exc,
                )
                continue
            except DeepalError as exc:
                logger.debug("Vehicle authorizations unavailable: %s", exc)
                return None

            result = VehicleAuthorizations.from_payload(data)
            if result.raw_codes:
                logger.debug(
                    "Vehicle authorization accepted body key=%s", next(iter(body))
                )
                return result
            empty_result = result

        if empty_result is not None:
            logger.debug("Vehicle authorization response carried no function codes")
        return empty_result

    async def get_vehicle_condition(
        self,
        vehicle_id: str,
        vin: Optional[str] = None,
        *,
        model_code: Optional[str] = None,
    ) -> VehicleCondition:
        """Fetch the telemetry condition of an international vehicle.

        ``model_code`` is the vehicle model code when the caller knows it; the
        parser uses it to select the S05 REST charge rule. It is optional so
        existing callers keep the generic behavior.
        """
        criteria = {
            "seat": "1",
            "door": "1",
            "hvac": "1",
            "charge": "1",
            "lamp": "1",
            "window": "1",
            "tire": "1",
            "vehicleStatus": "1",
            "fuel": "1",
        }
        if self.location_enabled:
            criteria["location"] = "1"
        raw = await self._request(
            INTL_GET_VEHICLE_CONDITION,
            json_data={
                "vechileCriteria": criteria,
                "vehicleId": vehicle_id,
            },
            auth_required=True,
        )
        if not isinstance(raw, dict):
            raw = {}

        return self.parse_condition(
            raw, vehicle_id, vin=vin, model_code=model_code
        )

    def parse_condition(
        self,
        raw: dict[str, Any],
        vehicle_id: str,
        vin: Optional[str] = None,
        *,
        model_code: Optional[str] = None,
    ) -> VehicleCondition:
        """Map a raw condition payload into the shared vehicle model."""
        s05 = is_s05_model(model_code)
        s07 = is_s07_model(model_code)
        max_charge_current = (
            MAX_PHEV_CHARGE_CURRENT_A
            if s05 and is_phev_model(model_code)
            else MAX_CHARGE_CURRENT_A
        )
        status = raw.get("vehicleStatus") or {}
        door = raw.get("door") or {}
        hvac = raw.get("hvac") or {}
        charge = raw.get("charge") or {}
        fuel = raw.get("fuel") or {}
        tire = raw.get("tire") or {}
        seat = raw.get("seat") or {}
        window = raw.get("window") or {}
        lamp = raw.get("lamp") or {}
        warnings = raw.get("warningLights") or {}
        window_openings = raw.get("windowOpenings")
        has_window_openings = isinstance(window_openings, dict)
        if not has_window_openings:
            window_openings = {}
        plans = charge.get("chargePlanList")
        if not isinstance(plans, list):
            plans = []
        # The S05 PHEV lists plans newest first, and the official app and the
        # car show and edit only the first entry, whatever its id. The id is not
        # unique: the cloud can keep older entries with id "1" that nothing can
        # reach any more (live capture), so only the first entry counts. An entry
        # without an end time is a "continue to full charge" plan, not a stub.
        # This is only known for the PHEV, so every other model keeps the "first
        # valid plan" rule.
        phev_plans = s05 and is_phev_model(model_code)
        first_plan = plans[0] if plans and isinstance(plans[0], dict) else {}
        if phev_plans:
            charge_plan = first_plan
        else:
            charge_plan = (
                next(
                    (
                        plan
                        for plan in plans
                        if isinstance(plan, dict) and _as_int(plan.get("isValid")) == 1
                    ),
                    first_plan,
                )
                or {}
            )
        plan_valid = _as_int(charge_plan.get("isValid"))

        def _tenths(value: Any) -> Optional[float]:
            parsed = _as_float(value)
            return parsed / 10 if parsed is not None else None

        def _level(value: Any) -> Optional[int]:
            """Return a seat level within 0-3, or None when it is unknown.

            Missing values and out-of-range values (the MQTT sleep sentinel 6
            included) mean the real level is unknown, not a level; callers keep
            the last valid value instead of exposing a made-up one.
            """
            level = _as_int(value)
            if level is None or not 0 <= level <= 3:
                return None
            return level

        def _lamp(value: Any) -> Optional[bool]:
            """Return a lamp flag; the S07 ``3`` is a no-reading value, not on."""
            if s07 and _as_int(value) == 3:
                return None
            return _flag_active(value)

        def _fog(value: Any) -> Optional[bool]:
            """Return a fog lamp flag; the S07 REST condition has no fog lamps."""
            if s07 and value is None:
                return None
            return _lamp(value)

        def _pm25(value: Any) -> Optional[float]:
            """Return the cabin PM2.5, or None for the S07 10-bit no-reading value."""
            reading = _as_float(value)
            if s07 and reading is not None and reading > 1000:
                return None
            return reading

        charge_status = charge.get("chargeStatus")
        parsed_status = _as_int(charge_status)
        con_status = charge.get("chargeConStatus")
        if s05:
            # The S05 BEV and PHEV can report a stale charge.chargeConStatus
            # while unplugged: 3 during the 2026-10-30 BEV drive and 1 for at
            # least 17 minutes after the unplug, and 3 in every REST condition
            # of the 2026-10-26 PHEV capture. Without a reliable chargeStatus
            # the normalized MQTT booleans are the only cable source; the raw
            # value stays in raw_data for diagnostics. State 8 (AC cable
            # connected, waiting for the schedule) is a plugged state too.
            if parsed_status in S05_PLUGGED_CHARGE_STATES:
                charger_connected = True
            elif parsed_status == 0:
                charger_connected = False
            elif isinstance(con_status, bool):
                charger_connected = con_status
            else:
                charger_connected = False
        elif s07:
            charger_connected = (
                s07_gun_connected(con_status) is True
                or s07_gun_connected(charge.get("dcChargeGunConnectStatus")) is True
                or s07_rest_charge_is_active(parsed_status) is True
            )
        elif parsed_status not in (None, 0):
            charger_connected = True
        else:
            charger_connected = _gun_connected(con_status)

        doors = door.get("doors") or []

        def door_open(index: int) -> bool:
            return _flag_active(_path_value(doors, (index,)))

        driver_lock = _as_int(door.get("driverLock"))
        passenger_lock = _as_int(door.get("passengerLock"))
        if driver_lock is not None:
            locked = driver_lock == 0
        elif passenger_lock is not None:
            locked = passenger_lock == 0
        else:
            locked = True

        target_temp = _as_float(hvac.get("remoteTemp"))

        remaining_charge_time = _as_int(charge.get("remainChargeTime"))
        if remaining_charge_time == CHARGE_TIME_SENTINEL:
            remaining_charge_time = None

        dc_gun_value = charge.get("dcChargeGunConnectStatus")
        ac_gun_value = charge.get("acChargeGunConnectStatus")
        if s07:
            # ``chargeConStatus`` is the only AC evidence in the REST payload.
            # With both fields connected it does not say which gun it means.
            dc_gun_connected = s07_gun_connected(dc_gun_value)
            ac_gun_connected = s07_gun_connected(
                con_status if ac_gun_value is None else ac_gun_value
            )
            if ac_gun_value is None and ac_gun_connected and dc_gun_connected:
                ac_gun_connected = None
            # ``dcChargeCurrent`` is the signed pack current: it is also sent
            # while AC charging and with the car just switched on (4.9 A), so it
            # is a DC charging current only during a DC charge.
            dc_current_valid = (
                dc_gun_connected is True
                and s07_rest_charge_is_active(parsed_status) is True
            )
        else:
            dc_gun_connected = _gun_connected(dc_gun_value)
            ac_gun_connected = _gun_connected_optional(ac_gun_value)
            dc_current_valid = True
        dc_charge_current = (
            clean_charge_current_magnitude(
                charge.get("dcChargeCurrent"),
                "charge.dcChargeCurrent",
                max_current=max_charge_current,
            )
            if dc_current_valid
            else None
        )

        battery = BatteryCondition(
            soc_percentage=_percent(status.get("soc")),
            remaining_range_km=_as_int(status.get("drvMileage")),
            charging_status=str(charge_status) if charge_status is not None else None,
            charger_connected=charger_connected,
            dc_gun_connected=dc_gun_connected,
            ac_gun_connected=ac_gun_connected,
            charge_current_a=clean_charge_current_magnitude(
                charge.get("chargeCurrent"),
                "charge.chargeCurrent",
                max_current=max_charge_current,
            ),
            ac_charge_current_a=clean_charge_current_magnitude(
                charge.get("acChargeCurrent"),
                "charge.acChargeCurrent",
                max_current=max_charge_current,
            ),
            dc_charge_current_a=dc_charge_current,
            battery_voltage_v=(
                _as_float(charge.get("liveBatteryVoltage")) if s07 else None
            ),
            battery_current_a=(
                _as_float(charge.get("liveBatteryCurrent")) if s07 else None
            ),
            remaining_charge_time_min=remaining_charge_time,
            charge_limit_percent=_percent(charge.get("maxSocPercent")),
            charge_schedule_enabled=(
                bool(plan_valid)
                if plan_valid is not None
                else (
                    _as_int(charge_plan.get("startSwitch")) == 1
                    and _as_int(charge_plan.get("endSwitch")) == 1
                )
            ),
            charge_plan_valid=(
                bool(plan_valid) if plan_valid is not None else None
            ),
            charge_plans=[plan for plan in plans if isinstance(plan, dict)],
            charge_schedule_start=(
                str(charge_plan["startTime"])
                if charge_plan.get("startTime") is not None
                else None
            ),
            charge_schedule_end=(
                str(charge_plan["endTime"])
                if charge_plan.get("endTime") is not None
                else None
            ),
            charge_plan_id=(
                str(charge_plan["planId"])
                if charge_plan.get("planId") is not None
                else None
            ),
            charge_plan_type=_as_int(charge_plan.get("planType")),
            charge_plan_time_format=_as_int(charge_plan.get("timeFormat")),
            charge_plan_time_zone=(
                str(charge_plan["timeZone"])
                if charge_plan.get("timeZone") is not None
                else None
            ),
        )

        fuel_condition = FuelCondition(
            level_percent=_as_int(fuel.get("leftPercent")),
            volume_l=_as_float(fuel.get("leftVolume")),
            tank_capacity_l=_as_float(fuel.get("tankVolume")),
            remaining_range_km=_fuel_range_km(fuel),
            temperature_c=_as_float(fuel.get("temperature")),
        )

        doors_condition = DoorsCondition(
            locked=locked,
            driver_locked=driver_lock == 0 if driver_lock is not None else None,
            passenger_locked=(
                passenger_lock == 0 if passenger_lock is not None else None
            ),
            driver_door_open=door_open(0),
            passenger_door_open=door_open(1),
            rear_left_door_open=door_open(2),
            rear_right_door_open=door_open(3),
            trunk_open=_flag_active(door.get("trunk")),
            hood_open=(
                None
                if s07 and _as_int(door.get("hood")) in (None, 3)
                else _flag_active(door.get("hood"))
            ),
            front_trunk_open=(
                None
                if not s07 or door.get("liveFrontTrunk") is None
                else _flag_active(door.get("liveFrontTrunk"))
            ),
        )

        window_list = window.get("windows") or []

        def window_open(index: int) -> bool:
            return _flag_active(_path_value(window_list, (index,)))

        windows_condition = WindowsCondition(
            front_left_open=window_open(0),
            front_right_open=window_open(1),
            rear_left_open=window_open(2),
            rear_right_open=window_open(3),
        )

        # An S07 REST snapshot carries the opening degrees in
        # ``window.openDegree`` while the normalized ``windowOpenings`` block is
        # normally absent. The normalized block wins whenever it is present.
        opening_degrees = (
            _opening_degrees(window.get("openDegree")) if s07 else None
        )
        if has_window_openings:
            window_openings_condition = WindowOpeningsCondition(
                front_left=_as_int(window_openings.get("frontLeft")),
                front_right=_as_int(window_openings.get("frontRight")),
                rear_left=_as_int(window_openings.get("rearLeft")),
                rear_right=_as_int(window_openings.get("rearRight")),
            )
        elif opening_degrees is not None:
            window_openings_condition = WindowOpeningsCondition(
                front_left=opening_degrees[0],
                front_right=opening_degrees[1],
                rear_left=opening_degrees[2],
                rear_right=opening_degrees[3],
            )
        else:
            window_openings_condition = WindowOpeningsCondition()

        def seat_status(position: str) -> SeatStatus:
            data = seat.get(position) or {}
            heating = data.get("heatStatus")
            if heating is None:
                heating = data.get("level")
            return SeatStatus(
                heating_level=_level(heating),
                ventilation_level=_level(data.get("ventStatus")),
            )

        seats_condition = SeatsCondition(
            front_left=seat_status("leftFront"),
            front_right=seat_status("rightFront"),
            rear_left=seat_status("leftBack"),
            rear_right=seat_status("rightBack"),
        )

        def tire_status(position: str) -> TireStatus:
            data = tire.get(position) or {}
            pressure = _as_float(data.get("pressure"))
            status_value = data.get("status")
            return TireStatus(
                pressure_bar=round(pressure / 100, 2) if pressure is not None else None,
                temperature_c=_as_float(data.get("temperature")),
                alarm=_flag_active(data.get("alarm"))
                or status_value not in (None, 0, "0"),
            )

        tires_condition = TiresCondition(
            front_left=tire_status("leftFront"),
            front_right=tire_status("rightFront"),
            rear_left=tire_status("leftBack"),
            rear_right=tire_status("rightBack"),
        )

        steering_heater = _as_int(status.get("steeringWheelHeater"))
        defrost = _as_int(hvac.get("defrostStatus"))
        ac_status = hvac.get("acStatus")
        inside_temperature_c = _tenths(hvac.get("insideTemp"))
        # The S07 reports relative humidity in percent, not the S05
        # absolute-humidity fixed point: the live ``innerHumidity`` and the REST
        # ``insideHumidity`` read the same number (22 = 22 %) on the same car.
        absolute_humidity = (
            None if s07 else _absolute_humidity(hvac.get("insideHumidity"))
        )
        if s07:
            relative_humidity = _as_float(hvac.get("relativeHumidity"))
            if relative_humidity is None:
                relative_humidity = s07_relative_humidity(
                    hvac.get("insideHumidity")
                )
        else:
            relative_humidity = relative_humidity_from_absolute(
                absolute_humidity, inside_temperature_c
            )

        climate = ClimateCondition(
            power_on=(
                ac_status not in (None, 0) if ac_status is not None else None
            ),
            target_temperature_c=target_temp / 10 if target_temp is not None else None,
            inside_temperature_c=inside_temperature_c,
            outside_temperature_c=_tenths(hvac.get("outsideTemp")),
            absolute_humidity=absolute_humidity,
            relative_humidity=relative_humidity,
            inside_pm25=_pm25(hvac.get("insidePm25")),
            air_quality_level=_as_int(hvac.get("insideAirQualityLevel")),
            defrost_on=None if defrost is None else defrost != 0,
            fan_level=_as_int(hvac.get("fanLevel")),
            steering_wheel_heater_on=(
                None if steering_heater is None else steering_heater != 0
            ),
            steering_wheel_heater_level=_as_int(status.get("steeringWheelHeaterLevel")),
        )

        lamps = LampsCondition(
            high_beam=_lamp(lamp.get("highBeam")),
            low_beam=_lamp(lamp.get("lowBeam")),
            position_lamp=_lamp(lamp.get("positionLamp")),
            front_fog=_fog(lamp.get("frontFoglamp")),
            rear_fog=_fog(lamp.get("rearFoglamp")),
            left_turn=_lamp(lamp.get("leftTurn")),
            right_turn=_lamp(lamp.get("rightTurn")),
        )

        last_updated = _to_millis(
            raw.get("lastUpdatedAt")
            if raw.get("lastUpdatedAt") is not None
            else status.get("lastUpdatedAt")
        )

        power_status = _as_int(status.get("powerStatus"))
        engine_status = _as_int(status.get("engineSts"))
        # An electric vehicle reports engineSts 0 while driving, so the
        # ignition state comes from the power status when it is reported
        # (0 = off, anything else = on) and falls back to engineSts otherwise.
        engine_on = (
            power_status not in (None, 0)
            if power_status is not None
            else engine_status not in (None, 0)
        )

        warnings_condition = WarningLightsCondition(
            battery_12v=_as_bool(warnings.get("battery12v")),
            tpms=_as_bool(warnings.get("tpms")),
            abs=_as_bool(warnings.get("abs")),
            airbag=_as_bool(warnings.get("airbag")),
            brake_fluid=_as_bool(warnings.get("brakeFluid")),
            brake=_as_bool(warnings.get("brake")),
            eps=_as_bool(warnings.get("eps")),
            power_limit=_as_bool(warnings.get("powerLimit")),
            power_system=_as_bool(warnings.get("powerSystem")),
            traction_battery_low=_as_bool(
                warnings.get("tractionBatteryLow")
            ),
            coolant_temperature=_as_bool(
                warnings.get("coolantTemperature")
            ),
        )
        if power_status == 0:
            # A sleeping car woken for a refresh reports the warning bits as 1
            # on a healthy vehicle. The gate is applied here, next to the
            # warning mapping, so the international REST and SDA conditions
            # follow the same rule as the S05 MQTT normalization.
            warnings_condition = WarningLightsCondition()

        condition = VehicleCondition(
            car_id=vehicle_id,
            vin=raw.get("vin") or vin or "",
            total_odometer_km=_as_float(status.get("totalMileage")),
            speed_kmh=_as_float(status.get("speed")),
            gear=(
                str(status["gearSignal"])
                if status.get("gearSignal") is not None
                else None
            ),
            epb_status=_as_int(status.get("epbSts")),
            power_status=power_status,
            vehicle_status=_as_int(status.get("status")),
            engine_on=engine_on,
            connected=(
                _as_int(status.get("connectStatus")) == 1
                if status.get("connectStatus") is not None
                else None
            ),
            battery=battery,
            fuel=fuel_condition,
            doors=doors_condition,
            windows=windows_condition,
            seats=seats_condition,
            climate=climate,
            tires=tires_condition,
            lamps=lamps,
            warnings=warnings_condition,
            key_battery_low=_as_bool(raw.get("keyBatteryLow")),
            air_recirculation=_as_bool(raw.get("airRecirculation")),
            window_openings=window_openings_condition,
            last_updated_timestamp=last_updated // 1000 if last_updated is not None else None,
            raw_data=raw,
        )
        apply_location(condition, raw)
        return condition

    MQTT_PROTOCOL_TYPES = frozenset({"MQTT", "SDA-MQTT", "TLV"})
    #: Protocols whose condition is requested over the S05 MQTT exchange.
    #: ``TLV`` uses the live push for telemetry but keeps the REST condition.
    MQTT_CONDITION_PROTOCOL_TYPES = frozenset({"MQTT", "SDA-MQTT"})
    #: Protocols the supervised live session bootstraps. ``SDA-MQTT`` uses the
    #: separate SDA condition path and is excluded.
    MQTT_LIVE_PUSH_PROTOCOL_TYPES = frozenset({"MQTT", "TLV"})

    @staticmethod
    def is_mqtt_vehicle(vehicle: Vehicle) -> bool:
        """Return whether the vehicle reports telemetry over MQTT.

        Both the legacy ``MQTT`` protocol (for example the S05), the SDA
        ``SDA-MQTT`` protocol (for example the E07) and ``TLV`` (the S07 live
        push) use the CA broker. ``TLV`` is a live-push vehicle only: it keeps
        the REST condition and never sends an S05 condition request.
        """
        return (vehicle.protocol_type or "").upper() in DeepalIntlClient.MQTT_PROTOCOL_TYPES

    @staticmethod
    def has_live_push(vehicle: Vehicle) -> bool:
        """Return whether the live session receives unsolicited MQTT reports.

        The supervised live session covers ``MQTT`` (S05) and ``TLV`` (S07).
        ``SDA-MQTT`` is excluded because it uses the separate SDA condition
        path, so it is not a live-push vehicle here.
        """
        return (
            (vehicle.protocol_type or "").upper()
            in DeepalIntlClient.MQTT_LIVE_PUSH_PROTOCOL_TYPES
        )

    @staticmethod
    def uses_mqtt_condition(vehicle: Vehicle) -> bool:
        """Return whether the vehicle's condition is requested over MQTT.

        Only the S05 ``MQTT`` and SDA ``SDA-MQTT`` protocols use the condition
        exchange. A ``TLV`` vehicle (S07) keeps the REST condition, so the
        coordinator must not call ``s05_mqtt_condition`` or publish a wake for
        it even though it is included in the live push session.
        """
        return (
            (vehicle.protocol_type or "").upper()
            in DeepalIntlClient.MQTT_CONDITION_PROTOCOL_TYPES
        )

    @staticmethod
    def is_sda_mqtt_vehicle(vehicle: Vehicle) -> bool:
        """Return whether the vehicle uses the SDA condition service."""
        return (vehicle.protocol_type or "").upper() == "SDA-MQTT"

    async def get_mqtt_config(
        self, vehicle_id: str, force: bool = False
    ) -> dict[str, Any]:
        """Return the CA gateway MQTT connection configuration for a vehicle.

        The configuration is per vehicle and practically static, so it is
        reused within ``mqtt_config_ttl`` (660 seconds by default, about two
        default poll cycles) instead of fetched for every session: the wake
        report wait and its retries bootstrap once. ``force`` bypasses the
        cache, and a failed fetch never leaves a stale value behind.
        """
        cached = self._mqtt_configs.get(vehicle_id)
        if not force and cached is not None and time.monotonic() < cached[1]:
            return cached[0]
        self._mqtt_configs.pop(vehicle_id, None)
        payload = {
            "deviceId": self.device_id,
            "carId": vehicle_id,
            "deviceType": 1,
            "confTimestamp": 0,
            "deviceTimestamp": str(int(time.time() * 1000)),
        }
        data = await self._request(
            INTL_CA_GET_CONN_CONF,
            json_data=payload,
            auth_required=True,
            base_url=self.ca_base_url,
        )
        if not isinstance(data, dict):
            raise DeepalAPIError("Unexpected S05 MQTT configuration response.")
        self._mqtt_configs[vehicle_id] = (
            data,
            time.monotonic() + self.mqtt_config_ttl,
        )
        return data

    @property
    def mqtt_user_ids(self) -> tuple[str, ...]:
        """Return the account ids usable for the MQTT auth token, in trial order.

        ``user_id`` is the only id when the login returned it. The Latin American
        gateway omits ``userId`` and returns ``caUserId``/``cacUserId`` instead;
        which of them the broker accepts is not documented, so both are
        candidates and the one in use goes first.
        """
        if self.user_id:
            return (self.user_id,)
        ids = [
            value
            for value in dict.fromkeys((self.ca_user_id, self.cac_user_id))
            if value
        ]
        if len(ids) > 1 and self._mqtt_user_id in ids:
            index = ids.index(self._mqtt_user_id)
            ids = ids[index:] + ids[:index]
        return tuple(ids)

    def _mqtt_user_id_field(self, value: str) -> str:
        """Return the login field an account id came from, for safe logs."""
        if value == self.user_id:
            return "userId"
        return "caUserId" if value == self.ca_user_id else "cacUserId"

    def _alternative_mqtt_id(self, token: str) -> Optional[str]:
        """Return the account id of a token if its outcome can change the choice.

        ``None`` with ``user_id``, once an id is confirmed, and for a token of a
        previous login.
        """
        if self.user_id or self._mqtt_user_id_confirmed:
            return None
        if not isinstance(token, _MqttToken) or token.login != self._mqtt_login:
            return None
        return token.account_id

    def _confirm_mqtt_user_id(self, token: str) -> None:
        """Keep the alternative account id the broker completed a login with."""
        account_id = self._alternative_mqtt_id(token)
        if account_id is None:
            return
        self._mqtt_user_id = account_id
        self._mqtt_user_id_confirmed = True
        self._mqtt_identity += 1
        if self._mqtt_token is not None and self._mqtt_token.account_id != account_id:
            self._invalidate_mqtt_token()
        logger.info(
            "Deepal MQTT login completed with the %s account id",
            self._mqtt_user_id_field(account_id),
        )

    def _reject_mqtt_user_id(self, token: str) -> None:
        """Move to the other alternative account id after a broker rejection.

        An id that already completed a login is kept: a later rejection is about
        the token or the broker, not about the identity.
        """
        account_id = self._alternative_mqtt_id(token)
        if account_id is None:
            return
        others = [value for value in self.mqtt_user_ids if value != account_id]
        if not others:
            return
        logger.info(
            "Deepal MQTT login failed with the %s account id; the next attempt uses %s",
            self._mqtt_user_id_field(account_id),
            self._mqtt_user_id_field(others[0]),
        )
        self._mqtt_rejected_user_id = account_id
        self._mqtt_user_id = others[0]
        self._mqtt_identity += 1
        self._invalidate_mqtt_token()

    def _invalidate_mqtt_token(self) -> None:
        """Drop the cached MQTT auth token (rejected, or the session changed)."""
        self._mqtt_token = None
        self._mqtt_token_expires_at = 0.0

    def _invalidate_mqtt_config(self) -> None:
        """Drop the cached CA connection configurations (rejected bootstrap)."""
        self._mqtt_configs.clear()

    def _next_mqtt_packet_id(self) -> int:
        """Return the next publish packet id; SUBSCRIBE reserves id 1."""
        packet_id = self._mqtt_packet_id
        self._mqtt_packet_id = 2 if packet_id >= 0xFFFF else packet_id + 1
        return packet_id

    async def get_mqtt_token(self, force: bool = False) -> str:
        """Exchange the account user id for a CA MQTT auth token.

        The token is account level and is reused within ``mqtt_token_ttl`` (one
        minute by default), so a refresh cycle with several vehicles asks the CA
        gateway once instead of once per MQTT session. ``force`` bypasses the
        cache after a rejection, and a failed fetch never leaves a stale value
        behind.

        The CA broker only accepts tokens issued by the CA
        ``getAuthTokenByUserId`` endpoint. The SDA ``/app-apigw/vot-auth`` route
        authenticates a different gateway and broker, so it is not a fallback
        here; a failure propagates unchanged (with its gateway code when
        present) so the coordinator can refresh the session and retry.

        Without ``user_id`` every id of :attr:`mqtt_user_ids` is tried until the
        gateway issues a token; the first error propagates when none is accepted.
        Once the broker completed a login with one of them, only that id is used,
        and an id the broker refused is not asked for again in the same exchange.
        An answer that arrives after a new login, or after an id was refused or
        confirmed, is returned but neither cached nor made current.
        """
        user_ids = self.mqtt_user_ids
        if not user_ids:
            raise DeepalAPIError(
                "S05 MQTT telemetry requires the account user id; log in again."
            )
        refused = _REFUSED_MQTT_IDS.get()
        if (
            not force
            and self._mqtt_token is not None
            and self._mqtt_token.account_id not in refused
            and time.monotonic() < self._mqtt_token_expires_at
        ):
            return self._mqtt_token
        self._invalidate_mqtt_token()
        if self._mqtt_user_id_confirmed:
            # A passing gateway error must not switch the confirmed identity.
            user_ids = user_ids[:1]
        user_ids = tuple(value for value in user_ids if value not in refused)
        if not user_ids:
            raise DeepalAPIError("The MQTT broker refused every account id.")
        login, identity = self._mqtt_login, self._mqtt_identity
        first_error: Optional[DeepalAPIError] = None
        for user_id in user_ids:
            try:
                token = await self._request_mqtt_token(user_id)
            except DeepalRateLimitError:
                raise
            except DeepalAPIError as exc:
                if len(user_ids) > 1:
                    logger.info(
                        "Deepal MQTT auth token refused for the %s account id: %s",
                        self._mqtt_user_id_field(user_id),
                        exc,
                    )
                first_error = first_error or exc
                continue
            token = _MqttToken(token, user_id, login)
            if identity == self._mqtt_identity:
                if not self.user_id:
                    self._mqtt_user_id = user_id
                self._mqtt_token = token
                self._mqtt_token_expires_at = time.monotonic() + self.mqtt_token_ttl
            return token
        assert first_error is not None
        raise first_error

    async def _request_mqtt_token(self, user_id: str) -> str:
        """Ask the CA gateway for the MQTT auth token of one account id."""
        data = await self._request(
            INTL_CA_GET_AUTH_TOKEN,
            json_data={"userId": user_id},
            auth_required=True,
            base_url=self.ca_base_url,
        )
        if not isinstance(data, dict) or not data.get("authToken"):
            raise DeepalAPIError("S05 MQTT auth response did not include authToken.")
        return str(data["authToken"])

    async def get_sda_broker_config(self, vehicle_id: str) -> SdaBrokerConfig:
        """Fetch the SDA broker connection configuration for a vehicle.

        The app calls the ``sda-app-control`` variant on the SDA gateway (the
        one the probe verified live on the E07, issue #2); the ``vot-app-conf``
        alternate recovered from the 1.12.0 DEX stays defined in ``endpoints``
        until the capture confirms which one the app uses.
        """
        data = await self._request(
            INTL_SDA_GET_MQTT_SERVER_CONFIG,
            auth_required=True,
            base_url=self.sda_base_url,
            method="GET",
            query={"carId": vehicle_id},
        )
        return parse_sda_broker_config(data)

    async def get_sda_auth_token(self) -> str:
        """Fetch the SDA ``vot-auth`` token the broker accepts as password.

        The official app calls this endpoint as a GET without parameters and
        the account identity travels in the session headers (issue #2 trace);
        the gateway envelope carries ``authToken`` flat or nested.
        """
        data = await self._request(
            INTL_SDA_GET_AUTH_TOKEN,
            auth_required=True,
            base_url=self.sda_base_url,
            method="GET",
        )
        token = _first_auth_token(data)
        if not token:
            raise DeepalAuthError("SDA auth response did not include an authToken.")
        return token

    async def _sda_device_ids(self, vehicle_id: str) -> tuple[str, ...]:
        """Collect the car's MQTT device DID candidates for an SDA session.

        The SDA broker configuration carries no device id, so the candidates
        come from the CA connection config and the function tree — the same
        sources the probe used on the E07 (issue #2). Each source is optional:
        a missing one only removes candidates.
        """
        candidates: list[str] = []
        config: Optional[Mapping[str, Any]] = None
        try:
            config = await self.get_mqtt_config(vehicle_id)
        except DeepalError:
            config = None
        if isinstance(config, Mapping):
            topics = resolve_mqtt_topics(config, None)
            for did in (topics.device_did, topics.login_did):
                if did and did not in candidates:
                    candidates.append(did)
            for did in device_id_candidates(config):
                if did not in candidates:
                    candidates.append(did)
        tree: Optional[Mapping[str, Any]] = None
        try:
            tree = await self.get_car_function_config(vehicle_id)
        except DeepalError:
            tree = None
        for did in device_id_candidates(tree or {}):
            if did not in candidates:
                candidates.append(did)
        return tuple(candidates)

    async def open_sda_session(
        self,
        vehicle_id: str,
        *,
        device_ids: Optional[Sequence[str]] = None,
        topics: Optional[Sequence[str]] = None,
        seconds: float = 10.0,
        login: bool = False,
    ) -> SdaSessionResult:
        """Open a read-only session on the SDA broker for an SDA-MQTT vehicle.

        Resolves the broker configuration and the ``vot-auth`` token, then
        connects with the app's confirmed ``authType 2`` identity
        (``clientId``/``username`` = a device DID, password = the token), trying
        the known DIDs in order and keeping the accepted one. Subscriptions
        default to the event and login topics the broker configuration and the
        CA configuration describe. No command is ever published; ``login`` opts
        into the ``client/loginout`` exchange that opens the app's session.
        The subscriptions use the DID the broker accepted. An authentication
        rejection (``0x86``, ``0x87``, ``0x8C``) raises
        :class:`DeepalAuthError` so the integration can reauthenticate; any
        other rejection and every transport failure raise
        :class:`DeepalConnectionError`.
        """
        config = await self.get_sda_broker_config(vehicle_id)
        if not config.usable or not config.host or not config.port:
            raise DeepalAPIError(
                "SDA broker configuration did not include host and port."
            )
        token = await self.get_sda_auth_token()
        candidates = (
            tuple(device_ids)
            if device_ids
            else await self._sda_device_ids(vehicle_id)
        )
        if not candidates:
            raise DeepalAPIError(
                "SDA session needs the car's device DID; none was found in the "
                "CA configuration or the function tree."
            )
        broker_payload = config.payload

        def subscriptions(device_id: str) -> Sequence[str]:
            # The topics follow the DID the broker accepted, not the first
            # candidate: the real broker rejects one of the two E07 DIDs.
            if topics is not None:
                return tuple(topics)
            return sda_session_topics(broker_payload, device_id, car_id=vehicle_id)

        try:
            result = await sda_broker_session(
                config.host,
                config.port,
                device_ids=candidates,
                password=token,
                topics=subscriptions,
                seconds=seconds,
                timeout=MQTT_SOCKET_TIMEOUT,
                keepalive=self.mqtt_keepalive,
                ssl_context=await self._async_mqtt_ssl_context(),
                login=login,
            )
        except (OSError, EOFError, asyncio.TimeoutError, ValueError) as exc:
            raise DeepalConnectionError(
                f"SDA broker session failed: {type(exc).__name__}: {exc}"
            ) from exc
        if result.connected:
            return result
        if result.connack_reason is not None:
            reason = MQTT_CONNACK_REASONS.get(
                result.connack_reason, "unknown reason code"
            )
            message = (
                "SDA broker rejected the session: "
                f"reason code {result.connack_reason} ({reason})"
            )
            if result.connack_reason in MQTT_AUTH_REJECTION_CODES:
                raise DeepalAuthError(
                    f"{message}; the account session or the device DID may be "
                    "stale."
                )
            raise DeepalConnectionError(message)
        raise DeepalConnectionError(
            "Could not reach the SDA broker for the resolved device DIDs."
        )

    async def _retry_mqtt_auth(self, action: Callable[[], Awaitable[Any]]) -> Any:
        """Run one MQTT exchange, retrying after a rejection that can be fixed.

        ``_open_s05_mqtt`` already drops the cached auth token before moving to
        the other alternative account id, and drops the token and connection
        configuration before raising :class:`DeepalMqttAuthRejected`, so a
        retry fetches fresh bootstrap material. When the broker refused an
        alternative id, the exchange is repeated at once with the other one,
        each id once. Without an alternative, only an authentication rejection
        is retried, once. Every other error propagates.
        """
        retried = False
        scope = _REFUSED_MQTT_IDS.set(frozenset())
        try:
            while True:
                self._mqtt_rejected_user_id = None
                try:
                    return await action()
                except DeepalAPIError as err:
                    rejected = self._mqtt_rejected_user_id
                    if rejected is None:
                        if retried or not isinstance(err, DeepalMqttAuthRejected):
                            raise
                    else:
                        refused = _REFUSED_MQTT_IDS.get() | {rejected}
                        _REFUSED_MQTT_IDS.set(refused)
                        if refused.issuperset(self.mqtt_user_ids):
                            raise
                    retried = True
                    if isinstance(err, DeepalMqttAuthRejected):
                        logger.warning(
                            "Deepal MQTT broker rejected the credentials (reason "
                            "code 0x%02X); retrying with a fresh token",
                            err.reason_code,
                        )
        finally:
            _REFUSED_MQTT_IDS.reset(scope)

    def create_mqtt_session(
        self,
        vehicles: Sequence[Vehicle],
        **kwargs: Any,
    ) -> "DeepalIntlMqttSession":
        """Create the supervised live session for the given MQTT vehicles.

        The caller owns the lifecycle: ``await session.start()`` after setup
        and ``await session.stop()`` before closing the client. The client
        stores the last created session and stops it on :meth:`close` as a
        safety net. ``SDA-MQTT`` vehicles are ignored when the session
        bootstraps; ``MQTT`` (S05) and ``TLV`` (S07 live push) vehicles are
        covered. A ``TLV`` vehicle never uses the S05 condition exchange.
        """
        from deepal.intl_mqtt import DeepalIntlMqttSession

        if kwargs.get("refresh_session") is None:

            async def _refresh_session(reason: str) -> bool:
                try:
                    await self.refresh_tokens(force=True)
                    return True
                except Exception as err:  # noqa: BLE001 - the session will back off
                    logger.warning(
                        "Deepal live MQTT session refresh failed: %s", err
                    )
                    return False

            kwargs["refresh_session"] = _refresh_session
        session = DeepalIntlMqttSession(self, vehicles, **kwargs)
        self.mqtt_session = session
        return session

    async def _acquire_live_mqtt_lock(self, timeout: float) -> bool:
        """Acquire the transport lock without exceeding the caller's budget."""
        try:
            await asyncio.wait_for(
                self._live_mqtt_lock.acquire(), timeout=max(0.05, timeout)
            )
        except asyncio.TimeoutError:
            return False
        return True

    async def _acquire_oneshot_mqtt(
        self, *, queue_timeout: float, live_timeout: float
    ) -> None:
        """Queue behind another one-shot exchange, then take the transport lock.

        A one-shot holder is waited for up to ``queue_timeout``; the transport
        lock itself, which only a connecting live session or the TLV probe can
        hold at that point, is waited for up to ``live_timeout``. Raises
        :class:`DeepalAPIError` when either wait runs out. Release with
        :meth:`_release_oneshot_mqtt`.
        """
        try:
            await asyncio.wait_for(
                self._mqtt_oneshot_lock.acquire(),
                timeout=max(0.05, queue_timeout),
            )
        except asyncio.TimeoutError as err:
            raise DeepalAPIError(
                "Another MQTT exchange is still running; try again later."
            ) from err
        if not await self._acquire_live_mqtt_lock(live_timeout):
            self._mqtt_oneshot_lock.release()
            raise DeepalAPIError(
                "The MQTT transport is busy: the live session is still "
                "connecting or a probe is running; try again later."
            )

    def _release_oneshot_mqtt(self) -> None:
        """Release the locks taken by :meth:`_acquire_oneshot_mqtt`."""
        self._live_mqtt_lock.release()
        self._mqtt_oneshot_lock.release()

    async def s05_mqtt_condition(
        self, vehicle_id: str, vin: Optional[str] = None, *, sda: bool = False
    ) -> VehicleCondition:
        """Fetch a live condition snapshot over MQTT.

        ``sda`` selects the SDA/VOT condition service (``Get_CarCondition``)
        used by ``SDA-MQTT`` vehicles; the legacy ``car_condition`` request
        remains the default and the last fallback probe. Sessions are
        serialized per client because all vehicles of an account share the
        broker client identity. An authentication rejection is retried once
        with fresh bootstrap material. When a live session covers the vehicle,
        the read is delegated to it instead of opening a second connection.
        While the live session is connecting, the call waits briefly for that
        transition; a session in backoff leaves the one-shot exchange free. A
        one-shot call queues behind another one-shot exchange for up to
        ``MQTT_ONESHOT_QUEUE_WAIT`` seconds.
        """
        session = self.mqtt_session
        if not sda and session is not None and session.supports(vehicle_id):
            if session.is_connected:
                return await session.request_condition(
                    vehicle_id,
                    timeout=self.mqtt_exchange_timeout or MQTT_EXCHANGE_TIMEOUT,
                )
            if session.is_connecting:
                await session.wait_connected(
                    timeout=min(
                        MQTT_LIVE_FALLBACK_WAIT,
                        self.mqtt_exchange_timeout or MQTT_EXCHANGE_TIMEOUT,
                    )
                )
                if session.is_connected:
                    return await session.request_condition(
                        vehicle_id,
                        timeout=self.mqtt_exchange_timeout or MQTT_EXCHANGE_TIMEOUT,
                    )
        await self._acquire_oneshot_mqtt(
            queue_timeout=MQTT_ONESHOT_QUEUE_WAIT,
            live_timeout=MQTT_LIVE_FALLBACK_WAIT,
        )
        try:
            session = self.mqtt_session
            if not (
                not sda
                and session is not None
                and session.supports(vehicle_id)
                and session.is_connected
            ):
                return await self._retry_mqtt_auth(
                    lambda: self._s05_mqtt_condition_locked(
                        vehicle_id, vin=vin, sda=sda
                    )
                )
        finally:
            self._release_oneshot_mqtt()
        # Delegate outside the transport lock so a slow response does not block
        # a reconnect; the session's own reader resolves or fails the future.
        if session is None:
            raise DeepalAPIError("The live MQTT session is not available.")
        return await session.request_condition(
            vehicle_id,
            timeout=self.mqtt_exchange_timeout or MQTT_EXCHANGE_TIMEOUT,
        )

    async def _s05_mqtt_condition_locked(
        self, vehicle_id: str, vin: Optional[str] = None, *, sda: bool = False
    ) -> VehicleCondition:
        self.last_mqtt_exchange = None
        config = await self.get_mqtt_config(vehicle_id)
        if sda:
            plan = sda_condition_plan(config)
            if plan.device_did is None and not plan.property_codes:
                tree = await self.get_car_function_config(vehicle_id)
                if tree:
                    config = {**config, "functionConfig": tree}
        token = await self.get_mqtt_token()
        try:
            try:
                result = await self._read_s05_params(
                    config, token, sda=sda, vehicle_id=vehicle_id
                )
            except (asyncio.TimeoutError, EOFError, OSError, ssl.SSLError) as exc:
                raise DeepalAPIError(f"S05 MQTT telemetry failed: {exc}") from exc
        except Exception as exc:
            self._emit_mqtt(
                "error",
                vehicle_id=vehicle_id,
                stage="condition",
                error=str(exc),
                error_type=type(exc).__name__,
            )
            raise
        self._emit_mqtt(
            "result",
            vehicle_id=vehicle_id,
            stage="condition",
            source=result.source,
            variants=result.variants,
            plan=result.plan.as_dict() if result.plan else None,
            param_count=len(result.params),
        )
        self.last_mqtt_exchange = result
        if not result.params:
            raise DeepalAPIError("S05 MQTT telemetry did not return vehicle condition.")
        condition = self.parse_condition(
            normalize_condition_params(result.params, result.model_code),
            vehicle_id,
            vin=vin,
            model_code=result.model_code,
        )
        apply_location(condition, result.params)
        condition.mqtt_raw_data = result.params
        condition.condition_source = result.source
        condition.mqtt_variants = result.variants or None
        condition.sda_plan = result.plan.as_dict() if result.plan else None
        return condition

    async def get_sda_vehicle_condition(
        self, vehicle_id: str, vin: Optional[str] = None
    ) -> VehicleCondition:
        """Fetch the SDA condition over REST for an ``SDA-MQTT`` vehicle.

        The endpoint lives on the SDA gateway (``sda_base_url``), not on the
        international host. The official app calls it as a GET with the
        snake_case ``car_id`` query parameter and the login token without the
        ``Bearer`` prefix; the camelCase keys stay as fallbacks for other
        regions. The flat SDA response is normalized with the SDA mapping.
        """
        attempts: tuple[
            tuple[str, Optional[dict[str, Any]], Optional[dict[str, Any]]], ...
        ] = (
            ("GET", None, {"car_id": vehicle_id}),
            ("GET", None, {"carId": vehicle_id}),
            ("GET", None, {"vehicleId": vehicle_id}),
        )
        last_error: Optional[DeepalAPIError] = None
        for method, body, query in attempts:
            try:
                raw = await self._request(
                    INTL_SDA_GET_CAR_CONDITION,
                    json_data=body,
                    auth_required=True,
                    base_url=self.sda_base_url,
                    method=method,
                    query=query,
                )
            except DeepalRateLimitError:
                # Another variant would only add requests to a rate limit.
                raise
            except DeepalAPIError as exc:
                last_error = exc
                continue
            if isinstance(raw, dict) and raw:
                return self._parse_sda_rest_condition(raw, vehicle_id, vin=vin)
        if last_error is not None:
            raise last_error
        raise DeepalAPIError("SDA REST condition did not return vehicle condition.")

    def _car_conf_payload(self, vehicle_id: str) -> dict[str, Any]:
        """Return the body the app sends to the CA configuration endpoints."""
        return {
            "deviceId": self.device_id,
            "carId": vehicle_id,
            "deviceType": 1,
            "confTimestamp": 0,
            "deviceTimestamp": str(int(time.time() * 1000)),
        }

    async def get_car_function_catalog(
        self,
        vehicle_id: str,
        redact_response: Optional[Callable[[Any], Any]] = None,
    ) -> Any:
        """Read the CA function catalog (``appGetCarConfFunc``) and nothing else.

        Unlike `get_car_function_config` it has no SDA fallback routes.
        """
        return await self._request(
            INTL_CA_GET_CAR_CONF_FUNC,
            json_data=self._car_conf_payload(vehicle_id),
            auth_required=True,
            base_url=self.ca_base_url,
            redact_response=redact_response,
        )

    async def get_user_security_code_status(
        self, redact_response: Optional[Callable[[Any], Any]] = None
    ) -> Any:
        """Read the control PIN status from the user service; no PIN is sent."""
        return await self._request(
            INTL_GET_USER_SECURITY_CODE_STATUS,
            json_data={},
            auth_required=True,
            redact_response=redact_response,
        )

    async def get_car_function_config(self, vehicle_id: str) -> dict[str, Any]:
        """Fetch the per-function VOT tree used to build the SDA plan.

        The app reads ``appGetCarConfFunc`` into ``CarFuncBean`` entries and
        derives the condition device and signals from it. The connection
        configuration does not always carry ``carConfigJson`` (the live E07 did
        not), so the tree is fetched explicitly, then from the SDA function
        config endpoints.
        """
        payload = self._car_conf_payload(vehicle_id)
        attempts: tuple[
            tuple[str, str, Optional[dict[str, Any]], Optional[dict[str, Any]]], ...
        ] = (
            ("POST", INTL_CA_GET_CAR_CONF_FUNC, payload, None),
            ("POST", INTL_SDA_GET_FUNCTION_CONFIG, {"carId": vehicle_id}, None),
            ("POST", INTL_SDA_VOT_FUNCTION_CONFIG, {"carId": vehicle_id}, None),
            ("GET", INTL_SDA_GET_FUNCTION_CONFIG, None, {"carId": vehicle_id}),
            ("GET", INTL_SDA_VOT_FUNCTION_CONFIG, None, {"carId": vehicle_id}),
        )
        for method, path, body, query in attempts:
            base_url = (
                self.ca_base_url
                if path == INTL_CA_GET_CAR_CONF_FUNC
                else self.sda_base_url
            )
            try:
                data = await self._request(
                    path,
                    json_data=body,
                    auth_required=True,
                    base_url=base_url,
                    method=method,
                    query=query,
                )
            except DeepalRateLimitError:
                # Another endpoint would only add requests to a rate limit.
                raise
            except DeepalAPIError as exc:
                logger.debug(
                    "Deepal SDA function config %s %s failed: %s",
                    method,
                    path,
                    exc,
                )
                continue
            if isinstance(data, list) and data:
                # The live appGetCarConfFunc returns the nodes as a list
                # (docs/apk-1.12.0-international-protocol.md); keep the dict
                # return type and let the tree walk find them.
                logger.debug(
                    "Deepal SDA function config %s %s returned %d nodes",
                    method,
                    path,
                    len(data),
                )
                return {"functionList": data}
            if isinstance(data, dict) and data:
                logger.debug(
                    "Deepal SDA function config %s %s returned keys=%s",
                    method,
                    path,
                    sorted(data)[:12],
                )
                return data
            logger.debug(
                "Deepal SDA function config %s %s returned no data", method, path
            )
        logger.debug("Deepal SDA function config was not found in any endpoint")
        return {}

    def _parse_sda_rest_condition(
        self, raw: dict[str, Any], vehicle_id: str, vin: Optional[str] = None
    ) -> VehicleCondition:
        """Map an SDA REST condition payload into the shared vehicle model."""
        payload: dict[str, Any] = raw
        for key in ("data", "params"):
            value = raw.get(key)
            if isinstance(value, dict) and value:
                payload = value
                break
        if any(key in payload for key in ("vehicleStatus", "door", "hvac", "charge")):
            normalized = payload
        elif any(
            key in payload
            for key in (
                "BcuSocDisp",
                "VIUSocDisp",
                "VcuResiMilg",
                "CdcTotMilg",
                "BcuChrgSts",
            )
        ):
            normalized = normalize_sda_params(payload)
        else:
            normalized = normalize_s05_params(payload)
        condition = self.parse_condition(normalized, vehicle_id, vin=vin)
        condition.mqtt_raw_data = payload
        condition.condition_source = "sda-rest"
        apply_location(condition, payload, normalized)
        return condition

    @staticmethod
    def _log_s05_discovery(params: dict[str, Any]) -> None:
        """Log the S05 parameters the normalization does not consume yet.

        Debug-only discovery aid: it formats the candidate values only when
        debug logging is enabled and never changes the returned condition.
        """
        if not params or not logger.isEnabledFor(logging.DEBUG):
            return
        charge = {
            key: params[key] for key in S05_CHARGE_DEBUG_KEYS if key in params
        }
        if charge:
            logger.debug(
                "S05 MQTT charge parameters: %s",
                json.dumps(charge, ensure_ascii=False, sort_keys=True, default=str),
            )
        unmapped = unmapped_s05_keys(params)
        if not unmapped:
            return
        logger.debug(
            "S05 MQTT unmapped parameters: %s",
            json.dumps(
                {
                    key: "[redacted]" if is_sensitive_key(key) else params[key]
                    for key in sorted(unmapped)
                },
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ),
        )

    def _build_mqtt_ssl_context(self, insecure: bool) -> ssl.SSLContext:
        """Build the TLS context for the captured insecure mode."""
        if insecure:
            logger.warning(
                "Deepal MQTT TLS verification is disabled (mqtt_tls_insecure=True); "
                "certificate and hostname checks are skipped."
            )
            context = ssl.create_default_context()
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            return context
        return ssl.create_default_context()

    async def _async_mqtt_ssl_context(self) -> ssl.SSLContext:
        """Return the cached TLS context, building it once when needed.

        The context is immutable once built, so every MQTT session of the
        client can share it. Building it reads the system certificate store,
        which is blocking and is therefore kept off the event loop. The cache
        is rebuilt only when ``mqtt_tls_insecure`` changes. The mode is
        captured before taking the lock so the built context and the cache key
        always describe the same configuration.
        """
        insecure = bool(self.mqtt_tls_insecure)
        async with self._mqtt_ssl_context_lock:
            if (
                self._mqtt_ssl_context_cached is None
                or self._mqtt_ssl_context_insecure != insecure
            ):
                self._mqtt_ssl_context_cached = await asyncio.to_thread(
                    self._build_mqtt_ssl_context, insecure
                )
                self._mqtt_ssl_context_insecure = insecure
            return self._mqtt_ssl_context_cached

    def _mqtt_basic_identifiers(
        self, config: dict[str, Any], login_did: str
    ) -> dict[str, Any]:
        """Collect the basic ReqPayLoad identifiers known to this client."""
        info = ((config.get("mqttConnectionInfos") or [None])[0]) or {}
        cluster = ((info.get("clusterInfos") or [None])[0]) or {}
        car_data = info.get("carConfigJson")
        if isinstance(car_data, str) and car_data.strip().startswith("{"):
            try:
                parsed = json.loads(car_data)
            except ValueError:
                parsed = {}
            car_data = parsed if isinstance(parsed, dict) else {}
        if not isinstance(car_data, dict):
            car_data = {}
        sources = (info, cluster, car_data, config)

        def first_value(*keys: str) -> Optional[str]:
            for source in sources:
                for key in keys:
                    value = source.get(key)
                    if value is not None and str(value):
                        return str(value)
            return None

        return basic_identifiers(
            ruid=login_did,
            uid=self.user_id
            or first_value("userId", "uid")
            or next(iter(self.mqtt_user_ids), None),
            vin=first_value("vin"),
            cid=first_value("carId", "car_id", "cid"),
        )

    def _resolve_broker_settings(
        self, config: dict[str, Any]
    ) -> MqttBrokerSettings:
        """Resolve the cluster settings and apply an explicit keepalive override."""
        settings = parse_mqtt_broker_settings(config)
        if self._mqtt_keepalive_override:
            settings = replace(settings, keepalive=float(self.mqtt_keepalive))
        return settings

    @staticmethod
    def _logout_context(
        resolved: MqttTopics,
        basic_info: Mapping[str, Any],
        secret_key: Optional[str],
        settings: MqttBrokerSettings,
    ) -> Optional[_S05Logout]:
        """Return the logout context for a completed login, or ``None``."""
        login_did = resolved.login_did or resolved.device_did
        if not secret_key or not resolved.login_publish or not login_did:
            return None
        return _S05Logout(
            topic=resolved.login_publish,
            login_did=login_did,
            basic_info=basic_info,
            qos=settings.effective_qos,
        )

    async def _open_s05_mqtt(
        self,
        config: dict[str, Any],
        token: str,
        *,
        sda: bool = False,
        vehicle_id: Optional[str] = None,
        settings: Optional[MqttBrokerSettings] = None,
        exchange: Optional[MqttExchangeResult] = None,
    ) -> tuple[
        MqttPacketReader,
        asyncio.StreamWriter,
        MqttTopics,
        dict[str, Any],
        Optional[str],
        Optional[SdaConditionPlan],
        MqttBrokerSettings,
    ]:
        """Connect, subscribe and log in; return the open session and login result.

        The caller owns the returned writer and must close it with
        :meth:`_close_s05_mqtt`, passing the returned packet reader so its
        pending read is cancelled. Every later read of the session must go
        through that packet reader: it keeps a partial packet and the ping
        deadline across calls. The trailing settings carry the resolved
        cluster values and the CONNACK limits applied to the session.
        """
        if settings is None:
            settings = self._resolve_broker_settings(config)
        resolved = resolve_mqtt_topics(config, fallback_did=self.mqtt_client_id)
        login_topic = resolved.login_publish
        login_did = resolved.login_did
        properties_topic = resolved.properties_publish
        device_did = resolved.device_did

        if (
            not settings.usable
            or not login_topic
            or not login_did
            or not device_did
        ):
            raise DeepalAPIError(
                "S05 MQTT configuration did not include required topics."
            )
        host = settings.host
        port = settings.port

        plan = sda_condition_plan(config) if sda else None
        sda_did = (plan.device_did if plan and plan.device_did else None) or device_did
        sda_topic = topic_with_device(properties_topic, sda_did) or properties_topic

        client_id, username = config_mqtt_identity(
            config,
            login_did,
            client_id=self.mqtt_client_id,
            username=self.mqtt_username,
        )
        basic_info = self._mqtt_basic_identifiers(config, login_did)
        self._emit_mqtt(
            "session_open",
            vehicle_id=vehicle_id,
            source="sda" if sda else "s05",
            host=host,
            port=port,
            qos=settings.qos,
            keepalive=settings.keepalive,
            connect_timeout=settings.connect_timeout,
            topics={
                "login": login_topic,
                "properties": properties_topic,
                "properties_set": resolved.properties_set_publish,
                "sda": sda_topic,
                "subscriptions": list(resolved.subscriptions),
            },
        )
        context = await self._async_mqtt_ssl_context()
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port, ssl=context, server_hostname=host),
            timeout=settings.connect_timeout,
        )
        packets = MqttPacketReader(reader, writer)
        try:
            writer.write(
                build_connect_packet(
                    client_id,
                    username,
                    token,
                    keepalive=settings.keepalive,
                    clean_start=self.mqtt_clean_start,
                )
            )
            await writer.drain()
            first, body = await packets.read(settings.connect_timeout)
            connack = parse_connack_info(first, body)
            if connack is None:
                raise DeepalAPIError(
                    "S05 MQTT broker returned a malformed CONNACK."
                )
            settings = settings.with_connack(connack)
            packets.keepalive = settings.effective_keepalive
            if exchange is not None:
                self.last_mqtt_exchange = replace(
                    exchange,
                    qos=settings.qos,
                    keepalive=settings.keepalive,
                    effective_qos=settings.effective_qos,
                    effective_keepalive=settings.effective_keepalive,
                    server_keep_alive=settings.server_keep_alive,
                    maximum_qos=settings.maximum_qos,
                )
            reason_code = connack.reason_code
            if reason_code != 0:
                reason = MQTT_CONNACK_REASONS.get(reason_code, "unknown reason code")
                # A rejected token must not survive the reuse window; force a
                # fresh fetch on the next attempt. The cached connection
                # configuration is dropped too: the rejection may come from a
                # stale broker/topic set.
                self._invalidate_mqtt_token()
                self._invalidate_mqtt_config()
                self._emit_mqtt(
                    "error",
                    vehicle_id=vehicle_id,
                    stage="connack",
                    reason_code=reason_code,
                    reason=reason,
                )
                message = (
                    "S05 MQTT broker rejected connection: "
                    f"reason code {reason_code} ({reason})"
                )
                if reason_code in MQTT_AUTH_REJECTION_CODES:
                    self._reject_mqtt_user_id(token)
                    raise DeepalMqttAuthRejected(message, reason_code=reason_code)
                raise DeepalAPIError(message)
            subscriptions = set(resolved.subscriptions)
            if sda and sda_topic and sda_topic != properties_topic:
                sda_response = (
                    sda_topic[:-4] + "/res"
                    if sda_topic.endswith("/req")
                    else sda_topic
                )
                subscriptions.add(sda_response)
            writer.write(
                build_subscribe_packet(
                    1, sorted(subscriptions), qos=settings.effective_qos
                )
            )
            await writer.drain()
            first, body = await packets.read(settings.connect_timeout)
            packet_id, reasons = parse_suback(first, body)
            if packet_id != 1 or not reasons or any(
                reason >= 0x80 for reason in reasons
            ):
                self._emit_mqtt(
                    "error",
                    vehicle_id=vehicle_id,
                    stage="suback",
                    packet_id=packet_id,
                    reasons=reasons,
                )
                self._reject_mqtt_user_id(token)
                raise DeepalAPIError(
                    "S05 MQTT broker did not acknowledge the subscription."
                )

            login_req_id = new_request_id(login_did)
            login_payload = login_request_payload(
                login_did, login_req_id, basic_info=basic_info
            )
            self._emit_mqtt(
                "publish",
                vehicle_id=vehicle_id,
                stage="login",
                topic=login_topic,
                payload=login_payload,
                services=[
                    {
                        "service_code": "login",
                        "params": {"encryptEnable": 1, "zipType": "gzip"},
                    }
                ],
                request_id=login_req_id,
            )
            writer.write(
                build_publish_packet(
                    login_topic,
                    login_payload,
                    qos=settings.effective_qos,
                    packet_id=self._next_mqtt_packet_id(),
                )
            )
            await writer.drain()

            secret_key: Optional[str] = None
            loop = asyncio.get_running_loop()
            deadline = loop.time() + MQTT_EXCHANGE_TIMEOUT
            while loop.time() < deadline and secret_key is None:
                try:
                    raw = await packets.read_publish(
                        max(0.05, deadline - loop.time())
                    )
                    if raw is None:
                        continue
                    topic, payload = raw.topic, publish_json(raw)
                except asyncio.TimeoutError:
                    break
                except ValueError as err:
                    logger.debug(
                        "Deepal MQTT: skipping a malformed PUBLISH packet (%s)", err
                    )
                    continue
                received_secret = secret_from_login_payload(payload)
                self._emit_mqtt(
                    "receive",
                    vehicle_id=vehicle_id,
                    stage="login",
                    topic=topic,
                    payload=payload,
                    request_id=payload.get("r"),
                    secret_received=bool(received_secret),
                )
                secret_key = received_secret
            if secret_key is None:
                self._emit_mqtt(
                    "timeout",
                    vehicle_id=vehicle_id,
                    stage="login",
                )
                self._reject_mqtt_user_id(token)
            else:
                self._confirm_mqtt_user_id(token)
        except BaseException:
            await self._close_s05_mqtt(
                writer, vehicle_id=vehicle_id, packets=packets
            )
            raise
        return packets, writer, resolved, basic_info, secret_key, plan, settings

    async def _close_s05_mqtt(
        self,
        writer: asyncio.StreamWriter,
        *,
        vehicle_id: Optional[str] = None,
        logout: Optional[_S05Logout] = None,
        timeout: float = MQTT_SOCKET_TIMEOUT,
        packets: Optional[MqttPacketReader] = None,
    ) -> _S05CloseResult:
        """Publish the optional logout, send DISCONNECT and close the session.

        ``timeout`` bounds each drain and the wait for the peer's close; a
        peer that does not answer is aborted instead of holding the caller for
        asyncio's 30-second TLS close wait. ``packets`` cancels the session's
        pending read.
        """
        if packets is not None:
            packets.close()
        logout_sent = False
        logout_error: Optional[str] = None
        if logout is not None:
            try:
                req_id = new_request_id(logout.login_did)
                payload = logout_request_payload(
                    logout.login_did, req_id, basic_info=logout.basic_info
                )
                writer.write(
                    build_publish_packet(
                        logout.topic,
                        payload,
                        qos=logout.qos,
                        packet_id=self._next_mqtt_packet_id(),
                    )
                )
                await asyncio.wait_for(writer.drain(), timeout=timeout)
                logout_sent = True
                self._emit_mqtt(
                    "publish",
                    vehicle_id=vehicle_id,
                    stage="logout",
                    topic=logout.topic,
                    payload=payload,
                    services=[
                        {
                            "service_code": "logout",
                            "params": payload["sers"][0]["params"],
                        }
                    ],
                    request_id=req_id,
                )
            except Exception as exc:
                logout_error = f"{type(exc).__name__}: {exc}"
                self._emit_mqtt(
                    "error",
                    vehicle_id=vehicle_id,
                    stage="logout",
                    error=logout_error,
                    error_type=type(exc).__name__,
                )
        self._emit_mqtt(
            "session_close",
            vehicle_id=vehicle_id,
            logout_sent=logout_sent,
            logout_error=logout_error,
        )
        try:
            writer.write(build_disconnect_packet())
            await asyncio.wait_for(writer.drain(), timeout=timeout)
        except Exception as exc:
            logger.debug("Deepal MQTT DISCONNECT failed: %s", exc)
        try:
            await close_mqtt_writer(writer, timeout)
        except Exception as exc:
            logger.debug("Deepal MQTT close wait failed: %s", exc)
        return _S05CloseResult(
            logout_sent=logout_sent, logout_error=logout_error
        )

    async def _read_s05_params(
        self,
        config: dict[str, Any],
        token: str,
        *,
        sda: bool = False,
        vehicle_id: Optional[str] = None,
    ) -> MqttExchangeResult:
        """Run one MQTT 5.0 login + condition exchange and return the raw parameters."""
        settings = self._resolve_broker_settings(config)
        self.last_mqtt_exchange = MqttExchangeResult(
            params={},
            plan=sda_condition_plan(config) if sda else None,
            qos=settings.qos,
            keepalive=settings.keepalive,
            connect_timeout=settings.connect_timeout,
            effective_qos=settings.effective_qos,
            effective_keepalive=settings.effective_keepalive,
        )
        (
            packets,
            writer,
            resolved,
            basic_info,
            secret_key,
            plan,
            settings,
        ) = await self._open_s05_mqtt(
            config,
            token,
            sda=sda,
            vehicle_id=vehicle_id,
            settings=settings,
            exchange=self.last_mqtt_exchange,
        )
        self.last_mqtt_exchange = replace(
            self.last_mqtt_exchange,
            qos=settings.qos,
            keepalive=settings.keepalive,
            effective_qos=settings.effective_qos,
            effective_keepalive=settings.effective_keepalive,
            server_keep_alive=settings.server_keep_alive,
            maximum_qos=settings.maximum_qos,
        )
        logout = self._logout_context(
            resolved, basic_info, secret_key, settings
        )
        partial: dict[str, Any] = {}
        variants: dict[str, dict[str, Any]] = {}
        source: Optional[str] = None

        def make_result(**kwargs: Any) -> MqttExchangeResult:
            return MqttExchangeResult(
                qos=settings.qos,
                keepalive=settings.keepalive,
                connect_timeout=settings.connect_timeout,
                server_keep_alive=settings.server_keep_alive,
                maximum_qos=settings.maximum_qos,
                effective_qos=settings.effective_qos,
                effective_keepalive=settings.effective_keepalive,
                **kwargs,
            )

        async def finish(result: MqttExchangeResult) -> MqttExchangeResult:
            close = await self._close_s05_mqtt(
                writer,
                vehicle_id=vehicle_id,
                logout=logout,
                timeout=settings.connect_timeout,
                packets=packets,
            )
            return replace(
                result,
                logout_sent=close.logout_sent,
                logout_error=close.logout_error,
            )

        try:
            properties_topic = resolved.properties_publish
            device_did = resolved.device_did
            login_did = resolved.login_did or device_did
            sda_did = (
                (plan.device_did if plan and plan.device_did else None) or device_did
            )
            sda_topic = topic_with_device(properties_topic, sda_did) or properties_topic
            if not properties_topic or not device_did or not secret_key:
                return await finish(make_result(params={}, plan=plan))

            model_code: Optional[str] = None
            probe_labels: dict[str, str] = {}
            if sda:
                probes: tuple[tuple[str, Optional[tuple[str, ...]]], ...] = (
                    ("sda-mqtt", None),
                )
                if plan and plan.property_codes:
                    probes += (("sda-mqtt-properties", plan.property_codes),)
                if plan and plan.strategy_codes:
                    probes += (("sda-mqtt-strategies", plan.strategy_codes),)
                probes += (
                    ("sda-mqtt-sections", SDA_CONDITION_SECTIONS),
                    ("legacy-mqtt", None),
                )
            else:
                probes = (("legacy-mqtt", None),)
            probe_index = -1
            probe_deadline: Optional[float] = None
            loop = asyncio.get_running_loop()
            exchange_timeout = self.mqtt_exchange_timeout or MQTT_EXCHANGE_TIMEOUT
            deadline = loop.time() + exchange_timeout

            def publish_probe(index: int) -> None:
                nonlocal probe_deadline
                label, signal_list = probes[index]
                req_id = new_request_id(sda_did or device_did)
                if label.startswith("sda"):
                    services = sda_condition_request_services(
                        signal_list=list(signal_list) if signal_list else None,
                        service_code=(
                            plan.service_code if plan else SDA_CONDITION_SERVICE
                        ),
                        command_code=(
                            plan.command_code if plan else SDA_CONDITION_COMMAND
                        ),
                        strategy_code=(
                            plan.strategy_codes[0]
                            if plan and plan.strategy_codes
                            else None
                        ),
                        strategy_id=(
                            plan.strategy_ids[0]
                            if plan and plan.strategy_ids
                            else None
                        ),
                    )
                    request = sda_condition_request_payload(
                        sda_did or device_did,
                        login_did,
                        secret_key,
                        req_id,
                        basic_info=basic_info,
                        signal_list=list(signal_list) if signal_list else None,
                        service_code=(
                            plan.service_code if plan else SDA_CONDITION_SERVICE
                        ),
                        command_code=(
                            plan.command_code if plan else SDA_CONDITION_COMMAND
                        ),
                        strategy_code=(
                            plan.strategy_codes[0]
                            if plan and plan.strategy_codes
                            else None
                        ),
                        strategy_id=(
                            plan.strategy_ids[0]
                            if plan and plan.strategy_ids
                            else None
                        ),
                    )
                    topic = sda_topic or properties_topic
                else:
                    services = condition_request_services()
                    request = condition_request_payload(
                        device_did,
                        login_did,
                        secret_key,
                        req_id,
                        basic_info=basic_info,
                    )
                    topic = properties_topic
                probe_labels[req_id] = label
                variants.setdefault(label, {})
                probe_deadline = loop.time() + self.mqtt_sda_probe_grace
                self._emit_mqtt(
                    "publish",
                    vehicle_id=vehicle_id,
                    stage="condition",
                    source=label,
                    topic=topic,
                    payload=request,
                    services=services,
                    request_id=req_id,
                )
                writer.write(
                    build_publish_packet(
                        topic,
                        request,
                        qos=settings.effective_qos,
                        packet_id=self._next_mqtt_packet_id(),
                    )
                )

            def advance_probe() -> bool:
                """Publish the next condition variant; False when exhausted."""
                nonlocal probe_index
                if probe_index + 1 >= len(probes):
                    return False
                probe_index += 1
                publish_probe(probe_index)
                return True

            def attempted_variants() -> dict[str, dict[str, Any]]:
                for label, _signal_list in probes[: probe_index + 1]:
                    variants.setdefault(label, {})
                return variants

            if advance_probe():
                await writer.drain()

            while loop.time() < deadline:
                if (
                    probe_index >= 0
                    and probe_deadline is not None
                    and loop.time() >= probe_deadline
                    and advance_probe()
                ):
                    await writer.drain()
                wait = deadline - loop.time()
                if (
                    probe_index >= 0
                    and probe_deadline is not None
                    and probe_index + 1 < len(probes)
                ):
                    wait = min(wait, max(0.05, probe_deadline - loop.time()))
                try:
                    raw = await packets.read_publish(max(0.05, wait))
                    if raw is None:
                        continue
                    topic, payload = raw.topic, publish_json(raw)
                except asyncio.TimeoutError:
                    if advance_probe():
                        await writer.drain()
                        continue
                    break
                except ValueError as err:
                    self._emit_mqtt(
                        "error",
                        vehicle_id=vehicle_id,
                        stage="condition",
                        error=f"malformed publish: {err}",
                    )
                    logger.debug(
                        "Deepal MQTT: skipping a malformed PUBLISH packet (%s)", err
                    )
                    continue

                params = self._s05_params_from_payload(payload, secret_key)
                model_code = self._model_code_from_payload(payload) or model_code
                label = probe_labels.get(str(payload.get("r")), None)
                self._emit_mqtt(
                    "receive",
                    vehicle_id=vehicle_id,
                    stage="condition",
                    source=label,
                    topic=topic,
                    payload=payload,
                    params=params,
                    decoded=bool(params),
                    request_id=payload.get("r"),
                )
                if not params:
                    continue
                if label:
                    variants[label] = params
                    source = label
                if topic.endswith("/properties/get/res") and len(params) > 10:
                    self._log_s05_discovery(params)
                    return await finish(
                        make_result(
                            params=params,
                            source=source,
                            variants=attempted_variants(),
                            plan=plan,
                            model_code=model_code,
                        )
                    )
                partial.update(params)
                if probe_index >= 0 and len(partial) > 30:
                    self._log_s05_discovery(partial)
                    return await finish(
                        make_result(
                            params=partial,
                            source=source,
                            variants=attempted_variants(),
                            plan=plan,
                            model_code=model_code,
                        )
                    )

            self._log_s05_discovery(partial)
            self._emit_mqtt(
                "timeout",
                vehicle_id=vehicle_id,
                stage="condition",
                source=source,
                partial=partial,
                variants=attempted_variants(),
            )
            return await finish(
                make_result(
                    params=partial,
                    source=source,
                    variants=attempted_variants(),
                    plan=plan,
                    model_code=model_code,
                )
            )
        except BaseException:
            close = await self._close_s05_mqtt(
                writer,
                vehicle_id=vehicle_id,
                logout=logout,
                timeout=settings.connect_timeout,
                packets=packets,
            )
            if self.last_mqtt_exchange is not None:
                self.last_mqtt_exchange = replace(
                    self.last_mqtt_exchange,
                    params=partial,
                    source=source,
                    variants=variants,
                    plan=plan,
                    logout_sent=close.logout_sent,
                    logout_error=close.logout_error,
                )
            raise

    async def s05_wait_for_report(
        self,
        vehicle_id: str,
        *,
        previous_timestamp: Optional[int] = None,
        interval: float = 5.0,
        timeout: float = 60.0,
        vin: Optional[str] = None,
    ) -> Optional[VehicleCondition]:
        """Wait for a newer report, using the live session when connected."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.05, timeout)
        session = self.mqtt_session
        if session is not None and session.supports(vehicle_id):
            if session.is_connected:
                return await session.wait_for_report(
                    vehicle_id,
                    previous_timestamp=previous_timestamp,
                    interval=interval,
                    timeout=max(0.05, deadline - loop.time()),
                )
            if session.is_connecting:
                await session.wait_connected(
                    timeout=min(
                        MQTT_LIVE_FALLBACK_WAIT,
                        max(0.0, deadline - loop.time()),
                    )
                )
                if session.is_connected:
                    return await session.wait_for_report(
                        vehicle_id,
                        previous_timestamp=previous_timestamp,
                        interval=interval,
                        timeout=max(0.05, deadline - loop.time()),
                    )
        await self._acquire_oneshot_mqtt(
            queue_timeout=max(0.05, deadline - loop.time()),
            live_timeout=max(0.05, deadline - loop.time()),
        )
        try:
            session = self.mqtt_session
            if not (
                session is not None
                and session.supports(vehicle_id)
                and session.is_connected
            ):
                return await self._s05_wait_for_report_oneshot(
                    vehicle_id,
                    previous_timestamp=previous_timestamp,
                    interval=interval,
                    timeout=max(0.05, deadline - loop.time()),
                    vin=vin,
                )
        finally:
            self._release_oneshot_mqtt()
        # The long wait must not hold the transport lock: a reconnect has to be
        # able to close the socket and fail the pending request.
        if session is None:
            raise DeepalAPIError("The live MQTT session is not available.")
        return await session.wait_for_report(
            vehicle_id,
            previous_timestamp=previous_timestamp,
            interval=interval,
            timeout=max(0.05, deadline - loop.time()),
        )

    async def _s05_wait_for_report_oneshot(
        self,
        vehicle_id: str,
        *,
        previous_timestamp: Optional[int] = None,
        interval: float = 5.0,
        timeout: float = 60.0,
        vin: Optional[str] = None,
    ) -> Optional[VehicleCondition]:
        """Wait for a newer S05 report over one bounded MQTT exchange.

        Opens a single session and re-publishes the condition request every
        ``interval`` seconds until a snapshot newer than ``previous_timestamp``
        arrives or the caller's ``timeout`` expires, so a wake refresh does not
        open one session per poll. Returns ``None`` when no newer report
        arrives in time; a broken session raises ``DeepalAPIError`` so the
        caller can retry with the remaining budget. The caller holds the MQTT
        transport lock for the whole (bounded) session because the broker
        closes concurrent sessions that share the account identity.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout

        async def open_session() -> tuple[Any, ...]:
            """Bootstrap and open a session with fresh material each try."""
            config = await self.get_mqtt_config(vehicle_id)
            token = await self.get_mqtt_token()
            opened = await self._open_s05_mqtt(
                config, token, vehicle_id=vehicle_id
            )
            packets, writer, secret_key = opened[0], opened[1], opened[4]
            if secret_key is None and self._mqtt_rejected_user_id is not None:
                await self._close_s05_mqtt(
                    writer, vehicle_id=vehicle_id, packets=packets
                )
                raise DeepalAPIError("S05 MQTT login did not return a secretKey.")
            return opened

        try:
            (
                packets,
                writer,
                resolved,
                basic_info,
                secret_key,
                _plan,
                settings,
            ) = await asyncio.wait_for(
                self._retry_mqtt_auth(open_session),
                timeout=max(0.05, deadline - loop.time()),
            )
        except (asyncio.TimeoutError, EOFError, OSError, ssl.SSLError) as exc:
            self._emit_mqtt(
                "error",
                vehicle_id=vehicle_id,
                stage="report_wait",
                error=str(exc),
                error_type=type(exc).__name__,
            )
            raise DeepalAPIError(
                f"S05 MQTT report wait failed: {exc}"
            ) from exc
        logout = self._logout_context(
            resolved, basic_info, secret_key, settings
        )
        try:
            if loop.time() >= deadline:
                return None
            request_timeout = (
                self.mqtt_exchange_timeout or MQTT_EXCHANGE_TIMEOUT
            )
            while True:
                wait = max(
                    0.05, min(request_timeout, deadline - loop.time())
                )
                try:
                    condition = await self._request_condition_on_session(
                        packets,
                        writer,
                        resolved,
                        basic_info,
                        secret_key,
                        vehicle_id,
                        vin,
                        settings,
                        wait,
                        require_timestamp=previous_timestamp is not None,
                    )
                except (
                    asyncio.TimeoutError,
                    EOFError,
                    OSError,
                    ssl.SSLError,
                ) as exc:
                    self._emit_mqtt(
                        "error",
                        vehicle_id=vehicle_id,
                        stage="report_wait",
                        error=str(exc),
                        error_type=type(exc).__name__,
                    )
                    raise DeepalAPIError(
                        f"S05 MQTT report wait failed: {exc}"
                    ) from exc
                if condition is not None:
                    timestamp = condition.last_updated_timestamp
                    if previous_timestamp is None or (
                        timestamp is not None
                        and timestamp > previous_timestamp
                    ):
                        self._emit_mqtt(
                            "result",
                            vehicle_id=vehicle_id,
                            stage="report_wait",
                            source="legacy-mqtt",
                            timestamp=timestamp,
                        )
                        return condition
                remaining = deadline - loop.time()
                if remaining <= 0:
                    self._emit_mqtt(
                        "timeout",
                        vehicle_id=vehicle_id,
                        stage="report_wait",
                        previous_timestamp=previous_timestamp,
                    )
                    return None
                await asyncio.sleep(min(interval, remaining))
        finally:
            await self._close_s05_mqtt(
                writer,
                vehicle_id=vehicle_id,
                logout=logout,
                timeout=settings.connect_timeout,
                packets=packets,
            )

    async def _request_condition_on_session(
        self,
        packets: MqttPacketReader,
        writer: asyncio.StreamWriter,
        resolved: MqttTopics,
        basic_info: Mapping[str, Any],
        secret_key: str,
        vehicle_id: str,
        vin: Optional[str],
        settings: MqttBrokerSettings,
        wait: float,
        *,
        require_timestamp: bool,
    ) -> Optional[VehicleCondition]:
        """Request one condition snapshot on an already open MQTT session.

        Returns a complete snapshot, or ``None`` when the reply did not arrive
        within ``wait`` or was incomplete. With ``require_timestamp`` a
        response without a report timestamp field does not count: the parser's
        current-time fallback must not make it look fresh.
        """
        properties_topic = resolved.properties_publish
        device_did = resolved.device_did
        login_did = resolved.login_did or device_did
        if not properties_topic or not device_did or not secret_key:
            raise DeepalAPIError(
                "S05 MQTT session is missing the properties topic or the secretKey."
            )
        req_id = new_request_id(device_did)
        request = condition_request_payload(
            device_did,
            login_did,
            secret_key,
            req_id,
            basic_info=basic_info,
        )
        self._emit_mqtt(
            "publish",
            vehicle_id=vehicle_id,
            stage="report_wait_request",
            topic=properties_topic,
            payload=request,
            services=condition_request_services(),
            request_id=req_id,
        )
        writer.write(
            build_publish_packet(
                properties_topic,
                request,
                qos=settings.effective_qos,
                packet_id=self._next_mqtt_packet_id(),
            )
        )
        await writer.drain()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait
        partial: dict[str, Any] = {}
        model_code: Optional[str] = None
        while loop.time() < deadline:
            try:
                raw = await packets.read_publish(
                    max(0.05, deadline - loop.time())
                )
                if raw is None:
                    continue
                topic, payload = raw.topic, publish_json(raw)
            except asyncio.TimeoutError:
                self._emit_mqtt(
                    "timeout",
                    vehicle_id=vehicle_id,
                    stage="report_wait_request",
                    request_id=req_id,
                    partial=partial,
                )
                return None
            except ValueError as err:
                self._emit_mqtt(
                    "error",
                    vehicle_id=vehicle_id,
                    stage="report_wait_request",
                    error=f"malformed publish: {err}",
                )
                logger.debug(
                    "Deepal MQTT: skipping a malformed PUBLISH packet (%s)", err
                )
                continue
            # The vehicle may answer the condition request directly or emit an
            # asynchronous properties/report with its own request id. Both are
            # valid sources as long as they decrypt and carry a newer report;
            # the caller applies the timestamp check.
            params = self._s05_params_from_payload(payload, secret_key)
            model_code = self._model_code_from_payload(payload) or model_code
            self._emit_mqtt(
                "receive",
                vehicle_id=vehicle_id,
                stage="report_wait_request",
                topic=topic,
                payload=payload,
                params=params,
                decoded=bool(params),
                request_id=payload.get("r"),
            )
            if not params:
                continue
            partial.update(params)
            if len(partial) > 10:
                break
        else:
            self._emit_mqtt(
                "timeout",
                vehicle_id=vehicle_id,
                stage="report_wait_request",
                request_id=req_id,
                partial=partial,
            )
            return None
        if require_timestamp and not any(
            key in partial
            for key in ("lastUpdatedTime", "lastUpdatedAt", "latestDate")
        ):
            self._emit_mqtt(
                "timeout",
                vehicle_id=vehicle_id,
                stage="report_wait_request",
                request_id=req_id,
                partial=partial,
                reason="no_timestamp",
            )
            return None
        normalized = normalize_condition_params(partial, model_code)
        condition = self.parse_condition(
            normalized,
            vehicle_id,
            vin=vin,
            model_code=model_code,
        )
        apply_location(condition, partial)
        condition.mqtt_raw_data = partial
        condition.condition_source = "legacy-mqtt"
        return condition

    async def wake_vehicle(self, vehicle_id: str) -> None:
        """Wake an MQTT-backed vehicle, using the live session when connected."""
        session = self.mqtt_session
        if session is not None and session.supports(vehicle_id):
            if session.is_connected:
                await session.wake(
                    vehicle_id,
                    timeout=self.mqtt_wake_timeout or MQTT_EXCHANGE_TIMEOUT,
                )
                return
            if session.is_connecting:
                await session.wait_connected(
                    timeout=min(
                        MQTT_LIVE_FALLBACK_WAIT,
                        self.mqtt_wake_timeout or MQTT_EXCHANGE_TIMEOUT,
                    )
                )
                if session.is_connected:
                    await session.wake(
                        vehicle_id,
                        timeout=(
                            self.mqtt_wake_timeout or MQTT_EXCHANGE_TIMEOUT
                        ),
                    )
                    return
        await self._acquire_oneshot_mqtt(
            queue_timeout=MQTT_ONESHOT_QUEUE_WAIT,
            live_timeout=MQTT_LIVE_FALLBACK_WAIT,
        )
        try:
            session = self.mqtt_session
            if not (
                session is not None
                and session.supports(vehicle_id)
                and session.is_connected
            ):
                await self._wake_vehicle_oneshot(vehicle_id)
                return
        finally:
            self._release_oneshot_mqtt()
        if session is None:
            raise DeepalAPIError("The live MQTT session is not available.")
        await session.wake(
            vehicle_id,
            timeout=self.mqtt_wake_timeout or MQTT_EXCHANGE_TIMEOUT,
        )

    async def _wake_vehicle_oneshot(self, vehicle_id: str) -> None:
        """Wake a vehicle through a one-shot MQTT exchange.

        Publishes the app's ``TxWakeup``/``Cnr_ReWakeup`` service on the
        ``properties/set/req`` topic and returns once the gateway acknowledges
        it with ``000000``. The vehicle then reports within a few seconds; the
        caller polls the condition for the fresh snapshot. The caller holds
        the MQTT transport lock because all vehicles of an account share the
        broker client identity. A failed wake drops the cached connection
        configuration and auth token, so the next attempt does not reuse
        material that may have caused the failure.
        """
        try:
            await self._retry_mqtt_auth(
                lambda: self._wake_vehicle_locked(vehicle_id)
            )
        except Exception:
            self._mqtt_configs.pop(vehicle_id, None)
            self._invalidate_mqtt_token()
            raise

    async def _wake_vehicle_locked(self, vehicle_id: str) -> None:
        self.last_mqtt_exchange = None
        config = await self.get_mqtt_config(vehicle_id)
        token = await self.get_mqtt_token()
        # The wake must be queued for an offline vehicle, so it always asks
        # for QoS 1 even when the cluster advertises QoS 0 for telemetry. The
        # CONNACK maximum_qos still caps the value.
        settings = replace(self._resolve_broker_settings(config), qos=1)
        exchange = MqttExchangeResult(params={}, source="wake", qos=1)
        try:
            (
                packets,
                writer,
                resolved,
                basic_info,
                secret_key,
                _plan,
                settings,
            ) = await self._open_s05_mqtt(
                config,
                token,
                vehicle_id=vehicle_id,
                settings=settings,
                exchange=exchange,
            )
        except (asyncio.TimeoutError, EOFError, OSError, ssl.SSLError) as exc:
            self._emit_mqtt(
                "error",
                vehicle_id=vehicle_id,
                stage="wake",
                error=str(exc),
                error_type=type(exc).__name__,
            )
            raise DeepalAPIError(f"S05 MQTT wake failed: {exc}") from exc

        if settings.maximum_qos == 0:
            logger.warning(
                "Deepal MQTT broker caps QoS at 0 for %s; the wake cannot be "
                "queued while the vehicle is offline",
                mask_identifier(vehicle_id),
            )

        logout = self._logout_context(
            resolved, basic_info, secret_key, settings
        )

        try:
            try:
                set_topic = resolved.properties_set_publish
                device_did = resolved.device_did
                login_did = resolved.login_did
                if not set_topic or not device_did or not login_did:
                    raise DeepalAPIError(
                        "S05 MQTT configuration did not include the properties/set topic."
                    )
                if not secret_key:
                    raise DeepalAPIError("S05 MQTT login did not return a secretKey.")

                req_id = new_request_id(device_did)
                wake_payload = wake_request_payload(
                    device_did,
                    login_did,
                    secret_key,
                    req_id,
                    basic_info=basic_info,
                )
                self._emit_mqtt(
                    "publish",
                    vehicle_id=vehicle_id,
                    stage="wake",
                    topic=set_topic,
                    payload=wake_payload,
                    services=wake_request_services(req_id),
                    request_id=req_id,
                )
                writer.write(
                    build_publish_packet(
                        set_topic,
                        wake_payload,
                        # At QoS 1 the broker queues the wake for the vehicle
                        # session when the car is deeply asleep and offline
                        # instead of dropping it. The packet id is unique per
                        # session.
                        qos=settings.effective_qos,
                        packet_id=self._next_mqtt_packet_id(),
                    )
                )
                await writer.drain()
                logger.info(
                    "Deepal wake for %s published on the properties/set topic",
                    mask_identifier(vehicle_id),
                )

                loop = asyncio.get_running_loop()
                started = loop.time()
                wait_seconds = self.mqtt_wake_timeout or MQTT_EXCHANGE_TIMEOUT
                deadline = started + wait_seconds
                observed: list[str] = []
                while loop.time() < deadline:
                    try:
                        first, body = await packets.read(
                            max(0.05, deadline - loop.time())
                        )
                    except asyncio.TimeoutError:
                        break
                    if first >> 4 != 3:
                        observed.append(f"packet_type={first >> 4}")
                        continue
                    try:
                        raw = parse_publish_raw(first, body)
                        if raw.packet_id is not None:
                            # Acknowledge before decoding: a QoS 1 message
                            # that is not JSON must not be redelivered.
                            writer.write(build_puback_packet(raw.packet_id))
                            await writer.drain()
                        topic, payload = raw.topic, publish_json(raw)
                    except ValueError as err:
                        logger.debug(
                            "Deepal MQTT: skipping a malformed PUBLISH packet (%s)",
                            err,
                        )
                        continue
                    matched = payload.get("r") == req_id
                    result = self._service_result_from_payload(payload, secret_key)
                    self._emit_mqtt(
                        "receive",
                        vehicle_id=vehicle_id,
                        stage="wake",
                        topic=topic,
                        payload=payload,
                        request_id=payload.get("r"),
                        matched=matched,
                        result=result,
                    )
                    observed.append(
                        "topic={} r={} result={}".format(
                            "/".join(topic.rsplit("/", 2)[-2:]),
                            "match" if matched else "other",
                            result,
                        )
                    )
                    if not matched or result is None:
                        continue
                    code, success = result
                    if success or code in WAKE_OK_CODES:
                        self._emit_mqtt(
                            "result",
                            vehicle_id=vehicle_id,
                            stage="wake",
                            code=code,
                            success=success,
                            duration_s=round(loop.time() - started, 1),
                        )
                        logger.info(
                            "Deepal wake for %s acknowledged with code %s after "
                            "%.1f s",
                            mask_identifier(vehicle_id),
                            code,
                            loop.time() - started,
                        )
                        return
                    self._emit_mqtt(
                        "error",
                        vehicle_id=vehicle_id,
                        stage="wake",
                        code=code,
                        error=f"wake rejected with code {code}",
                    )
                    raise DeepalAPIError(
                        f"Vehicle wake was rejected: {code}", code=code
                    )
                summary = "; ".join(observed[:8])
                if len(observed) > 8:
                    summary += f" (+{len(observed) - 8} more)"
                self._emit_mqtt(
                    "timeout",
                    vehicle_id=vehicle_id,
                    stage="wake",
                    observed=observed[:8],
                    wait_seconds=wait_seconds,
                )
                logger.warning(
                    "Deepal wake for %s got no acknowledgement within %.0f s: %s",
                    mask_identifier(vehicle_id),
                    wait_seconds,
                    summary or "no publishes received",
                )
                raise DeepalAPIError("Vehicle wake did not return a response.")
            except (asyncio.TimeoutError, EOFError, OSError, ssl.SSLError) as exc:
                self._emit_mqtt(
                    "error",
                    vehicle_id=vehicle_id,
                    stage="wake",
                    error=str(exc),
                    error_type=type(exc).__name__,
                )
                raise DeepalAPIError(f"S05 MQTT wake failed: {exc}") from exc
        finally:
            close = await self._close_s05_mqtt(
                writer,
                vehicle_id=vehicle_id,
                logout=logout,
                timeout=settings.connect_timeout,
                packets=packets,
            )
            if self.last_mqtt_exchange is not None:
                self.last_mqtt_exchange = replace(
                    self.last_mqtt_exchange,
                    logout_sent=close.logout_sent,
                    logout_error=close.logout_error,
                )

    @staticmethod
    def _service_result_from_payload(
        payload: dict[str, Any], secret_key: str
    ) -> Optional[tuple[str, bool]]:
        """Return the first service result ``(code, success)`` of one MQTT message."""
        req_id = payload.get("r")
        if not isinstance(req_id, str):
            return None
        for field in ("rs", "sers"):
            encrypted = payload.get(field)
            if not isinstance(encrypted, str) or not encrypted:
                continue
            try:
                items = aes_cbc_decrypt(encrypted, secret_key, req_id)
            except (ValueError, json.JSONDecodeError, OSError):
                continue
            for item in items:
                if isinstance(item, dict) and item.get("code"):
                    return str(item["code"]), bool(item.get("success"))
        return None

    @staticmethod
    def _model_code_from_payload(payload: Mapping[str, Any]) -> Optional[str]:
        """Return the vehicle model code advertised by one MQTT envelope.

        The condition responses carry the basic identifiers in ``b``; the app
        uses ``mc`` (with ``modelCode`` as a defensive alias). A response
        without the field returns ``None`` so the generic normalizer rule
        applies.
        """
        basic = payload.get("b")
        if not isinstance(basic, Mapping):
            return None
        code = basic.get("mc") or basic.get("modelCode")
        return str(code) if code else None

    @staticmethod
    def _s05_params_from_payload(
        payload: dict[str, Any], secret_key: str
    ) -> dict[str, Any]:
        """Read the condition parameters of one MQTT message.

        A plain ``sers`` list (``e: 0`` or an unencrypted service list) merges
        the ``params``/``data`` of the known condition services without
        attempting AES. A string ``rs``/``sers`` keeps the AES-CBC path.
        """
        params: dict[str, Any] = {}
        for field in ("rs", "sers"):
            services = payload.get(field)
            if not isinstance(services, list):
                continue
            for item in services:
                if not isinstance(item, Mapping):
                    continue
                if not is_condition_service_code(item.get("service_code")):
                    continue
                for key in ("params", "data"):
                    value = item.get(key)
                    if isinstance(value, Mapping):
                        params.update(value)
        if params:
            return params

        req_id = payload.get("r")
        if not isinstance(req_id, str):
            return {}
        for field in ("rs", "sers"):
            encrypted = payload.get(field)
            if not isinstance(encrypted, str) or not encrypted:
                continue
            try:
                items = aes_cbc_decrypt(encrypted, secret_key, req_id)
            except (ValueError, json.JSONDecodeError, OSError):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                service_code = item.get("service_code")
                item_params = item.get("params")
                item_data = item.get("data")
                if service_code in S05_SERVICE_CODES or service_code in SDA_SERVICE_CODES:
                    merged = False
                    if isinstance(item_params, dict):
                        params.update(item_params)
                        merged = True
                    if isinstance(item_data, dict):
                        params.update(item_data)
                        merged = True
                    if merged:
                        continue
                if logger.isEnabledFor(logging.DEBUG):
                    logger.debug(
                        "S05 MQTT unmapped service_code=%s keys=%s",
                        service_code,
                        sorted(item_params)
                        if isinstance(item_params, dict)
                        else repr(item_params),
                    )
        return params

    def _load_private_key(self):
        if not self.private_key_pem:
            raise DeepalCommandNotReady(
                "Login private key is required to sign commands."
            )
        try:
            return serialization.load_pem_private_key(
                self.private_key_pem.encode(), password=None
            )
        except (ValueError, TypeError) as exc:
            raise DeepalCommandAuthError(
                "The stored login private key is not usable; log in again to "
                "register a new command-signing key."
            ) from exc

    def sign_payload(
        self, payload: dict[str, Any], omit_keys: Optional[set[str]] = None
    ) -> str:
        """Sign a command payload with the login keypair.

        The default ``app`` policy signs alphabetically sorted ``key=value``
        pairs excluding exactly ``sign``, ``class`` and ``command``, including
        an empty ``rcToken``. The ``legacy`` policy keeps the per-command
        omission sets for rollback and live A/B checks.
        """
        private_key = self._load_private_key()
        if self.signing_policy == SIGNING_POLICY_LEGACY:
            omitted = set(omit_keys or ())
            omitted.add("sign")
        else:
            omitted = APP_SIGN_EXCLUDED_KEYS
        parts = []
        for key in sorted(payload):
            if key in omitted:
                continue
            value = payload[key]
            if isinstance(value, bool):
                value = str(value).lower()
            elif value is None:
                value = "null"
            parts.append(f"{key}={value}")
        canonical = "&".join(parts)
        signature = private_key.sign(
            canonical.encode(), padding.PKCS1v15(), hashes.SHA256()
        )
        return base64.encodebytes(signature).decode()

    async def get_serial_data(self, serial_type: str = "1") -> str:
        """Fetch the encrypted vehicle serial number used by signed commands."""
        data = await self._request(
            INTL_GET_SERIAL_NO,
            json_data={"type": serial_type},
            auth_required=True,
        )
        if not isinstance(data, str):
            raise DeepalAPIError("Unexpected serial number response.")
        return data

    def decrypt_serial_no(self, serial_data: str) -> str:
        """Decrypt a serial number with the login private key.

        A malformed ciphertext, a failed decryption or a result that is not a
        printable serial (PKCS#1 v1.5 with the wrong key can return garbage
        without an error) raises ``DeepalCommandAuthError``.
        """
        private_key = self._load_private_key()
        failure = DeepalCommandAuthError(
            "Could not decrypt the vehicle serial number; log in again to "
            "register a new command-signing key."
        )
        try:
            ciphertext = base64.b64decode(
                "".join(str(serial_data).split()), validate=True
            )
            serial = private_key.decrypt(ciphertext, padding.PKCS1v15()).decode().strip()
        except ValueError as exc:  # binascii.Error and UnicodeError included
            raise failure from exc
        if not serial or not serial.isprintable():
            raise failure
        return serial

    async def get_security_code_status(self) -> dict[str, Any]:
        """Fetch the control PIN status before exchanging it.

        The official app always calls this immediately before ``check-code``
        (live capture, changelog of BeauGiles/ha-deepal-cloud 0.3.4).
        """
        data = await self._request(
            INTL_GET_SECURITY_CODE_STATUS, json_data={}, auth_required=True
        )
        return data if isinstance(data, dict) else {}

    async def check_control_code(self, control_pin: str) -> str:
        """Exchange the remote-control PIN for an rcToken."""
        status = await self.get_security_code_status()
        retry_quantity = status.get("retryQuantity")
        try:
            remaining = int(retry_quantity) if retry_quantity is not None else None
        except (TypeError, ValueError):
            remaining = None
        if remaining is not None and remaining <= 0:
            raise DeepalRateLimitError(
                "No control-code attempts left; wait for the lockout to expire or "
                "reset the PIN in the My Changan app."
            )
        data = await self._request(
            INTL_CHECK_CONTROL_CODE,
            json_data={"safeCode": self.encrypt_request_value(control_pin)},
            auth_required=True,
        )
        if not isinstance(data, dict) or not data.get("rcToken"):
            raise DeepalCommandAuthError("Control-code check did not return an rcToken.")
        self.rc_token = str(data["rcToken"])
        return self.rc_token

    async def _exchange_rc_token(self, rejected: Optional[str] = None) -> str:
        """Return a usable rcToken, exchanging the control PIN at most once.

        Runs under a lock: a caller whose token was rejected gets the token
        another command already exchanged instead of clearing it, and only a
        token that is still the rejected one (or no token) triggers a new PIN
        exchange.
        """
        async with self._rc_token_lock:
            current = self.rc_token
            if current and current != rejected:
                return current
            self.rc_token = None
            return await self.check_control_code(self.control_pin)

    @staticmethod
    def _is_coded_rejection(exc: DeepalError) -> bool:
        """Return whether a command error proves the gateway rejected it.

        A 5xx answer, an invalid body or an error without a gateway code may
        come after the command was forwarded to the car, so it must not be
        replayed. Authentication rejections stay retryable.
        """
        if not isinstance(exc, DeepalAPIError):
            return True
        if exc.status_code is not None and exc.status_code >= 500:
            return False
        return exc.code not in (None, "")

    async def _signed_command(
        self,
        path: str,
        vehicle_id: str,
        payload: dict[str, Any],
        serial_type: str = "1",
        require_rc_token: bool = False,
        sign_omit_keys: Optional[set[str]] = None,
    ) -> str:
        if not self.private_key_pem:
            raise DeepalCommandNotReady(
                "Login private key is required to sign commands."
            )
        reused_rc_token = False
        rc_token: Optional[str] = None
        if require_rc_token:
            # The token is kept locally: another command may clear or replace
            # ``self.rc_token`` while this one fetches its serial number.
            rc_token = self.rc_token
            if rc_token:
                reused_rc_token = True
            elif self.control_pin:
                rc_token = await self._exchange_rc_token()
            else:
                raise DeepalCommandNotReady("Control PIN is required for this command.")

        serial_data = await self.get_serial_data(serial_type)
        serial_no = self.decrypt_serial_no(serial_data)
        signed_payload = {
            **payload,
            "seriralNo": serial_no,
            "vehicleId": vehicle_id,
        }
        if require_rc_token and rc_token:
            signed_payload["rcToken"] = rc_token
        signed_payload["sign"] = self.sign_payload(
            signed_payload, omit_keys=sign_omit_keys
        )

        try:
            data = await self._request(
                path, json_data=signed_payload, auth_required=True
            )
        except DeepalRateLimitError:
            # A rate limit is not a stale token: exchanging the PIN would spend
            # one of the account's attempts and replaying the command ignores
            # the gateway backoff. Let the caller handle the rate limit.
            raise
        except (DeepalAPIError, DeepalAuthError) as exc:
            # A cached rcToken is a session that expires (the official app asks
            # for the control PIN again roughly weekly); the server only reveals
            # it is stale when it rejects a command that reused it. Exchange a
            # fresh token with the stored PIN and retry once, but only after a
            # coded rejection: a 5xx or codeless failure may have reached the car.
            if not (
                require_rc_token
                and reused_rc_token
                and self.control_pin
                and self._is_coded_rejection(exc)
            ):
                raise
            rc_token = await self._exchange_rc_token(rejected=rc_token)
            signed_payload["rcToken"] = rc_token or ""
            signed_payload["sign"] = self.sign_payload(
                signed_payload, omit_keys=sign_omit_keys
            )
            data = await self._request(
                path, json_data=signed_payload, auth_required=True
            )

        if not isinstance(data, dict) or not data.get("commandId"):
            raise DeepalAPIError("Control command did not return a commandId.")
        return str(data["commandId"])

    async def control_air_conditioner(
        self,
        vehicle_id: str,
        enabled: bool,
        target_temp_c: float,
        run_time: int = 30,
        wind_mode: int = 1,
    ) -> str:
        """Turn the cabin air conditioner on or off and set its target temperature."""
        return await self._signed_command(
            path=INTL_CONTROL_AIR_CONDITIONER,
            vehicle_id=vehicle_id,
            payload={
                "command": "air",
                "enabled": enabled,
                "runTime": run_time,
                "targetTemp": int(round(target_temp_c * 10)),
                "windMode": wind_mode,
            },
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_condition_inquiry(self, vehicle_id: str) -> str:
        """Ask the vehicle to report fresh condition data."""
        return await self._signed_command(
            path=INTL_CONDITION_INQUIRY,
            vehicle_id=vehicle_id,
            payload={"command": "COMMAND_GET_NEW_CONDITION"},
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_doors(self, vehicle_id: str, open_value: bool) -> str:
        """Lock (`open_value=False`) or unlock (`open_value=True`) the vehicle.

        The app base request class always carries ``command``, set to ``lock``
        for this endpoint; it stays outside the canonical signature.
        """
        return await self._signed_command(
            path=INTL_CONTROL_DOORS,
            vehicle_id=vehicle_id,
            payload={"command": "lock", "open": open_value},
            require_rc_token=True,
            sign_omit_keys={"command"},
        )

    async def control_windows(
        self, vehicle_id: str, open_value: bool, open_type: int = 10
    ) -> str:
        """Open or close all windows."""
        return await self._signed_command(
            path=INTL_CONTROL_WINDOWS,
            vehicle_id=vehicle_id,
            payload={"command": "window", "open": open_value, "openType": open_type},
            require_rc_token=True,
            sign_omit_keys={"command"},
        )

    async def control_trunk(self, vehicle_id: str, open_value: bool) -> str:
        """Open or close the boot/trunk."""
        return await self._signed_command(
            path=INTL_CONTROL_TRUNK,
            vehicle_id=vehicle_id,
            payload={"command": "trunk", "open": open_value},
            require_rc_token=True,
            sign_omit_keys={"command"},
        )

    async def control_charge_limit(self, vehicle_id: str, percentage: int) -> str:
        """Set the maximum charge percentage."""
        return await self._signed_command(
            path=INTL_CHARGE_PERCENTAGE,
            vehicle_id=vehicle_id,
            payload={
                "chargePercentageMax": int(percentage),
                "command": "charge_max",
            },
            serial_type="2",
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_charge_schedule(
        self,
        vehicle_id: str,
        plan_id: str,
        start_time: str,
        end_time: str,
        enabled: bool,
        plan_type: int = 1,
        time_format: int = 1,
        time_zone: str = "GMT+08:00",
    ) -> str:
        """Update the charging schedule plan."""
        switch = 1 if enabled else 0
        return await self._signed_command(
            path=INTL_CHARGE_MODIFY_PLAN,
            vehicle_id=vehicle_id,
            payload={
                "command": "modify-plan",
                "endSwitch": switch,
                "endTime": end_time,
                "planId": str(plan_id),
                "planType": plan_type,
                "startTime": start_time,
                "timeFormat": time_format,
                "timeZone": time_zone,
            },
            serial_type="2",
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_flashing_honking(self, vehicle_id: str, action_type: int) -> str:
        """Flash the lights (`FLASH_HONK_FLASH`), sound the horn (`FLASH_HONK_BEE`),
        combine both (`FLASH_HONK_FLASH_BEE`) or turn them off (`FLASH_HONK_OFF`)."""
        return await self._signed_command(
            path=INTL_CONTROL_FLASHING_HONKING,
            vehicle_id=vehicle_id,
            payload={"command": "flash_bee", "type": action_type},
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_defrost(
        self,
        vehicle_id: str,
        enabled: bool,
        serial_type: str = "1",
        require_rc_token: bool = False,
    ) -> str:
        """Turn the front defrost on or off (optional command)."""
        return await self._signed_command(
            path=INTL_CONTROL_DEFROST,
            vehicle_id=vehicle_id,
            payload={"command": "defrost", "enabled": enabled},
            serial_type=serial_type,
            require_rc_token=require_rc_token,
            sign_omit_keys={"command", "rcToken"},
        )

    @staticmethod
    def _seat_payload(
        command: str,
        master_switch: Optional[int],
        master_level: Optional[int],
        copilot_switch: Optional[int],
        copilot_level: Optional[int],
    ) -> dict[str, Any]:
        """Build a seat command body with only the provided positions.

        The app omits null fields (no ``serializeNulls``), and the live probe
        showed that turning a seat off must send ``switch: 0`` without a level:
        a zero level is rejected with ``COMMON_1_1_01_005``.
        """
        payload: dict[str, Any] = {"command": command}
        if master_switch is not None:
            payload["masterSwitch"] = master_switch
        if master_level:
            payload["masterLevel"] = master_level
        if copilot_switch is not None:
            payload["copilotSwitch"] = copilot_switch
        if copilot_level:
            payload["copilotLevel"] = copilot_level
        return payload

    async def control_seats_heat(
        self,
        vehicle_id: str,
        master_switch: Optional[int] = None,
        master_level: Optional[int] = None,
        copilot_switch: Optional[int] = None,
        copilot_level: Optional[int] = None,
        serial_type: str = "1",
        require_rc_token: bool = False,
    ) -> str:
        """Set the driver/copilot seat heating levels (optional command).

        Only the requested position is serialized: the app's Gson body omits null
        fields, and the endpoint rejects explicit nulls.
        """
        return await self._signed_command(
            path=INTL_CONTROL_SEATS_HEAT,
            vehicle_id=vehicle_id,
            payload=self._seat_payload(
                "seats_heat",
                master_switch,
                master_level,
                copilot_switch,
                copilot_level,
            ),
            serial_type=serial_type,
            require_rc_token=require_rc_token,
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_seats_wind(
        self,
        vehicle_id: str,
        master_switch: Optional[int] = None,
        master_level: Optional[int] = None,
        copilot_switch: Optional[int] = None,
        copilot_level: Optional[int] = None,
        serial_type: str = "1",
        require_rc_token: bool = False,
    ) -> str:
        """Set the driver/copilot seat ventilation levels (optional command)."""
        return await self._signed_command(
            path=INTL_CONTROL_SEATS_WIND,
            vehicle_id=vehicle_id,
            payload=self._seat_payload(
                "seats_wind",
                master_switch,
                master_level,
                copilot_switch,
                copilot_level,
            ),
            serial_type=serial_type,
            require_rc_token=require_rc_token,
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_steering_wheel_heat(
        self,
        vehicle_id: str,
        open_value: bool,
        serial_type: str = "1",
        require_rc_token: bool = False,
    ) -> str:
        """Turn the steering wheel heating on or off (optional command)."""
        return await self._signed_command(
            path=INTL_CONTROL_STEERING_WHEEL_HEAT,
            vehicle_id=vehicle_id,
            payload={"command": "steering_wheel_heating", "open": open_value},
            serial_type=serial_type,
            require_rc_token=require_rc_token,
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_charge_plan_add(
        self,
        vehicle_id: str,
        start_time: str,
        end_time: Optional[str],
        end_switch: int,
        plan_type: int = 1,
        time_format: int = 1,
        time_zone: str = "GMT+08:00",
        serial_type: str = "2",
        require_rc_token: bool = False,
    ) -> str:
        """Add a charging schedule plan (optional command).

        ``end_time=None`` leaves the end out: a "continue to full charge" plan,
        as the app and the car write it (no endTime on the S05 PHEV).
        """
        payload: dict[str, Any] = {
            "command": "add_charge_plan",
            "endSwitch": end_switch,
            "planType": plan_type,
            "startTime": start_time,
            "timeFormat": time_format,
            "timeZone": time_zone,
        }
        if end_time is not None:
            payload["endTime"] = end_time
        return await self._signed_command(
            path=INTL_CHARGE_ADD_PLAN,
            vehicle_id=vehicle_id,
            payload=payload,
            serial_type=serial_type,
            require_rc_token=require_rc_token,
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_charge_plan_delete(
        self,
        vehicle_id: str,
        plan_id: str,
        serial_type: str = "2",
        require_rc_token: bool = False,
    ) -> str:
        """Delete a charging schedule plan (optional command)."""
        return await self._signed_command(
            path=INTL_CHARGE_DELETE_PLAN,
            vehicle_id=vehicle_id,
            payload={"command": "delete_charge_plan", "planId": str(plan_id)},
            serial_type=serial_type,
            require_rc_token=require_rc_token,
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_charge_plan_validity(
        self,
        vehicle_id: str,
        plan_id: str,
        enabled: bool,
        serial_type: str = "2",
        require_rc_token: bool = False,
    ) -> str:
        """Enable or disable a charging schedule plan (optional command)."""
        return await self._signed_command(
            path=INTL_CHARGE_VALIDITY,
            vehicle_id=vehicle_id,
            payload={
                "command": "COMMAND_VALID_CHARGE_PLAN",
                "enabled": enabled,
                "planId": str(plan_id),
            },
            serial_type=serial_type,
            require_rc_token=require_rc_token,
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_departure_plan_add(
        self,
        vehicle_id: str,
        start_time: str,
        weeks: str,
        plan_type: int = 1,
        schedule_type: int = 1,
        is_valid: int = 1,
        serial_type: str = "1",
        require_rc_token: bool = False,
    ) -> str:
        """Add a departure/charging-travel plan (optional command)."""
        return await self._signed_command(
            path=INTL_DEPARTURE_ADD_PLAN,
            vehicle_id=vehicle_id,
            payload={
                "command": "COMMAND_TRAVELPLAN_ADD",
                "isValid": is_valid,
                "planType": plan_type,
                "startTime": start_time,
                "type": schedule_type,
                "weeks": weeks,
            },
            serial_type=serial_type,
            require_rc_token=require_rc_token,
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_departure_plan_modify(
        self,
        vehicle_id: str,
        plan_id: int,
        start_time: str,
        weeks: str,
        plan_type: int = 1,
        schedule_type: int = 1,
        is_valid: int = 1,
        serial_type: str = "1",
        require_rc_token: bool = False,
    ) -> str:
        """Modify a departure/charging-travel plan (optional command)."""
        return await self._signed_command(
            path=INTL_DEPARTURE_MODIFY_PLAN,
            vehicle_id=vehicle_id,
            payload={
                "command": "COMMAND_TRAVELPLAN_MODIFY_PLAN",
                "isValid": is_valid,
                "planId": int(plan_id),
                "planType": plan_type,
                "startTime": start_time,
                "type": schedule_type,
                "weeks": weeks,
            },
            serial_type=serial_type,
            require_rc_token=require_rc_token,
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_departure_plan_delete(
        self,
        vehicle_id: str,
        plan_id: int,
        serial_type: str = "1",
        require_rc_token: bool = False,
    ) -> str:
        """Delete a departure/charging-travel plan (optional command)."""
        return await self._signed_command(
            path=INTL_DEPARTURE_DELETE,
            vehicle_id=vehicle_id,
            payload={
                "command": "COMMAND_TRAVELPLAN_DELETE",
                "planId": int(plan_id),
            },
            serial_type=serial_type,
            require_rc_token=require_rc_token,
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_departure_plan_validity(
        self,
        vehicle_id: str,
        plan_id: int,
        enabled: bool,
        serial_type: str = "1",
        require_rc_token: bool = False,
    ) -> str:
        """Enable or disable a departure/charging-travel plan (optional command)."""
        return await self._signed_command(
            path=INTL_DEPARTURE_VALIDITY,
            vehicle_id=vehicle_id,
            payload={
                "command": "COMMAND_TRAVELPLAN_MODIFY_VALIDITY",
                "enabled": enabled,
                "planId": int(plan_id),
            },
            serial_type=serial_type,
            require_rc_token=require_rc_token,
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_departure_plan_enabled(
        self,
        vehicle_id: str,
        plan_id: int,
        enabled: bool,
        serial_type: str = "1",
        require_rc_token: bool = False,
    ) -> str:
        """Start or stop a departure plan immediately (optional command)."""
        return await self._signed_command(
            path=INTL_DEPARTURE_ENABLED,
            vehicle_id=vehicle_id,
            payload={
                "command": "COMMAND_TRAVELPLAN_STARTSTOPPINGPLANNOW",
                "enabled": enabled,
                "planId": int(plan_id),
            },
            serial_type=serial_type,
            require_rc_token=require_rc_token,
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_fota_plan(
        self,
        vehicle_id: str,
        appointment: bool,
        timestamp: str,
        serial_type: str = "1",
        require_rc_token: bool = False,
    ) -> str:
        """Schedule an OTA appointment (optional command)."""
        return await self._signed_command(
            path=INTL_CONTROL_FOTA_PLAN,
            vehicle_id=vehicle_id,
            payload={
                "command": "COMMAND_APPOINT_UPGRADE",
                "appointment": appointment,
                "timestamp": timestamp,
            },
            serial_type=serial_type,
            require_rc_token=require_rc_token,
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_result(self, vehicle_id: str, command_id: str) -> dict[str, Any]:
        """Fetch the raw status payload of a signed command."""
        data = await self._request(
            INTL_CONTROL_RESULT,
            json_data={"vehicleId": vehicle_id, "commandId": command_id},
            auth_required=True,
        )
        return data if isinstance(data, dict) else {}

    async def control_result_status(
        self, vehicle_id: str, command_id: str
    ) -> CommandResult:
        """Fetch and classify the status of a signed command."""
        raw = await self.control_result(vehicle_id, command_id)
        return CommandResult.from_payload(raw)
