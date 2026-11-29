#!/usr/bin/env python3
"""Read-only diagnostic probe for a Latin-American Deepal S05 (carPlatform 2).

The probe runs on the tester's computer, not inside Home Assistant. It logs in
with the account (or reuses an entry copied from HA), then answers the questions
the 2026-11-29 LatAm diagnostic left open:

* does the login return ``userId`` (and ``caUserId``/``cacUserId``)?
* does the legacy ``/intl-app-gw/intl-app-car-condition`` service exist?
* which ``getConnConf`` body/identity does the Mexican gateway accept?
* which account id does ``getAuthTokenByUserId`` accept?
* do the REST control routes exist (404 of nginx vs business error)?
* which parameters does the car report over MQTT?

It is read-only: it never publishes a control command, a wake or a property set.
The only MQTT writes are the login/logout handshake and the single
``properties/get`` request that reads the condition. It never refreshes the
account session, so it cannot rotate the refresh token and log the integration
out.

The output is a human summary plus a redacted JSON report that is safe to send
back. Tokens, account ids, car ids, VIN, plate, topics and location are masked.

Usage examples::

    DEEPAL_EMAIL=you@example.com python tools/latam-probe/probe.py --send-email-code
    DEEPAL_EMAIL=you@example.com DEEPAL_CODE=123456 \\
        python tools/latam-probe/probe.py --country EC --environment release_znm

    # Reuse the entry copied from Home Assistant (no login, no token rotation)
    python tools/latam-probe/probe.py --entry-file ~/deepal-entry.json

See README.md in this folder for the safety notes and how to read the result.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[2]
for candidate in (ROOT / "deepal_sdk", Path.cwd() / "deepal_sdk"):
    if candidate.is_dir() and str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from deepal import DeepalIntlClient  # noqa: E402
from deepal.endpoints import (  # noqa: E402
    INTL_CA_GET_AUTH_TOKEN,
    INTL_CA_GET_CONN_CONF,
    INTL_CONDITION_INQUIRY,
    INTL_GET_FUNCTION_CONFIG,
    INTL_GET_SECURITY_CODE_STATUS,
)
from deepal.exceptions import DeepalAPIError, DeepalError  # noqa: E402
from deepal.mqtt import (  # noqa: E402
    parse_mqtt_broker_settings,
    resolve_mqtt_topics,
)
from deepal.redact import is_sensitive_key, redact_for_log  # noqa: E402

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_LOGIN = 10
EXIT_VEHICLES = 11
EXIT_NO_VEHICLE = 12
EXIT_INTERRUPTED = 130

#: Keys whose values must never reach the report raw.
_SECRET_KEYS = {
    "accesstoken",
    "authcode",
    "authtoken",
    "bearer",
    "cactoken",
    "credential",
    "password",
    "passwd",
    "privatekey",
    "private_key",
    "pubkey",
    "publickey",
    "rctoken",
    "refreshtoken",
    "rs",
    "secretkey",
    "serialno",
    "seriralno",
    "sers",
    "smscode",
    "token",
}

#: Identifier keys that keep a stable tag so findings stay comparable.
_TAG_KEYS = {
    "carid",
    "cacid",
    "cacuserid",
    "causerid",
    "deviceid",
    "devicedid",
    "did",
    "loginid",
    "ruid",
    "uid",
    "userid",
    "vehicleid",
    "vin",
}

#: Sensitive identifiers registered while the probe runs. Their raw values are
#: replaced in topics and free text.
_SENSITIVE_IDS: set[str] = set()

#: Gateway error codes can also arrive through auth exceptions that do not
#: carry the ``code`` attribute (for example ``DeepalSessionInvalidated``).
_GATEWAY_CODE = re.compile(r"\b(?:APIGW|APP|COMMON|CAC|HW|SYS|SDA)_-?\d+(?:_\d+)*\b")


def _code_from_message(message: Any) -> Optional[str]:
    """Return the gateway error code embedded in an exception message."""
    match = _GATEWAY_CODE.search(str(message or ""))
    return match.group(0) if match else None


def log(message: str = "") -> None:
    """Print one line, flushed so long runs show progress immediately."""
    print(message, flush=True)


def mask_identifier(value: Any) -> str:
    """Return a stable short tag for an identifier, never the value."""
    text = str(value or "").strip()
    if not text:
        return "unset"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]


def register_sensitive_ids(*values: Any) -> None:
    """Remember identifiers that must not appear raw in topics or messages."""
    for value in values:
        text = str(value or "").strip()
        if text:
            _SENSITIVE_IDS.add(text)


def mask_topic(topic: Any) -> str:
    """Mask every device segment of a ``$vdp/<did>/...`` topic."""
    text = str(topic or "")
    if not text.startswith("$vdp/"):
        return text
    parts = text.split("/")
    if len(parts) < 3:
        return text
    device = parts[1]
    for index, part in enumerate(parts[1:], start=1):
        if part and (index == 1 or part == device or part in _SENSITIVE_IDS):
            parts[index] = f"<did:{mask_identifier(part)}>"
    return "/".join(parts)


def mask_text(value: Any) -> Any:
    """Mask registered identifiers inside a free-text message."""
    if not isinstance(value, str):
        return value
    text = value
    for identifier in sorted(_SENSITIVE_IDS, key=len, reverse=True):
        if identifier and identifier in text:
            text = text.replace(identifier, f"<id:{mask_identifier(identifier)}>")
    if len(text) > 300:
        text = text[:300] + "...[truncated]"
    return text


def redact(value: Any) -> Any:
    """Return a report-safe copy of a payload with stable identifier tags."""
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if isinstance(item, str) and (
                item == "[redacted]"
                or (item.startswith("<") and item.endswith(">"))
            ):
                # Already masked by the probe (tags, char counts); do not mask
                # it a second time when the whole report is redacted at write.
                result[str(key)] = item
                continue
            if isinstance(item, (dict, list, tuple)):
                # Recurse into containers even under a sensitive key: the
                # nested keys decide what is a secret. This keeps structures
                # such as the list of auth-token attempts readable while the
                # token values inside stay masked.
                result[str(key)] = redact(item)
                continue
            compact = str(key).lower().replace("_", "")
            if isinstance(item, bool) or item is None:
                # Presence flags are never secrets, even under a token key.
                result[str(key)] = item
                continue
            if isinstance(item, (int, float)) and compact.endswith(
                ("present", "chars", "count", "tag")
            ):
                # Counts and presence/size helpers, not the secret itself.
                result[str(key)] = item
                continue
            if compact in _SECRET_KEYS:
                result[str(key)] = f"<{key}:{len(str(item))} chars>"
            elif compact in _TAG_KEYS:
                result[str(key)] = f"<{key}:{mask_identifier(item)}>"
            elif is_sensitive_key(key):
                # Location, plate, address, image URLs and any other key the
                # shared redactor classifies as sensitive.
                result[str(key)] = "[redacted]"
            else:
                result[str(key)] = redact(item)
        return result
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    if isinstance(value, str):
        if value == "[redacted]" or (value.startswith("<") and value.endswith(">")):
            return value
        return mask_text(redact_for_log(value))
    return redact_for_log(value)


def _write_report(path: Path, report: dict[str, Any]) -> None:
    """Write the redacted report; safe to call more than once."""
    path.write_text(
        json.dumps(redact(report), ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )


def _error_summary(exc: DeepalError) -> dict[str, Any]:
    """Return the diagnostic fields of one SDK/gateway error."""
    message = str(exc)
    return {
        "ok": False,
        "error": type(exc).__name__,
        "status_code": getattr(exc, "status_code", None),
        "code": getattr(exc, "code", None) or _code_from_message(message),
        "reason_code": getattr(exc, "reason_code", None),
        "message": mask_text(message),
    }


def _first_auth_token(raw: Any) -> Optional[str]:
    """Return ``authToken`` from the flat or nested gateway response."""
    if not isinstance(raw, dict):
        return None
    for candidate in (raw, raw.get("data"), raw.get("params")):
        if isinstance(candidate, dict) and candidate.get("authToken"):
            return str(candidate["authToken"])
    return None


def _conn_conf_summary(data: Any) -> dict[str, Any]:
    """Summarize one successful ``getConnConf`` response without its ids."""
    settings = parse_mqtt_broker_settings(data)
    topics = resolve_mqtt_topics(data, None)
    cluster_name = None
    auth_type = None
    msg_types: list[str] = []
    topic_count = 0
    has_car_config = False
    if isinstance(data, dict):
        infos = data.get("mqttConnectionInfos")
        if isinstance(infos, list) and infos and isinstance(infos[0], dict):
            first = infos[0]
            cluster_name = first.get("clusterName")
            has_car_config = any(
                key in first for key in ("carConfigJson", "carConfigFuncJson")
            )
            clusters = first.get("clusterInfos")
            if isinstance(clusters, list) and clusters and isinstance(clusters[0], dict):
                auth_type = clusters[0].get("authType")
            for info in infos:
                if not isinstance(info, dict):
                    continue
                for topic_info in info.get("topicInfos") or []:
                    if not isinstance(topic_info, dict):
                        continue
                    msg_types.append(str(topic_info.get("msgType") or "?"))
                    topic_count += len(topic_info.get("pubTopics") or []) + len(
                        topic_info.get("subTopics") or []
                    )
    return {
        "ok": bool(settings.host),
        "host": settings.host or None,
        "port": settings.port,
        "cluster_name": cluster_name,
        "auth_type": auth_type,
        "msg_types": sorted(set(msg_types)),
        "topic_count": topic_count,
        "has_car_config": has_car_config,
        "login_id_tag": mask_identifier(topics.login_did),
        "device_id_tag": mask_identifier(topics.device_did),
        "login_did_differs": bool(
            topics.login_did
            and topics.device_did
            and topics.login_did != topics.device_did
        ),
        "login_topic": mask_topic(topics.login_publish),
        "properties_topic": mask_topic(topics.properties_publish),
    }


def load_entry(path: Path) -> dict[str, Any]:
    """Load a Deepal entry from HA storage, an entry dict or a token file."""
    try:
        raw = json.loads(path.expanduser().read_text(encoding="utf-8"))
    except OSError as exc:
        raise SystemExit(f"Could not read {path}: {exc}") from exc
    except ValueError as exc:
        raise SystemExit(f"{path} is not valid JSON: {exc}") from exc

    if isinstance(raw, dict) and isinstance(raw.get("data"), dict):
        entries = raw["data"].get("entries")
        if isinstance(entries, list):
            candidates = [
                entry
                for entry in entries
                if isinstance(entry, dict) and entry.get("domain") == "deepal"
            ]
            if not candidates:
                raise SystemExit("No Deepal config entry found in the storage file.")
            candidates.sort(key=lambda entry: len(entry.get("data") or {}), reverse=True)
            data = dict(candidates[0].get("data") or {})
            options = dict(candidates[0].get("options") or {})
            data.setdefault("environment", options.get("environment"))
            return data
        raw = raw["data"]

    if not isinstance(raw, dict):
        raise SystemExit(f"{path} does not look like an entry or token file.")
    if "private_key_pem" in raw and "private_key" not in raw:
        raw = dict(raw)
        raw["private_key"] = raw.get("private_key_pem")
    return dict(raw)


def build_client(args: argparse.Namespace, entry: dict[str, Any]) -> DeepalIntlClient:
    """Build the international client from the CLI and the optional entry."""
    country = str(entry.get("country") or args.country).upper()
    environment = str(
        entry.get("environment") or args.environment or "release_znm"
    )
    client = DeepalIntlClient(
        country=country,
        environment=environment,
        timeout=args.timeout,
        mqtt_exchange_timeout=max(10.0, args.timeout),
        enable_api_logging=args.api_logging,
    )
    if entry:
        client.access_token = entry.get("access_token")
        client.refresh_token = entry.get("refresh_token")
        client.cac_token = entry.get("cac_token")
        client.user_id = entry.get("user_id")
        client.ca_user_id = entry.get("ca_user_id")
        client.cac_user_id = entry.get("cac_user_id")
        client.device_id = entry.get("device_id") or client.device_id
        private_key = entry.get("private_key")
        if private_key:
            try:
                client.set_login_keypair(private_key, entry.get("public_key"))
            except (ValueError, TypeError):
                # The probe only needs the HTTP/MQTT telemetry path; an
                # unusable signing key does not affect it.
                pass
    return client


async def ensure_session(
    client: DeepalIntlClient, args: argparse.Namespace
) -> int:
    """Log in when the client has no token. Return an exit code."""
    email = os.getenv("DEEPAL_EMAIL", "").strip()
    password = os.getenv("DEEPAL_PASSWORD", "")
    code = os.getenv("DEEPAL_CODE", "").strip()

    if args.send_email_code:
        if not email:
            log("Set DEEPAL_EMAIL to request the email code.")
            return EXIT_USAGE
        try:
            await client.request_email_code(email)
        except DeepalError as exc:
            log(f"Could not send the email code: {exc}")
            return EXIT_LOGIN
        log("Verification code sent. Re-run with DEEPAL_CODE=<code>.")
        return EXIT_OK

    if client.access_token:
        log("Using the stored access token (no login, no token rotation).")
        return EXIT_OK

    if not email:
        log("Set DEEPAL_EMAIL and DEEPAL_PASSWORD (or DEEPAL_CODE), or pass")
        log("--entry-file with a copied Deepal entry, to run the probe.")
        return EXIT_USAGE

    if not (password or code):
        log("Set DEEPAL_CODE (email verification code) or DEEPAL_PASSWORD.")
        log("Use --send-email-code first if you need a new code.")
        return EXIT_USAGE

    log(
        f"Logging in as {email[:2]}***@{email.split('@')[-1]} "
        f"(sales country {client.country})"
    )
    try:
        if code:
            await client.login_with_email_code(email, code, client.country)
        else:
            await client.login_with_email_password(email, password, client.country)
    except DeepalError as exc:
        log(f"Login failed: {exc}")
        return EXIT_LOGIN

    log(
        "Login fields present: "
        f"userId={bool(client.user_id)} "
        f"caUserId={bool(client.ca_user_id)} "
        f"cacUserId={bool(client.cac_user_id)} "
        f"cacToken={bool(client.cac_token)}"
    )
    return EXIT_OK


def _vehicle_summary(vehicle: Any) -> dict[str, Any]:
    """Return the non-identifying fields of one vehicle."""
    return {
        "series_name": vehicle.series_name,
        "model_name": vehicle.model_name,
        "model_code": vehicle.model_code,
        "series_code": vehicle.series_code,
        "car_platform": vehicle.car_platform,
        "protocol_type": vehicle.protocol_type,
        "vin_present": bool(vehicle.vin),
        "car_id_tag": mask_identifier(vehicle.car_id),
    }


def _select_vehicle(vehicles: list[Any], selector: Optional[str]) -> Any:
    """Return the requested vehicle, or the first MQTT one."""
    if not vehicles:
        raise SystemExit("The account has no vehicles.")
    if selector:
        wanted = selector.casefold()
        for vehicle in vehicles:
            if wanted in {
                str(vehicle.car_id).casefold(),
                str(vehicle.vin or "").casefold(),
            }:
                return vehicle
        raise SystemExit("The requested vehicle does not match this account.")
    for vehicle in vehicles:
        if DeepalIntlClient.is_mqtt_vehicle(vehicle):
            return vehicle
    return vehicles[0]


async def probe_function_config(
    client: DeepalIntlClient, car_id: str, vin: Optional[str]
) -> list[dict[str, Any]]:
    """Try the three known function-config bodies and report each result."""
    results: list[dict[str, Any]] = []
    for label, body in (
        ("vehicleId", {"vehicleId": car_id}),
        ("carId", {"carId": car_id}),
        ("vin", {"vin": vin}),
    ):
        if label == "vin" and not vin:
            results.append({"body": label, "skipped": "VIN not available"})
            continue
        try:
            data = await client._request(  # noqa: SLF001 - diagnostic tool
                INTL_GET_FUNCTION_CONFIG,
                json_data=body,
                auth_required=True,
            )
        except DeepalError as exc:
            results.append({"body": label, **_error_summary(exc)})
            continue
        codes = data.get("confList") if isinstance(data, dict) else None
        results.append(
            {
                "body": label,
                "ok": True,
                "code_count": len(codes) if isinstance(codes, list) else None,
                "codes": redact(codes) if isinstance(codes, list) else None,
                "has_oil_mileage": (
                    "#oilMileage" in codes if isinstance(codes, list) else None
                ),
            }
        )
    return results


async def probe_condition(client: DeepalIntlClient, vehicle: Any) -> dict[str, Any]:
    """Call the legacy condition endpoint once and classify the failure."""
    try:
        condition = await client.get_vehicle_condition(
            vehicle.car_id,
            vin=vehicle.vin,
            model_code=vehicle.model_code,
        )
    except DeepalError as exc:
        summary = _error_summary(exc)
        status = summary.get("status_code")
        if status == 404:
            summary["kind"] = "route_absent"
            summary["message"] = "nginx 404 (route not deployed)"
        elif summary.get("code"):
            summary["kind"] = "business_error"
        else:
            summary["kind"] = "unexpected"
        return summary
    return {
        "ok": True,
        "kind": "available",
        "source": condition.condition_source or "rest",
        "top_level_keys": sorted((condition.raw_data or {}).keys())[:24],
    }


async def probe_conn_conf(
    client: DeepalIntlClient, car_id: str
) -> tuple[list[dict[str, Any]], Optional[tuple[str, dict[str, Any]]]]:
    """Test the SDK body and the app-captured body for ``getConnConf``.

    Returns the result list and the first successful ``(variant, data)`` pair.
    """
    results: list[dict[str, Any]] = []
    successful: Optional[tuple[str, dict[str, Any]]] = None

    # V1: exactly what the SDK sends in production.
    try:
        data = await client.get_mqtt_config(car_id, force=True)
    except DeepalError as exc:
        results.append({"variant": "sdk-current", **_error_summary(exc)})
    else:
        summary = _conn_conf_summary(data)
        results.append({"variant": "sdk-current", **summary})
        if summary.get("ok") and isinstance(data, dict):
            successful = ("sdk-current", data)

    # V2: the body documented from the official iOS client.
    if not client.user_id:
        results.append(
            {
                "variant": "app-captured",
                "skipped": "the session has no userId to use as deviceId",
            }
        )
    else:
        body = {
            "tuid": "",
            "deviceType": "1",
            "deviceId": client.user_id,
            "carId": car_id,
        }
        try:
            data = await client._request(  # noqa: SLF001 - diagnostic tool
                INTL_CA_GET_CONN_CONF,
                json_data=body,
                auth_required=True,
                base_url=client.ca_base_url,
            )
        except DeepalError as exc:
            results.append({"variant": "app-captured", **_error_summary(exc)})
        else:
            summary = _conn_conf_summary(data)
            results.append({"variant": "app-captured", **summary})
            if successful is None and summary.get("ok") and isinstance(data, dict):
                successful = ("app-captured", data)

    return results, successful


async def probe_auth_tokens(
    client: DeepalIntlClient,
) -> tuple[list[dict[str, Any]], Optional[str]]:
    """Try ``getAuthTokenByUserId`` with every account id the session has."""
    results: list[dict[str, Any]] = []
    token: Optional[str] = None
    candidates = (
        ("userId", client.user_id),
        ("caUserId", client.ca_user_id),
        ("cacUserId", client.cac_user_id),
    )
    seen: set[str] = set()
    for label, value in candidates:
        text = str(value or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        try:
            data = await client._request(  # noqa: SLF001 - diagnostic tool
                INTL_CA_GET_AUTH_TOKEN,
                json_data={"userId": text},
                auth_required=True,
                base_url=client.ca_base_url,
            )
        except DeepalError as exc:
            results.append({"id": label, **_error_summary(exc)})
            continue
        found = _first_auth_token(data)
        results.append(
            {
                "id": label,
                "ok": bool(found),
                "auth_token_chars": len(found) if found else 0,
                "response": redact(data),
            }
        )
        if found and token is None:
            token = found
    if not results:
        results.append({"id": "none", "skipped": "no account id in the session"})
    return results, token


async def probe_control_routes(client: DeepalIntlClient) -> list[dict[str, Any]]:
    """Check whether the REST control service exists without changing the car.

    ``security-code/get-status`` and ``condition-inquiry`` are read-only
    queries. A 404 with an nginx HTML body means the route is not deployed;
    a JSON business error means the route exists but the empty body was
    rejected.
    """
    results: list[dict[str, Any]] = []
    for label, path in (
        ("security-code/get-status", INTL_GET_SECURITY_CODE_STATUS),
        ("condition-inquiry", INTL_CONDITION_INQUIRY),
    ):
        try:
            data = await client._request(  # noqa: SLF001 - diagnostic tool
                path,
                json_data={},
                auth_required=True,
            )
        except DeepalAPIError as exc:
            status = exc.status_code
            if status == 404:
                kind = "route_absent"
            elif exc.code:
                kind = "route_present_business_error"
            else:
                kind = "unexpected"
            results.append({"route": label, "status": status, "kind": kind, "code": exc.code})
        except DeepalError as exc:
            results.append({"route": label, **_error_summary(exc)})
        else:
            results.append({"route": label, "ok": True, "kind": "route_present", "data": redact(data)})
    return results


async def probe_mqtt(
    client: DeepalIntlClient,
    car_id: str,
    config: dict[str, Any],
    token: str,
) -> dict[str, Any]:
    """Run one MQTT login + properties/get and return the raw parameter keys."""
    started = time.monotonic()
    try:
        result = await client._read_s05_params(  # noqa: SLF001 - diagnostic tool
            config,
            token,
            vehicle_id=car_id,
        )
    except DeepalError as exc:
        return {
            "attempted": True,
            "ok": False,
            "duration_ms": round((time.monotonic() - started) * 1000, 1),
            **_error_summary(exc),
        }
    params = dict(result.params or {})
    return {
        "attempted": True,
        "ok": bool(params),
        "duration_ms": round((time.monotonic() - started) * 1000, 1),
        "source": result.source,
        "model_code": result.model_code,
        "qos": result.effective_qos,
        "keepalive": result.effective_keepalive,
        "param_count": len(params),
        "param_keys": sorted(params),
        "params": redact(params),
        "variant_keys": {
            key: sorted(value) for key, value in (result.variants or {}).items()
        },
        "logout_sent": result.logout_sent,
        "logout_error": result.logout_error,
    }


def _print_vehicle(vehicle: Any) -> None:
    """Print one vehicle without revealing its identifiers."""
    log(
        f"  {vehicle.series_name or vehicle.model_name or '?'} "
        f"model={vehicle.model_code or '?'} "
        f"platform={vehicle.car_platform} "
        f"protocol={vehicle.protocol_type or '?'} "
        f"car_id=<id:{mask_identifier(vehicle.car_id)}> "
        f"vin={'set' if vehicle.vin else 'unset'}"
    )


def _print_conn_conf(results: list[dict[str, Any]]) -> None:
    """Print the ``getConnConf`` variants in a compact form."""
    for result in results:
        name = result.get("variant")
        if result.get("ok"):
            log(
                f"  {name}: OK host={result.get('host')}:{result.get('port')} "
                f"topics={result.get('topic_count')} "
                f"msg_types={','.join(result.get('msg_types') or []) or '-'} "
                f"login_did_differs={result.get('login_did_differs')}"
            )
        else:
            status = result.get("status_code")
            log(
                f"  {name}: "
                f"{result.get('skipped') or result.get('code') or result.get('error')}"
                + (f" (HTTP {status})" if status is not None else "")
            )


async def run(args: argparse.Namespace) -> int:
    """Run the probe and write the redacted report."""
    entry: dict[str, Any] = {}
    if args.entry_file:
        entry = load_entry(Path(args.entry_file))

    client = build_client(args, entry)
    report: dict[str, Any] = {
        "schema": 1,
        "probe": "latam-probe",
        "created_at": datetime.now(UTC).isoformat(),
        "country": client.country,
        "environment": client.environment,
        "account": {
            "source": "entry-file" if entry else "login",
            "user_id_present": bool(client.user_id),
            "ca_user_id_present": bool(client.ca_user_id),
            "cac_user_id_present": bool(client.cac_user_id),
            "device_id_present": bool(client.device_id),
            "access_token_present": bool(client.access_token),
            "cac_token_present": bool(client.cac_token),
        },
    }

    async with client:
        code = await ensure_session(client, args)
        if code != EXIT_OK:
            return code
        if args.send_email_code:
            return EXIT_OK
        report["account"].update(
            {
                "user_id_present": bool(client.user_id),
                "ca_user_id_present": bool(client.ca_user_id),
                "cac_user_id_present": bool(client.cac_user_id),
                "device_id_present": bool(client.device_id),
                "access_token_present": bool(client.access_token),
                "cac_token_present": bool(client.cac_token),
            }
        )
        log(
            "Account ids present: "
            f"userId={bool(client.user_id)} "
            f"caUserId={bool(client.ca_user_id)} "
            f"cacUserId={bool(client.cac_user_id)}"
        )

        try:
            vehicles = await client.get_vehicles()
        except DeepalError as exc:
            log(f"Could not list the account vehicles: {exc}")
            log(
                "If the stored access token expired, do not refresh it here: "
                "open the integration once so it refreshes, re-authenticate, "
                "or use the email login."
            )
            return EXIT_VEHICLES
        report["vehicles"] = [_vehicle_summary(vehicle) for vehicle in vehicles]
        log("Vehicles in this account:")
        for vehicle in vehicles:
            _print_vehicle(vehicle)
        if args.list_vehicles:
            return EXIT_OK

        try:
            vehicle = _select_vehicle(vehicles, args.vehicle)
        except SystemExit as exc:
            log(str(exc))
            return EXIT_NO_VEHICLE
        register_sensitive_ids(
            vehicle.car_id,
            vehicle.vin,
            client.user_id,
            client.ca_user_id,
            client.cac_user_id,
            client.device_id,
        )
        report["selected_vehicle"] = _vehicle_summary(vehicle)
        log(
            f"Selected car_id=<id:{mask_identifier(vehicle.car_id)}>; "
            "probing the REST services"
        )

        report["function_config"] = await probe_function_config(
            client, vehicle.car_id, vehicle.vin
        )
        log("Function config bodies:")
        for item in report["function_config"]:
            if item.get("ok"):
                log(
                    f"  {item['body']}: OK codes={item.get('code_count')} "
                    f"oilMileage={item.get('has_oil_mileage')}"
                )
            else:
                status = item.get("status_code")
                log(
                    f"  {item['body']}: "
                    f"{item.get('skipped') or item.get('code') or item.get('error')}"
                    + (f" (HTTP {status})" if status is not None else "")
                )

        report["condition"] = await probe_condition(client, vehicle)
        condition = report["condition"]
        if condition.get("ok"):
            log(
                "Legacy condition: AVAILABLE "
                f"(source={condition.get('source')})"
            )
        else:
            log(
                "Legacy condition: "
                f"{condition.get('kind')} "
                f"HTTP {condition.get('status_code')} "
                f"code={condition.get('code')}"
            )

        log("MQTT connection configuration (getConnConf):")
        conn_results, successful_config = await probe_conn_conf(
            client, vehicle.car_id
        )
        report["conn_conf"] = conn_results
        _print_conn_conf(conn_results)

        log("MQTT auth token (getAuthTokenByUserId):")
        auth_results, auth_token = await probe_auth_tokens(client)
        report["auth_token"] = auth_results
        for item in auth_results:
            if item.get("ok"):
                log(f"  {item['id']}: OK ({item.get('auth_token_chars')} chars)")
            else:
                status = item.get("status_code")
                log(
                    f"  {item['id']}: "
                    f"{item.get('skipped') or item.get('code') or item.get('error')}"
                    + (f" (HTTP {status})" if status is not None else "")
                )

        if args.probe_control_routes:
            log("REST control routes (read-only queries):")
            report["control_routes"] = await probe_control_routes(client)
            for item in report["control_routes"]:
                status = item.get("status")
                log(
                    f"  {item['route']}: {item.get('kind')} "
                    + (f"HTTP {status} " if status is not None else "")
                    + f"code={item.get('code')}"
                )

        report_path = Path(args.report).expanduser()
        # Write the REST half before the MQTT step so a slow or broken broker
        # still leaves evidence on disk.
        _write_report(report_path, report)

        if args.mqtt and successful_config and auth_token:
            label, config = successful_config
            log(
                f"Reading one MQTT condition via the {label} config "
                "(this can wake the car and may conflict with another session)"
            )
            try:
                report["mqtt"] = await probe_mqtt(
                    client, vehicle.car_id, config, auth_token
                )
            except Exception as exc:  # noqa: BLE001 - a probe never loses the report
                report["mqtt"] = {
                    "attempted": True,
                    "ok": False,
                    "error": type(exc).__name__,
                    "message": mask_text(str(exc)),
                }
            mqtt = report["mqtt"]
            if mqtt.get("ok"):
                log(
                    f"  MQTT OK: {mqtt.get('param_count')} parameters, "
                    f"source={mqtt.get('source')} "
                    f"keys={','.join(mqtt.get('param_keys') or [])[:300]}"
                )
            else:
                log(
                    f"  MQTT failed: "
                    f"{mqtt.get('code') or mqtt.get('error')} "
                    f"{mqtt.get('message') or ''}"
                )
        elif args.mqtt:
            report["mqtt"] = {
                "attempted": False,
                "reason": (
                    "no successful getConnConf/authToken pair"
                    if not (successful_config and auth_token)
                    else "disabled"
                ),
            }
            log("MQTT read skipped: no successful bootstrap pair.")
        else:
            report["mqtt"] = {"attempted": False, "reason": "disabled by --no-mqtt"}
            log("MQTT read skipped: --no-mqtt.")

        _write_report(report_path, report)
        log("")
        log("Summary")
        log(f"  userId present: {bool(client.user_id)}")
        log(f"  condition available: {bool(report.get('condition', {}).get('ok'))}")
        log(
            "  getConnConf variants: "
            + ", ".join(
                f"{item.get('variant')}={'ok' if item.get('ok') else 'fail'}"
                for item in report.get("conn_conf", [])
            )
        )
        log(
            "  authToken variants: "
            + ", ".join(
                f"{item.get('id')}={'ok' if item.get('ok') else 'fail'}"
                for item in report.get("auth_token", [])
            )
        )
        if "mqtt" in report:
            mqtt_summary = report["mqtt"]
            if mqtt_summary.get("attempted"):
                log(f"  mqtt read: {mqtt_summary.get('ok')}")
            else:
                log(f"  mqtt read: skipped ({mqtt_summary.get('reason')})")
        log(f"  redacted report: {report_path}")
        log("Send the report back; it contains no tokens, ids, VIN or location.")
        return EXIT_OK


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    """Parse the command line."""
    parser = argparse.ArgumentParser(
        description=(
            "Read-only Deepal LatAm probe: condition service, getConnConf "
            "variants, auth token ids and one MQTT condition read."
        )
    )
    parser.add_argument(
        "--country",
        default="EC",
        help="sales country sent to the gateway (default: EC)",
    )
    parser.add_argument(
        "--environment",
        default="release_znm",
        help="regional environment (default: release_znm)",
    )
    parser.add_argument(
        "--entry-file",
        help=(
            "HA core.config_entries copy, a single entry dict or a token JSON; "
            "when omitted the probe logs in with DEEPAL_EMAIL"
        ),
    )
    parser.add_argument(
        "--vehicle",
        help="car id or VIN to probe (default: the first MQTT vehicle)",
    )
    parser.add_argument(
        "--send-email-code",
        action="store_true",
        help="send an email code and exit; re-run with DEEPAL_CODE",
    )
    parser.add_argument(
        "--list-vehicles",
        action="store_true",
        help="print the account vehicles and exit",
    )
    parser.add_argument(
        "--mqtt",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="read one MQTT condition (default: on; use --no-mqtt to skip)",
    )
    parser.add_argument(
        "--probe-control-routes",
        action="store_true",
        help="check whether the REST control routes exist using read-only queries",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="HTTP and MQTT timeout in seconds (default: 30)",
    )
    parser.add_argument(
        "--report",
        default="latam-probe-report.json",
        help="redacted JSON report path (default: latam-probe-report.json)",
    )
    parser.add_argument(
        "--api-logging",
        action="store_true",
        help="log the SDK API responses (redacted); useful for debugging",
    )
    return parser.parse_args(argv)


def main() -> int:
    """Entry point."""
    args = parse_args()
    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        log("Interrupted.")
        return EXIT_INTERRUPTED


if __name__ == "__main__":
    raise SystemExit(main())
