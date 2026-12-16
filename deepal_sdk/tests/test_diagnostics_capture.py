"""Tests for the Deepal full diagnostics capture."""

# The imports below must follow ``pytest.importorskip``.
# ruff: noqa: E402

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("homeassistant")

from custom_components.deepal import diagnostics_capture
from deepal.redact import redact_for_log
from aiohttp import web
from homeassistant.data_entry_flow import FlowResultType

from custom_components.deepal import config_flow
from custom_components.deepal.const import DOMAIN
from custom_components.deepal.diagnostics_capture import (
    DiagnosticsCapture,
    DiagnosticsDownloadView,
    async_capture_summary,
    redact_event,
)


class _FakeHass:
    def __init__(self, base: Path) -> None:
        self.base = base
        self.config = SimpleNamespace(
            path=lambda *parts: str(base.joinpath(*parts)),
            version="2026.9.0",
        )
        self.data: dict = {}
        self.tasks: list[asyncio.Task] = []
        self.background_tasks: list[asyncio.Task] = []
        self.reloaded: list[str] = []
        self.entry = _FakeEntry()
        self.config_entries = SimpleNamespace(
            async_get_entry=self._async_get_entry,
            async_get_known_entry=self._async_get_entry,
            async_update_entry=self._async_update_entry,
            async_reload=self._async_reload,
        )

    def _async_get_entry(self, entry_id):
        return self.entry if entry_id == self.entry.entry_id else None

    def _async_update_entry(self, entry, *, data=None, options=None, **kwargs):
        if data is not None:
            entry.data = dict(data)
        if options is not None:
            entry.options = dict(options)

    async def _async_reload(self, entry_id):
        self.reloaded.append(entry_id)
        return True

    def localize(self, key):
        return key.rsplit(".", 1)[-1]

    def async_create_task(self, coro, name=None):
        task = asyncio.create_task(coro, name=name)
        self.tasks.append(task)
        return task

    def async_create_background_task(self, coro, name, eager_start=True):
        task = asyncio.create_task(coro, name=name)
        self.background_tasks.append(task)
        return task


class _FakeEntry:
    def __init__(self) -> None:
        self.entry_id = "entry-1"
        self.title = "Deepal S05"
        self.data = {
            "access_token": "test_token_123",
            "vin": "VIN-PLACEHOLDER-1",
            "private_key": "test_private_key",
        }
        self.options = {"control_pin": "1234"}
        self.runtime_data = SimpleNamespace(
            coordinator=SimpleNamespace(
                vehicles=[SimpleNamespace(car_id="car-1", vin="VIN-PLACEHOLDER-1")]
            )
        )

    def async_create_background_task(self, hass, coro, name, eager_start=True):
        return hass.async_create_background_task(coro, name, eager_start)


def _event(**extra):
    return {
        "kind": "rest",
        "event": "response",
        "request": {"access_token": "test_token_123", "vin": "VIN-PLACEHOLDER-1"},
        "headers": {"authorization": "Bearer test_token_123"},
        "response": {"soc": 71, "vehicleId": "car-1"},
        **extra,
    }


@pytest.mark.asyncio
async def test_capture_writer_is_a_background_task(tmp_path):
    """The writer must not block Home Assistant startup or async_block_till_done."""
    hass = _FakeHass(tmp_path)
    entry = _FakeEntry()
    entry.options["enable_diagnostics_capture"] = True
    capture = DiagnosticsCapture(hass, entry, enabled=True)

    await capture.async_start()
    try:
        assert hass.background_tasks
        assert not hass.tasks
    finally:
        await capture.async_stop()


@pytest.mark.asyncio
async def test_capture_writes_header_and_redacted_events(tmp_path):
    hass = _FakeHass(tmp_path)
    entry = _FakeEntry()
    entry.options["enable_diagnostics_capture"] = True
    capture = DiagnosticsCapture(hass, entry, enabled=True)
    await capture.async_start()
    capture.record(
        _event(
            url="https://example.test/path?carId=car-1&ok=1",
            topic="$vdp/device-did/properties/get/res",
            r="device-did_1720000000000000",
            note="eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.signature",
        )
    )
    await capture.async_flush()
    status = await capture.async_status()
    await capture.async_stop()

    assert status["files"]
    path = Path(status["directory"]) / status["files"][0]["name"]
    content = path.read_text(encoding="utf-8")
    lines = [json.loads(line) for line in content.splitlines()]

    assert lines[0]["type"] == "header"
    assert lines[0]["integration_version"]
    assert "test_token_123" not in content
    assert "VIN-PLACEHOLDER-1" not in content
    assert "car-1" not in content
    assert "device-did" not in content
    assert "eyJhbGci" not in content
    assert "[redacted]" in content
    assert lines[1]["response"]["soc"] == 71


@pytest.mark.asyncio
async def test_capture_rotates_and_retains_a_bounded_number_of_files(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(diagnostics_capture, "DIAGNOSTICS_MAX_FILE_BYTES", 2000)
    monkeypatch.setattr(diagnostics_capture, "DIAGNOSTICS_MAX_FILES", 2)
    hass = _FakeHass(tmp_path)
    capture = DiagnosticsCapture(hass, _FakeEntry(), enabled=True)
    await capture.async_start()

    for index in range(20):
        capture.record(_event(note=f"event-{index}-" + "x" * 400))
    await capture.async_flush()
    status = await capture.async_status()
    await capture.async_stop()

    assert 1 < len(status["files"]) <= 2
    assert status["total_bytes"] <= 2000 * 2 + 2000


@pytest.mark.asyncio
async def test_recent_events_are_bounded_by_bytes(tmp_path, monkeypatch):
    monkeypatch.setattr(diagnostics_capture, "DIAGNOSTICS_RECENT_BYTES", 1200)
    hass = _FakeHass(tmp_path)
    capture = DiagnosticsCapture(hass, _FakeEntry(), enabled=True)
    await capture.async_start()

    for index in range(10):
        capture.record(_event(note=f"event-{index}-" + "x" * 300))

    status = await capture.async_status()
    await capture.async_stop()

    assert status["recent_bytes"] <= 1200
    assert len(status["recent_events"]) < 10
    assert status["recent_events"][-1]["note"].startswith("event-9")


@pytest.mark.asyncio
async def test_recent_events_are_bounded_by_count(tmp_path, monkeypatch):
    monkeypatch.setattr(diagnostics_capture, "DIAGNOSTICS_RECENT_EVENTS", 3)
    monkeypatch.setattr(diagnostics_capture, "DIAGNOSTICS_RECENT_BYTES", 10**9)
    hass = _FakeHass(tmp_path)
    capture = DiagnosticsCapture(hass, _FakeEntry(), enabled=True)
    await capture.async_start()

    for index in range(6):
        capture.record(_event(note=f"event-{index}"))

    status = await capture.async_status()
    await capture.async_stop()

    assert [event["note"] for event in status["recent_events"]] == [
        "event-3",
        "event-4",
        "event-5",
    ]
    assert status["recent_bytes"] > 0


@pytest.mark.asyncio
async def test_new_segment_and_delete_all(tmp_path):
    hass = _FakeHass(tmp_path)
    capture = DiagnosticsCapture(hass, _FakeEntry(), enabled=True)
    await capture.async_start()
    capture.record(_event(note="first"))
    await capture.async_flush()
    first_files = (await capture.async_status())["files"]
    assert first_files

    await capture.async_new_segment()
    capture.record(_event(note="second"))
    await capture.async_flush()
    assert len((await capture.async_status())["files"]) == 2

    await capture.async_delete_all()
    files = (await capture.async_status())["files"]
    await capture.async_stop()

    assert len(files) == 1
    assert all(path["name"] != first_files[0]["name"] for path in files)


@pytest.mark.asyncio
async def test_capture_ignores_events_after_stop(tmp_path):
    hass = _FakeHass(tmp_path)
    capture = DiagnosticsCapture(hass, _FakeEntry(), enabled=True)
    await capture.async_start()
    capture.record(_event(note="before"))
    await capture.async_flush()
    await capture.async_stop()
    capture.record(_event(note="after"))
    await asyncio.sleep(0)

    content = "\n".join(
        path.read_text(encoding="utf-8")
        for path in (tmp_path / "deepal_diagnostics" / "entry-1").glob("*.jsonl")
    )
    assert "before" in content
    assert "after" not in content


def _probe_report(directory: Path, name: str = "deepal_tlv_probe_1.jsonl") -> Path:
    """Write a minimal probe report in the shared diagnostics directory."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(
        '{"type": "probe_header"}\n'
        '{"type": "probe_summary", "result": "broker_disconnected"}\n'
        '{"type": "probe_report", "result": "broker_disconnected"}\n',
        encoding="utf-8",
    )
    return path


def _capture_segment(directory: Path, stamp: str) -> Path:
    """Write a minimal capture segment in the diagnostics directory."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"deepal_{stamp}.jsonl"
    path.write_text(
        '{"type": "header", "integration_version": "test"}\n'
        '{"ts": "2026-01-01T00:00:00+00:00", "note": "old"}\n',
        encoding="utf-8",
    )
    return path


@pytest.mark.asyncio
async def test_capture_does_not_adopt_a_probe_report(tmp_path):
    """A probe report must never become the active capture segment."""
    directory = tmp_path / "deepal_diagnostics" / "entry-1"
    probe = _probe_report(directory)
    before = probe.read_text(encoding="utf-8")

    hass = _FakeHass(tmp_path)
    capture = DiagnosticsCapture(hass, _FakeEntry(), enabled=True)
    await capture.async_start()
    capture.record(_event(note="capture-event"))
    await capture.async_flush()
    status = await capture.async_status()
    await capture.async_stop()

    assert status["active_file"] is not None
    assert status["active_file"] != probe.name
    assert [item["name"] for item in status["files"]] == [status["active_file"]]
    assert probe.read_text(encoding="utf-8") == before
    assert "capture-event" not in probe.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_retention_prunes_only_capture_segments(tmp_path, monkeypatch):
    monkeypatch.setattr(diagnostics_capture, "DIAGNOSTICS_MAX_FILES", 2)
    directory = tmp_path / "deepal_diagnostics" / "entry-1"
    probe = _probe_report(directory)
    for stamp in ("20260101-000000-000000", "20260102-000000-000000", "20260103-000000-000000"):
        _capture_segment(directory, stamp)

    hass = _FakeHass(tmp_path)
    capture = DiagnosticsCapture(hass, _FakeEntry(), enabled=False)
    await capture.async_new_segment()
    status = await capture.async_status()

    assert probe.exists()
    assert len(status["files"]) == 2
    assert all(not item["name"].startswith("deepal_tlv_probe_") for item in status["files"])


@pytest.mark.asyncio
async def test_delete_all_keeps_probe_reports(tmp_path):
    """The options delete action removes capture segments, not probe reports."""
    directory = tmp_path / "deepal_diagnostics" / "entry-1"
    probe = _probe_report(directory)
    before = probe.read_text(encoding="utf-8")

    hass = _FakeHass(tmp_path)
    capture = DiagnosticsCapture(hass, _FakeEntry(), enabled=True)
    await capture.async_start()
    capture.record(_event(note="before-delete"))
    await capture.async_flush()

    await capture.async_delete_all()
    status = await capture.async_status()
    await capture.async_stop()

    assert probe.exists()
    assert probe.read_text(encoding="utf-8") == before
    assert [item["name"] for item in status["files"]] == [status["active_file"]]
    content = (
        Path(status["directory"]) / status["active_file"]
    ).read_text(encoding="utf-8")
    assert "before-delete" not in content


@pytest.mark.asyncio
async def test_remove_deletes_every_diagnostics_file(tmp_path):
    """Entry removal drops the whole directory, stray files included."""
    directory = tmp_path / "deepal_diagnostics" / "entry-1"
    probe = _probe_report(directory)
    stray = directory / "owner-note.txt"
    stray.write_text("kept outside the capture namespace\n", encoding="utf-8")

    hass = _FakeHass(tmp_path)
    capture = DiagnosticsCapture(hass, _FakeEntry(), enabled=True)
    await capture.async_start()
    capture.record(_event(note="remove-me"))
    await capture.async_flush()
    assert capture._active_path is not None

    await capture.async_remove()

    assert not probe.exists()
    assert not stray.exists()
    assert not directory.exists()
    assert capture._active_path is None


@pytest.mark.asyncio
async def test_download_view_includes_capture_segments_and_probe_reports(tmp_path):
    import io
    import zipfile

    directory = tmp_path / "deepal_diagnostics" / "entry-1"
    probe = _probe_report(directory)
    segment = _capture_segment(directory, "20261211-120000-000000")

    hass = _FakeHass(tmp_path)
    response = await DiagnosticsDownloadView(hass).get(_admin_request(), hass.entry.entry_id)

    assert response.headers["Content-Type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(response.body)) as archive:
        names = archive.namelist()
        manifest = json.loads(archive.read("manifest.json"))
    assert probe.name in names
    assert segment.name in names
    assert manifest["probe_reports"] == [probe.name]
    assert manifest["capture_segments"] == [segment.name]


@pytest.mark.asyncio
async def test_capture_write_failure_does_not_raise(tmp_path):
    hass = _FakeHass(tmp_path)
    capture = DiagnosticsCapture(hass, _FakeEntry(), enabled=True)
    await capture.async_start()
    capture._write_event = lambda event: (_ for _ in ()).throw(RuntimeError("disk full"))
    capture.record(_event(note="boom"))
    await capture.async_flush()
    status = await capture.async_status()
    await capture.async_stop()

    assert status["last_error"] == "disk full"


@pytest.mark.asyncio
async def test_new_segment_without_a_writer_creates_a_file(tmp_path):
    hass = _FakeHass(tmp_path)
    capture = DiagnosticsCapture(hass, _FakeEntry(), enabled=False)
    await capture.async_new_segment()
    status = await capture.async_status()

    assert len(status["files"]) == 1
    header = json.loads(
        (Path(status["directory"]) / status["files"][0]["name"]).read_text(
            encoding="utf-8"
        )
    )
    assert header["type"] == "header"


@pytest.mark.parametrize(
    ("name", "expected", "confirm"),
    [
        ("strings.json", "capture files", "capture file"),
        ("translations/en.json", "capture files", "capture file"),
        ("translations/es.json", "archivos de captura", "archivos de captura"),
        ("translations/de.json", "Aufzeichnungsdateien", "Aufzeichnungsdateien"),
        ("translations/fr.json", "fichiers de capture", "fichiers de capture"),
        ("translations/it.json", "file di cattura", "file di cattura"),
        ("translations/pt.json", "ficheiros de captura", "ficheiros de captura"),
    ],
)
def test_delete_action_label_names_capture_files(
    name: str, expected: str, confirm: str
) -> None:
    """The delete action keeps probe reports, so its label says capture files."""
    path = (
        Path(__file__).resolve().parents[2]
        / "custom_components"
        / "deepal"
        / name
    )
    data = json.loads(path.read_text(encoding="utf-8"))
    label = data["selector"]["diagnostics_action"]["options"]["delete"]
    description = data["options"]["step"]["init"]["sections"]["diagnostics"][
        "data_description"
    ]["diagnostics_confirm_delete"]

    assert expected in label
    assert confirm in description


def test_redact_event_masks_nested_values_and_urls():
    event = _event(
        url="https://example.test/path?carId=car-1&ok=1",
        topic="$vdp/did-1/properties/get/res",
        request_id="did-1_1720000000000000",
        service_req_id="did-1_1720000000000001",
        nested={"lat": 38.9, "soc": 71},
    )

    result = redact_event(event)

    assert result["url"] == "https://example.test/path?carId=%5Bredacted%5D&ok=1"
    assert result["topic"] == "$vdp/[redacted]/properties/get/res"
    assert result["request_id"] == "[redacted]_1720000000000000"
    assert result["service_req_id"] == "[redacted]_1720000000000001"
    assert result["nested"] == {"lat": "[redacted]", "soc": 71}


def test_redact_event_masks_encrypted_mqtt_service_blobs():
    event = {
        "kind": "mqtt",
        "event": "receive",
        "payload": {
            "mt": "properties",
            "sers": "ciphertext-request",
            "rs": "ciphertext-response",
        },
        "services": [
            {"service_code": "car_condition", "params": {"fetchPropertyType": 0}}
        ],
        "params": {"soc": 71},
    }

    result = redact_event(event)

    assert result["payload"]["sers"] == "[redacted]"
    assert result["payload"]["rs"] == "[redacted]"
    assert result["payload"]["mt"] == "properties"
    assert result["params"] == {"soc": 71}
    assert result["services"][0]["params"]["fetchPropertyType"] == 0


@pytest.mark.asyncio
async def test_capture_summary_reads_the_registered_manager(tmp_path):
    hass = _FakeHass(tmp_path)
    entry = _FakeEntry()
    entry.options["enable_diagnostics_capture"] = True
    capture = DiagnosticsCapture(hass, entry, enabled=True)
    hass.data.setdefault(DOMAIN, {})["diagnostics_captures"] = {
        entry.entry_id: capture
    }
    await capture.async_start()
    capture.record(_event(note="summary"))
    await capture.async_flush()

    summary = await async_capture_summary(hass, entry)

    await capture.async_stop()
    assert summary["enabled"] is True
    assert summary["files"]
    assert summary["recent_events"]


@pytest.mark.asyncio
async def test_download_view_serves_a_single_jsonl_file(tmp_path):
    hass = _FakeHass(tmp_path)
    capture = DiagnosticsCapture(hass, hass.entry, enabled=True)
    await capture.async_start()
    capture.record(_event(note="download"))
    await capture.async_flush()

    response = await DiagnosticsDownloadView(hass).get(_admin_request(), hass.entry.entry_id)
    await capture.async_stop()

    assert response.headers["Content-Disposition"].startswith(
        'attachment; filename="deepal_'
    )
    assert response.headers["Content-Type"] == "application/x-ndjson; charset=utf-8"


@pytest.mark.asyncio
async def test_download_view_zips_multiple_files(tmp_path):
    import io
    import zipfile

    hass = _FakeHass(tmp_path)
    capture = DiagnosticsCapture(hass, hass.entry, enabled=True)
    await capture.async_start()
    capture.record(_event(note="first"))
    await capture.async_flush()
    await capture.async_new_segment()
    capture.record(_event(note="second"))
    await capture.async_flush()

    response = await DiagnosticsDownloadView(hass).get(_admin_request(), hass.entry.entry_id)
    await capture.async_stop()

    assert response.headers["Content-Type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(response.body)) as archive:
        names = archive.namelist()
        assert "manifest.json" in names
        assert any(name.endswith(".jsonl") for name in names)


@pytest.mark.asyncio
async def test_download_bundle_does_not_name_the_entry(tmp_path):
    import io
    import zipfile

    hass = _FakeHass(tmp_path)
    # The international entry title defaults to the car nickname.
    hass.entry.title = "Example nickname"
    capture = DiagnosticsCapture(hass, hass.entry, enabled=True)
    await capture.async_start()
    capture.record(_event(note="first"))
    await capture.async_flush()
    await capture.async_new_segment()
    capture.record(_event(note="second"))
    await capture.async_flush()

    response = await DiagnosticsDownloadView(hass).get(_admin_request(), hass.entry.entry_id)
    await capture.async_stop()

    with zipfile.ZipFile(io.BytesIO(response.body)) as archive:
        contents = [archive.read(name).decode() for name in archive.namelist()]
    assert len(contents) == 3
    assert not any("nickname" in text for text in contents)
    assert "nickname" not in response.headers["Content-Disposition"]


@pytest.mark.asyncio
async def test_download_view_rejects_an_unknown_entry(tmp_path):
    hass = _FakeHass(tmp_path)
    with pytest.raises(web.HTTPNotFound):
        await DiagnosticsDownloadView(hass).get(_admin_request(), "unknown-entry")


@pytest.mark.asyncio
async def test_options_flow_new_file_action_saves_and_returns_the_form(tmp_path):
    hass = _FakeHass(tmp_path)
    capture = DiagnosticsCapture(
        hass, hass.entry, enabled=False, base_dir=tmp_path
    )
    hass.entry.runtime_data = SimpleNamespace(
        capture=capture,
        coordinator=SimpleNamespace(vehicles=[]),
    )
    flow = object.__new__(config_flow.DeepalOptionsFlow)
    flow.handler = hass.entry.entry_id
    flow.hass = hass

    result = await flow.async_step_init(
        {
            "scan_interval": 60,
            config_flow.DIAGNOSTICS_SECTION: {
                "enable_diagnostics_capture": True,
                "diagnostics_action": "new",
                "diagnostics_confirm_delete": False,
            },
        }
    )

    assert result["type"] is FlowResultType.FORM
    assert hass.entry.options["enable_diagnostics_capture"] is True
    assert hass.reloaded == [hass.entry.entry_id]
    assert "enabled" in result["description_placeholders"]["diagnostics_status"]
    assert "download" in result["description_placeholders"]["diagnostics_status"]
    assert (await capture.async_status())["files"]


@pytest.mark.asyncio
async def test_options_flow_status_renders_a_browser_download_anchor(
    tmp_path, monkeypatch
):
    hass = _FakeHass(tmp_path)
    hass.entry.options["enable_diagnostics_capture"] = True
    capture = DiagnosticsCapture(
        hass, hass.entry, enabled=True, base_dir=tmp_path
    )
    hass.entry.runtime_data = SimpleNamespace(
        capture=capture,
        coordinator=SimpleNamespace(vehicles=[]),
    )
    monkeypatch.setattr(
        config_flow,
        "async_download_url",
        lambda hass, entry_id: f"/api/deepal/diagnostics/{entry_id}?authSig=test",
    )
    flow = object.__new__(config_flow.DeepalOptionsFlow)
    flow.handler = hass.entry.entry_id
    flow.hass = hass

    await capture.async_start()
    try:
        capture.record(_event(note="download"))
        await capture.async_flush()
        status = await flow._diagnostics_status(dict(hass.entry.options))
    finally:
        await capture.async_stop()

    assert (
        '<a href="/api/deepal/diagnostics/entry-1?authSig=test"'
        ' target="_blank">download</a>'
    ) in status
    assert "](/api/deepal/diagnostics/" not in status


@pytest.mark.asyncio
async def test_options_flow_delete_requires_confirmation(tmp_path):
    hass = _FakeHass(tmp_path)
    capture = DiagnosticsCapture(
        hass, hass.entry, enabled=False, base_dir=tmp_path
    )
    hass.entry.runtime_data = SimpleNamespace(
        capture=capture,
        coordinator=SimpleNamespace(vehicles=[]),
    )
    flow = object.__new__(config_flow.DeepalOptionsFlow)
    flow.handler = hass.entry.entry_id
    flow.hass = hass

    result = await flow.async_step_init(
        {
            config_flow.DIAGNOSTICS_SECTION: {
                "enable_diagnostics_capture": True,
                "diagnostics_action": "delete",
                "diagnostics_confirm_delete": False,
            },
        }
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "confirm_delete"}
    assert hass.reloaded == []


def test_download_url_uses_the_signed_path(monkeypatch):
    from custom_components.deepal import diagnostics_capture

    monkeypatch.setattr(
        diagnostics_capture,
        "async_sign_path",
        lambda hass, path, ttl: f"{path}?authSig=test",
    )
    hass = SimpleNamespace(data={})

    url = diagnostics_capture.async_download_url(hass, "entry-1")

    assert url == "/api/deepal/diagnostics/entry-1?authSig=test"


def test_download_url_falls_back_when_signing_is_unavailable(monkeypatch):
    from custom_components.deepal import diagnostics_capture

    def broken_sign(hass, path, ttl):
        raise KeyError("no auth store")

    monkeypatch.setattr(diagnostics_capture, "async_sign_path", broken_sign)
    hass = SimpleNamespace(data={})

    url = diagnostics_capture.async_download_url(hass, "entry-1")

    assert url == "/api/deepal/diagnostics/entry-1"


@pytest.mark.asyncio
async def test_capture_records_the_live_lifecycle_and_redacts_topics(tmp_path):
    hass = _FakeHass(tmp_path)
    entry = _FakeEntry()
    entry.options["enable_diagnostics_capture"] = True
    capture = DiagnosticsCapture(hass, entry, enabled=True)
    await capture.async_start()

    events = [
        {
            "kind": "mqtt",
            "event": "session_open",
            "host": "broker.example",
            "topics": {
                "login": "$vdp/device-did/loginout/req",
                "subscriptions": ["$vdp/device-did/properties/report"],
            },
        },
        {"kind": "mqtt", "event": "session_state", "state": "connecting"},
        {"kind": "mqtt", "event": "session_state", "state": "connected"},
        {
            "kind": "mqtt",
            "event": "receive",
            "topic": "$vdp/device-did/properties/report",
            "payload": {"did": "device-did", "rs": "ciphertext-blob"},
            "params": {"soc": 71},
        },
        {
            "kind": "mqtt",
            "event": "timeout",
            "stage": "live_keepalive",
            "reason": "PINGRESP not received",
        },
        {
            "kind": "mqtt",
            "event": "session_state",
            "state": "backoff",
            "retry_in": 1.0,
        },
        {
            "kind": "mqtt",
            "event": "session_state",
            "state": "connecting",
            "attempt": 2,
        },
        {"kind": "mqtt", "event": "session_state", "state": "connected"},
        {"kind": "mqtt", "event": "session_conflict", "short_lived": 3},
        {"kind": "mqtt", "event": "session_close", "logout_sent": True},
    ]
    for event in events:
        capture.record(event)
    await capture.async_flush()
    status = await capture.async_status()
    await capture.async_stop()

    path = Path(status["directory"]) / status["files"][0]["name"]
    content = path.read_text(encoding="utf-8")
    lines = [json.loads(line) for line in content.splitlines()]
    received = [line for line in lines if line.get("type") != "header"]

    assert [line["event"] for line in received] == [
        "session_open",
        "session_state",
        "session_state",
        "receive",
        "timeout",
        "session_state",
        "session_state",
        "session_state",
        "session_conflict",
        "session_close",
    ]
    assert received[4]["stage"] == "live_keepalive"
    assert received[6]["attempt"] == 2
    assert received[8]["short_lived"] == 3
    assert "device-did" not in content
    assert "ciphertext-blob" not in content
    assert "$vdp/[redacted]" in content
    assert received[3]["params"]["soc"] == 71


@pytest.mark.asyncio
async def test_capture_disabled_does_not_write_live_events(tmp_path):
    hass = _FakeHass(tmp_path)
    entry = _FakeEntry()
    entry.options["enable_diagnostics_capture"] = False
    capture = DiagnosticsCapture(hass, entry, enabled=False)
    await capture.async_start()
    capture.record({"kind": "mqtt", "event": "session_state", "state": "connected"})
    await capture.async_flush()
    await capture.async_stop()

    assert list((tmp_path / "deepal_diagnostics" / "entry-1").glob("*.jsonl")) == []


def test_redaction_masks_hardware_and_authorisation_ids():
    event = {
        "authInfo": {"authId": "1000000000000000001", "authStatus": 1},
        "commandId": "00000000000000000000000000000000_1797236670923_1",
        "payload": {"b": {"t": "0" * 32, "mc": "SC6471EAHBEV"}, "t": 5},
    }

    for redact in (redact_event, redact_for_log):
        result = redact(event)
        assert result["authInfo"] == {"authId": "[redacted]", "authStatus": 1}
        assert result["commandId"] == "[redacted]_1797236670923_1"
        assert result["payload"]["b"] == {"t": "[redacted]", "mc": "SC6471EAHBEV"}
        # ``t`` is only the telematics unit inside the MQTT basic block.
        assert result["payload"]["t"] == 5


def test_capture_masks_the_sda_plate_and_account_ids():
    event = _event(
        response={
            "code": 200,
            "data": [
                {
                    "carId": "car-1",
                    "car_num": "TEST-PLATE-1",
                    "car_pic": "https://img.example.invalid/car.png",
                    "carModelName": "Deepal S07",
                }
            ],
        },
        refresh={"caUserId": "ca-user-1", "cacUserId": "cac-user-1", "hwId": "hw-1"},
    )

    result = redact_event(event)
    serialized = json.dumps(result)

    for value in ("TEST-PLATE-1", "img.example.invalid", "ca-user-1", "cac-user-1", "hw-1"):
        assert value not in serialized, value
    assert result["response"]["data"][0]["carModelName"] == "Deepal S07"


def test_capture_and_report_mask_command_ids_in_text_and_snake_case():
    from custom_components.deepal.diagnostics import _redactor

    command_id = "0123456789abcdef0123456789abcdef_1797236670923_1"
    value = {"error": f"command {command_id} failed", "command_id": command_id}
    expected = {
        "error": "command [redacted]_1797236670923_1 failed",
        "command_id": "[redacted]_1797236670923_1",
    }

    assert redact_event(value) == expected
    assert _redactor({})(value) == expected


def test_diagnostics_report_masks_hardware_ids():
    from custom_components.deepal.diagnostics import _redactor

    result = _redactor({})(
        {
            "commandId": "00000000000000000000000000000000_1797236670923_1",
            "b": {"t": "0" * 32, "mc": "SC6471EAHBEV"},
        }
    )

    assert result == {
        "commandId": "[redacted]_1797236670923_1",
        "b": {"t": "[redacted]", "mc": "SC6471EAHBEV"},
    }


@pytest.mark.asyncio
async def test_remove_without_a_manager_deletes_the_capture_directory(tmp_path):
    """An entry that was not loaded in this run still loses its files."""
    directory = tmp_path / "deepal_diagnostics" / "entry-1"
    segment = _capture_segment(directory, "20261211-120000-000000")
    probe = _probe_report(directory)
    hass = _FakeHass(tmp_path)
    entry = SimpleNamespace(entry_id="entry-1", options={})

    await diagnostics_capture.async_remove_capture(hass, entry)

    assert not segment.exists()
    assert not probe.exists()
    assert not directory.exists()


def _admin_request(is_admin: bool = True) -> dict:
    return {"hass_user": SimpleNamespace(is_admin=is_admin)}


@pytest.mark.asyncio
async def test_download_view_rejects_a_non_administrator(tmp_path):
    from homeassistant.exceptions import Unauthorized

    directory = tmp_path / "deepal_diagnostics" / "entry-1"
    _capture_segment(directory, "20261211-120000-000000")
    hass = _FakeHass(tmp_path)

    with pytest.raises(Unauthorized):
        await DiagnosticsDownloadView(hass).get(
            _admin_request(False), hass.entry.entry_id
        )
    response = await DiagnosticsDownloadView(hass).get(
        _admin_request(), hass.entry.entry_id
    )
    assert response.headers["Content-Disposition"].startswith("attachment;")


def test_download_link_is_signed_for_the_requesting_administrator():
    """The options form signs inside the admin's request: the issuer is their token."""
    import base64

    from homeassistant.components.http import KEY_HASS_REFRESH_TOKEN_ID
    from homeassistant.helpers.http import current_request

    hass = SimpleNamespace(data={})
    token = current_request.set({KEY_HASS_REFRESH_TOKEN_ID: "admin-refresh-token"})
    try:
        url = diagnostics_capture.async_download_url(hass, "entry-1")
    finally:
        current_request.reset(token)

    signature = url.split("authSig=", 1)[1]
    payload = signature.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    assert claims["iss"] == "admin-refresh-token"
    assert claims["path"].endswith("/entry-1")


@pytest.mark.asyncio
async def test_bundle_and_status_file_work_run_in_a_worker_thread(tmp_path, monkeypatch):
    import threading

    directory = tmp_path / "deepal_diagnostics" / "entry-1"
    _capture_segment(directory, "20261211-120000-000000")
    _capture_segment(directory, "20261211-130000-000000")
    hass = _FakeHass(tmp_path)
    loop_thread = threading.current_thread()
    threads: dict[str, threading.Thread] = {}

    real_zipfile = diagnostics_capture.zipfile.ZipFile

    def recording_zipfile(*args, **kwargs):
        threads["zip"] = threading.current_thread()
        return real_zipfile(*args, **kwargs)

    real_stat = Path.stat

    def recording_stat(self, *args, **kwargs):
        if self.suffix == ".jsonl":
            threads["stat"] = threading.current_thread()
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(diagnostics_capture.zipfile, "ZipFile", recording_zipfile)
    monkeypatch.setattr(Path, "stat", recording_stat)

    await DiagnosticsDownloadView(hass).get(_admin_request(), hass.entry.entry_id)
    status = await DiagnosticsCapture(hass, hass.entry).async_status()

    assert len(status["files"]) == 2
    assert threads["zip"] is not loop_thread
    assert threads["stat"] is not loop_thread
