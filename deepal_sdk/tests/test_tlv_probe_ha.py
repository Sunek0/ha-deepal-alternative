"""Home Assistant-side tests for the TLV MQTT probe."""

# The imports below must follow ``pytest.importorskip`` and the ``sys.path``
# bootstrap, so they intentionally are not at the top of the module.
# ruff: noqa: E402

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("homeassistant")

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from homeassistant.const import EntityCategory
from homeassistant.exceptions import HomeAssistantError

from custom_components.deepal import button, tlv_probe
from custom_components.deepal.deepal import DeepalIntlClient
from custom_components.deepal.tlv_probe import (
    async_write_probe_report,
    supports_tlv_probe,
)

from test_ha_compat import FakeCoordinator, _model_vehicle


def _hass(tmp_path: Path) -> SimpleNamespace:
    async def async_add_executor_job(func, *args):
        return func(*args)

    return SimpleNamespace(
        config=SimpleNamespace(
            path=lambda value: str(tmp_path / value),
            version="2026.11.3",
            language="es",
        ),
        async_add_executor_job=async_add_executor_job,
    )


def test_tlv_probe_button_is_gated_to_tlv_vehicles() -> None:
    coordinator = FakeCoordinator()
    coordinator.client = object.__new__(DeepalIntlClient)
    coordinator.client.user_id = "test-user-1"
    s07 = _model_vehicle(
        "car-1", series_name="S07", model_code="C673", protocol_type="TLV"
    )
    s05 = _model_vehicle(
        "car-2", series_name="S05", series_code="C857-EU", protocol_type="MQTT"
    )

    assert supports_tlv_probe(s07, coordinator.client) is True
    assert supports_tlv_probe(s05, coordinator.client) is False

    entity = button.DeepalTlvProbeButton(coordinator, s07)
    assert entity.entity_category == EntityCategory.DIAGNOSTIC
    assert entity.translation_key == "tlv_probe_mqtt"


def test_tlv_probe_button_requires_an_account_user_id() -> None:
    coordinator = FakeCoordinator()
    coordinator.client = object.__new__(DeepalIntlClient)
    coordinator.client.user_id = None
    coordinator.client.ca_user_id = coordinator.client.cac_user_id = None
    s07 = _model_vehicle("car-1", series_name="S07", protocol_type="TLV")

    assert supports_tlv_probe(s07, coordinator.client) is False


@pytest.mark.asyncio
async def test_tlv_probe_report_is_redacted(tmp_path: Path) -> None:
    hass = _hass(tmp_path)
    entry = SimpleNamespace(entry_id="entry-1", title="Volt S007")
    vehicle = _model_vehicle(
        "car-1",
        vin="LS5AXXXXX123456",
        series_name="S07",
        model_code="C673",
        protocol_type="TLV",
    )
    report = {
        "result": "broker_data",
        "seconds": 120,
        "message_count": 1,
        "telemetry_count": 1,
        "config": {"top_level_keys": ["mqttConnectionInfos"]},
        "messages": [{"topic_kind": "properties_report", "bytes": 8}],
        "errors": [],
    }
    summary = {
        "result": "broker_data",
        "message": "ok",
        "message_count": 1,
        "telemetry_count": 1,
    }

    path = await async_write_probe_report(
        hass, entry, vehicle, report, summary
    )
    text = path.read_text(encoding="utf-8")

    assert "probe_header" in text
    assert "probe_summary" in text
    assert "probe_report" in text
    assert "car-1" not in text
    assert "LS5AXXXXX123456" not in text
    assert "token" not in text.lower()
    # The entry title defaults to the car nickname.
    assert "Volt S007" not in text
    assert path.name.startswith("deepal_tlv_probe_")


@pytest.mark.asyncio
async def test_tlv_probe_header_records_the_ha_version_fallback(
    tmp_path: Path,
) -> None:
    """A hass without ``config.version`` still writes a non-empty ha_version."""
    hass = _hass(tmp_path)
    hass.config.version = ""
    entry = SimpleNamespace(entry_id="entry-1", title="Volt S007")
    vehicle = _model_vehicle("car-1", series_name="S07", protocol_type="TLV")

    path = await async_write_probe_report(
        hass, entry, vehicle, {"result": "broker_no_data"}, {"result": "x"}
    )
    header = json.loads(path.read_text(encoding="utf-8").splitlines()[0])

    assert header["type"] == "probe_header"
    assert header["ha_version"]
    assert header["integration_version"]


def test_tlv_probe_summary_uses_the_result_translation() -> None:
    translations = {
        "component.deepal.common.tlv_probe_result_broker_disconnected": (
            "The broker closed the session; repeat the test with a single client."
        ),
        "component.deepal.common.tlv_probe_result_ca_token_rejected": (
            "The token was rejected; refresh the session."
        ),
    }

    disconnected = tlv_probe._summary_for(
        {"result": "broker_disconnected", "seconds": 120}, translations
    )
    rejected = tlv_probe._summary_for(
        {"result": "ca_token_rejected", "seconds": 120}, translations
    )

    assert disconnected["result"] == "broker_disconnected"
    assert "single client" in disconnected["message"]
    assert "refresh the session" in rejected["message"]


_TRANSLATION_FILES = (
    "strings.json",
    "translations/de.json",
    "translations/en.json",
    "translations/es.json",
    "translations/fr.json",
    "translations/it.json",
    "translations/pl.json",
    "translations/pt.json",
)


@pytest.mark.parametrize("name", _TRANSLATION_FILES)
def test_tlv_probe_guidance_exists_in_every_language(name: str) -> None:
    """The probe result keys live in strings.json and all six translations."""
    path = (
        Path(__file__).resolve().parents[2]
        / "custom_components"
        / "deepal"
        / name
    )
    common = json.loads(path.read_text(encoding="utf-8"))["common"]

    assert common["tlv_probe_result_ca_token_rejected"].strip()
    assert common["tlv_probe_result_broker_no_data"].strip()
    assert common["tlv_probe_result_broker_disconnected"].strip()


def test_tlv_probe_guidance_names_the_takeover_and_the_single_client() -> None:
    path = (
        Path(__file__).resolve().parents[2]
        / "custom_components"
        / "deepal"
        / "strings.json"
    )
    common = json.loads(path.read_text(encoding="utf-8"))["common"]
    guidance = common["tlv_probe_result_broker_disconnected"]

    assert "session" in guidance.lower()
    assert "single client" in guidance.lower()
    assert "another Home Assistant instance" in guidance


@pytest.mark.asyncio
async def test_start_rejects_a_second_running_probe(tmp_path: Path) -> None:
    coordinator = SimpleNamespace(client=object.__new__(DeepalIntlClient))
    coordinator.client.user_id = "test-user-1"
    entry = SimpleNamespace(
        entry_id="entry-1",
        runtime_data=SimpleNamespace(coordinator=coordinator),
    )
    vehicle = _model_vehicle("car-1", series_name="S07", protocol_type="TLV")
    running = asyncio.create_task(asyncio.sleep(10))
    tlv_probe._RUNNING["entry-1"] = running
    try:
        with pytest.raises(HomeAssistantError) as err:
            await tlv_probe.async_start_tlv_probe(_hass(tmp_path), entry, vehicle)
        assert err.value.translation_key == "tlv_probe_running"
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
        tlv_probe._RUNNING.pop("entry-1", None)


@pytest.mark.asyncio
async def test_tlv_probe_notification_links_the_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_translations(hass: Any) -> dict[str, str]:
        return {
            "component.deepal.common.tlv_probe_finish_title": "Prueba completada",
            "component.deepal.common.tlv_probe_result_broker_data": "Llegaron {count} mensajes.",
            "component.deepal.common.tlv_probe_download": "Descargar informe",
        }

    captured: dict[str, Any] = {}

    def fake_create(hass, message, **kwargs):
        captured["message"] = message
        captured.update(kwargs)

    monkeypatch.setattr(tlv_probe, "async_translations", fake_translations)
    monkeypatch.setattr(
        tlv_probe.persistent_notification, "async_create", fake_create
    )
    report = {"result": "broker_data", "telemetry_count": 3, "seconds": 120}
    summary = {"result": "broker_data", "message": "Llegaron 3 mensajes."}

    await tlv_probe._async_notify_finish(
        SimpleNamespace(),
        SimpleNamespace(entry_id="entry-1"),
        report,
        summary,
        "/api/deepal/diagnostics/entry-1?authSig=test",
    )

    assert captured["title"] == "Prueba completada"
    assert "Descargar informe" in captured["message"]
    assert "authSig=test" in captured["message"]
    assert captured["notification_id"] == "deepal_tlv_probe_entry-1"
