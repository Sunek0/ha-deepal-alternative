"""One-click read-only MQTT probe for `protocolType: TLV` vehicles."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.translation import async_get_translations

from .const import DOMAIN, VERSION
from .deepal import DeepalIntlClient
from .deepal.tlv_probe import DEFAULT_PROBE_SECONDS, probe_mqtt_vehicle
from .diagnostics_capture import (
    TLV_PROBE_PREFIX,
    async_download_url,
    capture_directory,
)
from .runtime_data import DeepalConfigEntry

_LOGGER = logging.getLogger(__name__)

#: The signed report link lives longer than the normal capture link so the
#: owner has time to download and send the file.
PROBE_DOWNLOAD_TTL_MINUTES = 60

_NOTIFICATION_PREFIX = "deepal_tlv_probe_"
_RUNNING: dict[str, asyncio.Task[None]] = {}


def supports_tlv_probe(vehicle: Any, client: Any) -> bool:
    """Return whether the vehicle and account can run the TLV probe."""
    return (
        isinstance(client, DeepalIntlClient)
        and bool(getattr(client, "user_id", None))
        and (getattr(vehicle, "protocol_type", None) or "").upper() == "TLV"
    )


def is_tlv_probe_running(entry_id: str) -> bool:
    """Return whether a probe task is active for the entry."""
    task = _RUNNING.get(entry_id)
    return task is not None and not task.done()


def _notification_id(entry_id: str) -> str:
    """Return the persistent notification id of the entry probe."""
    return f"{_NOTIFICATION_PREFIX}{entry_id}"


async def async_translations(hass: HomeAssistant) -> dict[str, str]:
    """Return the integration common translations for the current language."""
    try:
        return await async_get_translations(
            hass,
            getattr(getattr(hass, "config", None), "language", "en") or "en",
            "common",
            [DOMAIN],
        )
    except Exception:  # noqa: BLE001 - a missing translation falls back to the key
        return {}


def _text(translations: dict[str, str], key: str, **values: Any) -> str:
    """Return one translated common string with its placeholders filled."""
    prefix = f"component.{DOMAIN}.common."
    text = translations.get(prefix + key) or key
    try:
        return text.format(**values)
    except (KeyError, IndexError):
        return text


def _vehicle_summary(vehicle: Any) -> dict[str, Any]:
    """Return the non-identifying vehicle fields included in the report."""
    return {
        "series_name": getattr(vehicle, "series_name", None),
        "model_name": getattr(vehicle, "model_name", None),
        "model_code": getattr(vehicle, "model_code", None),
        "series_code": getattr(vehicle, "series_code", None),
        "protocol_type": getattr(vehicle, "protocol_type", None),
        "car_platform": getattr(vehicle, "car_platform", None),
    }


def _write_private(path: Path, text: str) -> None:
    """Write the report with private permissions."""
    path.write_text(text, encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass


def _report_text(
    hass: HomeAssistant,
    entry: DeepalConfigEntry,
    vehicle: Any,
    report: dict[str, Any],
    summary: dict[str, Any],
) -> str:
    """Serialize the report as one JSONL document."""
    header = {
        "schema_version": 1,
        "type": "probe_header",
        "created_at": datetime.now(UTC).isoformat(),
        "integration_version": VERSION,
        "ha_version": (
            getattr(getattr(hass, "config", None), "version", "") or HA_VERSION
        ),
        "entry_title": getattr(entry, "title", ""),
        "vehicle": _vehicle_summary(vehicle),
        "probe_seconds": report.get("seconds"),
    }
    events = [
        header,
        {"type": "probe_summary", **summary},
        {"type": "probe_report", **report},
    ]
    return "\n".join(
        json.dumps(event, ensure_ascii=False, default=str) for event in events
    ) + "\n"


async def async_write_probe_report(
    hass: HomeAssistant,
    entry: DeepalConfigEntry,
    vehicle: Any,
    report: dict[str, Any],
    summary: dict[str, Any],
) -> Path:
    """Write the probe report into the entry diagnostics directory."""
    directory = capture_directory(hass, entry.entry_id)
    await hass.async_add_executor_job(_ensure_directory, directory)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S-%f")
    path = directory / f"{TLV_PROBE_PREFIX}{stamp}.jsonl"
    text = _report_text(hass, entry, vehicle, report, summary)
    await hass.async_add_executor_job(_write_private, path, text)
    return path


def _ensure_directory(directory: Path) -> None:
    """Create the capture directory with private permissions."""
    directory.mkdir(parents=True, exist_ok=True)
    try:
        directory.chmod(0o700)
    except OSError:
        pass


def _summary_for(
    report: dict[str, Any], translations: dict[str, str]
) -> dict[str, Any]:
    """Return the user-facing summary of one probe report."""
    result = str(report.get("result") or "error")
    key = f"tlv_probe_result_{result}"
    if result == "error" and any(
        isinstance(error, dict) and error.get("stage") == "live_session"
        for error in report.get("errors") or []
    ):
        key = "tlv_probe_result_live_session"
    outcome = _text(
        translations,
        key,
        seconds=int(report.get("seconds") or DEFAULT_PROBE_SECONDS),
        count=int(report.get("telemetry_count") or 0),
    )
    return {
        "result": result,
        "message": outcome,
        "message_count": report.get("message_count", 0),
        "telemetry_count": report.get("telemetry_count", 0),
    }


async def _async_notify_finish(
    hass: HomeAssistant,
    entry: DeepalConfigEntry,
    report: dict[str, Any],
    summary: dict[str, Any],
    url: str | None,
    error: str | None = None,
) -> None:
    """Publish the final notification with the report link."""
    translations = await async_translations(hass)
    title = _text(translations, "tlv_probe_finish_title")
    message = summary["message"]
    if error:
        message = f"{message}\n\n{_text(translations, 'tlv_probe_report_missing', error=error)}"
    if url:
        label = _text(translations, "tlv_probe_download")
        message = f"{message}\n\n[{label}]({url})"
    persistent_notification.async_create(
        hass,
        message,
        title=title,
        notification_id=_notification_id(entry.entry_id),
    )


async def _async_run_probe(
    hass: HomeAssistant,
    entry: DeepalConfigEntry,
    vehicle: Any,
    client: DeepalIntlClient,
) -> None:
    """Run the probe and publish its report, never raising into the task."""
    report: dict[str, Any]
    try:
        report = await probe_mqtt_vehicle(
            client,
            getattr(vehicle, "car_id"),
            seconds=DEFAULT_PROBE_SECONDS,
        )
    except asyncio.CancelledError:
        raise
    except Exception as err:  # noqa: BLE001 - the owner still needs a report
        report = {
            "created_at": datetime.now(UTC).isoformat(),
            "seconds": DEFAULT_PROBE_SECONDS,
            "result": "error",
            "config": {},
            "connection": {},
            "messages": [],
            "message_count": 0,
            "telemetry_count": 0,
            "errors": [{"stage": "probe", "error": str(err)}],
        }
    translations = await async_translations(hass)
    summary = _summary_for(report, translations)
    url: str | None = None
    error: str | None = None
    try:
        await async_write_probe_report(hass, entry, vehicle, report, summary)
        url = async_download_url(
            hass,
            entry.entry_id,
            ttl_minutes=PROBE_DOWNLOAD_TTL_MINUTES,
        )
    except Exception as err:  # noqa: BLE001 - report the failure in the notification
        error = str(err)
        _LOGGER.warning("Deepal TLV probe report could not be written: %s", err)
    await _async_notify_finish(hass, entry, report, summary, url, error)


async def async_start_tlv_probe(
    hass: HomeAssistant,
    entry: DeepalConfigEntry,
    vehicle: Any,
) -> None:
    """Start one read-only TLV probe for the entry."""
    coordinator = entry.runtime_data.coordinator
    client = coordinator.client
    if not supports_tlv_probe(vehicle, client):
        raise HomeAssistantError(
            "The TLV MQTT probe is not available for this vehicle.",
            translation_domain=DOMAIN,
            translation_key="tlv_probe_unavailable",
        )
    if is_tlv_probe_running(entry.entry_id):
        raise HomeAssistantError(
            "A TLV MQTT probe is already running.",
            translation_domain=DOMAIN,
            translation_key="tlv_probe_running",
        )
    translations = await async_translations(hass)
    persistent_notification.async_create(
        hass,
        _text(translations, "tlv_probe_start_message"),
        title=_text(translations, "tlv_probe_start_title"),
        notification_id=_notification_id(entry.entry_id),
    )
    task = entry.async_create_background_task(
        hass,
        _async_run_probe(hass, entry, vehicle, client),
        name=f"{DOMAIN} TLV probe {getattr(vehicle, 'car_id', '')}",
    )
    _RUNNING[entry.entry_id] = task
    task.add_done_callback(lambda _task: _RUNNING.pop(entry.entry_id, None))


async def async_cancel_tlv_probe(entry_id: str) -> None:
    """Cancel a running probe, if any, and wait for it to stop."""
    task = _RUNNING.pop(entry_id, None)
    if task is None:
        return
    if not task.done():
        task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception as err:  # noqa: BLE001 - unload must continue
        _LOGGER.debug("Deepal TLV probe cancellation failed: %s", err)
