"""Read-only MQTT probe for a vehicle whose cloud protocol is ``TLV``.

The S07 reports ``protocolType: TLV``, a third protocol next to the S05
``MQTT`` and the E07 ``SDA-MQTT``. Before implementing a TLV decoder we need
to know whether the CA gateway exposes a broker for that car and whether the
vehicle publishes anything on it.

The probe reuses the verified CA bootstrap and the one-shot session opener,
but never publishes a condition, wake or command request. It listens to the
server topics and records a small, redacted summary of what arrived.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Optional

from deepal.exceptions import CA_TOKEN_ERROR_CODES, DeepalError
from deepal.mqtt import (
    MQTT_CONNACK_REASONS,
    is_condition_service_code,
    resolve_mqtt_topics,
)
from deepal.redact import (
    is_sensitive_key,
    redact_for_log,
    redact_mqtt_request_id,
    redact_topic,
)

#: Default listen window. Long enough for a sleeping car to wake and report
#: once, short enough for a non-technical owner to supervise the test.
DEFAULT_PROBE_SECONDS = 120.0

#: How long the probe waits for the MQTT transport lock. A one-shot exchange
#: or a connecting live session holds it for well under this.
PROBE_TRANSPORT_WAIT = 30.0

#: Keep the report small even if a chatty car publishes hundreds of deltas.
MAX_PROBE_MESSAGES = 200

#: Bytes of a binary payload kept for the technical appendix. The payload is
#: never written in full: it may contain personal data once decoded.
FIRST_BYTES = 32

_TELEMETRY_SUFFIXES = (
    ("/properties/report", "properties_report"),
    ("/properties/get/res", "properties_get_res"),
    ("/events/up", "events_up"),
    ("/msg/up", "msg_up"),
)
_OTHER_SUFFIXES = (
    ("/properties/set/res", "properties_set_res"),
    ("/commands/res", "commands_res"),
    ("/strategy/res", "strategy_res"),
    ("/loginout/res", "loginout_res"),
    ("/loginout/req", "loginout_req"),
)
_VDP_TOPIC = re.compile(r"\$vdp/[^\s\"']+")
_VIN = re.compile(rb"[A-HJ-NPR-Z0-9]{17}")
_IDENTIFIER = re.compile(
    r"(?:[0-9A-Fa-f]{16,}|[0-9]{10,}|[0-9a-fA-F-]{32,36})"
)

#: Scalar routing/encoding fields of the JSON envelope. They identify the
#: message format without copying the envelope or the service payload.
_ENVELOPE_SCALARS = ("e", "z", "mt", "tt", "st", "tf", "v")

#: Bound on a scalar envelope string, so an odd envelope cannot smuggle a long
#: value into the report.
_MAX_ENVELOPE_STRING = 80


def _first_mapping(value: Any) -> Optional[Mapping[str, Any]]:
    """Return the first mapping of a value that may be a mapping or a list."""
    if isinstance(value, Mapping):
        return value
    if isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, Mapping):
                return item
    return None


def _topic_kind(topic: str) -> str:
    """Classify a topic by its suffix without keeping the device segment."""
    for suffix, kind in _TELEMETRY_SUFFIXES + _OTHER_SUFFIXES:
        if topic.endswith(suffix):
            return kind
    return "other"


def _is_telemetry(kind: str) -> bool:
    """Return whether a topic kind carries vehicle telemetry."""
    return kind in {
        "properties_report",
        "properties_get_res",
        "events_up",
        "msg_up",
    }


def _safe_param_keys(params: Mapping[str, Any]) -> list[str]:
    """Return parameter names that are safe to include in the report."""
    return [
        str(key)
        for key in sorted(params, key=str)
        if not is_sensitive_key(key)
    ][:80]


def _car_config_metadata(value: Any) -> dict[str, Any]:
    """Summarize a ``carConfigJson`` value without copying its content."""
    if value is None:
        return {"present": False}
    if isinstance(value, str):
        text = value
        parsed: Any = None
        if text.strip().startswith(("{", "[")):
            try:
                parsed = json.loads(text)
            except (TypeError, ValueError):
                parsed = None
        metadata: dict[str, Any] = {
            "present": True,
            "type": "string",
            "length": len(text),
            "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        }
        if isinstance(parsed, dict):
            metadata["top_level_keys"] = sorted(str(key) for key in parsed)[:80]
        elif isinstance(parsed, list):
            metadata["list_length"] = len(parsed)
            first = _first_mapping(parsed)
            if first is not None:
                metadata["first_item_keys"] = sorted(
                    str(key) for key in first
                )[:80]
        return metadata
    if isinstance(value, Mapping):
        return {
            "present": True,
            "type": "object",
            "top_level_keys": sorted(str(key) for key in value)[:80],
        }
    if isinstance(value, (list, tuple)):
        return {
            "present": True,
            "type": "array",
            "list_length": len(value),
        }
    return {"present": True, "type": type(value).__name__}


def _safe_topic(topic: Any) -> str:
    """Redact the device segment and any vehicle-identifier segment of a topic."""
    text = redact_topic(str(topic))
    return "/".join(
        "[redacted]"
        if _VIN.fullmatch(part.encode("latin-1", "ignore"))
        or _IDENTIFIER.fullmatch(part)
        else part
        for part in text.split("/")
    )


def _redacted_topic_map(value: Any) -> Any:
    """Redact the device segment of every topic in a map or list."""
    if isinstance(value, Mapping):
        return {
            _safe_topic(key): value[key]
            for key in value
        }
    if isinstance(value, (list, tuple)):
        return [_safe_topic(item) for item in value]
    return value


def _config_shape(
    config: dict[str, Any],
    resolved: Any,
    settings: Any,
) -> dict[str, Any]:
    """Build the redacted ``getConnConf`` summary for the report."""
    info = _first_mapping(config.get("mqttConnectionInfos"))
    cluster = _first_mapping(info.get("clusterInfos")) if info else None
    topic_infos = (info.get("topicInfos") if info else None) or []
    topics = []
    for item in topic_infos if isinstance(topic_infos, (list, tuple)) else ():
        if not isinstance(item, Mapping):
            continue
        topics.append(
            {
                "msg_type": item.get("msgType") or item.get("msg_type"),
                "pub_topics": [
                    _safe_topic(topic)
                    for topic in item.get("pubTopics") or []
                ],
                "sub_topics": [
                    _safe_topic(topic)
                    for topic in item.get("subTopics") or []
                ],
            }
        )
    car_config = None
    if info is not None:
        car_config = info.get("carConfigJson") or info.get("carConfigFuncJson")
    if car_config is None and isinstance(config, Mapping):
        car_config = config.get("mCarConfigJson") or config.get("carConfigJson")
    return {
        "top_level_keys": sorted(str(key) for key in config)[:80],
        "mqtt_connection_infos": bool(info),
        "info_keys": sorted(str(key) for key in info)[:80] if info else [],
        "cluster_keys": sorted(str(key) for key in cluster)[:80] if cluster else [],
        "broker": {
            "host": getattr(settings, "host", None),
            "port": getattr(settings, "port", None),
            "qos": getattr(settings, "qos", None),
            "keepalive": getattr(settings, "keepalive", None),
            "connect_timeout": getattr(settings, "connect_timeout", None),
        },
        "topic_infos": topics,
        "msg_type_list": config.get("msgTypeList")
        if isinstance(config.get("msgTypeList"), list)
        else [],
        "topic_to_msgtype": _redacted_topic_map(config.get("topicToMsgtype"))
        if isinstance(config.get("topicToMsgtype"), Mapping)
        else {},
        "all_sub_topics": _redacted_topic_map(config.get("allSubTopics"))
        if isinstance(config.get("allSubTopics"), list)
        else [],
        "car_config_json": _car_config_metadata(car_config),
        "resolved": {
            "login_topic": _safe_topic(resolved.login_publish)
            if getattr(resolved, "login_publish", None)
            else None,
            "properties_topic": _safe_topic(resolved.properties_publish)
            if getattr(resolved, "properties_publish", None)
            else None,
            "subscriptions": [
                _safe_topic(topic)
                for topic in getattr(resolved, "subscriptions", ()) or ()
            ],
        },
    }


def _scalar_value(value: Any) -> Any:
    """Return a JSON-safe scalar, bounded and marked when a string is cut."""
    if isinstance(value, str):
        if len(value) > _MAX_ENVELOPE_STRING:
            return (
                f"{value[:_MAX_ENVELOPE_STRING]}"
                f"...[truncated {len(value) - _MAX_ENVELOPE_STRING} chars]"
            )
        return value
    if value is None or isinstance(value, (int, float, bool)):
        return value
    return type(value).__name__


def _encoding_summary(decoded: Mapping[str, Any]) -> dict[str, Any]:
    """Summarize the envelope encoding flags without copying the envelope."""
    encoding = {
        key: _scalar_value(decoded[key])
        for key in _ENVELOPE_SCALARS
        if key in decoded
    }
    services = decoded.get("sers")
    if isinstance(services, str):
        encoding["sers_type"] = "string"
    elif isinstance(services, list):
        encoding["sers_type"] = "list"
    elif services is None:
        encoding["sers_type"] = "none"
    else:
        encoding["sers_type"] = type(services).__name__
    return encoding


def _plain_service_params(services: Any) -> dict[str, Any]:
    """Merge the ``params``/``data`` of the known condition services.

    The plain path runs whenever ``sers`` is a list or ``e`` is ``0``; the
    AU/ASEAN S07 is one such sender, not the only one. Only a named condition
    service contributes; an item without a ``service_code`` or with an unknown
    code merges nothing.
    """
    if not isinstance(services, list):
        return {}
    params: dict[str, Any] = {}
    for item in services:
        if not isinstance(item, Mapping):
            continue
        if not is_condition_service_code(item.get("service_code")):
            continue
        for field in ("params", "data"):
            value = item.get(field)
            if isinstance(value, Mapping):
                params.update(value)
    return params


def _uses_plain_services(decoded: Mapping[str, Any], services: Any) -> bool:
    """Return whether the payload uses the plain service-list encoding.

    The gate accepts a list ``sers`` or an integer ``e`` of zero. ``True`` and
    ``False`` are integers in Python, so the zero check uses ``type(value) is
    int`` to keep a JSON ``false`` on the encrypted/string path.
    """
    if isinstance(services, list):
        return True
    value = decoded.get("e")
    return type(value) is int and value == 0


def _payload_summary(
    client: Any,
    raw: Any,
    secret_key: Optional[str],
) -> dict[str, Any]:
    """Summarize one PUBLISH payload without copying it into the report."""
    payload = raw.payload
    summary: dict[str, Any] = {
        "topic_kind": _topic_kind(raw.topic),
        "qos": raw.qos,
        "retain": raw.retain,
        "bytes": len(payload),
        "json": False,
        "decoded": False,
        "param_count": 0,
        "param_keys": [],
    }
    if not payload:
        return summary
    try:
        decoded = json.loads(payload.decode())
    except (UnicodeDecodeError, ValueError):
        decoded = None
    if isinstance(decoded, dict):
        summary["json"] = True
        summary["keys"] = sorted(str(key) for key in decoded)[:40]
        summary["request_id"] = redact_mqtt_request_id(decoded.get("r"))
        summary["encoding"] = _encoding_summary(decoded)
        model_code = client._model_code_from_payload(decoded)
        if model_code:
            summary["model_code"] = str(model_code)
        services = decoded.get("sers")
        if isinstance(services, list):
            summary["services"] = [
                item.get("service_code")
                for item in services
                if isinstance(item, Mapping) and item.get("service_code")
            ][:20]
        params: dict[str, Any] = {}
        if _uses_plain_services(decoded, services):
            params = _plain_service_params(services)
        if not params and secret_key:
            try:
                params = client._s05_params_from_payload(decoded, secret_key)
            except Exception:  # noqa: BLE001 - a bad payload must not stop the probe
                params = {}
        if params:
            summary["decoded"] = True
            summary["param_count"] = len(params)
            summary["param_keys"] = _safe_param_keys(params)
        return summary
    first = payload[:FIRST_BYTES]
    summary["first_bytes"] = "[redacted]" if _VIN.search(first) else first.hex()
    summary["encrypt_flag"] = payload[0]
    summary["zip_flag"] = payload[1] if len(payload) > 1 else None
    return summary


def _safe_error(error: BaseException) -> dict[str, Any]:
    """Return a redacted error summary for the report."""
    text = _VDP_TOPIC.sub("$vdp/[redacted]", str(error))
    result: dict[str, Any] = {
        "error_type": type(error).__name__,
        "error": redact_for_log(text),
    }
    code = getattr(error, "code", None)
    if code is not None:
        result["code"] = code
    reason_code = getattr(error, "reason_code", None)
    if reason_code is not None:
        result["reason_code"] = reason_code
        result["reason"] = MQTT_CONNACK_REASONS.get(
            int(reason_code), "unknown reason code"
        )
    return result


def _is_ca_token_rejection(error: BaseException) -> bool:
    """Return whether the gateway rejected the account token.

    The CA gateway answers ``APIGW_-1_7_01_004``/``APIGW_1_7_02_001`` before it
    builds a connection configuration, so such a rejection says nothing about
    the car. The code travels as an attribute or, when the session-token
    classifier rebuilt the error without it, only inside the message.
    """
    code = getattr(error, "code", None)
    if code is not None and str(code) in CA_TOKEN_ERROR_CODES:
        return True
    text = str(error)
    return any(marker in text for marker in CA_TOKEN_ERROR_CODES)


def _result_for(report: dict[str, Any]) -> str:
    """Return the classified probe result."""
    if report.get("fatal"):
        return "error"
    if report.get("token_rejected"):
        return "ca_token_rejected"
    if report.get("config_error"):
        return "no_mqtt_config"
    if not report.get("connected"):
        return "error"
    connection = report.get("connection") or {}
    if (
        report.get("broker_closed")
        and not report.get("telemetry_count")
        and connection.get("login")
    ):
        return "broker_disconnected"
    return "broker_data" if report.get("telemetry_count") else "broker_no_data"


def _live_session_active(client: Any, *, connecting: bool) -> bool:
    """Return whether the client's live session holds or is taking the broker."""
    session = getattr(client, "mqtt_session", None)
    if session is None:
        return False
    if getattr(session, "is_connected", False):
        return True
    return connecting and bool(getattr(session, "is_connecting", False))


def _refuse_live_session(report: dict[str, Any]) -> dict[str, Any]:
    """Return the probe report for a live session that owns the broker."""
    report["fatal"] = True
    report["errors"].append(
        {
            "stage": "live_session",
            "error": "A live MQTT session is active for this account.",
        }
    )
    report["result"] = "error"
    return report


async def probe_mqtt_vehicle(
    client: Any,
    vehicle_id: str,
    *,
    seconds: float = DEFAULT_PROBE_SECONDS,
    max_messages: int = MAX_PROBE_MESSAGES,
) -> dict[str, Any]:
    """Run one read-only MQTT probe and return its redacted report payload.

    The caller owns the result; this function never changes entity state. It
    uses the verified CA bootstrap and one-shot session opener, then listens
    without publishing a condition, wake or command request.
    """
    started = time.monotonic()
    report: dict[str, Any] = {
        "created_at": datetime.now(UTC).isoformat(),
        "seconds": max(1.0, float(seconds)),
        "result": "error",
        "config": {},
        "connection": {},
        "messages": [],
        "message_count": 0,
        "telemetry_count": 0,
        "messages_truncated": False,
        "broker_closed": False,
        "errors": [],
    }
    config: Optional[dict[str, Any]] = None
    settings: Any = None
    resolved: Any = None
    writer: Any = None
    packets: Any = None
    logout = None
    # The probe holds the transport lock the live session connects under, so
    # a live session in backoff or conflict cannot reconnect with the same
    # client id while the probe listens.
    lock = getattr(client, "_live_mqtt_lock", None)
    lock_acquired = False
    try:
        if _live_session_active(client, connecting=True):
            return _refuse_live_session(report)
        if lock is not None:
            try:
                await asyncio.wait_for(
                    lock.acquire(), timeout=PROBE_TRANSPORT_WAIT
                )
            except asyncio.TimeoutError:
                report["fatal"] = True
                report["errors"].append(
                    {
                        "stage": "live_session",
                        "error": "The MQTT transport stayed busy; try again later.",
                    }
                )
                report["result"] = "error"
                return report
            lock_acquired = True
            # The live session connects under this lock and releases it once
            # connected, so it may have connected while we waited.
            if _live_session_active(client, connecting=False):
                return _refuse_live_session(report)
        try:
            config = await client.get_mqtt_config(vehicle_id)
        except DeepalError as err:
            if _is_ca_token_rejection(err):
                report["token_rejected"] = True
            else:
                report["config_error"] = True
            report["errors"].append({"stage": "getConnConf", **_safe_error(err)})
            report["result"] = _result_for(report)
            return report

        settings = client._resolve_broker_settings(config)
        resolved = resolve_mqtt_topics(
            config, fallback_did=client.mqtt_client_id
        )
        report["config"] = _config_shape(config, resolved, settings)
        if not settings.usable:
            report["config_error"] = True
            report["errors"].append(
                {
                    "stage": "config",
                    "error": "The connection configuration has no usable broker.",
                }
            )
            report["result"] = _result_for(report)
            return report
        if not resolved.login_publish or not resolved.properties_publish:
            report["config_error"] = True
            report["errors"].append(
                {
                    "stage": "config",
                    "error": "The connection configuration has no login or properties topic.",
                }
            )
            report["result"] = _result_for(report)
            return report

        try:
            token = await client.get_mqtt_token()
        except DeepalError as err:
            report["errors"].append({"stage": "getAuthTokenByUserId", **_safe_error(err)})
            report["fatal"] = True
            report["result"] = _result_for(report)
            return report

        try:
            (
                packets,
                writer,
                resolved,
                basic_info,
                secret_key,
                _plan,
                settings,
            ) = await client._open_s05_mqtt(
                config,
                token,
                vehicle_id=vehicle_id,
                settings=settings,
            )
        except DeepalError as err:
            report["errors"].append({"stage": "connect", **_safe_error(err)})
            report["fatal"] = True
            report["result"] = _result_for(report)
            return report

        logout = client._logout_context(resolved, basic_info, secret_key, settings)
        report["connection"] = {
            "connected": True,
            "login": bool(secret_key),
            "server_keep_alive": settings.server_keep_alive,
            "maximum_qos": settings.maximum_qos,
            "effective_qos": settings.effective_qos,
            "effective_keepalive": settings.effective_keepalive,
            "subscriptions": len(resolved.subscriptions or ()),
        }

        deadline = time.monotonic() + report["seconds"]
        close_error: Optional[BaseException] = None
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            try:
                raw = await packets.read_publish(max(0.05, min(1.0, remaining)))
            except asyncio.TimeoutError:
                continue
            except (asyncio.IncompleteReadError, ConnectionError) as err:
                close_error = err
                break
            except ValueError as err:
                report["errors"].append({"stage": "publish", "error": str(err)})
                continue
            if raw is None:
                continue
            summary = _payload_summary(client, raw, secret_key)
            report["message_count"] += 1
            if _is_telemetry(summary["topic_kind"]):
                report["telemetry_count"] += 1
            if len(report["messages"]) < max_messages:
                summary["at"] = datetime.now(UTC).isoformat()
                report["messages"].append(summary)
            else:
                report["messages_truncated"] = True

        report["connected"] = True
        if close_error is not None:
            # The broker ended the session after the login. With no telemetry
            # this usually means another client took over the same client id
            # (the app or another HA instance), so it is reported separately
            # from a broken transport.
            report["broker_closed"] = True
            report["errors"].append({"stage": "listen", **_safe_error(close_error)})
        report["result"] = _result_for(report)
        return report
    except asyncio.CancelledError:
        raise
    except Exception as err:  # noqa: BLE001 - the probe must report, not crash HA
        report["fatal"] = True
        report["errors"].append({"stage": "probe", **_safe_error(err)})
        report["result"] = _result_for(report)
        return report
    finally:
        try:
            if writer is not None:
                try:
                    close = await client._close_s05_mqtt(
                        writer,
                        vehicle_id=vehicle_id,
                        logout=logout,
                        timeout=getattr(settings, "connect_timeout", 15.0),
                        packets=packets,
                    )
                    report.setdefault("connection", {})["logout_sent"] = (
                        close.logout_sent
                    )
                    report["connection"]["logout_error"] = close.logout_error
                except Exception as err:  # noqa: BLE001 - close must not mask the result
                    report.setdefault("errors", []).append(
                        {"stage": "close", **_safe_error(err)}
                    )
        finally:
            if lock_acquired and lock is not None:
                lock.release()
            report["duration_seconds"] = round(time.monotonic() - started, 2)
            report["result"] = _result_for(report)
