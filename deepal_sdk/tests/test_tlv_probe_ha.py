"""Home Assistant-side tests for the TLV MQTT probe."""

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
    assert path.name.startswith("deepal_tlv_probe_")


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
