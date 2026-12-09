"""Tests for the read-only TLV MQTT probe."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from deepal.mqtt import parse_publish_raw
from deepal.tlv_probe import probe_mqtt_vehicle

from test_intl_client import (
    _FakeMqttBroker,
    _client,
    _install_fake_broker,
    _mqtt_config,
)


def _handler(*, config: dict[str, Any] | None = None) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/getConnConf"):
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "000000",
                    "data": _mqtt_config() if config is None else config,
                },
            )
        if path.endswith("/getAuthTokenByUserId"):
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "000000",
                    "data": {"authToken": "test-mqtt-token"},
                },
            )
        return httpx.Response(
            200, json={"success": True, "code": "000000", "data": {}}
        )

    return handler


def _raw_publish(topic: str, payload: bytes) -> bytes:
    """Build a QoS 0 MQTT 5 PUBLISH with a binary payload."""
    topic_bytes = topic.encode()
    body = len(topic_bytes).to_bytes(2, "big") + topic_bytes + b"\x00" + payload
    remaining = len(body)
    encoded = bytearray()
    while True:
        byte = remaining % 128
        remaining //= 128
        if remaining:
            byte |= 0x80
        encoded.append(byte)
        if not remaining:
            break
    return bytes([0x30]) + bytes(encoded) + body


class _ReportBroker(_FakeMqttBroker):
    """Fake broker that pushes one telemetry report after the login."""

    def __init__(self, payload: bytes, **kwargs: Any) -> None:
        super().__init__({}, **kwargs)
        self._probe_payload = payload
        self._probe_fed = False

    def _on_publish(self, first: int, body: bytes) -> None:
        super()._on_publish(first, body)
        if self.login_payload is not None and not self._probe_fed:
            self._probe_fed = True
            self.reader.feed_data(
                _raw_publish("$vdp/device-did/properties/report", self._probe_payload)
            )


@pytest.mark.asyncio
async def test_parse_publish_raw_keeps_a_binary_payload() -> None:
    packet = _raw_publish("$vdp/device-did/properties/report", b"\x01\x02\x03")
    first, body = packet[0], packet[2:]  # QoS 0, one-byte remaining length
    raw = parse_publish_raw(first, body)

    assert raw.topic == "$vdp/device-did/properties/report"
    assert raw.payload == b"\x01\x02\x03"
    assert raw.qos == 0
    assert raw.retain is False
    assert raw.packet_id is None


@pytest.mark.asyncio
async def test_probe_reports_no_configuration() -> None:
    client = _client(_handler(config={}))
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    report = await probe_mqtt_vehicle(client, "car-1", seconds=0.1)
    await client.close()

    assert report["result"] == "no_mqtt_config"
    assert report["config"]["mqtt_connection_infos"] is False


@pytest.mark.parametrize(
    ("code", "msg"),
    [
        ("APIGW_-1_7_01_004", "invalided token"),
        ("APIGW_1_7_02_001", "X-Tsp-User-Token is empty"),
    ],
)
@pytest.mark.asyncio
async def test_probe_reports_a_rejected_ca_token(code: str, msg: str) -> None:
    """A token rejection is not evidence that the car has no broker."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/getConnConf"):
            return httpx.Response(
                200, json={"success": False, "code": code, "msg": msg}
            )
        return httpx.Response(
            200, json={"success": True, "code": "000000", "data": {}}
        )

    client = _client(handler)
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    report = await probe_mqtt_vehicle(client, "car-1", seconds=0.1)
    await client.close()

    assert report["result"] == "ca_token_rejected"
    assert "config_error" not in report
    assert report["errors"][0]["stage"] == "getConnConf"
    assert code in report["errors"][0]["error"]


@pytest.mark.asyncio
async def test_probe_reports_broker_without_telemetry(monkeypatch) -> None:
    broker = _FakeMqttBroker({})
    _install_fake_broker(monkeypatch, broker)
    client = _client(_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    report = await probe_mqtt_vehicle(client, "car-1", seconds=0.1)
    await client.close()

    assert report["result"] == "broker_no_data"
    assert report["telemetry_count"] == 0
    assert report["connection"]["connected"] is True
    assert report["connection"]["login"] is True


@pytest.mark.asyncio
async def test_probe_reports_telemetry_and_redacts_the_payload(monkeypatch) -> None:
    broker = _ReportBroker(
        json.dumps(
            {
                "r": "device-did_1700000000",
                "b": {"mc": "C673", "vin": "LS5AXXXXX123456"},
                "soc": 71,
                "lat": 40.4,
            }
        ).encode()
    )
    _install_fake_broker(monkeypatch, broker)
    client = _client(_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    report = await probe_mqtt_vehicle(client, "car-1", seconds=0.3)
    await client.close()

    assert report["result"] == "broker_data"
    assert report["telemetry_count"] == 1
    assert report["messages"][0]["topic_kind"] == "properties_report"
    assert report["messages"][0]["json"] is True
    text = json.dumps(report, ensure_ascii=False)
    assert "LS5AXXXXX123456" not in text
    assert "test-mqtt-token" not in text


@pytest.mark.asyncio
async def test_probe_reports_a_binary_payload_without_decoding(monkeypatch) -> None:
    broker = _ReportBroker(b"\x01\x00\x00\x00")
    _install_fake_broker(monkeypatch, broker)
    client = _client(_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    report = await probe_mqtt_vehicle(client, "car-1", seconds=0.3)
    await client.close()

    assert report["result"] == "broker_data"
    message = report["messages"][0]
    assert message["json"] is False
    assert message["first_bytes"] == "01000000"


@pytest.mark.asyncio
async def test_probe_reports_a_connect_rejection(monkeypatch) -> None:
    broker = _FakeMqttBroker({}, connack_reason_code=0x87)
    _install_fake_broker(monkeypatch, broker)
    client = _client(_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    report = await probe_mqtt_vehicle(client, "car-1", seconds=0.1)
    await client.close()

    assert report["result"] == "error"
    assert report["errors"][0]["stage"] == "connect"
    assert report["errors"][0]["reason_code"] == 0x87


@pytest.mark.asyncio
async def test_probe_refuses_while_a_live_session_is_connected() -> None:
    client = _client(_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"
    client.mqtt_session = SimpleNamespace(is_connected=True, is_connecting=False)

    report = await probe_mqtt_vehicle(client, "car-1", seconds=0.1)
    await client.close()

    assert report["result"] == "error"
    assert report["errors"][0]["stage"] == "live_session"
    assert client._mqtt_lock.locked() is False


@pytest.mark.asyncio
async def test_probe_does_not_publish_a_condition(monkeypatch) -> None:
    broker = _FakeMqttBroker({})
    _install_fake_broker(monkeypatch, broker)
    client = _client(_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    await probe_mqtt_vehicle(client, "car-1", seconds=0.1)
    await client.close()

    assert broker.condition_payload is None
    assert broker.wake_payload is None
    assert broker.logout_payload is not None
