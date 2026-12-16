"""Tests for the read-only TLV MQTT probe."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from deepal.mqtt import aes_cbc_encrypt, parse_publish_raw
from deepal.tlv_probe import (
    _encoding_summary,
    _result_for,
    _uses_plain_services,
    probe_mqtt_vehicle,
)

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


class _ClosingBroker(_FakeMqttBroker):
    """Fake broker that closes the session right after the login response."""

    def __init__(self, *, reset: bool = False, **kwargs: Any) -> None:
        super().__init__({}, **kwargs)
        self._reset = reset
        self._closed = False

    def _on_publish(self, first: int, body: bytes) -> None:
        super()._on_publish(first, body)
        if self.login_payload is not None and not self._closed:
            self._closed = True
            # The login response is already buffered; close the transport on
            # the next loop turn so the probe reads it before the reset.
            asyncio.get_running_loop().call_later(0.05, self._close_transport)

    def _close_transport(self) -> None:
        if self._reset:
            self.reader.set_exception(ConnectionResetError("Connection reset"))
        else:
            self.reader.feed_eof()


def _json_report(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload).encode()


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
    assert "first_bytes" not in report["messages"][0]
    text = json.dumps(report, ensure_ascii=False)
    assert "LS5AXXXXX123456" not in text
    assert "test-mqtt-token" not in text


@pytest.mark.asyncio
async def test_probe_records_the_plain_envelope_and_service_keys(monkeypatch) -> None:
    """The AU/ASEAN S07 sends ``e: 0`` and a plain ``sers`` list."""

    broker = _ReportBroker(
        _json_report(
            {
                "r": "device-did_1700000000",
                "e": 0,
                "z": "unzip",
                "mt": "properties",
                "tt": 2,
                "st": 1,
                "tf": 0,
                "v": 1,
                "b": {"mc": "C673", "cc": "CC-IDENTIFIER-ABCDEF"},
                "sers": [
                    {
                        "service_code": "car_condition",
                        "params": {
                            "soc": 71,
                            "insideTemp": 180,
                            "vin": "LS5AXXXXX123456",
                            "tokenValue": "secret-value-xyz",
                        },
                    }
                ],
            }
        )
    )
    _install_fake_broker(monkeypatch, broker)
    client = _client(_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    report = await probe_mqtt_vehicle(client, "car-1", seconds=0.3)
    await client.close()

    message = report["messages"][0]
    assert report["telemetry_count"] == 1
    assert message["services"] == ["car_condition"]
    assert message["encoding"] == {
        "e": 0,
        "z": "unzip",
        "mt": "properties",
        "tt": 2,
        "st": 1,
        "tf": 0,
        "v": 1,
        "sers_type": "list",
    }
    assert message["decoded"] is True
    assert message["param_count"] == 4
    assert message["param_keys"] == ["insideTemp", "soc"]
    assert "first_bytes" not in message
    text = json.dumps(report, ensure_ascii=False)
    assert "LS5AXXXXX123456" not in text
    assert "secret-value-xyz" not in text
    assert "CC-IDENTIFIER-ABCDEF" not in text
    assert message["model_code"] == "C673"


@pytest.mark.asyncio
async def test_probe_decrypts_an_encrypted_sers_string(monkeypatch) -> None:
    """The S05 encrypted ``sers`` string keeps using the AES path."""
    request_id = "device-did_1700000000"
    encrypted = aes_cbc_encrypt(
        [
            {
                "service_code": "car_condition",
                "params": {"soc": 64, "insideTemp": 175},
            },
            {"service_code": "unmapped_service", "params": {"other": 1}},
        ],
        "secret-key-12345",
        request_id,
    )
    broker = _ReportBroker(
        _json_report(
            {
                "r": request_id,
                "e": 1,
                "z": "gzip",
                "mt": "properties",
                "sers": encrypted,
            }
        )
    )
    _install_fake_broker(monkeypatch, broker)
    client = _client(_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    report = await probe_mqtt_vehicle(client, "car-1", seconds=0.3)
    await client.close()

    message = report["messages"][0]
    assert message["encoding"]["e"] == 1
    assert message["encoding"]["sers_type"] == "string"
    assert message["decoded"] is True
    assert message["param_count"] == 2
    assert message["param_keys"] == ["insideTemp", "soc"]
    assert "first_bytes" not in message


@pytest.mark.asyncio
async def test_probe_keeps_e_false_on_the_encrypted_path(monkeypatch) -> None:
    """JSON ``false`` is not a plain ``e: 0`` envelope; the string uses AES."""
    request_id = "device-did_1700000000"
    encrypted = aes_cbc_encrypt(
        [{"service_code": "car_condition", "params": {"soc": 55}}],
        "secret-key-12345",
        request_id,
    )
    broker = _ReportBroker(
        _json_report(
            {
                "r": request_id,
                "e": False,
                "z": "gzip",
                "sers": encrypted,
            }
        )
    )
    _install_fake_broker(monkeypatch, broker)
    client = _client(_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    report = await probe_mqtt_vehicle(client, "car-1", seconds=0.3)
    await client.close()

    message = report["messages"][0]
    assert message["encoding"]["e"] is False
    assert message["encoding"]["sers_type"] == "string"
    assert message["decoded"] is True
    assert message["param_keys"] == ["soc"]


@pytest.mark.asyncio
async def test_probe_ignores_unknown_services_in_a_plain_list(monkeypatch) -> None:
    broker = _ReportBroker(
        _json_report(
            {
                "r": "device-did_1700000000",
                "e": 0,
                "sers": [
                    {
                        "service_code": "unknown_service",
                        "params": {"soc": 71},
                    }
                ],
            }
        )
    )
    _install_fake_broker(monkeypatch, broker)
    client = _client(_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    report = await probe_mqtt_vehicle(client, "car-1", seconds=0.3)
    await client.close()

    message = report["messages"][0]
    assert message["decoded"] is False
    assert message["param_count"] == 0
    assert message["param_keys"] == []
    assert "soc" not in json.dumps(report, ensure_ascii=False)


@pytest.mark.asyncio
async def test_probe_ignores_services_without_a_service_code(monkeypatch) -> None:
    """``S05_SERVICE_CODES`` carries ``None``; an absent code is not a service."""
    broker = _ReportBroker(
        _json_report(
            {
                "r": "device-did_1700000000",
                "e": 0,
                "sers": [
                    {"params": {"soc": 71}},
                    {"service_code": "", "params": {"odometer": 12000}},
                    {"service_code": "car_condition", "params": {"speed": 42}},
                ],
            }
        )
    )
    _install_fake_broker(monkeypatch, broker)
    client = _client(_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    report = await probe_mqtt_vehicle(client, "car-1", seconds=0.3)
    await client.close()

    message = report["messages"][0]
    assert message["decoded"] is True
    assert message["param_count"] == 1
    assert message["param_keys"] == ["speed"]
    assert "odometer" not in json.dumps(report, ensure_ascii=False)
    assert "soc" not in json.dumps(report, ensure_ascii=False)


def test_encoding_summary_caps_long_scalars() -> None:
    summary = _encoding_summary({"e": 0, "z": "x" * 500, "sers": []})

    assert summary["e"] == 0
    assert summary["z"] == f"{'x' * 80}...[truncated 420 chars]"
    assert summary["sers_type"] == "list"


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"e": 0, "sers": "ciphertext"}, True),
        ({"e": 1, "sers": "ciphertext"}, False),
        ({"e": False, "sers": "ciphertext"}, False),
        ({"e": True, "sers": "ciphertext"}, False),
        ({"e": 0, "sers": []}, True),
        ({"sers": []}, True),
        ({"sers": {"service_code": "car_condition"}}, False),
    ],
)
def test_plain_service_gate_requires_a_list_or_an_integer_zero(
    payload: dict[str, Any], expected: bool
) -> None:
    assert _uses_plain_services(payload, payload.get("sers")) is expected


@pytest.mark.parametrize(
    ("login", "expected"),
    [(True, "broker_disconnected"), (False, "broker_no_data")],
)
def test_result_for_requires_a_login_for_a_broker_close(
    login: bool, expected: str
) -> None:
    report = {
        "connected": True,
        "broker_closed": True,
        "telemetry_count": 0,
        "connection": {"login": login},
    }

    assert _result_for(report) == expected


@pytest.mark.asyncio
async def test_probe_reports_a_message_only_ca_token_rejection() -> None:
    """The session-token classifier can rebuild the error without its code."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/getConnConf"):
            return httpx.Response(
                200,
                json={
                    "success": False,
                    "msg": "APIGW_-1_7_01_004 invalided token",
                },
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
    assert "APIGW_-1_7_01_004" in report["errors"][0]["error"]


@pytest.mark.asyncio
async def test_probe_reports_a_non_token_gateway_failure_as_config() -> None:
    """Any other getConnConf failure stays no_mqtt_config."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/getConnConf"):
            return httpx.Response(
                200,
                json={
                    "success": False,
                    "code": "SYS_1_1_01_001",
                    "msg": "gateway unavailable",
                },
            )
        return httpx.Response(
            200, json={"success": True, "code": "000000", "data": {}}
        )

    client = _client(handler)
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    report = await probe_mqtt_vehicle(client, "car-1", seconds=0.1)
    await client.close()

    assert report["result"] == "no_mqtt_config"
    assert report["config_error"] is True
    assert "token_rejected" not in report


@pytest.mark.parametrize("reset", [False, True])
@pytest.mark.asyncio
async def test_probe_reports_a_post_login_broker_close(
    monkeypatch, reset: bool
) -> None:
    """A broker close after the login is a session result, not a generic error."""
    broker = _ClosingBroker(reset=reset)
    _install_fake_broker(monkeypatch, broker)
    client = _client(_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    report = await probe_mqtt_vehicle(client, "car-1", seconds=1.0)
    await client.close()

    assert report["result"] == "broker_disconnected"
    assert report["connection"]["connected"] is True
    assert report["connection"]["login"] is True
    assert report["telemetry_count"] == 0
    assert report["broker_closed"] is True
    assert report["errors"][0]["stage"] == "listen"


@pytest.mark.asyncio
async def test_probe_does_not_report_a_close_without_a_login(monkeypatch) -> None:
    """A post-connect close with no login is not a ``broker_disconnected``."""
    broker = _ClosingBroker()
    _install_fake_broker(monkeypatch, broker)
    client = _client(_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"
    original = client._open_s05_mqtt

    async def open_without_login(*args: Any, **kwargs: Any) -> Any:
        reader, writer, resolved, basic_info, _secret, plan, settings = (
            await original(*args, **kwargs)
        )
        return reader, writer, resolved, basic_info, None, plan, settings

    monkeypatch.setattr(client, "_open_s05_mqtt", open_without_login)

    report = await probe_mqtt_vehicle(client, "car-1", seconds=1.0)
    await client.close()

    assert report["connection"]["connected"] is True
    assert report["connection"]["login"] is False
    assert report["broker_closed"] is True
    assert report["result"] == "broker_no_data"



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
    assert client._live_mqtt_lock.locked() is False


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


@pytest.mark.asyncio
async def test_probe_excludes_a_live_session_in_backoff(monkeypatch) -> None:
    """A live session in backoff must not reconnect while the probe listens."""
    from test_intl_client import _live_s07_vehicle

    state = {"opened": 0, "open_now": 0, "peak": 0}

    class _CountingBroker(_FakeMqttBroker):
        _closed = False

        def close(self) -> None:
            if not self._closed:
                self._closed = True
                state["open_now"] -= 1
            super().close()

    async def fake_open_connection(host, port, *, ssl=None, server_hostname=None):
        state["opened"] += 1
        if state["opened"] == 1:
            raise ConnectionRefusedError("first live connect fails")
        broker = _CountingBroker({})
        state["open_now"] += 1
        state["peak"] = max(state["peak"], state["open_now"])
        return broker.reader, broker

    monkeypatch.setattr(asyncio, "open_connection", fake_open_connection)
    client = _client(_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"
    session = client.create_mqtt_session(
        [_live_s07_vehicle()], backoff_initial=0.3, backoff_max=0.3
    )
    await session.start()
    for _ in range(100):
        if session.state == "backoff":
            break
        await asyncio.sleep(0.01)
    assert session.state == "backoff"

    report = await probe_mqtt_vehicle(client, "car-1", seconds=1.0)

    assert report["connection"]["connected"] is True
    assert state["peak"] == 1
    for _ in range(200):
        if session.is_connected:
            break
        await asyncio.sleep(0.01)
    # The live session connects once the probe released the transport.
    assert session.is_connected
    await session.stop()
    await client.close()


@pytest.mark.asyncio
async def test_probe_refuses_a_live_session_that_connected_while_it_waited() -> None:
    client = _client(_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"
    live = SimpleNamespace(is_connected=False, is_connecting=False)
    client.mqtt_session = live
    await client._live_mqtt_lock.acquire()

    async def connect_then_release() -> None:
        await asyncio.sleep(0.05)
        live.is_connected = True
        client._live_mqtt_lock.release()

    releaser = asyncio.create_task(connect_then_release())
    report = await probe_mqtt_vehicle(client, "car-1", seconds=0.1)
    await releaser
    await client.close()

    assert report["errors"][0]["stage"] == "live_session"
    assert client._live_mqtt_lock.locked() is False
