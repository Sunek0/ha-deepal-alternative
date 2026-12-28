"""Log redaction helpers for API payloads and headers."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from typing import Any

_REDACTED = "[redacted]"
_MAX_STRING_LENGTH = 500
_VDP_TOPIC_PREFIX = "$vdp/"
_JWT = re.compile(r"^eyJ[\w-]+\.[\w-]+\.[\w-]+$")
#: A ``<device>_<timestamp>_<n>`` command id inside free text. The observed
#: device prefixes are 32 hex characters; 16 is the conservative floor.
_COMMAND_ID_IN_TEXT = re.compile(r"(?<![0-9A-Za-z_])[0-9A-Fa-f]{16,}(?=_\d+_\d+(?![0-9A-Za-z_]))")
_MASK_SUFFIX_LENGTH = 4
_SAFE_HEADER_KEYS = (
    "selectcountry",
    "appversion",
    "language",
    "x-os-version",
    "x-tsp-timestamp",
    "x-vcs-timestamp",
)

#: Shared sensitive-key model: the SDK log redaction and the Home Assistant
#: diagnostics report both decide with this list through ``is_sensitive_key``.
_SENSITIVE_EXACT_KEYS = {
    "access_token",
    "address",
    "authcode",
    "authid",
    "alti",
    "altitude",
    "authorization",
    "brokerurl",
    "cac_token",
    "cactoken",
    "car_id",
    "carid",
    "carname",
    "carnum",
    "carpic",
    "causerid",
    "cacuserid",
    "cid",
    "clientid",
    "control_pin",
    "createat",
    "credential",
    "device_id",
    "devicedid",
    "deviceid",
    "detailaddress",
    "did",
    "email",
    "engineno",
    "frameno",
    "gps",
    "gpstime",
    "heading",
    "hwid",
    "iccid",
    "imageurl",
    "imei",
    "imgurl",
    "lat",
    "latitude",
    "licenseplate",
    "lng",
    "location_timestamp",
    "logindid",
    "lon",
    "longitude",
    "mobile",
    "modelurl",
    "nickname",
    "otp",
    "passwd",
    "password",
    "phone",
    "platenumber",
    "position",
    "private_key",
    "private_key_pem",
    "privatekey",
    "pubkey",
    "public_key",
    "publickey",
    "rctoken",
    "realname",
    "refresh_token",
    "ruid",
    "safecode",
    "secretkey",
    "serialno",
    "seriralno",
    "sign",
    "smscode",
    "thumbnailurl",
    "token",
    "tspuserid",
    "uid",
    "user_id",
    "userid",
    "username",
    "vehicleid",
    "vehiclevin",
    "vin",
    "vincode",
}

_SENSITIVE_KEY_PARTS = (
    "authorization",
    "bearer",
    "credential",
    "email",
    "latitude",
    "longitude",
    "mobile",
    "password",
    "passwd",
    "pem",
    "phone",
    "pin",
    "plate",
    "private",
    "rctoken",
    "secret",
    "serial",
    "signature",
    "sms",
    "token",
    "vehicleid",
    # "key" tampoco: "unlockKeyDrivingStatus" lo contiene. Las claves que lo
    # llevan quedan cubiertas por nombre exacto ("pubkey", "secretkey") o por
    # otras partes ("secret" en secretKey).
    # "vin" NO va aquí: "driving" lo contiene y ocultaba claves inocentes como
    # "unlockKeyDrivingStatus". El VIN se oculta por nombre exacto (EXACT_KEYS).
)


def is_sensitive_key(key: Any) -> bool:
    """Return whether a JSON/header key should never be logged raw."""
    normalized = str(key).lower().replace("-", "_")
    compact = normalized.replace("_", "")
    return (
        normalized in _SENSITIVE_EXACT_KEYS
        or compact in _SENSITIVE_EXACT_KEYS
        or any(part in compact for part in _SENSITIVE_KEY_PARTS)
    )


def redact_command_id(value: Any) -> Any:
    """Mask the device prefix of a ``<device>_<timestamp>_<n>`` command id.

    Everything before the last two fields is masked, so a prefix that itself
    contains ``_`` does not leak its tail. A two-field ``<device>_<timestamp>``
    id keeps only the timestamp.
    """
    if not isinstance(value, str):
        return value
    parts = value.rsplit("_", 2)
    if len(parts) == 3 and parts[0]:
        return f"{_REDACTED}_{parts[1]}_{parts[2]}"
    if len(parts) == 2 and parts[0]:
        return f"{_REDACTED}_{parts[1]}"
    return value


def redact_command_ids_in_text(value: Any) -> Any:
    """Mask the device prefix of command ids quoted inside a text."""
    if not isinstance(value, str) or "_" not in value:
        return value
    return _COMMAND_ID_IN_TEXT.sub(_REDACTED, value)


def mask_identifier(value: Any) -> str:
    """Return a log-safe form of an opaque identifier such as a vehicle id.

    Only the last four characters of a long value stay readable, enough to
    tell two vehicles apart in a log without exposing the id.
    """
    text = "" if value is None else str(value)
    if len(text) > 2 * _MASK_SUFFIX_LENGTH:
        return f"{_REDACTED}{text[-_MASK_SUFFIX_LENGTH:]}"
    return _REDACTED


def redact_basic_block(value: Any) -> Any:
    """Mask the telematics unit id ``t`` of an MQTT ``b`` block.

    ``t`` is too generic a name for the sensitive key list, so it is only
    masked inside this block.
    """
    if isinstance(value, dict) and "t" in value:
        return {**value, "t": _REDACTED}
    return value


def redact_auth_info(value: Any) -> Any:
    """Mask the grant time of an ``authInfo`` block.

    ``startTime`` also names the charge plan hours, so it is only masked here.
    """
    if isinstance(value, list):
        return [redact_auth_info(item) for item in value]
    if not isinstance(value, dict):
        return value
    return {
        key: _REDACTED
        if str(key).lower().replace("_", "").replace("-", "") == "starttime"
        else item
        for key, item in value.items()
    }


def redact_identifier_field(key: Any, value: Any) -> Any:
    """Mask the identifiers that only their key, block name or shape gives away.

    ``commandId`` and ``command_id`` lose their device prefix, the MQTT ``b``
    block its unit id, ``authInfo`` its start time, and a command id quoted in
    any text value loses its device prefix too.
    """
    name = str(key).lower().replace("-", "_")
    if name.replace("_", "") == "commandid":
        return redact_command_id(value)
    if name == "b":
        return redact_basic_block(value)
    if name.replace("_", "") == "authinfo":
        return redact_auth_info(value)
    return redact_command_ids_in_text(value)


def redact_for_log(value: Any, max_string_length: int = _MAX_STRING_LENGTH) -> Any:
    """Return a redacted, log-safe copy of an API payload.

    ``max_string_length`` bounds every string in the copy. The log default is
    deliberately small; diagnostics capture can pass a larger bound.
    """
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if is_sensitive_key(key):
                result[key] = _REDACTED
                continue
            item = redact_identifier_field(key, item)
            result[key] = redact_for_log(item, max_string_length)
        return result
    if isinstance(value, list):
        return [redact_for_log(item, max_string_length) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_for_log(item, max_string_length) for item in value)
    if isinstance(value, str):
        if _JWT.match(value):
            return _REDACTED
        value = redact_command_ids_in_text(value)
        if len(value) > max_string_length:
            return (
                f"{value[:max_string_length]}"
                f"...[truncated {len(value) - max_string_length} chars]"
            )
        return value
    if isinstance(value, bytes):
        return f"<{len(value)} bytes>"
    return value


#: The envelope fields that tell the outcome of a read-only query apart.
_PROBE_ENVELOPE_KEYS = frozenset({"code", "success"})
#: Fields of the PIN status that keep their values.
PROBE_STATUS_KEYS = _PROBE_ENVELOPE_KEYS | {"expireTime", "retryQuantity", "status"}
#: Fields of the function catalog that keep their values. Everything else is
#: masked, because the answer shape of the gateway these are read from is
#: unknown and may carry identifiers under unexpected names.
PROBE_CATALOG_KEYS = _PROBE_ENVELOPE_KEYS | {
    "applicationFuncCode",
    "commandCode",
    "commandName",
    "digitalProductFuncId",
    "digitalProductFuncName",
    "funcFlag",
    "id",
    "msgType",
    "parentId",
    "propertyCode",
    "propertyName",
    "serviceCode",
    "strategyCode",
    "strategyId",
    "strategyName",
}
_EMAIL = re.compile(r"[^\s@](?:@|%40)[^\s@]")
#: Eight or more digits, bare or written like a phone number. ``_`` is not a
#: separator, so business codes such as ``COMMON_1_1_01_001`` stay.
_LONG_NUMBER = re.compile(r"\d(?:[\s()+./-]{0,3}\d){7,}")
_SESSION_TEXT = re.compile(r"eyJ[\w-]+\.[\w-]+|\bbearer\s+\S", re.IGNORECASE)
_OPAQUE_RUN = re.compile(r"[A-Za-z0-9+/=-]{16,}")


def _looks_personal(text: str) -> bool:
    """Return whether a text has the shape of an email, number or token."""
    if _EMAIL.search(text) or _LONG_NUMBER.search(text) or _SESSION_TEXT.search(text):
        return True
    return any(
        sum(char.isdigit() for char in run) >= 3 and any(char.isalpha() for char in run)
        for run in _OPAQUE_RUN.findall(text)
    )


def redact_probe_response(
    value: Any,
    identifiers: Iterable[Any] = (),
    *,
    whole_words: Iterable[Any] = (),
    kept: frozenset[str] = PROBE_CATALOG_KEYS,
) -> Any:
    """Return a copy of a read-only query answer that is safe to share.

    Field names stay visible and only the ``kept`` fields keep their values.
    Even there, and in field names, emails, long numbers, phones and tokens are
    masked, whether text or number. So are the known account, vehicle and
    session ``identifiers``, ignoring case. Short ones and ``whole_words`` (a
    control PIN) only match as a word of their own, so a function code that
    merely contains them stays. A body that is not JSON is replaced by its
    length.
    """
    if isinstance(value, str) and not value.lstrip().startswith(("{", "[")):
        return f"<{len(value)} characters, not JSON>"
    known = [str(item).casefold() for item in identifiers if item]
    contained = [item for item in known if len(item) >= 5]
    words = [item for item in known if len(item) < 5]
    words += [str(item).casefold() for item in whole_words if item]
    patterns = [
        re.compile(rf"(?<![\w-])(?<!\w\.){re.escape(word)}(?![\w-])(?!\.\w)")
        for word in words
    ]

    def _unsafe(text: str) -> bool:
        folded = text.casefold()
        return (
            _looks_personal(text)
            or any(item in folded for item in contained)
            or any(pattern.search(folded) for pattern in patterns)
        )

    def _walk(item: Any, keep: bool) -> Any:
        if isinstance(item, dict):
            result = {}
            for key, child in item.items():
                name = str(key)
                if _unsafe(name):
                    name = _REDACTED
                result[name] = (
                    _REDACTED
                    if is_sensitive_key(key)
                    else _walk(child, name in kept)
                )
            return result
        if isinstance(item, list):
            return [_walk(child, keep) for child in item]
        if isinstance(item, str) and item.lstrip().startswith(("{", "[")):
            try:
                return _walk(json.loads(item), False)
            except ValueError:
                return _REDACTED
        if item is None or isinstance(item, bool):
            return item
        if not keep or _unsafe(str(item)):
            return _REDACTED
        return redact_for_log(item)

    return _walk(value, False)


def redact_topic(topic: str) -> str:
    """Mask the device segment of a ``$vdp/<did>/...`` MQTT topic."""
    if not isinstance(topic, str) or not topic.startswith(_VDP_TOPIC_PREFIX):
        return topic
    parts = topic.split("/")
    if len(parts) > 1:
        parts[1] = _REDACTED
    return "/".join(parts)


def redact_mqtt_request_id(value: Any) -> Any:
    """Mask the device prefix of an MQTT ``<did>_<timestamp>`` request id."""
    if not isinstance(value, str):
        return value
    prefix, separator, suffix = value.rpartition("_")
    if separator and prefix and suffix.isdigit():
        return f"{_REDACTED}_{suffix}"
    return value


def safe_headers(headers: dict[str, str]) -> dict[str, str]:
    """Return only the non-sensitive headers useful for debugging regions."""
    lookup = {str(key).lower(): value for key, value in headers.items()}
    return {key: lookup[key] for key in _SAFE_HEADER_KEYS if key in lookup}
