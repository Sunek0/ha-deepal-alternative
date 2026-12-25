"""Unit tests for the international (email login) client."""

import asyncio
import base64
import hashlib
import json
import logging
import ssl
import time
from typing import Any, Optional

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from deepal import (
    CommandResultStatus,
    DeepalAPIError,
    DeepalAuthError,
    DeepalCommandAuthError,
    DeepalCommandNotReady,
    DeepalConnectionError,
    DeepalIntlClient,
    DeepalIntlMqttSession,
    DeepalMqttAuthRejected,
    DeepalRateLimitError,
    DeepalSessionInvalidated,
    MqttSessionState,
    MqttSessionStats,
    SeatCapabilities,
    Vehicle,
    VehicleCapabilities,
    WindowOpeningsCondition,
    FLASH_HONK_BEE,
    FLASH_HONK_FLASH,
    FLASH_HONK_FLASH_BEE,
    FLASH_HONK_OFF,
    relative_humidity_from_absolute,
)
from deepal.mqtt import (
    S07_LIVE_STALE_SECONDS,
    SDA_CONDITION_SECTIONS,
    MqttExchangeResult,
    SdaSessionResult,
    aes_cbc_decrypt,
    aes_cbc_encrypt,
    build_publish_packet,
    drop_stale_s05_light_bits,
    normalize_s05_params,
    normalize_s07_params,
    parse_publish,
    sda_condition_plan,
)
from deepal.intl import (
    INTL_REFRESH_THROTTLE_SECONDS,
    _S05Logout,
)
import deepal.intl as intl_module
from deepal.endpoints import (
    INTL_CA_GET_AUTH_TOKEN,
    INTL_CA_GET_CAR_CONF_FUNC,
    INTL_CA_GET_CONN_CONF,
    INTL_CHARGE_ADD_PLAN,
    INTL_CHARGE_DELETE_PLAN,
    INTL_CHARGE_VALIDITY,
    INTL_CHECK_CONTROL_CODE,
    INTL_CONDITION_INQUIRY,
    INTL_CONTROL_AIR_CONDITIONER,
    INTL_CONTROL_DEFROST,
    INTL_CONTROL_FOTA_PLAN,
    INTL_CONTROL_RESULT,
    INTL_CONTROL_SEATS_HEAT,
    INTL_CONTROL_SEATS_WIND,
    INTL_CONTROL_STEERING_WHEEL_HEAT,
    INTL_DEPARTURE_ADD_PLAN,
    INTL_DEPARTURE_DELETE,
    INTL_DEPARTURE_ENABLED,
    INTL_DEPARTURE_MODIFY_PLAN,
    INTL_DEPARTURE_VALIDITY,
    INTL_GET_MY_CARS,
    INTL_GET_SECURITY_CODE_STATUS,
    INTL_GET_VEHICLE_MODEL,
    INTL_GET_SERIAL_NO,
    INTL_CHARGE_MODIFY_PLAN,
    INTL_CHARGE_PERCENTAGE,
    INTL_CONTROL_DOORS,
    INTL_CONTROL_FLASHING_HONKING,
    INTL_CONTROL_TRUNK,
    INTL_CONTROL_WINDOWS,
    INTL_GET_VEHICLE_CONDITION,
    INTL_LOGIN_BY_EMAIL_PASSWORD,
    INTL_LOGIN_BY_MOBILE_PASSWORD,
    INTL_LOGOUT,
    INTL_REFRESH_TOKEN,
    INTL_SDA_GET_AUTH_TOKEN,
    INTL_SDA_GET_MQTT_SERVER_CONFIG,
    INTL_SEND_EMAIL_CODE,
    INTL_SEND_SMS_CODE,
)

EMAIL = "test.user@example.com"
CODE = "123456"

_REAL_MODEL_HOST_IS_PUBLIC = intl_module._async_host_is_public


@pytest.fixture(autouse=True)
def _allow_public_model_hosts(monkeypatch):
    """Keep the model-download tests independent from DNS."""

    async def _public(host, resolver=None):
        return True

    monkeypatch.setattr(intl_module, "_async_host_is_public", _public)


def _client(handler) -> DeepalIntlClient:
    transport = httpx.MockTransport(handler)
    return DeepalIntlClient(
        country="GB",
        language="en_GB",
        device_id="test-device-id",
        httpx_client=httpx.AsyncClient(transport=transport),
    )


def _split_mqtt_packet(data: bytes) -> tuple[int, bytes]:
    first = data[0]
    multiplier = 1
    remaining = 0
    pos = 1
    while True:
        byte = data[pos]
        pos += 1
        remaining += (byte & 0x7F) * multiplier
        if not byte & 0x80:
            break
        multiplier *= 128
    return first, data[pos : pos + remaining]


def _connect_keepalive(packet: bytes) -> int:
    _first, body = _split_mqtt_packet(packet)
    assert body[:6] == b"\x00\x04MQTT"
    return int.from_bytes(body[8:10], "big")


class _FakeMqttBroker:
    """In-process MQTT 5.0 broker for the one-shot S05 exchange."""

    def __init__(
        self,
        params: dict[str, Any],
        *,
        secret_key: str = "secret-key-12345",
        reply_condition_after_pings: int = 0,
        connack_reason_code: int = 0,
        service_code: str = "car_condition",
        condition_sequence: Optional[list[Optional[dict[str, Any]]]] = None,
        wake_reply: bool = True,
        reply_pingresp: bool = False,
        suback_packet: Optional[bytes] = None,
        connack_packet: Optional[bytes] = None,
        connack_reason_codes: Optional[list[int]] = None,
    ) -> None:
        self.reader = asyncio.StreamReader()
        self.writes: list[bytes] = []
        self.close_count = 0
        self.writes_before_close: Optional[int] = None
        self.connect_packet: Optional[bytes] = None
        self.subscribe_packet: Optional[bytes] = None
        self.login_topic: Optional[str] = None
        self.login_payload: Optional[dict[str, Any]] = None
        self.logout_payload: Optional[dict[str, Any]] = None
        self.condition_topic: Optional[str] = None
        self.condition_payload: Optional[dict[str, Any]] = None
        self.wake_topic: Optional[str] = None
        self.wake_payload: Optional[dict[str, Any]] = None
        self.wake_code = "200"
        self.wake_success = True
        self.wake_reply = wake_reply
        self.reply_pingresp = reply_pingresp
        self.suback_packet = suback_packet
        self.connack_packet = connack_packet
        self.connack_reason_codes = (
            list(connack_reason_codes)
            if connack_reason_codes is not None
            else None
        )
        self.condition_publishes: list[dict[str, Any]] = []
        self.condition_sequence = (
            list(condition_sequence) if condition_sequence is not None else None
        )
        self.pings = 0
        self.params = params
        self.secret_key = secret_key
        self.reply_condition_after_pings = reply_condition_after_pings
        self.connack_reason_code = connack_reason_code
        self.service_code = service_code
        self._condition_sent = False

    def write(self, data: bytes) -> None:
        self.writes.append(data)
        first, body = _split_mqtt_packet(data)
        if first == 0x10:
            self.connect_packet = data
            if self.connack_reason_codes:
                self.connack_reason_code = self.connack_reason_codes.pop(0)
            self.reader.feed_data(
                self.connack_packet
                if self.connack_packet is not None
                else bytes(
                    [0x20, 0x03, 0x00, self.connack_reason_code & 0xFF, 0x00]
                )
            )
        elif first == 0x82:
            self.subscribe_packet = data
            self.reader.feed_data(
                self.suback_packet
                if self.suback_packet is not None
                else b"\x90\x05\x00\x01\x00\x00\x00"
            )
        elif first & 0xF0 == 0x30:
            self._on_publish(first, body)
        elif first == 0xC0:
            self.pings += 1
            if self.reply_pingresp:
                self.reader.feed_data(b"\xd0\x00")
            if (
                not self._condition_sent
                and self.condition_payload is not None
                and self.pings >= self.reply_condition_after_pings
            ):
                self._feed_condition_response()

    def _on_publish(self, first: int, body: bytes) -> None:
        topic, payload, _packet_id = parse_publish(first, body)
        if "loginout" in topic:
            services = [
                item.get("service_code")
                for item in payload.get("sers") or []
                if isinstance(item, dict)
            ]
            if "logout" in services:
                self.logout_payload = payload
                return
            self.login_topic = topic
            self.login_payload = payload
            self.reader.feed_data(
                build_publish_packet(
                    "$vdp/login-did/server/loginout",
                    {
                        "r": payload["r"],
                        "rs": [{"params": {"secretKey": self.secret_key}}],
                    },
                )
            )
            return
        if "properties/set/req" in topic:
            self.wake_topic = topic
            self.wake_payload = payload
            if not self.wake_reply:
                return
            req_id = payload["r"]
            encrypted = aes_cbc_encrypt(
                [
                    {
                        "code": self.wake_code,
                        "success": self.wake_success,
                        "service_req_id": req_id,
                    }
                ],
                self.secret_key,
                req_id,
            )
            self.reader.feed_data(
                build_publish_packet(
                    "$vdp/device-did/properties/set/res",
                    {"r": req_id, "rs": encrypted},
                )
            )
            return
        self.condition_topic = topic
        self.condition_payload = payload
        self.condition_publishes.append(payload)
        if self.condition_sequence is not None:
            entry = self.condition_sequence.pop(0) if self.condition_sequence else None
            if entry is not None:
                self._feed_condition_response(entry)
            return
        if self.reply_condition_after_pings == 0:
            self._feed_condition_response()

    def _feed_condition_response(
        self, entry: Optional[dict[str, Any]] = None
    ) -> None:
        payload = self.condition_payload
        if payload is None:
            return
        self._condition_sent = True
        req_id = payload["r"]
        if entry is None:
            entry = {"service_code": self.service_code, "params": self.params}
        encrypted = aes_cbc_encrypt([entry], self.secret_key, req_id)
        self.reader.feed_data(
            build_publish_packet(
                "$vdp/device-did/properties/get/res",
                {"r": req_id, "rs": encrypted},
            )
        )

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        self.writes_before_close = len(self.writes)
        self.close_count += 1

    async def wait_closed(self) -> None:
        pass


class _PushReportBroker(_FakeMqttBroker):
    """Answer the condition request with an uncorrelated properties/report."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.push_timestamps: list[int] = []
        self.push_count = 0

    def _on_publish(self, first: int, body: bytes) -> None:
        topic, payload, _packet_id = parse_publish(first, body)
        if "properties/get/req" in topic:
            self.condition_topic = topic
            self.condition_payload = payload
            self.condition_publishes.append(payload)
            self.push_count += 1
            push_timestamp = (
                self.push_timestamps[self.push_count - 1]
                if self.push_count <= len(self.push_timestamps)
                else 7000
            )
            push_req_id = f"{payload['r']}-push"
            push_params = {**self.params, "lastUpdatedTime": push_timestamp}
            encrypted = aes_cbc_encrypt(
                [{"service_code": self.service_code, "params": push_params}],
                self.secret_key,
                push_req_id,
            )
            self.reader.feed_data(
                build_publish_packet(
                    "$vdp/device-did/properties/report",
                    {"r": push_req_id, "rs": encrypted},
                )
            )
            return
        super()._on_publish(first, body)


def _install_fake_broker(monkeypatch, broker: _FakeMqttBroker) -> dict[str, Any]:
    captured: dict[str, Any] = {}

    async def fake_open_connection(host, port, *, ssl=None, server_hostname=None):
        captured["host"] = host
        captured["port"] = port
        captured["ssl"] = ssl
        captured.setdefault("ssl_contexts", []).append(ssl)
        captured["server_hostname"] = server_hostname
        return broker.reader, broker

    monkeypatch.setattr(asyncio, "open_connection", fake_open_connection)
    return captured


S05_BROKER_PARAMS: dict[str, Any] = {
    "soc": 71,
    "remainedPowerMile": 320,
    "totalOdometer": 12000,
    "driverDoor": 0,
    "passengerDoor": 0,
    "leftRearDoor": 0,
    "rightRearDoor": 0,
    "trunk": 0,
    "driverDoorLock": 0,
    "passengerDoorLock": 0,
    "diverWindow": 0,
    "passengerWindow": 0,
    "lfTyrePressure": 240,
}

E07_SDA_CONDITION: dict[str, Any] = {
    "BcuSocDisp": "91.6",
    "VIUSocDisp": 92,
    "VcuResiMilg": 422,
    "CdcTotMilg": "18894.2",
    "EspVehSpd": 0,
    "BcuChrgSts": 1,
    "AcChrgCnctrSts": 1,
    "DcChrgCnctrSts": 0,
    "ObcChrgInpAcIL1": "28.3",
    "BcuChrgTiDisp": 66,
    "TboxSocChrgTarSet": 100,
    "DrvrDoorSts": 2,
    "PassDoorSts": 2,
    "LeReDoorSts": 2,
    "RiReDoorSts": 2,
    "ObjStTypePLGDoorSt": 2,
    "FrtGateSts": 2,
    "DrvrDoorLockLogicSts": 2,
    "PassDoorLockLogicSts": 2,
    "DrvrWinPos": 0,
    "PassWinPos": 0,
    "LeReWinPos": 0,
    "RiReWinPos": 0,
    "ITMSAcIntT": "18.0",
    "ITMSDrvrAutT": "24.0",
    "ITMSACOnOff": 0,
    "ITMSPm25InCarDens": 4,
    "DrHeatGear": "0",
    "DrVentGear": "0",
    "SteeringHeat": 0,
}


def _mqtt_config(**overrides: Any) -> dict[str, Any]:
    info: dict[str, Any] = {
        "clusterInfos": [{"brokerUrl": "ssl://broker.example", "brokerPort": 8883}],
        "topicInfos": [
            {
                "msgType": "loginout",
                "pubTopics": ["$vdp/login-did/client/loginout"],
                "subTopics": ["$vdp/login-did/server/loginout"],
            },
            {
                "msgType": "properties",
                "pubTopics": [
                    "$vdp/device-did/properties/get/req",
                    "$vdp/device-did/properties/set/req",
                ],
                "subTopics": ["$vdp/device-did/properties/get/res"],
            },
            {
                "msgType": "event",
                "subTopics": ["$vdp/device-did/device-did/server/event"],
            },
            {
                "msgType": "command",
                "subTopics": ["$vdp/device-did/device-did/client/action"],
            },
        ],
        "vin": "VIN-PLACEHOLDER-1",
        "carId": "car-1",
    }
    info.update(overrides)
    return {"mqttConnectionInfos": [info]}


def _mqtt_http_handler():
    """Mock HTTP handler serving the CA config and token for wake tests."""

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/getConnConf") or path.endswith("/appGetCarConfFunc"):
            return httpx.Response(
                200, json={"success": True, "code": "000000", "data": _mqtt_config()}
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
        return httpx.Response(200, json={"success": True, "code": "000000", "data": {}})

    return handler


@pytest.mark.asyncio
async def test_request_email_code_encrypts_email_and_sends_app_headers():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = request.url
        captured["method"] = request.method
        captured["headers"] = request.headers
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"success": True, "code": "0", "data": {}})

    client = _client(handler)
    await client.request_email_code(EMAIL)
    await client.close()

    assert captured["method"] == "POST"
    assert captured["url"].path == INTL_SEND_EMAIL_CODE
    assert captured["headers"]["appid"] == "ca"
    assert captured["headers"]["appversion"] == "V1.12.0"
    assert captured["headers"]["x-os-version"] == "9"
    assert captured["headers"]["selectcountry"] == "GB"
    assert captured["headers"]["deviceid"] == "test-device-id"
    assert captured["body"]["type"] == "0"
    assert EMAIL not in captured["body"]["email"]


@pytest.mark.asyncio
async def test_login_with_email_code_returns_tokens():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": {
                    "token": "test_token_123",
                    "refreshToken": "test_refresh_123",
                    "cacToken": "test_cac_123",
                    "userId": "test-user-1",
                },
            },
        )

    client = _client(handler)
    token = await client.login_with_email_code(EMAIL, CODE)
    await client.close()

    assert captured["body"]["authCode"] == CODE
    assert captured["body"]["salesCountry"] == "GB"
    assert captured["body"]["pubKey"]
    assert captured["body"]["pubKey"].endswith("\n")
    assert EMAIL not in captured["body"]["email"]
    assert token.access_token == "test_token_123"
    assert token.refresh_token == "test_refresh_123"
    assert token.user_id == "test-user-1"
    assert client.access_token == "test_token_123"
    assert client.cac_token == "test_cac_123"
    assert client.private_key_pem
    assert client.public_key


@pytest.mark.asyncio
async def test_login_uses_provided_pub_key_and_sales_country():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"success": True, "code": "0", "data": {"token": "test_token_123"}}
        )

    client = _client(handler)
    await client.login_with_email_code(EMAIL, CODE, sales_country="PT", pub_key="test_pub_key")
    await client.close()

    assert captured["body"]["pubKey"] == "test_pub_key"
    assert captured["body"]["salesCountry"] == "PT"
    assert client.private_key_pem is None


@pytest.mark.asyncio
async def test_invalid_code_raises_api_error_without_tokens():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"success": False, "code": "APP_1_1_07_002", "msg": "invalid code"},
        )

    client = _client(handler)
    with pytest.raises(DeepalAPIError) as err:
        await client.login_with_email_code(EMAIL, CODE)
    await client.close()

    assert err.value.code == "APP_1_1_07_002"
    assert client.access_token is None


@pytest.mark.asyncio
async def test_http_401_raises_auth_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"success": False, "code": "401"})

    client = _client(handler)
    with pytest.raises(DeepalAuthError):
        await client.request_email_code(EMAIL)
    await client.close()


@pytest.mark.asyncio
async def test_transport_error_raises_connection_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    client = _client(handler)
    with pytest.raises(DeepalConnectionError):
        await client.request_email_code(EMAIL)
    await client.close()


@pytest.mark.asyncio
async def test_request_sms_code_encrypts_mobile_and_sends_country_code():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = request.url
        captured["headers"] = request.headers
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"success": True, "code": "0", "data": {}})

    client = _client(handler)
    await client.request_sms_code("600000000", "34")
    await client.close()

    assert captured["url"].path == INTL_SEND_SMS_CODE
    assert captured["headers"]["selectcountry"] == "GB"
    assert captured["body"]["countryCode"] == "34"
    assert "600000000" not in captured["body"]["mobile"]
    assert "authorization" not in captured["headers"]


@pytest.mark.asyncio
async def test_login_with_sms_code_returns_tokens():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": {"token": "test_token_456", "refreshToken": "test_refresh_456"},
            },
        )

    client = _client(handler)
    token = await client.login_with_sms_code("600000000", CODE, "34")
    await client.close()

    assert captured["body"]["authCode"] == CODE
    assert captured["body"]["countryCode"] == "34"
    assert "600000000" not in captured["body"]["mobile"]
    assert captured["body"]["salesCountry"] == "GB"
    assert captured["body"]["pubKey"]
    assert token.access_token == "test_token_456"
    assert token.refresh_token == "test_refresh_456"


@pytest.mark.asyncio
async def test_sms_invalid_code_raises_api_error_without_tokens():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"success": False, "code": "APP_1_1_07_002", "msg": "invalid code"},
        )

    client = _client(handler)
    with pytest.raises(DeepalAPIError) as err:
        await client.login_with_sms_code("600000000", CODE, "34")
    await client.close()

    assert err.value.code == "APP_1_1_07_002"
    assert client.access_token is None


@pytest.mark.asyncio
async def test_sms_login_reuses_generated_keypair():
    captured = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(
            200, json={"success": True, "code": "0", "data": {"token": "test_token_789"}}
        )

    client = _client(handler)
    await client.login_with_sms_code("600000000", CODE, "34")
    private_key_pem = client.private_key_pem
    await client.login_with_sms_code("600000000", CODE, "34")
    await client.close()

    assert captured[1]["pubKey"] == captured[0]["pubKey"]
    assert client.private_key_pem == private_key_pem


def test_public_key_body_from_private_matches_generate_login_keypair():
    private_pem, pub_body = DeepalIntlClient.generate_login_keypair()

    derived = DeepalIntlClient.public_key_body_from_private(private_pem)

    assert derived == pub_body


def test_public_key_body_keeps_base64_lines_containing_end():
    pem = (
        "-----BEGIN PUBLIC KEY-----\n"
        "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8A\n"
        "AAAAxBEGINqAAAA\n"
        "BBBBxENDqBBBB==\n"
        "-----END PUBLIC KEY-----\n"
    )

    body = DeepalIntlClient._strip_pem_armor(pem)

    assert "AAAAxBEGINqAAAA" in body
    assert "BBBBxENDqBBBB==" in body
    assert "-----" not in body
    assert body.endswith("\n")
    assert not body.endswith("\n\n")


def test_set_login_keypair_derives_public_key_when_missing():
    private_pem, pub_body = DeepalIntlClient.generate_login_keypair()
    client = _client(lambda request: httpx.Response(200, json={}))

    resolved = client.set_login_keypair(private_pem)

    assert resolved == pub_body
    assert client.private_key_pem == private_pem
    assert client.public_key == pub_body


def test_set_login_keypair_keeps_provided_public_key():
    private_pem, _ = DeepalIntlClient.generate_login_keypair()
    client = _client(lambda request: httpx.Response(200, json={}))

    resolved = client.set_login_keypair(private_pem, public_key="test_pub_key")

    assert resolved == "test_pub_key"
    assert client.public_key == "test_pub_key"


def test_set_login_keypair_rejects_an_invalid_private_key_even_with_public_key():
    client = _client(lambda request: httpx.Response(200, json={}))

    with pytest.raises(ValueError):
        client.set_login_keypair("not-a-pem", public_key="test_pub_key")

    assert client.private_key_pem is None
    assert client.public_key is None


def test_load_private_key_wraps_a_corrupt_pem_as_command_auth_error():
    client = _client(lambda request: httpx.Response(200, json={}))
    client.private_key_pem = "not-a-pem"

    with pytest.raises(DeepalCommandAuthError):
        client._load_private_key()


@pytest.mark.asyncio
async def test_constructor_restores_keypair_and_device_id():
    private_pem, pub_body = DeepalIntlClient.generate_login_keypair()
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        captured["deviceid"] = request.headers.get("deviceid")
        return httpx.Response(
            200, json={"success": True, "code": "0", "data": {"token": "test_token_123"}}
        )

    transport = httpx.MockTransport(handler)
    client = DeepalIntlClient(
        country="GB",
        device_id="test-device-id",
        private_key_pem=private_pem,
        public_key=pub_body,
        httpx_client=httpx.AsyncClient(transport=transport),
    )
    await client.login_with_email_code(EMAIL, CODE)
    await client.close()

    assert captured["deviceid"] == "test-device-id"
    assert captured["body"]["pubKey"] == pub_body
    assert client.device_id == "test-device-id"
    assert client.private_key_pem == private_pem
    assert client.public_key == pub_body


def test_constructor_generates_device_id_only_when_absent():
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={}))
    client = DeepalIntlClient(
        country="GB", httpx_client=httpx.AsyncClient(transport=transport)
    )

    assert len(client.device_id) == 32
    assert client.device_id == client.device_id.lower()
    assert all(char in "0123456789abcdef" for char in client.device_id)
    assert client.private_key_pem is None
    assert client.public_key is None


def test_ensure_pub_key_reuses_stored_pair():
    private_pem, pub_body = DeepalIntlClient.generate_login_keypair()
    client = _client(lambda request: httpx.Response(200, json={}))
    client.private_key_pem = private_pem
    client.public_key = pub_body

    assert client._ensure_pub_key() == pub_body
    assert client.private_key_pem == private_pem
    assert client.public_key == pub_body


def test_ensure_pub_key_derives_public_from_private_only():
    private_pem, pub_body = DeepalIntlClient.generate_login_keypair()
    client = _client(lambda request: httpx.Response(200, json={}))
    client.private_key_pem = private_pem

    assert client._ensure_pub_key() == pub_body
    assert client.private_key_pem == private_pem
    assert client.public_key == pub_body


def test_ensure_pub_key_generates_only_when_absent():
    client = _client(lambda request: httpx.Response(200, json={}))

    resolved = client._ensure_pub_key()

    assert client.public_key == resolved
    assert client.private_key_pem
    assert DeepalIntlClient.public_key_body_from_private(
        client.private_key_pem
    ) == resolved


def test_ensure_pub_key_caller_key_does_not_replace_stored_material():
    private_pem, pub_body = DeepalIntlClient.generate_login_keypair()
    client = _client(lambda request: httpx.Response(200, json={}))
    client.private_key_pem = private_pem
    client.public_key = pub_body

    assert client._ensure_pub_key("caller_key") == "caller_key"
    assert client.private_key_pem == private_pem
    assert client.public_key == pub_body


@pytest.mark.asyncio
async def test_sms_transport_error_raises_connection_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    client = _client(handler)
    with pytest.raises(DeepalConnectionError):
        await client.request_sms_code("600000000", "34")
    await client.close()


@pytest.mark.asyncio
async def test_sms_invalid_inputs_raise_value_error_without_request():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"success": True, "code": "0", "data": {}})

    client = _client(handler)
    with pytest.raises(ValueError):
        await client.request_sms_code("600000000", "")
    with pytest.raises(ValueError):
        await client.request_sms_code("600000000", "abc")
    with pytest.raises(ValueError):
        await client.request_sms_code("", "34")
    with pytest.raises(ValueError):
        await client.request_sms_code("+34600000000", "34")
    with pytest.raises(ValueError):
        await client.login_with_sms_code("+34600000000", CODE, "34")
    await client.close()

    assert calls == []


@pytest.mark.asyncio
async def test_sms_dial_code_with_plus_is_normalized():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"success": True, "code": "0", "data": {}})

    client = _client(handler)
    await client.request_sms_code("600000000", "+34")
    await client.close()

    assert captured["body"]["countryCode"] == "34"


@pytest.mark.asyncio
async def test_login_with_email_password_encrypts_body_and_stores_tokens():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": {"token": "test_token_123", "refreshToken": "test_refresh_123"},
            },
        )

    client = _client(handler)
    token = await client.login_with_email_password(EMAIL, "secret-password")
    await client.close()

    assert captured["path"] == INTL_LOGIN_BY_EMAIL_PASSWORD
    assert captured["body"]["salesCountry"] == "GB"
    assert captured["body"]["pubKey"]
    assert EMAIL not in captured["body"]["email"]
    assert "secret-password" not in captured["body"]["password"]
    assert token.access_token == "test_token_123"
    assert client.access_token == "test_token_123"


@pytest.mark.asyncio
async def test_login_with_email_password_rejection_raises_auth_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"success": False, "code": "APP_1_1_02_003", "msg": "bad password"},
        )

    client = _client(handler)
    with pytest.raises(DeepalAuthError):
        await client.login_with_email_password(EMAIL, "wrong-password")
    await client.close()

    assert client.access_token is None


@pytest.mark.asyncio
async def test_login_with_password_sends_mobile_payload():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={"success": True, "code": "0", "data": {"token": "test_token_456"}},
        )

    client = _client(handler)
    token = await client.login_with_password("600000000", "secret-password", "+34")
    await client.close()

    assert captured["path"] == INTL_LOGIN_BY_MOBILE_PASSWORD
    assert captured["body"]["countryCode"] == "34"
    assert "600000000" not in captured["body"]["mobile"]
    assert "secret-password" not in captured["body"]["password"]
    assert captured["body"]["salesCountry"] == "GB"
    assert captured["body"]["pubKey"]
    assert token.access_token == "test_token_456"


@pytest.mark.asyncio
async def test_login_with_password_invalid_input_makes_no_request():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"success": True, "code": "0", "data": {}})

    client = _client(handler)
    with pytest.raises(ValueError):
        await client.login_with_password("+34600000000", "secret-password", "34")
    with pytest.raises(ValueError):
        await client.login_with_password("600000000", "secret-password", "")
    await client.close()

    assert calls == []


@pytest.mark.asyncio
async def test_logout_posts_with_session_and_clears_tokens():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["auth"] = request.headers.get("authorization")
        captured["tsp"] = request.headers.get("X-Tsp-User-Token")
        return httpx.Response(200, json={"success": True, "code": "0", "data": {}})

    client = _client(handler)
    client.access_token = "test_token_123"
    client.refresh_token = "test_refresh_123"
    client.cac_token = "test_cac_123"
    client.rc_token = "test_rc_123"
    client.access_token_expires_at = 1700000000
    await client.logout()
    await client.close()

    assert captured["path"] == INTL_LOGOUT
    assert captured["auth"] == "test_token_123|test_cac_123"
    assert captured["tsp"] == "test_token_123"
    assert client.access_token is None
    assert client.refresh_token is None
    assert client.cac_token is None
    assert client.rc_token is None
    assert client.access_token_expires_at is None


@pytest.mark.asyncio
async def test_logout_without_session_makes_no_request():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"success": True, "code": "0", "data": {}})

    client = _client(handler)
    await client.logout()
    await client.close()

    assert calls == []
    assert client.access_token is None


@pytest.mark.asyncio
async def test_logout_clears_tokens_when_remote_fails():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    client = _client(handler)
    client.access_token = "test_token_123"
    client.refresh_token = "test_refresh_123"
    client.cac_token = "test_cac_123"
    client.rc_token = "test_rc_123"
    await client.logout()
    await client.close()

    assert client.access_token is None
    assert client.refresh_token is None
    assert client.cac_token is None
    assert client.rc_token is None


@pytest.mark.asyncio
async def test_logout_clears_tokens_when_gateway_rejects():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"success": False, "code": "APP_1_1_02_007", "msg": "nope"},
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    client.refresh_token = "test_refresh_123"
    client.cac_token = "test_cac_123"
    client.rc_token = "test_rc_123"
    await client.logout()
    await client.close()

    assert client.access_token is None
    assert client.refresh_token is None
    assert client.cac_token is None
    assert client.rc_token is None


@pytest.mark.asyncio
async def test_authorization_includes_cac_token():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["auth"] = request.headers.get("authorization")
        captured["tsp"] = request.headers.get("X-Tsp-User-Token")
        captured["vcs"] = request.headers.get("X-VCS-User-Token")
        captured["path"] = request.url.path
        return httpx.Response(200, json={"success": True, "code": "0", "data": []})

    client = _client(handler)
    client.access_token = "test_token_123"
    client.cac_token = "test_cac_123"
    await client.get_vehicles()
    await client.close()

    assert captured["path"] == INTL_GET_MY_CARS
    assert captured["auth"] == "test_token_123|test_cac_123"
    assert captured["tsp"] == "test_token_123"
    assert captured["vcs"] == "test_token_123"


@pytest.mark.asyncio
async def test_tsp_headers_use_access_token_without_cac():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["tsp"] = request.headers.get("X-Tsp-User-Token")
        captured["vcs"] = request.headers.get("X-VCS-User-Token")
        captured["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"success": True, "code": "0", "data": []})

    client = _client(handler)
    client.access_token = "test_token_123"
    await client.get_vehicles()
    await client.close()

    assert captured["tsp"] == "test_token_123"
    assert captured["vcs"] == "test_token_123"
    assert captured["auth"] == "test_token_123"


@pytest.mark.asyncio
async def test_get_vehicles_maps_international_fields():
    payload = [
        {
            "carId": "test-car-1",
            "vin": "LS5AXXXXX123456",
            "seriesName": "Deepal S07",
            "seriesCode": "C673",
            "modelName": "S07 Max",
            "modelCode": "C673-G2",
            "nickName": "Mi coche",
            "licensePlate": "1234ABC",
            "imgUrl": "https://img.example/test.png",
            "carPlatform": 2,
            "protocolType": "MQTT",
        },
        {
            "carId": "test-car-2",
            "vin": "LS5AXXXXX654321",
            "seriesName": "Deepal S05",
            "vehicleImageUrl": "https://img.example/s05.png",
        },
        {
            "carId": "test-car-3",
            "vin": "LS5AXXXXX000000",
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content) == {}
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    vehicles = await client.get_vehicles()
    await client.close()

    assert len(vehicles) == 3
    vehicle = vehicles[0]
    assert vehicle.car_id == "test-car-1"
    assert vehicle.vin == "LS5AXXXXX123456"
    assert vehicle.series_name == "Deepal S07"
    assert vehicle.series_code == "C673"
    assert vehicle.model_name == "S07 Max"
    assert vehicle.model_code == "C673-G2"
    assert vehicle.car_name == "Mi coche"
    assert vehicle.license_plate == "1234ABC"
    assert vehicle.thumbnail_url == "https://img.example/test.png"
    assert vehicle.car_platform == 2
    assert vehicle.protocol_type == "MQTT"
    assert vehicles[1].thumbnail_url == "https://img.example/s05.png"
    assert vehicles[1].car_platform is None
    assert vehicles[2].series_name is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data",
    [
        None,
        "oops",
        {"unexpected": []},
        {"list": None},
        [1, "x", None],
        [{"vin": "VIN-ONLY"}],
    ],
)
async def test_get_vehicles_tolerates_an_unusable_payload(data):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"success": True, "code": "0", "data": data}
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    try:
        assert await client.get_vehicles() == []
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_get_vehicles_normalizes_scalar_fields():
    payload = [
        {
            "carId": 123,
            "vin": 456,
            "seriesName": 789,
            "carPlatform": "2",
            "protocolType": 3,
        }
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"success": True, "code": "0", "data": payload}
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    vehicles = await client.get_vehicles()
    await client.close()

    assert len(vehicles) == 1
    assert vehicles[0].car_id == "123"
    assert vehicles[0].vin == "456"
    assert vehicles[0].series_name == "789"
    assert vehicles[0].car_platform == 2
    assert vehicles[0].protocol_type == "3"


@pytest.mark.asyncio
async def test_get_vehicle_model_posts_car_id_and_platform():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": {
                    "modelUrl": "https://cdn.example/model.zip",
                    "md5": "0123456789abcdef0123456789abcdef",
                },
            },
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    asset = await client.get_vehicle_model("test-car-1", 2)
    await client.close()

    assert captured["path"] == INTL_GET_VEHICLE_MODEL
    assert captured["body"] == {"carId": "test-car-1", "carPlatform": 2}
    assert asset.model_url == "https://cdn.example/model.zip"
    assert asset.md5 == "0123456789abcdef0123456789abcdef"


@pytest.mark.asyncio
async def test_get_vehicle_model_without_platform_sends_car_id_only():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": {"modelUrl": "https://cdn.example/model.zip"},
            },
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    asset = await client.get_vehicle_model("test-car-1")
    await client.close()

    assert captured["body"] == {"carId": "test-car-1"}
    assert asset.md5 is None


@pytest.mark.asyncio
async def test_get_vehicle_model_requires_model_url():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"success": True, "code": "0", "data": {"md5": "abc"}}
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    with pytest.raises(DeepalAPIError, match="modelUrl"):
        await client.get_vehicle_model("test-car-1", 1)
    await client.close()


@pytest.mark.asyncio
async def test_get_vehicle_model_auth_rejected():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"success": False, "code": "auth"})

    client = _client(handler)
    client.access_token = "test_token_123"
    with pytest.raises(DeepalAuthError):
        await client.get_vehicle_model("test-car-1", 1)
    await client.close()


@pytest.mark.asyncio
async def test_get_vehicle_model_parameter_error_is_reported():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": False,
                "code": "COMMON_1_1_01_002",
                "msg": "Parameter error",
            },
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    with pytest.raises(DeepalAPIError, match="COMMON_1_1_01_002"):
        await client.get_vehicle_model("test-car-1", 2)
    await client.close()


@pytest.mark.asyncio
async def test_download_vehicle_model_archive_verifies_md5():
    archive = b"PK\x03\x04 layered model bytes"
    archive_md5 = hashlib.md5(archive).hexdigest()
    requests: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, str(request.url)))
        if request.method == "POST":
            assert json.loads(request.content) == {
                "carId": "test-car-1",
                "carPlatform": 2,
            }
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0",
                    "data": {
                        "modelUrl": "https://cdn.example/model.zip",
                        "md5": archive_md5,
                    },
                },
            )
        return httpx.Response(200, content=archive)

    client = _client(handler)
    client.access_token = "test_token_123"
    content = await client.download_vehicle_model_archive("test-car-1", 2)
    await client.close()

    assert content == archive
    assert requests == [
        ("POST", "https://m.iov.changanauto.com.de" + INTL_GET_VEHICLE_MODEL),
        ("GET", "https://cdn.example/model.zip"),
    ]


@pytest.mark.asyncio
async def test_download_vehicle_model_archive_rejects_md5_mismatch():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0",
                    "data": {
                        "modelUrl": "https://cdn.example/model.zip",
                        "md5": "deadbeef",
                    },
                },
            )
        return httpx.Response(200, content=b"unexpected")

    client = _client(handler)
    client.access_token = "test_token_123"
    with pytest.raises(DeepalAPIError, match="checksum mismatch"):
        await client.download_vehicle_model_archive("test-car-1", 2)
    await client.close()


@pytest.mark.asyncio
async def test_download_vehicle_model_archive_rejects_non_https():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": {"modelUrl": "http://cdn.example/model.zip"},
            },
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    with pytest.raises(DeepalAPIError, match="not HTTPS"):
        await client.download_vehicle_model_archive("test-car-1", 2)
    await client.close()

    assert calls == ["POST"]


@pytest.mark.asyncio
async def test_download_vehicle_model_archive_rejects_redirect():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0",
                    "data": {"modelUrl": "https://cdn.example/model.zip"},
                },
            )
        return httpx.Response(302, headers={"location": "https://evil.example/x"})

    client = _client(handler)
    client.access_token = "test_token_123"
    with pytest.raises(DeepalAPIError, match="redirect"):
        await client.download_vehicle_model_archive("test-car-1", 2)
    await client.close()


@pytest.mark.asyncio
async def test_model_host_policy_rejects_internal_hosts():
    for host in (
        "127.0.0.1",
        "10.0.0.5",
        "169.254.1.1",
        "::1",
        "fe80::1",
        "localhost",
        "camera.local",
        "",
    ):
        assert await _REAL_MODEL_HOST_IS_PUBLIC(host) is False

    async def public_resolver(host):
        return [(None, None, None, None, ("93.184.216.34", 443))]

    async def internal_resolver(host):
        return [(None, None, None, None, ("192.168.1.10", 443))]

    assert await _REAL_MODEL_HOST_IS_PUBLIC("cdn.example", public_resolver) is True
    assert await _REAL_MODEL_HOST_IS_PUBLIC("evil.example", internal_resolver) is False


@pytest.mark.asyncio
async def test_download_vehicle_model_archive_rejects_an_internal_host(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": {"modelUrl": "https://127.0.0.1/model.zip"},
            },
        )

    monkeypatch.setattr(
        intl_module, "_async_host_is_public", _REAL_MODEL_HOST_IS_PUBLIC
    )
    client = _client(handler)
    client.access_token = "test_token_123"

    with pytest.raises(DeepalAPIError, match="internal host"):
        await client.download_vehicle_model_archive("test-car-1", 2)
    await client.close()


@pytest.mark.asyncio
async def test_download_vehicle_model_archive_rejects_http_error():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0",
                    "data": {"modelUrl": "https://cdn.example/model.zip"},
                },
            )
        return httpx.Response(500, content=b"error")

    client = _client(handler)
    client.access_token = "test_token_123"
    with pytest.raises(DeepalAPIError, match="HTTP 500"):
        await client.download_vehicle_model_archive("test-car-1", 2)
    await client.close()


@pytest.mark.asyncio
async def test_download_vehicle_model_archive_maps_rate_limits():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0",
                    "data": {"modelUrl": "https://cdn.example/model.zip"},
                },
            )
        return httpx.Response(
            429, headers={"Retry-After": "120"}, content=b"slow down"
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    with pytest.raises(DeepalRateLimitError) as err:
        await client.download_vehicle_model_archive("test-car-1", 2)
    await client.close()

    assert err.value.retry_after == 120.0
    assert err.value.status_code == 429


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_download_vehicle_model_archive_maps_auth_rejections(status):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0",
                    "data": {"modelUrl": "https://cdn.example/model.zip"},
                },
            )
        return httpx.Response(status, content=b"no")

    client = _client(handler)
    client.access_token = "test_token_123"
    with pytest.raises(DeepalAuthError):
        await client.download_vehicle_model_archive("test-car-1", 2)
    await client.close()


@pytest.mark.asyncio
async def test_download_vehicle_model_archive_keeps_the_status_on_other_errors():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0",
                    "data": {"modelUrl": "https://cdn.example/model.zip"},
                },
            )
        return httpx.Response(404, content=b"missing")

    client = _client(handler)
    client.access_token = "test_token_123"
    with pytest.raises(DeepalAPIError) as err:
        await client.download_vehicle_model_archive("test-car-1", 2)
    await client.close()

    assert not isinstance(err.value, (DeepalAuthError, DeepalRateLimitError))
    assert err.value.status_code == 404


@pytest.mark.asyncio
async def test_get_vehicle_condition_maps_international_payload():
    captured = {}
    payload = {
        "lastUpdatedAt": "2023-11-14T22:13:20Z",
        "vehicleStatus": {"soc": 82, "drvMileage": 410, "totalMileage": 12450},
        "door": {
            "doors": [1, 0, 0, 1],
            "trunk": 1,
            "driverLock": 0,
        },
        "hvac": {"acStatus": 1, "remoteTemp": 225},
        "charge": {"chargeStatus": 2, "chargeConStatus": 3},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition(
        "test-car-1", vin="LS5AXXXXX123456"
    )
    await client.close()

    assert captured["path"] == INTL_GET_VEHICLE_CONDITION
    assert captured["body"]["vehicleId"] == "test-car-1"
    assert captured["body"]["vechileCriteria"]["door"] == "1"
    assert captured["body"]["vechileCriteria"]["fuel"] == "1"
    assert condition.car_id == "test-car-1"
    assert condition.vin == "LS5AXXXXX123456"
    assert condition.total_odometer_km == 12450
    assert condition.battery.soc_percentage == 82
    assert condition.battery.remaining_range_km == 410
    assert condition.battery.charging_status == "2"
    assert condition.battery.charger_connected is True
    assert condition.doors.locked is True
    assert condition.doors.driver_door_open is True
    assert condition.doors.passenger_door_open is False
    assert condition.doors.rear_left_door_open is False
    assert condition.doors.rear_right_door_open is True
    assert condition.doors.trunk_open is True
    assert condition.climate.power_on is True
    assert condition.climate.target_temperature_c == 22.5
    assert condition.last_updated_timestamp == 1700000000
    assert condition.raw_data == payload


@pytest.mark.asyncio
async def test_get_vehicle_condition_maps_the_fuel_block():
    captured = {}
    payload = {
        "vehicleStatus": {"soc": 55},
        "fuel": {
            "leftPercent": 62,
            "leftVolume": 28,
            "tankVolume": 45,
            "temperature": 18.5,
            "fuelNedcRemainingMileage": 310,
            "fuelWltcRemainingMileage": 290,
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("test-car-1")
    await client.close()

    assert captured["body"]["vechileCriteria"]["fuel"] == "1"
    assert condition.fuel.level_percent == 62
    assert condition.fuel.volume_l == 28.0
    assert condition.fuel.tank_capacity_l == 45.0
    assert condition.fuel.remaining_range_km == 290
    assert condition.fuel.temperature_c == 18.5


@pytest.mark.asyncio
async def test_get_vehicle_condition_without_fuel_block_keeps_it_unknown():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"success": True, "code": "0", "data": {"vehicleStatus": {}}}
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("test-car-1")
    await client.close()

    assert condition.fuel.level_percent is None
    assert condition.fuel.volume_l is None
    assert condition.fuel.tank_capacity_l is None
    assert condition.fuel.remaining_range_km is None
    assert condition.fuel.temperature_c is None


@pytest.mark.asyncio
async def test_get_vehicle_condition_maps_rest_charge_time_sentinel():
    payload = {"charge": {"remainChargeTime": 8191, "chargeStatus": 0}}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("test-car-1")
    await client.close()

    assert condition.battery.remaining_charge_time_min is None


@pytest.mark.asyncio
async def test_get_vehicle_condition_keeps_normal_charge_time():
    payload = {"charge": {"remainChargeTime": 95}}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("test-car-1")
    await client.close()

    assert condition.battery.remaining_charge_time_min == 95


@pytest.mark.asyncio
async def test_get_vehicle_condition_uses_vehicle_status_timestamp_fallback():
    payload = {"vehicleStatus": {"lastUpdatedAt": 1700000000000}}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("test-car-1")
    await client.close()

    assert condition.last_updated_timestamp == 1700000000


@pytest.mark.asyncio
async def test_get_vehicle_condition_accepts_epoch_seconds_timestamp():
    payload = {"lastUpdatedAt": 1700000000}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("test-car-1")
    await client.close()

    assert condition.last_updated_timestamp == 1700000000


@pytest.mark.asyncio
async def test_get_vehicle_condition_without_raw_vin_uses_parameter():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": {}})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition(
        "test-car-1", vin="LS5AXXXXX123456"
    )
    await client.close()

    assert condition.vin == "LS5AXXXXX123456"


@pytest.mark.asyncio
async def test_get_vehicle_condition_defaults_for_missing_groups():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": {}})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("test-car-1")
    await client.close()

    assert condition.battery.soc_percentage is None
    assert condition.doors.locked is True
    assert condition.doors.driver_door_open is False
    assert condition.climate.power_on is None
    assert condition.climate.steering_wheel_heater_on is None
    assert condition.climate.steering_wheel_heater_level is None
    assert condition.climate.defrost_on is None
    assert condition.windows.front_left_open is False
    assert condition.windows.rear_right_open is False
    assert condition.seats.front_left.heating_level is None
    assert condition.seats.front_right.ventilation_level is None
    assert condition.tires.front_left.pressure_bar is None
    assert condition.tires.rear_right.alarm is False


@pytest.mark.asyncio
async def test_get_vehicle_condition_maps_extended_telemetry():
    payload = {
        "tire": {
            "leftFront": {"pressure": 240, "temperature": 21},
            "rightFront": {"pressure": 239},
            "leftBack": {"pressure": 245},
            "rightBack": {"pressure": 180, "alarm": 1},
        },
        "window": {"windows": [1, 0, 0, 0]},
        "seat": {
            "leftFront": {"heatStatus": 2, "ventStatus": 1},
            "rightFront": {"heatStatus": 0, "ventStatus": 0},
            "leftBack": {"level": 1},
            "rightBack": {"level": 0},
        },
        "vehicleStatus": {"steeringWheelHeater": 1, "steeringWheelHeaterLevel": 3},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("test-car-1")
    await client.close()

    assert condition.tires.front_left.pressure_bar == 2.4
    assert condition.tires.front_left.temperature_c == 21
    assert condition.tires.front_right.pressure_bar == 2.39
    assert condition.tires.rear_right.pressure_bar == 1.8
    assert condition.tires.rear_right.alarm is True
    assert condition.tires.rear_left.alarm is False
    assert condition.windows.front_left_open is True
    assert condition.windows.front_right_open is False
    assert condition.seats.front_left.heating_level == 2
    assert condition.seats.front_left.ventilation_level == 1
    assert condition.seats.front_right.heating_level == 0
    assert condition.seats.rear_left.heating_level == 1
    assert condition.seats.rear_right.heating_level == 0
    assert condition.climate.steering_wheel_heater_on is True
    assert condition.climate.steering_wheel_heater_level == 3


@pytest.mark.asyncio
async def test_refresh_tokens_updates_session():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": {
                    "token": "test_token_new",
                    "refreshToken": "test_refresh_new",
                    "cacToken": "test_cac_new",
                },
            },
        )

    client = _client(handler)
    client.access_token = "test_token_old"
    client.refresh_token = "test_refresh_old"
    token = await client.refresh_tokens()
    await client.close()

    assert captured["path"] == INTL_REFRESH_TOKEN
    assert captured["body"]["refreshToken"] == "test_refresh_old"
    assert token.access_token == "test_token_new"
    assert token.refresh_token == "test_refresh_new"
    assert token.cac_token == "test_cac_new"
    assert client.cac_token == "test_cac_new"


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (httpx.Response(502, text="<html>bad gateway</html>"), DeepalAPIError),
        (
            httpx.Response(
                503,
                json={"success": False, "code": "SYS_1", "msg": "busy"},
            ),
            DeepalAPIError,
        ),
        (
            httpx.Response(
                503,
                json={"success": False, "code": "X_1", "msg": "invalided token"},
            ),
            DeepalAuthError,
        ),
    ],
)
@pytest.mark.asyncio
async def test_refresh_server_errors_keep_the_status_unless_the_session_is_invalid(
    response, error
):
    client = _client(lambda request: response)
    client.refresh_token = "test_refresh_123"

    with pytest.raises(error) as err:
        await client.refresh_tokens(force=True)

    if error is DeepalAPIError:
        assert err.value.status_code == response.status_code


@pytest.mark.asyncio
async def test_refresh_tokens_without_refresh_token_raises():
    client = _client(lambda request: httpx.Response(200, json={}))
    with pytest.raises(DeepalAuthError):
        await client.refresh_tokens()
    await client.close()


def test_refresh_throttle_constants_match_app():
    assert INTL_REFRESH_THROTTLE_SECONDS == 1800.0


def _refresh_request_counter(counter: dict, token: str = "test_token_new"):
    def handler(request: httpx.Request) -> httpx.Response:
        counter["requests"] = counter.get("requests", 0) + 1
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": {"token": token, "refreshToken": "test_refresh_new"},
            },
        )

    return handler


@pytest.mark.asyncio
async def test_refresh_reactive_attempts_are_throttled_inside_window():
    counter: dict = {}
    client = _client(_refresh_request_counter(counter))
    client.access_token = "test_token_old"
    client.refresh_token = "test_refresh_old"

    first = await client.refresh_tokens()
    second = await client.refresh_tokens()
    await client.close()

    assert counter["requests"] == 1
    assert first.access_token == "test_token_new"
    assert second.access_token == "test_token_new"
    assert second.refresh_token == "test_refresh_new"


@pytest.mark.asyncio
async def test_refresh_throttle_window_elapsing_allows_next_attempt():
    counter: dict = {}
    client = _client(_refresh_request_counter(counter))
    client.access_token = "test_token_old"
    client.refresh_token = "test_refresh_old"

    await client.refresh_tokens()
    assert counter["requests"] == 1

    client._last_refresh_attempt_at -= INTL_REFRESH_THROTTLE_SECONDS + 1
    await client.refresh_tokens()
    await client.close()

    assert counter["requests"] == 2


@pytest.mark.asyncio
async def test_refresh_throttle_is_per_client():
    counter_a: dict = {}
    counter_b: dict = {}
    client_a = _client(_refresh_request_counter(counter_a))
    client_b = _client(_refresh_request_counter(counter_b))
    for client in (client_a, client_b):
        client.access_token = "test_token_old"
        client.refresh_token = "test_refresh_old"

    await client_a.refresh_tokens()
    await client_a.refresh_tokens()
    await client_b.refresh_tokens()
    await client_a.close()
    await client_b.close()

    assert counter_a["requests"] == 1
    assert counter_b["requests"] == 1


@pytest.mark.asyncio
async def test_refresh_proactive_bypasses_throttle_near_expiry():
    counter: dict = {}
    client = _client(_refresh_request_counter(counter))
    client.refresh_token = "test_refresh_old"
    expires = int(time.time()) + 60
    client.access_token = _jwt_with_exp(expires)
    client.access_token_expires_at = expires
    client._last_refresh_attempt_at = time.monotonic()

    token = await client.refresh_tokens()
    await client.close()

    assert counter["requests"] == 1
    assert token.access_token == "test_token_new"


@pytest.mark.asyncio
async def test_refresh_opaque_token_stays_throttled():
    counter: dict = {}
    client = _client(_refresh_request_counter(counter))
    client.access_token = "test_token_old"
    client.refresh_token = "test_refresh_old"
    client._last_refresh_attempt_at = time.monotonic()

    token = await client.refresh_tokens()
    await client.close()

    assert counter.get("requests", 0) == 0
    assert token.access_token == "test_token_old"


@pytest.mark.asyncio
async def test_refresh_single_flight_shares_result():
    counter: dict = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        counter["requests"] = counter.get("requests", 0) + 1
        await asyncio.sleep(0)
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": {"token": "test_token_new", "refreshToken": "test_refresh_new"},
            },
        )

    client = _client(handler)
    client.access_token = "test_token_old"
    client.refresh_token = "test_refresh_old"

    first, second = await asyncio.gather(
        client.refresh_tokens(), client.refresh_tokens()
    )
    await client.close()

    assert counter["requests"] == 1
    assert first.access_token == "test_token_new"
    assert second.access_token == "test_token_new"


@pytest.mark.asyncio
async def test_refresh_single_flight_shares_failure():
    counter: dict = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        counter["requests"] = counter.get("requests", 0) + 1
        await asyncio.sleep(0)
        raise httpx.ConnectError("boom", request=request)

    client = _client(handler)
    client.access_token = "test_token_old"
    client.refresh_token = "test_refresh_old"

    results = await asyncio.gather(
        client.refresh_tokens(), client.refresh_tokens(), return_exceptions=True
    )
    await client.close()

    assert counter["requests"] == 1
    assert len(results) == 2
    assert all(isinstance(result, DeepalConnectionError) for result in results)


@pytest.mark.asyncio
async def test_refresh_keeps_previous_user_id_when_response_omits_it():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"success": True, "code": "0", "data": {"token": "test_token_new"}},
        )

    client = _client(handler)
    client.access_token = "test_token_old"
    client.refresh_token = "test_refresh_old"
    client.user_id = "test-user-1"

    token = await client.refresh_tokens()
    await client.close()

    assert client.user_id == "test-user-1"
    assert token.user_id == "test-user-1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code",
    ["APP_1_1_02_003", "APP_1_1_02_006", "CAC_1_1_01_045", "46000", 46000],
)
async def test_kick_out_codes_raise_auth_error(code):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"success": False, "code": code, "msg": "session kicked out"},
        )

    client = _client(handler)
    with pytest.raises(DeepalAuthError):
        await client.request_email_code(EMAIL)
    await client.close()


@pytest.mark.asyncio
async def test_unrelated_gateway_code_stays_api_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"success": False, "code": "APP_1_1_02_007", "msg": "other failure"},
        )

    client = _client(handler)
    with pytest.raises(DeepalAPIError) as err:
        await client.request_email_code(EMAIL)
    await client.close()

    assert not isinstance(err.value, DeepalAuthError)
    assert err.value.code == "APP_1_1_02_007"


@pytest.mark.asyncio
async def test_message_only_token_rejection_is_an_auth_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": False,
                "code": "APIGW_-1_7_01_004",
                "msg": "invalided token",
            },
        )

    client = _client(handler)
    with pytest.raises(DeepalAuthError) as err:
        await client.request_email_code(EMAIL)
    await client.close()

    assert isinstance(err.value, DeepalSessionInvalidated)


@pytest.mark.asyncio
async def test_recognized_codes_keep_their_classification():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": False,
                "code": "HW_1_1_01_047",
                "msg": "invalid token",
            },
        )

    client = _client(handler)
    with pytest.raises(DeepalRateLimitError):
        await client.request_email_code(EMAIL)
    await client.close()


@pytest.mark.asyncio
async def test_http_timeout_defaults_to_30_seconds():
    client = _client(lambda request: httpx.Response(200, json={}))

    assert client.timeout == 30.0
    await client.close()


def test_http_timeout_cannot_be_overridden():
    with pytest.raises(TypeError):
        DeepalIntlClient(country="GB", timeout=5.0)


def test_http_timeout_is_read_only():
    client = DeepalIntlClient(country="GB")
    with pytest.raises(AttributeError):
        client.timeout = 5.0
    assert client.timeout == 30.0


def test_mqtt_waits_are_independent_of_the_http_timeout():
    import inspect

    from deepal import intl as intl_module

    assert intl_module.MQTT_SOCKET_TIMEOUT == 15.0
    assert intl_module.MQTT_EXCHANGE_TIMEOUT == 20.0
    for name in ("_read_s05_params", "s05_wait_for_report", "_wake_vehicle_locked"):
        source = inspect.getsource(getattr(intl_module.DeepalIntlClient, name))
        assert "self.timeout" not in source


def _login_keypair(key_size: int = 1024) -> tuple[str, object]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=key_size)
    private_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    return private_pem, key.public_key()


def _encrypted_serial(public_key, serial: str) -> str:
    return base64.b64encode(public_key.encrypt(serial.encode(), padding.PKCS1v15())).decode()


def test_sign_payload_sorts_keys_and_omits_requested_ones():
    client = _client(lambda request: httpx.Response(200, json={}))
    client.private_key_pem, public_key = _login_keypair()

    signature = client.sign_payload(
        {"b": 1, "a": True, "sign": "old", "command": "air"},
        omit_keys={"command"},
    )

    public_key.verify(
        base64.b64decode(signature),
        b"a=true&b=1",
        padding.PKCS1v15(),
        hashes.SHA256(),
    )


def test_sign_payload_without_private_key_raises():
    client = _client(lambda request: httpx.Response(200, json={}))
    with pytest.raises(DeepalAuthError):
        client.sign_payload({"a": 1})


@pytest.mark.asyncio
async def test_control_air_conditioner_signs_and_returns_command_id():
    captured = {}
    private_pem, public_key = _login_keypair()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == INTL_GET_SERIAL_NO:
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0",
                    "data": _encrypted_serial(public_key, "SN123"),
                },
            )
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"success": True, "code": "0", "data": {"commandId": "cmd-1"}}
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem
    command_id = await client.control_air_conditioner("car-1", True, 22.0)
    await client.close()

    assert command_id == "cmd-1"
    assert captured["path"] == INTL_CONTROL_AIR_CONDITIONER
    body = captured["body"]
    assert body["command"] == "air"
    assert body["enabled"] is True
    assert body["targetTemp"] == 220
    assert body["runTime"] == 30
    assert body["windMode"] == 1
    assert body["seriralNo"] == "SN123"
    assert body["vehicleId"] == "car-1"
    assert "rcToken" not in body

    public_key.verify(
        base64.b64decode(body["sign"]),
        (
            "enabled=true&runTime=30&seriralNo=SN123&targetTemp=220"
            "&vehicleId=car-1&windMode=1"
        ).encode(),
        padding.PKCS1v15(),
        hashes.SHA256(),
    )


@pytest.mark.asyncio
async def test_control_air_conditioner_without_private_key_raises():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"success": True, "code": "0", "data": {}})

    client = _client(handler)
    client.access_token = "test_token_123"
    with pytest.raises(DeepalAuthError):
        await client.control_air_conditioner("car-1", True, 21.0)
    await client.close()

    assert calls == []


@pytest.mark.asyncio
async def test_control_air_conditioner_without_command_id_raises():
    private_pem, public_key = _login_keypair()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == INTL_GET_SERIAL_NO:
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0",
                    "data": _encrypted_serial(public_key, "SN123"),
                },
            )
        return httpx.Response(200, json={"success": True, "code": "0", "data": {}})

    client = _client(handler)
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem
    with pytest.raises(DeepalAPIError):
        await client.control_air_conditioner("car-1", True, 21.0)
    await client.close()


@pytest.mark.asyncio
async def test_check_control_code_returns_and_caches_rc_token():
    captured = {"paths": []}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["paths"].append(request.url.path)
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={"success": True, "code": "0", "data": {"rcToken": "test_rc_123"}},
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    token = await client.check_control_code("1234")
    await client.close()

    assert captured["paths"] == [INTL_GET_SECURITY_CODE_STATUS, INTL_CHECK_CONTROL_CODE]
    assert "1234" not in captured["body"]["safeCode"]
    assert token == "test_rc_123"
    assert client.rc_token == "test_rc_123"


@pytest.mark.asyncio
async def test_signed_command_requires_control_pin_for_token():
    private_pem, public_key = _login_keypair()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == INTL_GET_SERIAL_NO:
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0",
                    "data": _encrypted_serial(public_key, "SN123"),
                },
            )
        raise AssertionError("command must not be sent without a control PIN")

    client = _client(handler)
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem
    with pytest.raises(DeepalAuthError):
        await client._signed_command(
            "/intl-app-gw/intl-app-car-control/api/control/doors",
            "car-1",
            {"command": "lock"},
            require_rc_token=True,
        )
    await client.close()


@pytest.mark.asyncio
async def test_control_condition_inquiry_sends_signed_command():
    captured = {}
    private_pem, public_key = _login_keypair()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == INTL_GET_SERIAL_NO:
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0",
                    "data": _encrypted_serial(public_key, "SN123"),
                },
            )
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"success": True, "code": "0", "data": {"commandId": "cmd-inq"}}
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem
    command_id = await client.control_condition_inquiry("car-1")
    await client.close()

    assert command_id == "cmd-inq"
    assert captured["path"] == INTL_CONDITION_INQUIRY
    assert captured["body"]["command"] == "COMMAND_GET_NEW_CONDITION"
    assert captured["body"]["vehicleId"] == "car-1"
    assert captured["body"]["sign"]


@pytest.mark.asyncio
async def test_control_result_returns_payload():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": {"resultCode": 0, "errorMsg": ""},
            },
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    result = await client.control_result("car-1", "cmd-1")
    await client.close()

    assert captured["path"] == INTL_CONTROL_RESULT
    assert captured["body"] == {"vehicleId": "car-1", "commandId": "cmd-1"}
    assert result["resultCode"] == 0


@pytest.mark.asyncio
async def test_control_result_without_data_returns_empty_dict():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0"})

    client = _client(handler)
    client.access_token = "test_token_123"
    result = await client.control_result("car-1", "cmd-1")
    await client.close()

    assert result == {}


@pytest.mark.asyncio
async def test_get_mqtt_config_and_token_use_ca_gateway():
    captured = {"urls": []}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["urls"].append(str(request.url))
        if request.url.path.endswith("/device/getConnConf"):
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0",
                    "data": {"mqttConnectionInfos": []},
                },
            )
        return httpx.Response(
            200, json={"success": True, "code": "0", "data": {"authToken": "tsp-token"}}
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    config = await client.get_mqtt_config("car-1")
    token = await client.get_mqtt_token()
    await client.close()

    assert config == {"mqttConnectionInfos": []}
    assert token == "tsp-token"
    assert all("ca-m.iov.changanauto.com.de" in url for url in captured["urls"])


def _mqtt_config_counter_handler(calls: list[str]):
    """Serve the CA config and token while recording every request path."""

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.endswith("/getConnConf") or request.url.path.endswith(
            "/appGetCarConfFunc"
        ):
            return httpx.Response(
                200, json={"success": True, "code": "000000", "data": _mqtt_config()}
            )
        return httpx.Response(
            200,
            json={"success": True, "code": "000000", "data": {"authToken": "tok-1"}},
        )

    return handler


@pytest.mark.asyncio
async def test_get_mqtt_config_reuses_the_cached_configuration():
    calls: list[str] = []
    client = _client(_mqtt_config_counter_handler(calls))
    client.access_token = "test_token_123"
    client.user_id = "user-1"

    first = await client.get_mqtt_config("car-1")
    second = await client.get_mqtt_config("car-1")
    await client.close()

    assert first == second
    assert sum("getConnConf" in path for path in calls) == 1


@pytest.mark.asyncio
async def test_get_mqtt_config_expired_window_refetches():
    calls: list[str] = []
    client = _client(_mqtt_config_counter_handler(calls))
    client.access_token = "test_token_123"
    client.user_id = "user-1"
    client.mqtt_config_ttl = 0.0

    await client.get_mqtt_config("car-1")
    await client.get_mqtt_config("car-1")
    await client.close()

    assert sum("getConnConf" in path for path in calls) == 2


@pytest.mark.asyncio
async def test_get_mqtt_config_force_bypasses_the_cache():
    calls: list[str] = []
    client = _client(_mqtt_config_counter_handler(calls))
    client.access_token = "test_token_123"
    client.user_id = "user-1"

    await client.get_mqtt_config("car-1")
    await client.get_mqtt_config("car-1", force=True)
    await client.close()

    assert sum("getConnConf" in path for path in calls) == 2


@pytest.mark.asyncio
async def test_get_mqtt_config_cache_is_per_vehicle():
    calls: list[str] = []
    client = _client(_mqtt_config_counter_handler(calls))
    client.access_token = "test_token_123"
    client.user_id = "user-1"

    await client.get_mqtt_config("car-1")
    await client.get_mqtt_config("car-2")
    await client.close()

    assert sum("getConnConf" in path for path in calls) == 2


@pytest.mark.asyncio
async def test_logout_invalidates_the_cached_configuration():
    calls: list[str] = []
    client = _client(_mqtt_config_counter_handler(calls))
    client.access_token = "test_token_123"
    client.user_id = "user-1"

    await client.get_mqtt_config("car-1")
    await client.logout()
    client.access_token = "test_token_123"
    await client.get_mqtt_config("car-1")
    await client.close()

    assert sum("getConnConf" in path for path in calls) == 2


@pytest.mark.asyncio
async def test_rejected_connection_invalidates_the_cached_configuration(monkeypatch):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS, connack_reason_code=0x86)
    _install_fake_broker(monkeypatch, broker)
    calls: list[str] = []
    client = _client(_mqtt_config_counter_handler(calls))
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    await client.get_mqtt_config("car-1")
    with pytest.raises(DeepalAPIError):
        await client.s05_mqtt_condition("car-1")
    await client.get_mqtt_config("car-1")
    await client.close()

    # The initial fetch, the retry bootstrap and the explicit fetch after the
    # rejected exchange.
    assert sum("getConnConf" in path for path in calls) == 3


@pytest.mark.asyncio
async def test_s05_mqtt_condition_retries_an_auth_rejection_once(monkeypatch):
    broker = _FakeMqttBroker(
        S05_BROKER_PARAMS, connack_reason_codes=[0x87, 0]
    )
    _install_fake_broker(monkeypatch, broker)
    token_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/getConnConf"):
            return httpx.Response(
                200, json={"success": True, "code": "000000", "data": _mqtt_config()}
            )
        if path.endswith("/getAuthTokenByUserId"):
            token_calls.append(path)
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

    client = _client(handler)
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    condition = await client.s05_mqtt_condition("car-1")
    await client.close()

    assert condition.battery.soc_percentage == 71
    assert sum(packet[0] == 0x10 for packet in broker.writes) == 2
    assert len(token_calls) == 2


@pytest.mark.asyncio
async def test_s05_mqtt_condition_stops_after_a_second_auth_rejection(monkeypatch):
    broker = _FakeMqttBroker(
        S05_BROKER_PARAMS, connack_reason_codes=[0x87, 0x87]
    )
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    with pytest.raises(DeepalMqttAuthRejected) as err:
        await client.s05_mqtt_condition("car-1")
    await client.close()

    assert err.value.reason_code == 0x87
    assert sum(packet[0] == 0x10 for packet in broker.writes) == 2


@pytest.mark.parametrize("reason_code", [0x85, 0x88, 0x89])
@pytest.mark.asyncio
async def test_s05_mqtt_condition_does_not_retry_non_auth_rejections(
    monkeypatch, reason_code
):
    broker = _FakeMqttBroker(
        S05_BROKER_PARAMS, connack_reason_code=reason_code
    )
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    with pytest.raises(DeepalAPIError) as err:
        await client.s05_mqtt_condition("car-1")
    await client.close()

    assert not isinstance(err.value, DeepalMqttAuthRejected)
    assert sum(packet[0] == 0x10 for packet in broker.writes) == 1


@pytest.mark.asyncio
async def test_wake_retries_an_auth_rejection_once(monkeypatch):
    broker = _FakeMqttBroker(
        S05_BROKER_PARAMS, connack_reason_codes=[0x86, 0]
    )
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    await client.wake_vehicle("car-1")
    await client.close()

    assert broker.wake_payload is not None
    assert sum(packet[0] == 0x10 for packet in broker.writes) == 2


@pytest.mark.asyncio
async def test_wake_stops_after_a_second_auth_rejection(monkeypatch):
    broker = _FakeMqttBroker(
        S05_BROKER_PARAMS, connack_reason_codes=[0x86, 0x87]
    )
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    with pytest.raises(DeepalMqttAuthRejected) as err:
        await client.wake_vehicle("car-1")
    await client.close()

    assert err.value.reason_code == 0x87
    assert sum(packet[0] == 0x10 for packet in broker.writes) == 2


@pytest.mark.asyncio
async def test_get_mqtt_token_without_user_id_raises():
    client = _client(lambda request: httpx.Response(200, json={}))
    client.access_token = "test_token_123"
    with pytest.raises(DeepalAPIError):
        await client.get_mqtt_token()
    await client.close()


def _account_id_handler(requested: list[str], refused: tuple[str, ...] = ()):
    """Serve the CA bootstrap and record the account id of each token request."""
    base = _mqtt_http_handler()

    def handler(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/getAuthTokenByUserId"):
            return base(request)
        user_id = json.loads(request.content)["userId"]
        requested.append(user_id)
        if user_id in refused:
            return httpx.Response(
                200,
                json={"success": False, "code": f"REFUSED_{user_id}", "msg": "refused"},
            )
        return base(request)

    return handler


def _latam_client(handler) -> DeepalIntlClient:
    """Return a logged-in client whose login omitted ``userId``."""
    client = _client(handler)
    client._store_tokens(
        {"token": "test_token_123", "caUserId": "ca-1", "cacUserId": "cac-1"}
    )
    return client


@pytest.mark.asyncio
async def test_mqtt_user_ids_prefer_the_login_user_id():
    client = _client(lambda request: httpx.Response(200, json={}))
    assert client.mqtt_user_ids == ()
    client._store_tokens(
        {"token": "t", "userId": "u-1", "caUserId": "ca-1", "cacUserId": "cac-1"}
    )
    assert client.mqtt_user_ids == ("u-1",)
    client._store_tokens({"token": "t", "caUserId": "ca-1", "cacUserId": "cac-1"})
    assert client.mqtt_user_ids == ("ca-1", "cac-1")
    client._store_tokens({"token": "t", "caUserId": "same", "cacUserId": "same"})
    assert client.mqtt_user_ids == ("same",)
    await client.close()


@pytest.mark.asyncio
async def test_mqtt_token_never_tries_alternatives_with_a_user_id():
    requested: list[str] = []
    client = _latam_client(_account_id_handler(requested, refused=("u-1",)))
    client.user_id = "u-1"

    with pytest.raises(DeepalAPIError):
        await client.get_mqtt_token()
    await client.close()

    assert requested == ["u-1"]


@pytest.mark.asyncio
async def test_mqtt_token_falls_back_to_the_second_account_id(caplog):
    requested: list[str] = []
    client = _latam_client(_account_id_handler(requested, refused=("ca-1",)))

    with caplog.at_level(logging.DEBUG, logger="deepal_sdk"):
        assert await client.get_mqtt_token() == "test-mqtt-token"
        await client.get_mqtt_token(force=True)
    await client.close()

    # The accepted id goes first from then on.
    assert requested == ["ca-1", "cac-1", "cac-1"]
    messages = [record.getMessage() for record in caplog.records]
    assert any("refused for the caUserId account id" in text for text in messages)


@pytest.mark.asyncio
async def test_mqtt_token_raises_the_first_refusal():
    requested: list[str] = []
    client = _latam_client(_account_id_handler(requested, refused=("ca-1", "cac-1")))

    with pytest.raises(DeepalAPIError) as err:
        await client.get_mqtt_token()
    await client.close()

    assert requested == ["ca-1", "cac-1"]
    assert err.value.code == "REFUSED_ca-1"


@pytest.mark.asyncio
async def test_s05_mqtt_condition_tries_the_next_account_id_after_a_broker_rejection(
    monkeypatch, caplog
):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS, connack_reason_codes=[0x87, 0])
    _install_fake_broker(monkeypatch, broker)
    requested: list[str] = []
    client = _latam_client(_account_id_handler(requested))

    with caplog.at_level(logging.INFO, logger="deepal_sdk"):
        condition = await client.s05_mqtt_condition("car-1")

    assert condition.battery.soc_percentage == 71
    assert requested == ["ca-1", "cac-1"]
    assert any(
        "login completed with the cacUserId account id" in record.getMessage()
        for record in caplog.records
    )
    assert "cac-1" not in caplog.text

    # A confirmed id survives a later rejection, and a new login forgets it.
    client._reject_mqtt_user_id(await client.get_mqtt_token())
    assert client.mqtt_user_ids == ("cac-1", "ca-1")
    client._store_tokens({"token": "t", "caUserId": "ca-1", "cacUserId": "cac-1"})
    assert client.mqtt_user_ids == ("ca-1", "cac-1")
    await client.close()


class _AccountIdBroker(_FakeMqttBroker):
    """One connection whose answer depends on the account id of its token."""

    def __init__(self, outcomes: dict[str, str], events: list[tuple[str, str]]):
        super().__init__(S05_BROKER_PARAMS)
        self.outcomes = outcomes
        self.events = events
        self.account_id = ""

    def write(self, data: bytes) -> None:
        if data[0] == 0x10:
            self.account_id = next(
                user_id
                for user_id in ("ca-1", "cac-1")
                if f"token-{user_id}".encode() in data
            )
            self.events.append(("open", self.account_id))
            outcome = self.outcomes.get(self.account_id)
            if outcome == "suback":
                self.suback_packet = b"\x90\x04\x00\x01\x00\x87"
            elif outcome == "no_secret":
                self.secret_key = ""
            elif outcome == "connack":
                self.connack_reason_code = 0x87
        super().write(data)

    def close(self) -> None:
        self.events.append(("close", self.account_id))
        super().close()


def _install_account_id_brokers(
    monkeypatch, outcomes: dict[str, str]
) -> list[tuple[str, str]]:
    """Serve a new broker per connection and return the open/close events."""
    events: list[tuple[str, str]] = []

    async def fake_open_connection(host, port, *, ssl=None, server_hostname=None):
        broker = _AccountIdBroker(outcomes, events)
        return broker.reader, broker

    monkeypatch.setattr(asyncio, "open_connection", fake_open_connection)
    # A login without a secret key waits for the whole exchange timeout.
    monkeypatch.setattr("deepal.intl.MQTT_EXCHANGE_TIMEOUT", 0.05)
    return events


def _opened(events: list[tuple[str, str]]) -> list[str]:
    return [user_id for kind, user_id in events if kind == "open"]


def _account_token_handler(requested: list[str], refused=lambda user_id: False):
    """Issue a token that names the account id it was requested for."""
    base = _mqtt_http_handler()

    def handler(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/getAuthTokenByUserId"):
            return base(request)
        user_id = json.loads(request.content)["userId"]
        requested.append(user_id)
        if refused(user_id):
            return httpx.Response(500, json={"success": False, "msg": "error"})
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "000000",
                "data": {"authToken": f"token-{user_id}"},
            },
        )

    return handler


async def _condition_exchange(client: DeepalIntlClient) -> None:
    await client.s05_mqtt_condition("car-1")


async def _wake_exchange(client: DeepalIntlClient) -> None:
    await client._wake_vehicle_oneshot("car-1")


async def _report_exchange(client: DeepalIntlClient) -> None:
    assert await client.s05_wait_for_report("car-1", timeout=5) is not None


@pytest.mark.parametrize("outcome", ["suback", "no_secret"])
@pytest.mark.parametrize(
    "exchange", [_condition_exchange, _wake_exchange, _report_exchange]
)
@pytest.mark.asyncio
async def test_mqtt_exchange_uses_the_other_account_id_at_once(
    monkeypatch, exchange, outcome
):
    events = _install_account_id_brokers(monkeypatch, {"ca-1": outcome})
    requested: list[str] = []
    client = _latam_client(_account_token_handler(requested))

    await exchange(client)
    await client.close()

    assert requested == ["ca-1", "cac-1"]
    # The refused connection is closed before the second one is opened.
    assert events == [
        ("open", "ca-1"),
        ("close", "ca-1"),
        ("open", "cac-1"),
        ("close", "cac-1"),
    ]


@pytest.mark.parametrize(
    "outcomes",
    [
        {"ca-1": "suback", "cac-1": "suback"},
        {"ca-1": "no_secret", "cac-1": "no_secret"},
        {"ca-1": "connack", "cac-1": "connack"},
        {"ca-1": "connack", "cac-1": "suback"},
        {"ca-1": "suback", "cac-1": "connack"},
    ],
)
@pytest.mark.parametrize("exchange", [_condition_exchange, _report_exchange])
@pytest.mark.asyncio
async def test_mqtt_exchange_tries_each_account_id_once_when_both_fail(
    monkeypatch, exchange, outcomes
):
    events = _install_account_id_brokers(monkeypatch, outcomes)
    client = _latam_client(_account_token_handler([]))

    with pytest.raises(DeepalAPIError):
        await exchange(client)
    await client.close()

    assert _opened(events) == ["ca-1", "cac-1"]


@pytest.mark.asyncio
async def test_mqtt_retry_stops_when_the_gateway_refuses_the_other_account_id(
    monkeypatch,
):
    events = _install_account_id_brokers(monkeypatch, {"ca-1": "suback"})
    requested: list[str] = []
    refused_ids = {"cac-1"}
    client = _latam_client(
        _account_token_handler(requested, refused=refused_ids.__contains__)
    )

    with pytest.raises(DeepalAPIError):
        await client.s05_mqtt_condition("car-1")

    # The id the broker refused is neither requested nor connected again.
    assert requested == ["ca-1", "cac-1"]
    assert _opened(events) == ["ca-1"]

    # The next attempt recovers once the gateway issues the token again.
    refused_ids.clear()
    await client.s05_mqtt_condition("car-1")
    await client.close()

    assert requested == ["ca-1", "cac-1", "cac-1"]
    assert _opened(events) == ["ca-1", "cac-1"]


@pytest.mark.parametrize("outcome", ["suback", "no_secret"])
@pytest.mark.parametrize("ids", [{"userId": "ca-1"}, {"caUserId": "ca-1"}])
@pytest.mark.asyncio
async def test_mqtt_exchange_does_not_retry_without_an_alternative_id(
    monkeypatch, ids, outcome
):
    events = _install_account_id_brokers(monkeypatch, {"ca-1": outcome})
    client = _client(_account_token_handler([]))
    client._store_tokens({"token": "test_token_123", **ids})

    with pytest.raises(DeepalAPIError):
        await client.s05_mqtt_condition("car-1")
    await client.close()

    assert _opened(events) == ["ca-1"]


@pytest.mark.parametrize("outcome", ["suback", "no_secret"])
@pytest.mark.asyncio
async def test_mqtt_exchange_keeps_a_confirmed_account_id(monkeypatch, outcome):
    outcomes: dict[str, str] = {}
    events = _install_account_id_brokers(monkeypatch, outcomes)
    client = _latam_client(_account_token_handler([]))
    await client.s05_mqtt_condition("car-1")
    outcomes["ca-1"] = outcome

    with pytest.raises(DeepalAPIError):
        await client.s05_mqtt_condition("car-1")
    await client.close()

    assert _opened(events) == ["ca-1", "ca-1"]


@pytest.mark.asyncio
async def test_mqtt_token_error_keeps_the_confirmed_account_id(monkeypatch):
    _install_account_id_brokers(monkeypatch, {})
    requested: list[str] = []
    failing: set[str] = set()
    client = _latam_client(
        _account_token_handler(requested, refused=lambda user_id: user_id in failing)
    )
    await client.s05_mqtt_condition("car-1")
    failing.add("ca-1")

    with pytest.raises(DeepalAPIError):
        await client.get_mqtt_token(force=True)
    failing.clear()
    assert await client.get_mqtt_token(force=True) == "token-ca-1"
    await client.close()

    assert requested == ["ca-1", "ca-1", "ca-1"]


def _late_token_handler(requested: list[str]):
    """Hold the answer to the first token request until ``release`` is set."""
    base = _account_token_handler(requested)
    release = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        response = base(request)
        if request.url.path.endswith("/getAuthTokenByUserId") and len(requested) == 1:
            await release.wait()
        return response

    return handler, release


async def _start_late_token_request(
    client: DeepalIntlClient, requested: list[str]
) -> "asyncio.Task[str]":
    """Request a token as the live session does, outside the transport lock."""
    late = asyncio.create_task(client.get_mqtt_token())
    while not requested:
        await asyncio.sleep(0)
    return late


async def _connect_with(client: DeepalIntlClient, token: str) -> None:
    config = await client.get_mqtt_config("car-1")
    opened = await client._open_s05_mqtt(config, token, vehicle_id="car-1")
    await client._close_s05_mqtt(opened[1], vehicle_id="car-1", packets=opened[0])


@pytest.mark.parametrize("arrival", ["before_login", "after_login"])
@pytest.mark.asyncio
async def test_mqtt_late_token_does_not_replace_the_confirmed_account_id(
    monkeypatch, arrival
):
    events = _install_account_id_brokers(monkeypatch, {"ca-1": "suback"})
    requested: list[str] = []
    handler, release = _late_token_handler(requested)
    client = _latam_client(handler)
    late = await _start_late_token_request(client, requested)
    if arrival == "before_login":
        # The late answer lands while the cacUserId connection is being opened.
        open_connection = asyncio.open_connection

        async def answer_first(*args, **kwargs):
            reader, broker = await open_connection(*args, **kwargs)
            if requested[-1] == "cac-1":
                release.set()
                await late
            return reader, broker

        monkeypatch.setattr(asyncio, "open_connection", answer_first)

    await client.s05_mqtt_condition("car-1")
    release.set()
    stale = await late
    assert client.mqtt_user_ids == ("cac-1", "ca-1")
    # The live session then connects with the token it asked for.
    with pytest.raises(DeepalAPIError):
        await _connect_with(client, stale)
    await client.s05_mqtt_condition("car-1")
    token = await client.get_mqtt_token(force=True)
    await client.close()

    assert token == "token-cac-1"
    assert client.mqtt_user_ids == ("cac-1", "ca-1")
    assert _opened(events) == ["ca-1", "cac-1", "ca-1", "cac-1"]


@pytest.mark.asyncio
async def test_mqtt_late_token_does_not_restore_a_rejected_account_id(monkeypatch):
    _install_account_id_brokers(monkeypatch, {"ca-1": "suback", "cac-1": "suback"})
    requested: list[str] = []
    handler, release = _late_token_handler(requested)
    client = _latam_client(handler)
    late = await _start_late_token_request(client, requested)
    with pytest.raises(DeepalAPIError):
        await _connect_with(client, await client.get_mqtt_token())
    release.set()
    await late
    token = await client.get_mqtt_token()
    await client.close()

    assert token == "token-cac-1"


@pytest.mark.parametrize("outcome", ["suback", "accepted"])
@pytest.mark.asyncio
async def test_mqtt_late_token_is_ignored_after_a_new_login(monkeypatch, outcome):
    _install_account_id_brokers(monkeypatch, {"ca-1": outcome})
    requested: list[str] = []
    handler, release = _late_token_handler(requested)
    client = _latam_client(handler)
    late = await _start_late_token_request(client, requested)

    client._store_tokens({"token": "t", "caUserId": "cac-1", "cacUserId": "ca-1"})
    release.set()
    stale = await late
    assert client._mqtt_token is None
    # Neither the outcome of a connection of the old session counts.
    try:
        await _connect_with(client, stale)
    except DeepalAPIError:
        pass
    assert client.mqtt_user_ids == ("cac-1", "ca-1")
    assert not client._mqtt_user_id_confirmed
    assert await client.get_mqtt_token() == "token-cac-1"
    await client.close()


@pytest.mark.parametrize("ids", ["user_id", "single", "confirmed"])
@pytest.mark.asyncio
async def test_mqtt_auth_rejection_retry_is_unchanged_with_one_identity(
    monkeypatch, ids
):
    outcomes: dict[str, str] = {}
    events = _install_account_id_brokers(monkeypatch, outcomes)
    requested: list[str] = []
    client = _client(_account_token_handler(requested))
    login = {
        "user_id": {"userId": "ca-1"},
        "single": {"caUserId": "ca-1"},
        "confirmed": {"caUserId": "ca-1", "cacUserId": "cac-1"},
    }[ids]
    client._store_tokens({"token": "test_token_123", **login})
    if ids == "confirmed":
        await client.s05_mqtt_condition("car-1")
        client._invalidate_mqtt_token()
        requested.clear()
        events.clear()
    outcomes["ca-1"] = "connack"

    with pytest.raises(DeepalMqttAuthRejected):
        await client.s05_mqtt_condition("car-1")
    await client.close()

    assert requested == ["ca-1", "ca-1"]
    assert _opened(events) == ["ca-1", "ca-1"]


def _mqtt_token_counter_handler(calls: list[str]):
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(
            200, json={"success": True, "code": "0", "data": {"authToken": "tok-1"}}
        )

    return handler


@pytest.mark.asyncio
async def test_get_mqtt_token_reuses_the_cached_token():
    calls: list[str] = []
    client = _client(_mqtt_token_counter_handler(calls))
    client.access_token = "test_token_123"
    client.user_id = "user-1"

    first = await client.get_mqtt_token()
    second = await client.get_mqtt_token()
    await client.close()

    assert first == second == "tok-1"
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_get_mqtt_token_expired_window_refetches():
    calls: list[str] = []
    client = _client(_mqtt_token_counter_handler(calls))
    client.access_token = "test_token_123"
    client.user_id = "user-1"
    client.mqtt_token_ttl = 0.0

    await client.get_mqtt_token()
    await client.get_mqtt_token()
    await client.close()

    assert len(calls) == 2


@pytest.mark.asyncio
async def test_get_mqtt_token_forced_fetch_bypasses_the_cache():
    calls: list[str] = []
    client = _client(_mqtt_token_counter_handler(calls))
    client.access_token = "test_token_123"
    client.user_id = "user-1"

    await client.get_mqtt_token()
    forced = await client.get_mqtt_token(force=True)
    await client.close()

    assert forced == "tok-1"
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_two_sessions_within_the_window_fetch_the_token_once(monkeypatch):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS)
    _install_fake_broker(monkeypatch, broker)
    auth_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/getConnConf"):
            return httpx.Response(
                200,
                json={"success": True, "code": "000000", "data": _mqtt_config()},
            )
        if path.endswith("/getAuthTokenByUserId"):
            auth_calls.append(path)
            return httpx.Response(
                200,
                json={"success": True, "code": "000000", "data": {"authToken": "tok-1"}},
            )
        return httpx.Response(
            200, json={"success": True, "code": "000000", "data": {}}
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"

    first = await client.s05_mqtt_condition("car-1")
    second = await client.s05_mqtt_condition("car-1")
    await client.close()

    assert first.battery.soc_percentage == 71
    assert second.battery.soc_percentage == 71
    assert len(auth_calls) == 1


@pytest.mark.asyncio
async def test_get_mqtt_token_cache_clears_on_logout():
    client = _client(_mqtt_token_counter_handler([]))
    client.access_token = "test_token_123"
    client.user_id = "user-1"

    await client.get_mqtt_token()
    await client.logout()
    await client.close()

    assert client._mqtt_token is None


@pytest.mark.asyncio
async def test_get_mqtt_token_cache_clears_when_the_session_refreshes():
    auth_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == INTL_REFRESH_TOKEN:
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0",
                    "data": {"token": "new-access-token", "refreshToken": "r2"},
                },
            )
        return _mqtt_token_counter_handler(auth_calls)(request)

    client = _client(handler)
    client.access_token = "test_token_123"
    client.refresh_token = "test_refresh_123"
    client.user_id = "user-1"

    await client.get_mqtt_token()
    await client.refresh_tokens(force=True)
    await client.get_mqtt_token()
    await client.close()

    assert len(auth_calls) == 2


@pytest.mark.asyncio
async def test_ca_gateway_error_exposes_code():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": False,
                "code": "APIGW_1_7_02_001",
                "msg": "X-Tsp-User-Token is empty",
            },
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    with pytest.raises(DeepalAPIError) as err:
        await client.get_mqtt_config("car-1")
    await client.close()

    assert err.value.code == "APIGW_1_7_02_001"


@pytest.mark.asyncio
async def test_get_vehicle_capabilities_maps_max_codes():
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": {
                    "confList": [
                        "#driverSeatHeat",
                        "#passengerSeatHeat",
                        "#driverSeatVent",
                        "#passengerSeatVent",
                        "#ota",
                    ]
                },
            },
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    capabilities = await client.get_vehicle_capabilities("car-1")
    await client.close()

    assert captured == [{"vehicleId": "car-1"}]
    assert capabilities is not None
    assert capabilities.trim_hint == "max"
    assert capabilities.seats["front_left"].ventilation is True
    assert capabilities.seats["front_right"].ventilation is True
    assert capabilities.seats["rear_left"].ventilation is False
    assert capabilities.seats["front_left"].heating is True
    assert capabilities.raw_codes[-1] == "#ota"
    assert capabilities.has_fuel is False


@pytest.mark.asyncio
async def test_get_vehicle_capabilities_detects_the_fuel_code():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": {"confList": ["#oilMileage", "#Mileage", "#evMileage"]},
            },
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    capabilities = await client.get_vehicle_capabilities("car-1")
    await client.close()

    assert capabilities is not None
    assert capabilities.has_fuel is True
    assert capabilities.raw_codes == ["#oilMileage", "#Mileage", "#evMileage"]


@pytest.mark.asyncio
async def test_get_vehicle_capabilities_tries_next_body_candidate():
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured.append(body)
        if "vehicleId" in body:
            return httpx.Response(
                200,
                json={"success": False, "code": "SYS_1_1_01_002", "msg": "bad vehicleId"},
            )
        return httpx.Response(
            200, json={"success": True, "data": {"confList": ["#ota"]}}
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    capabilities = await client.get_vehicle_capabilities("car-1")
    await client.close()

    assert captured == [{"vehicleId": "car-1"}, {"carId": "car-1"}]
    assert capabilities is not None
    assert capabilities.trim_hint == "pro"


@pytest.mark.asyncio
async def test_get_vehicle_capabilities_auth_error_returns_none():
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200, json={"success": False, "code": "APP_1_1_02_004", "msg": "no auth"}
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    capabilities = await client.get_vehicle_capabilities("car-1")
    await client.close()

    assert capabilities is None
    assert calls == 1


@pytest.mark.asyncio
async def test_get_vehicle_capabilities_without_conf_list_returns_none():
    client = _client(
        lambda request: httpx.Response(200, json={"success": True, "data": {}})
    )
    client.access_token = "test_token_123"
    assert await client.get_vehicle_capabilities("car-1") is None
    await client.close()


def test_vehicle_capabilities_from_codes_keeps_unknown_codes():
    capabilities = VehicleCapabilities.from_codes(["#weirdCode", "#driverSeatVent"])

    assert capabilities.raw_codes == ["#weirdCode", "#driverSeatVent"]
    assert capabilities.trim_hint == "max"
    assert capabilities.seats["rear_left"] == SeatCapabilities()


def test_vehicle_capabilities_without_front_ventilation_hints_pro():
    capabilities = VehicleCapabilities.from_codes(["#ota", "#driverSeatHeat"])

    assert capabilities.trim_hint == "pro"
    assert capabilities.seats["front_left"].heating is True
    assert capabilities.seats["front_left"].ventilation is False


@pytest.mark.parametrize(
    ("codes", "expected"),
    [
        (["DriverSeatHeaterSW"], ("heating", "front_left")),
        (["DriverSeatHeaterLevel"], ("heating", "front_left")),
        (["FronSeatHeaterSW"], ("heating", "front_right")),
        (["FronSeatHeaterLevel"], ("heating", "front_right")),
        (["DriverSeatVentilatorSW"], ("ventilation", "front_left")),
        (["DriverSeatVentilatorLevel"], ("ventilation", "front_left")),
        (["FronSeatVentilationSW"], ("ventilation", "front_right")),
        (["FronSeatVentilationLevel"], ("ventilation", "front_right")),
    ],
)
def test_vehicle_capabilities_recognize_the_s07_front_seat_codes(codes, expected):
    function, position = expected
    capabilities = VehicleCapabilities.from_codes(codes)

    for seat_position, seat in capabilities.seats.items():
        for seat_function in ("heating", "ventilation"):
            assert getattr(seat, seat_function) is (
                seat_position == position and seat_function == function
            )
    # The S07 aliases do not feed the S05-only trim hint.
    assert capabilities.trim_hint == "pro"


def test_vehicle_capabilities_s07_vent_aliases_do_not_change_the_trim_hint():
    capabilities = VehicleCapabilities.from_codes(
        ["FronSeatVentilationSW", "DriverSeatVentilatorLevel"]
    )

    assert capabilities.seats["front_left"].ventilation is True
    assert capabilities.seats["front_right"].ventilation is True
    assert capabilities.trim_hint == "pro"


def test_vehicle_capabilities_s07_without_seat_codes_keeps_the_defaults():
    capabilities = VehicleCapabilities.from_codes([])

    assert set(capabilities.seats) == {
        "front_left",
        "front_right",
        "rear_left",
        "rear_right",
    }
    assert all(
        not seat.heating and not seat.ventilation
        for seat in capabilities.seats.values()
    )


def test_vehicle_capabilities_s07_unknown_seat_codes_keep_the_defaults():
    capabilities = VehicleCapabilities.from_codes(["#heat3", "#vent3", "#ota"])

    assert all(
        not seat.heating and not seat.ventilation
        for seat in capabilities.seats.values()
    )


def test_vehicle_capabilities_s05_seat_codes_are_unchanged():
    capabilities = VehicleCapabilities.from_codes(
        ["#driverSeatHeat", "#passengerSeatHeat", "#driverSeatVent"]
    )

    assert capabilities.seats["front_left"].heating is True
    assert capabilities.seats["front_left"].ventilation is True
    assert capabilities.seats["front_right"].heating is True
    assert capabilities.seats["front_right"].ventilation is False
    assert capabilities.seats["rear_left"] == SeatCapabilities()
    assert capabilities.seats["rear_right"] == SeatCapabilities()


def test_vehicle_capabilities_charge_limit_flags_the_supported_codes():
    assert VehicleCapabilities.from_codes(["BatteryMaxSoc"]).has_charge_limit is True
    assert VehicleCapabilities.from_codes(["#chargeSet"]).has_charge_limit is True
    assert VehicleCapabilities.from_codes(["#chargeset"]).has_charge_limit is True
    assert VehicleCapabilities.from_codes(["batterymaxsoc"]).has_charge_limit is True


def test_vehicle_capabilities_charge_limit_is_false_without_the_codes():
    capabilities = VehicleCapabilities.from_codes(["#oilMileage", "#driverSeatVent"])

    assert capabilities.has_charge_limit is False
    assert capabilities.has_fuel is True
    assert capabilities.trim_hint == "max"
    assert capabilities.raw_codes == ["#oilMileage", "#driverSeatVent"]


@pytest.mark.parametrize(
    ("protocol_type", "is_mqtt", "is_sda", "has_push"),
    [
        ("MQTT", True, False, True),
        ("SDA-MQTT", True, True, False),
        ("sda-mqtt", True, True, False),
        ("TLV", True, False, True),
        ("tlv", True, False, True),
        ("REST", False, False, False),
        (None, False, False, False),
    ],
)
def test_mqtt_protocol_detection(protocol_type, is_mqtt, is_sda, has_push):
    vehicle = Vehicle(car_id="car-1", vin="VIN", protocol_type=protocol_type)

    assert DeepalIntlClient.is_mqtt_vehicle(vehicle) is is_mqtt
    assert DeepalIntlClient.has_live_push(vehicle) is has_push
    assert DeepalIntlClient.is_sda_mqtt_vehicle(vehicle) is is_sda


@pytest.mark.parametrize(
    ("protocol_type", "uses_condition"),
    [
        ("MQTT", True),
        ("SDA-MQTT", True),
        ("TLV", False),
        ("tlv", False),
        ("REST", False),
        (None, False),
    ],
)
def test_only_s05_and_sda_request_the_condition_over_mqtt(
    protocol_type, uses_condition
):
    vehicle = Vehicle(car_id="car-1", vin="VIN", protocol_type=protocol_type)

    assert DeepalIntlClient.uses_mqtt_condition(vehicle) is uses_condition


def test_s07_lamp_three_stays_unknown_after_parsing():
    client = DeepalIntlClient.__new__(DeepalIntlClient)

    condition = client.parse_condition(
        normalize_s07_params(
            {"highBeam": 3, "lowBeam": 0, "positionLamp": 1}
        ),
        "car-1",
        model_code="C673",
    )

    assert condition.lamps.high_beam is None
    assert condition.lamps.low_beam is False
    assert condition.lamps.position_lamp is True


def test_s07_active_charge_current_stays_unverified():
    client = DeepalIntlClient.__new__(DeepalIntlClient)

    condition = client.parse_condition(
        normalize_s07_params(
            {"BattACChrgInCurr": 16.2, "obcChrgInpAcI": 6.2}
        ),
        "car-1",
        model_code="SC6471EAHBEV",
    )

    assert condition.battery.charge_current_a is None
    assert condition.battery.ac_charge_current_a == 6.2


@pytest.mark.parametrize(
    ("ac", "dc", "ac_expected", "dc_expected"),
    [
        (0, 1, False, True),
        (1, 1, True, True),
        (0, 0, False, False),
    ],
)
def test_s07_mqtt_gun_flags_are_trusted(ac, dc, ac_expected, dc_expected):
    client = DeepalIntlClient.__new__(DeepalIntlClient)

    condition = client.parse_condition(
        normalize_s07_params(
            {
                "acChargeGunConnectionState": ac,
                "dcDhargeGunConnectionState": dc,
            }
        ),
        "car-1",
        model_code="SC6471EAHBEV",
    )

    assert condition.battery.ac_gun_connected is ac_expected
    assert condition.battery.dc_gun_connected is dc_expected


def test_s07_series_code_only_uses_the_s07_normalizer():
    from deepal.intl_mqtt import _VehicleContext
    from deepal.mqtt import MqttTopics

    client = _client(_mqtt_http_handler())
    vehicle = Vehicle(
        car_id="car-1",
        vin="VIN-PLACEHOLDER-1",
        series_name="S07",
        series_code="C673",
        model_code=None,
        protocol_type="TLV",
    )
    session = client.create_mqtt_session([vehicle])
    context = _VehicleContext(
        vehicle=vehicle,
        config={},
        topics=MqttTopics(),
        basic_info={},
        login_did="device-did",
        device_did="device-did",
        dids=("device-did",),
        model_code=None,
    )
    context.accumulated = {
        "lastUpdatedAt": 1796983200000,
        "soc": 48,
        "chargeSoc": 90,
        "highBeam": 3,
        "lowBeam": 0,
        "positionLamp": 1,
        "insidePm25": 1023,
        "trunk": 3,
    }

    condition = session._parse_condition(context, None)

    assert condition.battery.soc_percentage == 48
    assert condition.battery.charge_limit_percent == 90
    assert condition.lamps.high_beam is None
    assert condition.lamps.low_beam is False
    assert condition.lamps.position_lamp is True
    assert condition.climate.inside_pm25 is None
    assert condition.mqtt_raw_data["trunk"] == 3
    assert condition.last_updated_timestamp == 1796983200


@pytest.mark.asyncio
async def test_s05_mqtt_condition_uses_normalized_params():
    raw_params = {
        "soc": 71,
        "remainedPowerMile": 320,
        "totalOdometer": 12000,
        "driverDoor": 0,
        "passengerDoor": 0,
        "leftRearDoor": 0,
        "rightRearDoor": 0,
        "trunk": 0,
        "driverDoorLock": 0,
        "passengerDoorLock": 0,
        "diverWindow": 0,
        "passengerWindow": 0,
        "leftRearWindow": 0,
        "rightRearWindow": 0,
        "lfTyrePressure": 240,
        "rfTyrePressure": 241,
        "lrTyrePressure": 242,
        "rrTyrePressure": 243,
        "chargeCoverStatus": 3,
    }

    async def fake_config(vehicle_id: str) -> dict:
        return {}

    async def fake_token() -> str:
        return "tsp-token"

    async def fake_params(config: dict, token: str, **kwargs) -> MqttExchangeResult:
        return MqttExchangeResult(
            params=dict(raw_params),
            source="legacy-mqtt",
            variants={"legacy-mqtt": dict(raw_params)},
        )

    client = _client(lambda request: httpx.Response(200, json={}))
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    client.get_mqtt_config = fake_config
    client.get_mqtt_token = fake_token
    client._read_s05_params = fake_params
    condition = await client.s05_mqtt_condition("car-1")
    await client.close()

    assert condition.car_id == "car-1"
    assert condition.battery.soc_percentage == 71
    assert condition.battery.remaining_range_km == 320
    assert condition.total_odometer_km == 12000
    assert condition.doors.locked is True
    assert condition.tires.front_left.pressure_bar == 2.4
    assert condition.mqtt_raw_data == raw_params


@pytest.mark.asyncio
async def test_s05_mqtt_condition_keeps_a_bit_reported_ready():
    raw_params = {
        **S05_BROKER_PARAMS,
        "powerStatusFeedBack": "2",
        "brakeLightStatus": "1",
    }

    async def fake_config(vehicle_id: str) -> dict:
        return {}

    async def fake_token() -> str:
        return "tsp-token"

    async def fake_params(config: dict, token: str, **kwargs) -> MqttExchangeResult:
        return MqttExchangeResult(
            params=dict(raw_params),
            source="legacy-mqtt",
            variants={"legacy-mqtt": dict(raw_params)},
        )

    client = _client(lambda request: httpx.Response(200, json={}))
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    client.get_mqtt_config = fake_config
    client.get_mqtt_token = fake_token
    client._read_s05_params = fake_params
    condition = await client.s05_mqtt_condition("car-1")
    await client.close()

    assert condition.warnings.brake is True


@pytest.mark.parametrize(
    ("raw_value", "expected"),
    [(2, True), (1, False), (0, False), (None, None)],
)
@pytest.mark.asyncio
async def test_s05_mqtt_condition_maps_the_steering_fallback(raw_value, expected):
    raw_params: dict = {"soc": 71}
    if raw_value is not None:
        raw_params["steeringWheelHeating"] = raw_value

    async def fake_config(vehicle_id: str) -> dict:
        return {}

    async def fake_token() -> str:
        return "tsp-token"

    async def fake_params(config: dict, token: str, **kwargs) -> MqttExchangeResult:
        return MqttExchangeResult(
            params=dict(raw_params),
            source="legacy-mqtt",
            variants={"legacy-mqtt": dict(raw_params)},
        )

    client = _client(lambda request: httpx.Response(200, json={}))
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    client.get_mqtt_config = fake_config
    client.get_mqtt_token = fake_token
    client._read_s05_params = fake_params
    condition = await client.s05_mqtt_condition("car-1")
    await client.close()

    assert condition.climate.steering_wheel_heater_on is expected


@pytest.mark.asyncio
async def test_s05_mqtt_condition_normalizes_connection_eof():
    async def fake_config(vehicle_id: str) -> dict:
        return {}

    async def fake_token() -> str:
        return "tsp-token"

    async def fake_params(config: dict, token: str, **kwargs) -> dict:
        raise asyncio.IncompleteReadError(b"", 1)

    client = _client(lambda request: httpx.Response(200, json={}))
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    client.get_mqtt_config = fake_config
    client.get_mqtt_token = fake_token
    client._read_s05_params = fake_params

    with pytest.raises(DeepalAPIError) as err:
        await client.s05_mqtt_condition("car-1")
    await client.close()

    assert "S05 MQTT telemetry failed" in str(err.value)


@pytest.mark.asyncio
async def test_read_s05_params_logs_unmapped_parameters(monkeypatch, caplog):
    params = {
        **S05_BROKER_PARAMS,
        "chargeCoverStatus": 3,
        "mysterySignal": 7,
        "Lat": 41.65,
        "Lng": -0.89,
    }
    broker = _FakeMqttBroker(params)
    _install_fake_broker(monkeypatch, broker)
    client = _client(lambda request: httpx.Response(200, json={}))
    client.user_id = "test-user-1"

    with caplog.at_level(logging.DEBUG, logger="deepal_sdk"):
        result = await client._read_s05_params(_mqtt_config(), "test-mqtt-token")
    await client.close()

    assert result.params["soc"] == 71
    assert "S05 MQTT unmapped parameters" in caplog.text
    assert "chargeCoverStatus" in caplog.text
    assert "mysterySignal" in caplog.text
    assert '"soc"' not in caplog.text
    assert "Lat" in caplog.text
    assert "41.65" not in caplog.text


@pytest.mark.asyncio
async def test_read_s05_params_skips_discovery_log_when_debug_disabled(
    monkeypatch, caplog
):
    params = {**S05_BROKER_PARAMS, "chargeCoverStatus": 3}
    broker = _FakeMqttBroker(params)
    _install_fake_broker(monkeypatch, broker)
    client = _client(lambda request: httpx.Response(200, json={}))
    client.user_id = "test-user-1"

    with caplog.at_level(logging.WARNING, logger="deepal_sdk"):
        result = await client._read_s05_params(_mqtt_config(), "test-mqtt-token")
    await client.close()

    assert result.params["soc"] == 71
    assert "chargeCoverStatus" not in caplog.text


def test_plain_sers_list_is_merged_without_aes():
    payload = {
        "e": 0,
        "z": "unzip",
        "r": "req-1",
        "sers": [
            {"service_code": "car_condition", "params": {"soc": 48}},
            {"service_code": "BMS_Service", "data": {"chargeSoc": 90}},
            {"service_code": "Unknown_Service", "params": {"ignored": 1}},
        ],
    }

    params = DeepalIntlClient._s05_params_from_payload(payload, "secret-key-12345")

    assert params == {"soc": 48, "chargeSoc": 90}


def test_plain_sers_list_requires_a_known_condition_service():
    payload = {
        "e": 0,
        "r": "req-1",
        "sers": [{"service_code": "Unknown_Service", "params": {"soc": 48}}],
    }

    assert DeepalIntlClient._s05_params_from_payload(
        payload, "secret-key-12345"
    ) == {}


def test_s05_payload_logs_unknown_service_code(caplog):
    req_id = "req-1"
    encrypted = aes_cbc_encrypt(
        [{"service_code": "Unknown_Service", "params": {"foo": 1}}],
        "secret-key-12345",
        req_id,
    )

    with caplog.at_level(logging.DEBUG, logger="deepal_sdk"):
        params = DeepalIntlClient._s05_params_from_payload(
            {"r": req_id, "rs": encrypted}, "secret-key-12345"
        )

    assert params == {}
    assert "Unknown_Service" in caplog.text
    assert "foo" in caplog.text


def test_mqtt_constructor_defaults_and_overrides():
    client = _client(lambda request: httpx.Response(200, json={}))
    assert client.mqtt_client_id is None
    assert client.mqtt_username is None
    assert client.mqtt_keepalive == 50
    assert client._mqtt_keepalive_override is False
    assert client.mqtt_config_ttl == 660
    assert client.mqtt_clean_start is True
    assert client.mqtt_tls_insecure is False

    overridden = DeepalIntlClient(
        country="GB",
        language="en_GB",
        device_id="test-device-id",
        mqtt_client_id="client-1",
        mqtt_username="user-1",
        mqtt_keepalive=30,
        mqtt_clean_start=False,
        mqtt_tls_insecure=True,
    )
    assert overridden.mqtt_client_id == "client-1"
    assert overridden.mqtt_username == "user-1"
    assert overridden.mqtt_keepalive == 30
    assert overridden._mqtt_keepalive_override is True
    assert overridden.mqtt_clean_start is False
    assert overridden.mqtt_tls_insecure is True


@pytest.mark.asyncio
async def test_read_s05_params_runs_mqtt5_exchange(monkeypatch):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS)
    captured = _install_fake_broker(monkeypatch, broker)
    client = _client(lambda request: httpx.Response(200, json={}))
    client.user_id = "test-user-1"

    result = await client._read_s05_params(_mqtt_config(), "test-mqtt-token")
    await client.close()

    assert result.params["soc"] == 71
    assert captured["host"] == "broker.example"
    assert captured["port"] == 8883
    assert captured["server_hostname"] == "broker.example"
    assert captured["ssl"].verify_mode == ssl.CERT_REQUIRED
    assert captured["ssl"].check_hostname is True

    assert broker.connect_packet is not None
    assert broker.connect_packet[8] == 5
    assert b"login-did" in broker.connect_packet

    assert broker.subscribe_packet is not None
    assert b"$vdp/login-did/server/loginout" in broker.subscribe_packet
    assert b"$vdp/device-did/properties/get/res" in broker.subscribe_packet
    assert b"client/action" not in broker.subscribe_packet

    assert broker.login_topic == "$vdp/login-did/client/loginout"
    assert broker.login_payload is not None
    assert "a" not in broker.login_payload and "pl" not in broker.login_payload
    assert broker.login_payload["b"] == {
        "vin": "VIN-PLACEHOLDER-1",
        "uid": "test-user-1",
        "cid": "car-1",
        "ruid": "login-did",
    }

    assert broker.condition_topic == "$vdp/device-did/properties/get/req"
    assert broker.condition_payload is not None
    assert "a" not in broker.condition_payload
    assert "pl" not in broker.condition_payload
    assert broker.condition_payload["b"] == {
        "vin": "VIN-PLACEHOLDER-1",
        "uid": "test-user-1",
        "cid": "car-1",
        "ruid": "login-did",
    }
    assert broker.wake_topic is None

    assert broker.writes[-1] == b"\xe0\x02\x00\x00"
    assert broker.writes_before_close == len(broker.writes)
    assert broker.close_count == 1


@pytest.mark.asyncio
async def test_s05_wait_for_report_reuses_one_exchange(monkeypatch):
    stale_params = {**S05_BROKER_PARAMS, "lastUpdatedTime": 5000}
    fresh_params = {**S05_BROKER_PARAMS, "lastUpdatedTime": 7000}
    broker = _FakeMqttBroker(
        S05_BROKER_PARAMS,
        condition_sequence=[
            {"service_code": "car_condition", "params": stale_params},
            {"service_code": "car_condition", "params": fresh_params},
        ],
    )
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    condition = await client.s05_wait_for_report(
        "car-1", previous_timestamp=6000, interval=0.01, timeout=5.0
    )
    await client.close()

    assert condition is not None
    assert condition.last_updated_timestamp == 7000
    assert len(broker.condition_publishes) == 2
    assert len([write for write in broker.writes if write[0] == 0x10]) == 1
    assert broker.close_count == 1


@pytest.mark.asyncio
async def test_s05_wait_for_report_accepts_an_uncorrelated_push(monkeypatch):
    broker = _PushReportBroker(S05_BROKER_PARAMS)
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    condition = await client.s05_wait_for_report(
        "car-1", previous_timestamp=6000, interval=0.01, timeout=1.0
    )
    await client.close()

    assert condition is not None
    assert condition.last_updated_timestamp == 7000
    assert broker.condition_payload is not None
    assert condition.mqtt_raw_data["lastUpdatedTime"] == 7000


@pytest.mark.asyncio
async def test_s05_wait_for_report_ignores_a_stale_push_and_keeps_polling(
    monkeypatch,
):
    broker = _PushReportBroker(S05_BROKER_PARAMS)
    broker.push_timestamps = [5000, 7000]
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    condition = await client.s05_wait_for_report(
        "car-1", previous_timestamp=6000, interval=0.01, timeout=1.0
    )
    await client.close()

    assert condition is not None
    assert condition.last_updated_timestamp == 7000
    assert len(broker.condition_publishes) == 2


@pytest.mark.asyncio
async def test_s05_wait_for_report_bootstraps_the_config_once(monkeypatch):
    stale_params = {**S05_BROKER_PARAMS, "lastUpdatedTime": 5000}
    fresh_params = {**S05_BROKER_PARAMS, "lastUpdatedTime": 7000}
    broker = _FakeMqttBroker(
        S05_BROKER_PARAMS,
        condition_sequence=[
            {"service_code": "car_condition", "params": stale_params},
            {"service_code": "car_condition", "params": fresh_params},
        ],
    )
    _install_fake_broker(monkeypatch, broker)
    calls: list[str] = []
    client = _client(_mqtt_config_counter_handler(calls))
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    await client.s05_wait_for_report(
        "car-1", previous_timestamp=6000, interval=0.01, timeout=5.0
    )
    await client.close()

    assert sum("getConnConf" in path for path in calls) == 1


@pytest.mark.asyncio
async def test_s05_wait_for_report_times_out_without_a_newer_report(monkeypatch):
    stale_params = {**S05_BROKER_PARAMS, "lastUpdatedTime": 5000}
    broker = _FakeMqttBroker(
        S05_BROKER_PARAMS,
        condition_sequence=[
            {"service_code": "car_condition", "params": stale_params},
        ],
    )
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    condition = await client.s05_wait_for_report(
        "car-1", previous_timestamp=6000, interval=0.01, timeout=0.2
    )
    await client.close()

    assert condition is None


@pytest.mark.asyncio
async def test_s05_wait_for_report_ignores_responses_without_a_timestamp(monkeypatch):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS)
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    condition = await client.s05_wait_for_report(
        "car-1", previous_timestamp=1, interval=0.01, timeout=0.2
    )
    await client.close()

    assert condition is None


@pytest.mark.asyncio
async def test_s05_wait_for_report_accepts_the_first_report_without_previous(monkeypatch):
    params = {**S05_BROKER_PARAMS, "lastUpdatedTime": 9000}
    broker = _FakeMqttBroker(
        S05_BROKER_PARAMS,
        condition_sequence=[{"service_code": "car_condition", "params": params}],
    )
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    condition = await client.s05_wait_for_report(
        "car-1", interval=0.01, timeout=1.0
    )
    await client.close()

    assert condition is not None
    assert condition.last_updated_timestamp == 9000


@pytest.mark.asyncio
async def test_s05_wait_for_report_raises_on_rejected_connection(monkeypatch):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS, connack_reason_code=0x86)
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    with pytest.raises(DeepalMqttAuthRejected):
        await client.s05_wait_for_report(
            "car-1", previous_timestamp=1, interval=0.01, timeout=0.5
        )
    await client.close()

    assert sum(packet[0] == 0x10 for packet in broker.writes) == 2


@pytest.mark.asyncio
async def test_s05_wait_for_report_retries_an_auth_rejection_once(monkeypatch):
    broker = _FakeMqttBroker(
        {**S05_BROKER_PARAMS, "lastUpdatedTime": 9000},
        connack_reason_codes=[0x86, 0],
    )
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    condition = await client.s05_wait_for_report(
        "car-1", previous_timestamp=1, interval=0.01, timeout=1.0
    )
    await client.close()

    assert condition is not None
    assert sum(packet[0] == 0x10 for packet in broker.writes) == 2


class _MalformedFirstBroker(_FakeMqttBroker):
    """Broker injecting a truncated PUBLISH before every real reply."""

    def _on_publish(self, first: int, body: bytes) -> None:
        self.reader.feed_data(bytes([0x30, 0x01, 0x00]))
        super()._on_publish(first, body)


@pytest.mark.asyncio
async def test_malformed_publishes_are_skipped_during_the_s05_exchange(monkeypatch):
    broker = _MalformedFirstBroker(S05_BROKER_PARAMS)
    _install_fake_broker(monkeypatch, broker)
    client = _client(lambda request: httpx.Response(200, json={}))
    client.user_id = "test-user-1"

    result = await client._read_s05_params(_mqtt_config(), "test-mqtt-token")
    await client.close()

    assert result.params["soc"] == 71


@pytest.mark.asyncio
async def test_malformed_publishes_are_skipped_while_waiting_for_the_wake(monkeypatch):
    broker = _MalformedFirstBroker(S05_BROKER_PARAMS)
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    await client.wake_vehicle("car-1")
    await client.close()

    assert broker.wake_payload is not None
    assert broker.wake_payload["mt"] == "properties"


@pytest.mark.asyncio
async def test_wake_vehicle_publishes_wake_service(monkeypatch):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS)
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    await client.wake_vehicle("car-1")
    await client.close()

    assert broker.wake_topic == "$vdp/device-did/properties/set/req"
    assert broker.wake_payload is not None
    assert broker.wake_payload["mt"] == "properties"
    assert broker.wake_payload["did"] == "device-did"
    assert "a" not in broker.wake_payload and "pl" not in broker.wake_payload
    assert broker.wake_payload["b"] == {
        "vin": "VIN-PLACEHOLDER-1",
        "uid": "test-user-1",
        "cid": "car-1",
        "ruid": "login-did",
    }
    services = aes_cbc_decrypt(
        broker.wake_payload["sers"], broker.secret_key, broker.wake_payload["r"]
    )
    assert services[0]["service_code"] == "TxWakeup"
    assert services[0]["command_code"] == "Cnr_ReWakeup"
    assert services[0]["service_req_id"] == broker.wake_payload["r"]
    assert services[0]["params"] == {}
    assert broker.condition_topic is None
    wake_packet = next(
        packet for packet in broker.writes if b"properties/set/req" in packet
    )
    assert wake_packet[0] == 0x32  # PUBLISH with QoS 1
    _wake_topic, _wake_body, wake_packet_id = parse_publish(
        *_split_mqtt_packet(wake_packet)
    )
    login_packet = next(
        packet for packet in broker.writes if b"client/loginout" in packet
    )
    _login_topic, _login_body, login_packet_id = parse_publish(
        *_split_mqtt_packet(login_packet)
    )
    assert wake_packet_id > 1
    assert wake_packet_id != login_packet_id
    assert broker.writes[-1] == b"\xe0\x02\x00\x00"
    assert broker.close_count == 1


@pytest.mark.asyncio
async def test_wake_uses_qos_one_when_the_cluster_asks_for_qos_zero(monkeypatch):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS)
    _install_fake_broker(monkeypatch, broker)

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/getConnConf"):
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "000000",
                    "data": _mqtt_config(
                        clusterInfos=[
                            {
                                "brokerUrl": "ssl://broker.example",
                                "brokerPort": 8883,
                                "qos": 0,
                            }
                        ]
                    ),
                },
            )
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "000000",
                "data": {"authToken": "test-mqtt-token"},
            },
        )

    client = _client(handler)
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    await client.wake_vehicle("car-1")
    await client.close()

    wake_packet = next(
        packet for packet in broker.writes if b"properties/set/req" in packet
    )
    assert wake_packet[0] == 0x32  # PUBLISH with QoS 1
    assert client.last_mqtt_exchange is not None
    assert client.last_mqtt_exchange.source == "wake"
    assert client.last_mqtt_exchange.qos == 1
    assert client.last_mqtt_exchange.effective_qos == 1
    assert client.last_mqtt_exchange.logout_sent is True


@pytest.mark.asyncio
async def test_wake_downgrades_to_qos_zero_when_the_broker_caps_it(
    monkeypatch, caplog
):
    connack = bytes([0x20, 0x08, 0x00, 0x00, 0x05, 0x13, 0x00, 0x2D, 0x24, 0x00])
    broker = _FakeMqttBroker(S05_BROKER_PARAMS, connack_packet=connack)
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    with caplog.at_level(logging.WARNING, logger="deepal_sdk"):
        await client.wake_vehicle("car-1")
    await client.close()

    wake_packet = next(
        packet for packet in broker.writes if b"properties/set/req" in packet
    )
    assert wake_packet[0] == 0x30  # PUBLISH with QoS 0
    assert client.last_mqtt_exchange is not None
    assert client.last_mqtt_exchange.maximum_qos == 0
    assert client.last_mqtt_exchange.effective_qos == 0
    assert "caps QoS at 0" in caplog.text


@pytest.mark.asyncio
async def test_mqtt_tls_context_is_cached_across_sessions(monkeypatch):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS)
    captured = _install_fake_broker(monkeypatch, broker)
    built: list[ssl.SSLContext] = []
    real_create_default_context = ssl.create_default_context

    def counting_create_default_context(*args, **kwargs):
        context = real_create_default_context(*args, **kwargs)
        built.append(context)
        return context

    monkeypatch.setattr(
        ssl, "create_default_context", counting_create_default_context
    )
    client = _client(_mqtt_http_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    await client.s05_mqtt_condition("car-1")
    await client.s05_mqtt_condition("car-1")
    await client.close()

    contexts = captured["ssl_contexts"]
    assert len(contexts) == 2
    assert contexts[0] is contexts[1]
    assert len(built) == 1


@pytest.mark.asyncio
async def test_mqtt_tls_context_is_rebuilt_when_the_insecure_mode_changes(
    monkeypatch,
):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS)
    captured = _install_fake_broker(monkeypatch, broker)
    built: list[ssl.SSLContext] = []
    real_create_default_context = ssl.create_default_context

    def counting_create_default_context(*args, **kwargs):
        context = real_create_default_context(*args, **kwargs)
        built.append(context)
        return context

    monkeypatch.setattr(
        ssl, "create_default_context", counting_create_default_context
    )
    client = _client(_mqtt_http_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    await client.s05_mqtt_condition("car-1")
    client.mqtt_tls_insecure = True
    await client.s05_mqtt_condition("car-1")
    await client.close()

    contexts = captured["ssl_contexts"]
    assert len(contexts) == 2
    assert contexts[0] is not contexts[1]
    assert len(built) == 2


@pytest.mark.asyncio
async def test_wake_rejects_a_missing_suback(monkeypatch):
    broker = _FakeMqttBroker(
        S05_BROKER_PARAMS,
        suback_packet=b"\x30\x02{}",
    )
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    with pytest.raises(DeepalAPIError, match="acknowledge the subscription"):
        await client.wake_vehicle("car-1")
    await client.close()

    assert broker.close_count == 1


@pytest.mark.asyncio
async def test_wake_rejects_a_failed_suback_reason(monkeypatch):
    broker = _FakeMqttBroker(
        S05_BROKER_PARAMS,
        suback_packet=b"\x90\x04\x00\x01\x00\x80",
    )
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    with pytest.raises(DeepalAPIError, match="acknowledge the subscription"):
        await client.wake_vehicle("car-1")
    await client.close()

    assert broker.close_count == 1


@pytest.mark.asyncio
async def test_failed_wake_invalidates_the_cached_session(monkeypatch):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS)
    broker.wake_success = False
    broker.wake_code = "VVCC_-1_-1_02_023"
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"
    await client.get_mqtt_config("car-1")
    await client.get_mqtt_token()
    assert "car-1" in client._mqtt_configs
    assert client._mqtt_token is not None

    with pytest.raises(DeepalAPIError):
        await client.wake_vehicle("car-1")
    await client.close()

    assert "car-1" not in client._mqtt_configs
    assert client._mqtt_token is None
    assert broker.close_count == 1


@pytest.mark.asyncio
async def test_wake_vehicle_raises_on_rejected_service(monkeypatch):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS)
    broker.wake_success = False
    broker.wake_code = "VVCC_-1_-1_02_023"
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    with pytest.raises(DeepalAPIError) as err:
        await client.wake_vehicle("car-1")
    await client.close()

    assert err.value.code == "VVCC_-1_-1_02_023"
    assert "rejected" in str(err.value)
    assert broker.close_count == 1


@pytest.mark.asyncio
async def test_wake_accepts_the_gateway_success_code(monkeypatch):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS)
    broker.wake_success = False
    broker.wake_code = "000000"
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"

    await client.wake_vehicle("car-1")
    await client.close()

    assert broker.wake_payload is not None
    assert broker.close_count == 1


@pytest.mark.asyncio
async def test_wake_without_acknowledgement_logs_the_observed_packets(
    monkeypatch, caplog
):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS, wake_reply=False)
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test-access-token"
    client.user_id = "test-user-1"
    client.mqtt_wake_timeout = 0.05

    with caplog.at_level(logging.INFO, logger="deepal_sdk"):
        with pytest.raises(DeepalAPIError) as err:
            await client.wake_vehicle("car-1")
    await client.close()

    assert "did not return a response" in str(err.value)
    assert "published on the properties/set topic" in caplog.text
    assert "got no acknowledgement within 0 s: no publishes received" in caplog.text
    assert broker.close_count == 1


@pytest.mark.asyncio
async def test_mqtt_sessions_are_serialized():
    client = _client(lambda request: httpx.Response(200, json={}))

    active = 0
    peak = 0

    async def fake_open(
        config,
        token,
        *,
        sda=False,
        vehicle_id=None,
        settings=None,
        exchange=None,
    ):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0.02)
            raise DeepalAPIError("session closed for the test")
        finally:
            active -= 1

    async def fake_config(vehicle_id: str) -> dict:
        return {}

    async def fake_token() -> str:
        return "tsp-token"

    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    client.get_mqtt_config = fake_config
    client.get_mqtt_token = fake_token
    client._open_s05_mqtt = fake_open

    async def read():
        with pytest.raises(DeepalAPIError):
            await client.s05_mqtt_condition("car-1")

    async def wake():
        with pytest.raises(DeepalAPIError):
            await client.wake_vehicle("car-1")

    await asyncio.gather(read(), read(), wake())
    await client.close()

    assert peak == 1


@pytest.mark.asyncio
async def test_read_s05_params_rejects_connack_reason_code(monkeypatch):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS, connack_reason_code=0x86)
    _install_fake_broker(monkeypatch, broker)
    client = _client(lambda request: httpx.Response(200, json={}))
    client.user_id = "test-user-1"
    client._mqtt_token = "stale-token"
    client._mqtt_token_expires_at = time.monotonic() + 60.0

    with pytest.raises(DeepalAPIError) as err:
        await client._read_s05_params(_mqtt_config(), "test-mqtt-token")
    await client.close()

    assert "134" in str(err.value)
    assert "bad user name or password" in str(err.value)
    assert broker.close_count == 1
    assert client._mqtt_token is None


@pytest.mark.parametrize("reason_code", [0x86, 0x87, 0x8C])
@pytest.mark.asyncio
async def test_read_s05_params_maps_authentication_connack_reasons(
    monkeypatch, reason_code
):
    broker = _FakeMqttBroker(
        S05_BROKER_PARAMS, connack_reason_code=reason_code
    )
    _install_fake_broker(monkeypatch, broker)
    client = _client(lambda request: httpx.Response(200, json={}))
    client.user_id = "test-user-1"

    with pytest.raises(DeepalMqttAuthRejected) as err:
        await client._read_s05_params(_mqtt_config(), "test-mqtt-token")
    await client.close()

    assert err.value.reason_code == reason_code


@pytest.mark.asyncio
async def test_read_s05_params_sends_pingreq_when_keepalive_elapses(monkeypatch):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS, reply_condition_after_pings=2)
    _install_fake_broker(monkeypatch, broker)
    client = _client(lambda request: httpx.Response(200, json={}))
    client.user_id = "test-user-1"
    client.mqtt_keepalive = 0.01

    result = await client._read_s05_params(_mqtt_config(), "test-mqtt-token")
    await client.close()

    assert result.params["soc"] == 71
    assert broker.pings >= 2
    assert broker.writes[-1] == b"\xe0\x02\x00\x00"
    assert broker.writes_before_close == len(broker.writes)
    assert broker.close_count == 1


@pytest.mark.asyncio
async def test_read_s05_params_resolves_template_topics(monkeypatch):
    config = {
        "mqttConnectionInfos": [
            {
                "clusterInfos": [{"brokerUrl": "ssl://broker.example:8883"}],
                "clientId": "did-9",
                "topicInfos": [
                    {
                        "msgType": "properties",
                        "subTopics": ["$vdp/did-9/properties/get/res"],
                    }
                ],
            }
        ]
    }
    broker = _FakeMqttBroker(S05_BROKER_PARAMS)
    _install_fake_broker(monkeypatch, broker)
    client = _client(lambda request: httpx.Response(200, json={}))
    client.user_id = "test-user-1"

    result = await client._read_s05_params(config, "test-mqtt-token")
    await client.close()

    assert result.params["soc"] == 71
    assert broker.login_topic == "$vdp/did-9/client/loginout"
    assert broker.condition_topic == "$vdp/did-9/properties/get/req"
    assert broker.subscribe_packet is not None
    assert b"$vdp/did-9/server/loginout" in broker.subscribe_packet
    assert b"$vdp/did-9/did-9/server/event" in broker.subscribe_packet


@pytest.mark.asyncio
async def test_one_shot_uses_cluster_settings(monkeypatch):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS)
    _install_fake_broker(monkeypatch, broker)
    client = _client(lambda request: httpx.Response(200, json={}))
    client.user_id = "test-user-1"
    config = _mqtt_config(
        clusterInfos=[
            {
                "brokerUrl": "ssl://broker.example",
                "brokerPort": 8883,
                "qos": 0,
                "timeOutInterval": 30,
                "heartTimeInterval": 60,
            }
        ]
    )

    result = await client._read_s05_params(config, "test-mqtt-token")
    await client.close()

    assert _connect_keepalive(broker.connect_packet) == 60
    assert broker.subscribe_packet is not None
    assert broker.subscribe_packet[-1] == 0
    login_packet = next(
        packet
        for packet in broker.writes
        if b"client/loginout" in packet and b'"login"' in packet
    )
    condition_packet = next(
        packet for packet in broker.writes if b"properties/get/req" in packet
    )
    assert login_packet[0] == 0x30
    assert condition_packet[0] == 0x30
    assert result.qos == 0
    assert result.keepalive == 60
    assert result.effective_qos == 0
    assert result.effective_keepalive == 60
    assert result.connect_timeout == 30


@pytest.mark.asyncio
async def test_one_shot_applies_connack_limits(monkeypatch):
    connack = bytes([0x20, 0x08, 0x00, 0x00, 0x05, 0x13, 0x00, 0x2D, 0x24, 0x00])
    broker = _FakeMqttBroker(S05_BROKER_PARAMS, connack_packet=connack)
    _install_fake_broker(monkeypatch, broker)
    client = _client(lambda request: httpx.Response(200, json={}))
    client.user_id = "test-user-1"

    result = await client._read_s05_params(_mqtt_config(), "test-mqtt-token")
    await client.close()

    assert result.server_keep_alive == 45
    assert result.maximum_qos == 0
    assert result.qos == 1
    assert result.keepalive == 50
    assert result.effective_qos == 0
    assert result.effective_keepalive == 45
    login_packet = next(
        packet
        for packet in broker.writes
        if b"client/loginout" in packet and b'"login"' in packet
    )
    assert login_packet[0] == 0x30


@pytest.mark.asyncio
async def test_rejected_connack_keeps_the_connack_limits(monkeypatch):
    connack = bytes([0x20, 0x08, 0x01, 0x86, 0x05, 0x13, 0x00, 0x2D, 0x24, 0x00])
    broker = _FakeMqttBroker(S05_BROKER_PARAMS, connack_packet=connack)
    _install_fake_broker(monkeypatch, broker)
    client = _client(lambda request: httpx.Response(200, json={}))
    client.user_id = "test-user-1"

    with pytest.raises(DeepalAPIError):
        await client._read_s05_params(_mqtt_config(), "test-mqtt-token")
    await client.close()

    assert client.last_mqtt_exchange is not None
    assert client.last_mqtt_exchange.server_keep_alive == 45
    assert client.last_mqtt_exchange.maximum_qos == 0
    assert client.last_mqtt_exchange.effective_qos == 0
    assert client.last_mqtt_exchange.effective_keepalive == 45


@pytest.mark.asyncio
async def test_failed_suback_keeps_the_connack_limits(monkeypatch):
    connack = bytes([0x20, 0x08, 0x00, 0x00, 0x05, 0x13, 0x00, 0x2D, 0x24, 0x00])
    broker = _FakeMqttBroker(
        S05_BROKER_PARAMS,
        connack_packet=connack,
        suback_packet=b"\x30\x02{}",
    )
    _install_fake_broker(monkeypatch, broker)
    client = _client(lambda request: httpx.Response(200, json={}))
    client.user_id = "test-user-1"

    with pytest.raises(DeepalAPIError):
        await client._read_s05_params(_mqtt_config(), "test-mqtt-token")
    await client.close()

    assert client.last_mqtt_exchange is not None
    assert client.last_mqtt_exchange.server_keep_alive == 45
    assert client.last_mqtt_exchange.maximum_qos == 0
    assert client.last_mqtt_exchange.effective_qos == 0
    assert client.last_mqtt_exchange.effective_keepalive == 45


@pytest.mark.asyncio
async def test_one_shot_publishes_qos_one_with_unique_ids(monkeypatch):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS)
    _install_fake_broker(monkeypatch, broker)
    client = _client(lambda request: httpx.Response(200, json={}))
    client.user_id = "test-user-1"

    await client._read_s05_params(_mqtt_config(), "test-mqtt-token")
    await client.close()

    login_packet = next(
        packet
        for packet in broker.writes
        if b"client/loginout" in packet and b'"login"' in packet
    )
    condition_packet = next(
        packet for packet in broker.writes if b"properties/get/req" in packet
    )
    assert login_packet[0] == 0x32
    assert condition_packet[0] == 0x32
    _login_topic, _login_body, login_packet_id = parse_publish(
        *_split_mqtt_packet(login_packet)
    )
    _condition_topic, _condition_body, condition_packet_id = parse_publish(
        *_split_mqtt_packet(condition_packet)
    )
    assert login_packet_id is not None
    assert condition_packet_id is not None
    assert login_packet_id != condition_packet_id


@pytest.mark.asyncio
async def test_one_shot_keepalive_override_wins(monkeypatch):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS)
    _install_fake_broker(monkeypatch, broker)
    client = _client(lambda request: httpx.Response(200, json={}))
    client.user_id = "test-user-1"
    client.mqtt_keepalive = 30
    config = _mqtt_config(
        clusterInfos=[
            {
                "brokerUrl": "ssl://broker.example",
                "brokerPort": 8883,
                "heartTimeInterval": 60,
            }
        ]
    )

    await client._read_s05_params(config, "test-mqtt-token")
    await client.close()

    assert _connect_keepalive(broker.connect_packet) == 30


@pytest.mark.asyncio
async def test_failed_bootstrap_does_not_logout(monkeypatch):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS, connack_reason_code=0x86)
    _install_fake_broker(monkeypatch, broker)
    client = _client(lambda request: httpx.Response(200, json={}))
    client.user_id = "test-user-1"

    with pytest.raises(DeepalAPIError):
        await client._read_s05_params(_mqtt_config(), "test-mqtt-token")
    await client.close()

    assert broker.logout_payload is None
    assert not any(b'"service_code":"logout"' in packet for packet in broker.writes)


class _FailingConditionBroker(_FakeMqttBroker):
    """Fail the condition publish after a successful login."""

    def _on_publish(self, first: int, body: bytes) -> None:
        topic, _payload, _packet_id = parse_publish(first, body)
        if "properties/get/req" in topic:
            raise ConnectionError("condition publish failed")
        super()._on_publish(first, body)


@pytest.mark.asyncio
async def test_failed_exchange_keeps_the_close_result(monkeypatch):
    broker = _FailingConditionBroker(S05_BROKER_PARAMS)
    _install_fake_broker(monkeypatch, broker)
    client = _client(lambda request: httpx.Response(200, json={}))
    client.user_id = "test-user-1"

    with pytest.raises(ConnectionError):
        await client._read_s05_params(_mqtt_config(), "test-mqtt-token")
    await client.close()

    assert client.last_mqtt_exchange is not None
    assert client.last_mqtt_exchange.logout_sent is True
    assert client.last_mqtt_exchange.logout_error is None
    assert broker.logout_payload is not None


@pytest.mark.asyncio
async def test_one_shot_sends_logout_before_disconnect(monkeypatch):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS)
    _install_fake_broker(monkeypatch, broker)
    client = _client(lambda request: httpx.Response(200, json={}))
    client.user_id = "test-user-1"

    await client._read_s05_params(_mqtt_config(), "test-mqtt-token")
    await client.close()

    assert broker.logout_payload is not None
    assert broker.logout_payload["sers"][0]["service_code"] == "logout"
    assert broker.writes[-1] == b"\xe0\x02\x00\x00"
    assert b'"service_code":"logout"' in broker.writes[-2]


class _FailingDrainWriter:
    """Writer whose drain fails so the logout failure path is exercised."""

    def __init__(self) -> None:
        self.writes: list[bytes] = []
        self.closed = False

    def write(self, data: bytes) -> None:
        self.writes.append(data)

    async def drain(self) -> None:
        raise ConnectionError("socket is gone")

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        pass


@pytest.mark.asyncio
async def test_one_shot_close_tolerates_a_logout_failure():
    client = _client(lambda request: httpx.Response(200, json={}))
    writer = _FailingDrainWriter()
    logout = _S05Logout(
        topic="$vdp/login-did/client/loginout",
        login_did="login-did",
        basic_info={},
        qos=1,
    )

    result = await client._close_s05_mqtt(writer, logout=logout)
    await client.close()

    assert result.logout_sent is False
    assert result.logout_error is not None
    assert "ConnectionError" in result.logout_error
    assert writer.closed is True
    assert b"\xe0\x02\x00\x00" in writer.writes


def _sda_client():
    client = _client(lambda request: httpx.Response(200, json={}))
    client.user_id = "test-user-1"
    client.mqtt_sda_probe_grace = 0.01
    client.mqtt_exchange_timeout = 0.2
    return client


def _published_services(broker, payload):
    return aes_cbc_decrypt(payload["sers"], broker.secret_key, payload["r"])


def test_sda_payload_merges_data_and_params():
    req_id = "req-1"
    encrypted = aes_cbc_encrypt(
        [
            {
                "service_code": "CarCondition",
                "data": {"soc": 55, "totalOdometer": 1000},
            },
            {
                "service_code": "CarCondition",
                "params": {"remainedPowerMile": 210},
            },
        ],
        "secret-key-12345",
        req_id,
    )

    params = DeepalIntlClient._s05_params_from_payload(
        {"r": req_id, "rs": encrypted}, "secret-key-12345"
    )

    assert params == {
        "soc": 55,
        "totalOdometer": 1000,
        "remainedPowerMile": 210,
    }


def test_sda_payload_with_empty_data_and_params():
    req_id = "req-1"
    encrypted = aes_cbc_encrypt(
        [{"service_code": "CarCondition", "data": {}, "params": {}}],
        "secret-key-12345",
        req_id,
    )

    params = DeepalIntlClient._s05_params_from_payload(
        {"r": req_id, "rs": encrypted}, "secret-key-12345"
    )

    assert params == {}


@pytest.mark.asyncio
async def test_read_s05_params_sda_uses_the_first_variant(monkeypatch):
    broker = _FakeMqttBroker(
        {},
        condition_sequence=[
            {"service_code": "CarCondition", "data": dict(S05_BROKER_PARAMS)}
        ],
    )
    _install_fake_broker(monkeypatch, broker)
    client = _sda_client()

    result = await client._read_s05_params(
        _mqtt_config(), "test-mqtt-token", sda=True
    )
    await client.close()

    assert result.params == S05_BROKER_PARAMS
    assert result.source == "sda-mqtt"
    assert result.variants == {"sda-mqtt": S05_BROKER_PARAMS}
    assert len(broker.condition_publishes) == 1
    services = _published_services(broker, broker.condition_publishes[0])
    assert services == [
        {
            "service_code": "CarCondition",
            "command_code": "Get_CarCondition",
            "params": {"ConditionQueryType": 0},
        }
    ]


@pytest.mark.asyncio
async def test_read_s05_params_sda_falls_back_to_signal_list(monkeypatch):
    broker = _FakeMqttBroker(
        {},
        condition_sequence=[
            None,
            {"service_code": "CarCondition", "data": dict(S05_BROKER_PARAMS)},
        ],
    )
    _install_fake_broker(monkeypatch, broker)
    client = _sda_client()

    result = await client._read_s05_params(
        _mqtt_config(), "test-mqtt-token", sda=True
    )
    await client.close()

    assert result.params == S05_BROKER_PARAMS
    assert result.source == "sda-mqtt-sections"
    assert result.variants["sda-mqtt"] == {}
    assert result.variants["sda-mqtt-sections"] == S05_BROKER_PARAMS
    assert len(broker.condition_publishes) == 2
    services = _published_services(broker, broker.condition_publishes[1])
    assert services[0]["params"]["SignalList"] == list(SDA_CONDITION_SECTIONS)


@pytest.mark.asyncio
async def test_read_s05_params_sda_falls_back_to_legacy(monkeypatch):
    broker = _FakeMqttBroker(
        {},
        condition_sequence=[
            None,
            None,
            {"service_code": "car_condition", "params": dict(S05_BROKER_PARAMS)},
        ],
    )
    _install_fake_broker(monkeypatch, broker)
    client = _sda_client()

    result = await client._read_s05_params(
        _mqtt_config(), "test-mqtt-token", sda=True
    )
    await client.close()

    assert result.params == S05_BROKER_PARAMS
    assert result.source == "legacy-mqtt"
    assert result.variants["sda-mqtt"] == {}
    assert result.variants["sda-mqtt-sections"] == {}
    assert result.variants["legacy-mqtt"] == S05_BROKER_PARAMS
    assert len(broker.condition_publishes) == 3
    services = _published_services(broker, broker.condition_publishes[2])
    assert services[0]["service_code"] == "car_condition"


@pytest.mark.asyncio
async def test_read_s05_params_sda_all_variants_empty(monkeypatch):
    broker = _FakeMqttBroker({}, condition_sequence=[None, None, None])
    _install_fake_broker(monkeypatch, broker)
    client = _sda_client()

    result = await client._read_s05_params(
        _mqtt_config(), "test-mqtt-token", sda=True
    )
    await client.close()

    assert result.params == {}
    assert result.source is None
    assert result.variants == {
        "sda-mqtt": {},
        "sda-mqtt-sections": {},
        "legacy-mqtt": {},
    }
    assert len(broker.condition_publishes) == 3


@pytest.mark.asyncio
async def test_s05_mqtt_condition_records_the_sda_source():
    exchange = MqttExchangeResult(
        params=dict(S05_BROKER_PARAMS),
        source="sda-mqtt",
        variants={"sda-mqtt": dict(S05_BROKER_PARAMS)},
    )

    async def fake_config(vehicle_id: str) -> dict:
        return {}

    async def fake_token() -> str:
        return "tsp-token"

    async def fake_params(config: dict, token: str, **kwargs) -> MqttExchangeResult:
        return exchange

    client = _client(lambda request: httpx.Response(200, json={}))
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    client.get_mqtt_config = fake_config
    client.get_mqtt_token = fake_token
    client._read_s05_params = fake_params

    condition = await client.s05_mqtt_condition("car-1", sda=True)
    await client.close()

    assert condition.condition_source == "sda-mqtt"
    assert condition.mqtt_variants == {"sda-mqtt": dict(S05_BROKER_PARAMS)}


@pytest.mark.asyncio
async def test_read_s05_params_sda_uses_the_plan_property_list(monkeypatch):
    tree = {
        "functionList": [
            {
                "id": "2",
                "deviceId": "plan-did",
                "commandCode": "Get_CarCondition",
                "serviceCode": "CarCondition",
                "strategyCode": "strategy-1",
                "propertyCode": "carCondition",
            },
            {"id": "3", "parentId": "2", "propertyCode": "socLeft"},
        ]
    }
    config = _mqtt_config(carConfigJson=json.dumps(tree))
    broker = _FakeMqttBroker(
        {},
        condition_sequence=[
            None,
            {"service_code": "CarCondition", "data": dict(S05_BROKER_PARAMS)},
        ],
    )
    _install_fake_broker(monkeypatch, broker)
    client = _sda_client()

    result = await client._read_s05_params(config, "test-mqtt-token", sda=True)
    await client.close()

    assert result.params == S05_BROKER_PARAMS
    assert result.source == "sda-mqtt-properties"
    assert result.plan is not None and result.plan.device_did == "plan-did"
    assert len(broker.condition_publishes) == 2
    services = _published_services(broker, broker.condition_publishes[1])
    assert services[0]["params"]["SignalList"] == ["carCondition", "socLeft"]
    assert services[0]["strategy_code"] == "strategy-1"
    assert broker.condition_topic == "$vdp/plan-did/properties/get/req"
    assert broker.subscribe_packet is not None
    assert b"$vdp/plan-did/properties/get/res" in broker.subscribe_packet


@pytest.mark.asyncio
async def test_get_sda_vehicle_condition_uses_the_app_get_request():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["url"] = str(request.url)
        captured["token"] = request.headers.get("X-Tsp-User-Token")
        captured["encoding"] = request.headers.get("Accept-Encoding")
        return httpx.Response(
            200,
            json={"success": True, "code": "0", "data": E07_SDA_CONDITION},
        )

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = DeepalIntlClient(environment="release_ase", httpx_client=http_client)
    try:
        client.access_token = "Bearer jwtA|jwtB"
        condition = await client.get_sda_vehicle_condition("car-1", vin="VIN")
    finally:
        await client.close()
        await http_client.aclose()

    assert captured["method"] == "GET"
    assert captured["url"] == (
        "https://prod-m.sda.changanauto.sg"
        "/app-apigw/sda-app-control/api/v1/sda-app/car-ctrl/"
        "getCarConditionByCarId?car_id=car-1"
    )
    assert captured["token"] == "jwtA|jwtB"
    assert captured["encoding"] == "identity"
    assert condition.condition_source == "sda-rest"
    assert condition.battery.soc_percentage == 92
    assert condition.battery.remaining_range_km == 422
    assert condition.total_odometer_km == 18894.2
    assert condition.battery.charger_connected is True
    assert condition.battery.remaining_charge_time_min == 66
    assert condition.battery.charge_limit_percent == 100
    assert condition.doors.locked is True
    assert condition.doors.driver_door_open is False
    assert condition.windows.front_left_open is False
    assert condition.climate.inside_temperature_c == 18.0


@pytest.mark.asyncio
async def test_get_sda_vehicle_condition_retries_with_the_camel_case_key():
    queries = []

    def handler(request: httpx.Request) -> httpx.Response:
        queries.append(dict(request.url.params))
        if "car_id" in request.url.params:
            return httpx.Response(
                200,
                json={
                    "success": False,
                    "code": "44000",
                    "msg": "vehicle does not exist",
                },
            )
        return httpx.Response(
            200,
            json={"success": True, "code": "0", "data": {"VIUSocDisp": 55}},
        )

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = DeepalIntlClient(environment="release_ase", httpx_client=http_client)
    try:
        client.access_token = "test_token_123"
        condition = await client.get_sda_vehicle_condition("car-1")
    finally:
        await client.close()
        await http_client.aclose()

    assert queries == [{"car_id": "car-1"}, {"carId": "car-1"}]
    assert condition.battery.soc_percentage == 55
    assert condition.condition_source == "sda-rest"


@pytest.mark.asyncio
async def test_get_car_function_config_uses_the_ca_endpoint():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": {
                    "functionList": [{"id": "1", "deviceId": "did-1"}]
                },
            },
        )

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = DeepalIntlClient(environment="release_ase", httpx_client=http_client)
    try:
        client.access_token = "test_token_123"
        tree = await client.get_car_function_config("car-1")
    finally:
        await client.close()
        await http_client.aclose()

    assert captured["url"] == (
        "https://ca-m.iov.changanauto.sg"
        "/user-apigw/vot-connect-conf-center/api/device/appGetCarConfFunc"
    )
    assert captured["body"]["carId"] == "car-1"
    assert tree["functionList"][0]["deviceId"] == "did-1"


@pytest.mark.asyncio
async def test_get_car_function_config_falls_back_to_the_sda_endpoint():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if "ca-m" in str(request.url):
            return httpx.Response(
                200,
                json={"success": False, "code": "COMMON_1_1_01_005", "msg": "no"},
            )
        captured["url"] = str(request.url)
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": {
                    "functionList": [{"id": "1", "deviceId": "did-sda"}]
                },
            },
        )

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = DeepalIntlClient(environment="release_ase", httpx_client=http_client)
    try:
        client.access_token = "test_token_123"
        tree = await client.get_car_function_config("car-1")
    finally:
        await client.close()
        await http_client.aclose()

    assert captured["url"] == (
        "https://prod-m.sda.changanauto.sg"
        "/app-apigw/sda-app-control/api/v1/sda-app/car-ctrl/get-function-config"
    )
    assert tree["functionList"][0]["deviceId"] == "did-sda"


@pytest.mark.asyncio
async def test_get_car_function_config_logs_failures(caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"success": False, "code": "COMMON_1_1_01_005", "msg": "no"},
        )

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = DeepalIntlClient(environment="release_ase", httpx_client=http_client)
    try:
        client.access_token = "test_token_123"
        with caplog.at_level(logging.DEBUG, logger="deepal_sdk"):
            tree = await client.get_car_function_config("car-1")
    finally:
        await client.close()
        await http_client.aclose()

    assert tree == {}
    assert "Deepal SDA function config" in caplog.text


@pytest.mark.asyncio
async def test_s05_mqtt_condition_fetches_the_tree_when_missing():
    fetched = {
        "functionList": [
            {
                "id": "1",
                "deviceId": "did-1",
                "commandCode": "Get_CarCondition",
                "propertyCode": "carCondition",
            }
        ]
    }
    captured_config = {}

    async def fake_config(vehicle_id: str) -> dict:
        return _mqtt_config()

    async def fake_token() -> str:
        return "tsp-token"

    async def fake_tree(vehicle_id: str) -> dict:
        return fetched

    async def fake_params(config: dict, token: str, **kwargs) -> MqttExchangeResult:
        captured_config.update(config)
        return MqttExchangeResult(
            params={},
            source=None,
            variants={"sda-mqtt": {}},
            plan=sda_condition_plan(config),
        )

    client = _client(lambda request: httpx.Response(200, json={}))
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    client.get_mqtt_config = fake_config
    client.get_mqtt_token = fake_token
    client.get_car_function_config = fake_tree
    client._read_s05_params = fake_params

    with pytest.raises(DeepalAPIError):
        await client.s05_mqtt_condition("car-1", sda=True)
    await client.close()

    assert captured_config["functionConfig"] == fetched
    assert client.last_mqtt_exchange is not None
    assert client.last_mqtt_exchange.plan.device_did == "did-1"
    assert client.last_mqtt_exchange.params == {}


@pytest.mark.asyncio
async def test_read_s05_params_uses_configured_identity(monkeypatch):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS)
    _install_fake_broker(monkeypatch, broker)
    client = _client(lambda request: httpx.Response(200, json={}))
    client.user_id = "test-user-1"
    client.mqtt_client_id = "client-1"
    client.mqtt_username = "user-1"

    await client._read_s05_params(_mqtt_config(), "test-mqtt-token")
    await client.close()

    assert broker.connect_packet is not None
    assert b"\x00\x08client-1" in broker.connect_packet
    assert b"\x00\x06user-1" in broker.connect_packet


@pytest.mark.asyncio
async def test_read_s05_params_prefers_config_identity(monkeypatch):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS)
    _install_fake_broker(monkeypatch, broker)
    client = _client(lambda request: httpx.Response(200, json={}))
    client.user_id = "test-user-1"

    await client._read_s05_params(
        _mqtt_config(clientId="config-client", userName="config-user"),
        "test-mqtt-token",
    )
    await client.close()

    assert broker.connect_packet is not None
    assert b"config-client" in broker.connect_packet
    assert b"config-user" in broker.connect_packet


@pytest.mark.asyncio
async def test_read_s05_params_insecure_tls_override(monkeypatch, caplog):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS)
    captured = _install_fake_broker(monkeypatch, broker)
    client = _client(lambda request: httpx.Response(200, json={}))
    client.user_id = "test-user-1"
    client.mqtt_tls_insecure = True

    with caplog.at_level(logging.WARNING, logger="deepal_sdk"):
        result = await client._read_s05_params(_mqtt_config(), "test-mqtt-token")
    await client.close()

    assert result.params["soc"] == 71
    assert captured["ssl"].verify_mode == ssl.CERT_NONE
    assert captured["ssl"].check_hostname is False
    assert "mqtt_tls_insecure" in caplog.text


def test_sign_payload_uses_mime_base64():
    client = _client(lambda request: httpx.Response(200, json={}))
    client.private_key_pem, public_key = _login_keypair()

    signature = client.sign_payload({"a": 1})

    assert "\n" in signature
    public_key.verify(
        base64.b64decode(signature),
        b"a=1",
        padding.PKCS1v15(),
        hashes.SHA256(),
    )


@pytest.mark.asyncio
async def test_serial_no_signing_rejected_raises_auth_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": False,
                "code": "COMMON_1_1_01_001",
                "msg": "sign verify failed",
            },
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    client.private_key_pem, _ = _login_keypair()
    with pytest.raises(DeepalAuthError):
        await client.get_serial_data()
    await client.close()


def _stale_rc_token_handler(counts: dict):
    private_pem, public_key = _login_keypair()

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == INTL_GET_SERIAL_NO:
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0",
                    "data": _encrypted_serial(public_key, "SN123"),
                },
            )
        if path == INTL_GET_SECURITY_CODE_STATUS:
            counts["status"] = counts.get("status", 0) + 1
            return httpx.Response(200, json={"success": True, "code": "0", "data": {}})
        if path == INTL_CHECK_CONTROL_CODE:
            counts["check"] = counts.get("check", 0) + 1
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0",
                    "data": {"rcToken": "fresh-token"},
                },
            )
        counts["command"] = counts.get("command", 0) + 1
        if counts["command"] == 1:
            return httpx.Response(
                200,
                json={
                    "success": False,
                    "code": "COMMON_1_1_04_001",
                    "msg": "rcToken expired",
                },
            )
        return httpx.Response(
            200, json={"success": True, "code": "0", "data": {"commandId": "cmd-1"}}
        )

    return private_pem, handler


@pytest.mark.asyncio
async def test_stale_rc_token_is_re_exchanged_and_retried():
    counts: dict = {}
    private_pem, handler = _stale_rc_token_handler(counts)
    client = _client(handler)
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem
    client.rc_token = "stale-token"
    client.control_pin = "1234"

    command_id = await client._signed_command(
        "/intl-app-gw/intl-app-car-control/api/control/doors",
        "car-1",
        {"command": "lock", "open": True},
        require_rc_token=True,
        sign_omit_keys={"command", "rcToken"},
    )
    await client.close()

    assert command_id == "cmd-1"
    assert counts["command"] == 2
    assert counts["check"] == 1
    assert counts["status"] == 1
    assert client.rc_token == "fresh-token"


@pytest.mark.asyncio
async def test_stale_rc_token_without_pin_propagates():
    counts: dict = {}
    private_pem, handler = _stale_rc_token_handler(counts)
    client = _client(handler)
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem
    client.rc_token = "stale-token"

    with pytest.raises(DeepalAPIError):
        await client._signed_command(
            "/intl-app-gw/intl-app-car-control/api/control/doors",
            "car-1",
            {"command": "lock", "open": True},
            require_rc_token=True,
            sign_omit_keys={"command", "rcToken"},
        )
    await client.close()

    assert counts["command"] == 1
    assert "check" not in counts


@pytest.mark.asyncio
async def test_rate_limited_command_does_not_exchange_the_control_pin():
    counts: dict = {}
    private_pem, public_key = _login_keypair()

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == INTL_GET_SERIAL_NO:
            counts["serial"] = counts.get("serial", 0) + 1
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0",
                    "data": _encrypted_serial(public_key, "SN123"),
                },
            )
        if path in (INTL_GET_SECURITY_CODE_STATUS, INTL_CHECK_CONTROL_CODE):
            counts["pin"] = counts.get("pin", 0) + 1
            return httpx.Response(200, json={"success": True, "code": "0", "data": {}})
        counts["command"] = counts.get("command", 0) + 1
        return httpx.Response(429, text="slow down")

    client = _client(handler)
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem
    client.rc_token = "cached-token"
    client.control_pin = "1234"

    with pytest.raises(DeepalRateLimitError):
        await client._signed_command(
            "/intl-app-gw/intl-app-car-control/api/control/doors",
            "car-1",
            {"command": "lock", "open": True},
            require_rc_token=True,
            sign_omit_keys={"command", "rcToken"},
        )
    await client.close()

    assert counts == {"serial": 1, "command": 1}
    assert client.rc_token == "cached-token"


@pytest.mark.asyncio
async def test_rate_limit_error_mapped():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"success": False, "code": "CAC_1_1_01_033", "msg": "too many requests"},
        )

    client = _client(handler)
    with pytest.raises(DeepalRateLimitError):
        await client.request_email_code(EMAIL)
    await client.close()


@pytest.mark.asyncio
async def test_serial_decrypt_mismatch_raises_command_auth_error():
    client = _client(lambda request: httpx.Response(200, json={}))
    _, other_public_key = _login_keypair(key_size=2048)
    client.private_key_pem, _ = _login_keypair()
    serial = _encrypted_serial(other_public_key, "SN123")

    with pytest.raises(DeepalCommandAuthError):
        client.decrypt_serial_no(serial)
    await client.close()


@pytest.mark.asyncio
async def test_command_prerequisites_raise_command_not_ready():
    client = _client(lambda request: httpx.Response(200, json={}))

    with pytest.raises(DeepalCommandNotReady):
        await client._signed_command(
            "/intl-app-gw/intl-app-car-control/api/control/doors",
            "car-1",
            {"command": "lock"},
        )

    client.private_key_pem, _ = _login_keypair()
    with pytest.raises(DeepalCommandNotReady):
        await client._signed_command(
            "/intl-app-gw/intl-app-car-control/api/control/doors",
            "car-1",
            {"command": "lock"},
            require_rc_token=True,
        )
    await client.close()


@pytest.mark.asyncio
async def test_get_vehicle_condition_maps_extended_status_groups():
    payload = {
        "vehicleStatus": {
            "soc": 70,
            "drvMileage": 300,
            "totalMileage": 1000,
            "speed": 42.5,
            "gearSignal": "D",
            "epbSts": 0,
            "powerStatus": 2,
            "status": 1,
            "engineSts": 1,
            "connectStatus": 1,
        },
        "hvac": {
            "insideTemp": 215,
            "outsideTemp": 180,
            "insideHumidity": 84,
            "insidePm25": 12,
            "insideAirQualityLevel": 3,
            "defrostStatus": 1,
        },
        "charge": {
            "dcChargeGunConnectStatus": 0,
            "acChargeCurrent": 16.2,
            "dcChargeCurrent": 0,
            "chargeCurrent": 16.2,
            "remainChargeTime": 95,
            "maxSocPercent": 80,
            "chargePlanList": [
                {"startSwitch": 1, "endSwitch": 1, "startTime": "2300", "endTime": "0700"}
            ],
        },
        "door": {
            "doors": [0, 0, 0, 0],
            "trunk": 0,
            "driverLock": 0,
            "passengerLock": 1,
        },
        "lamp": {
            "highBeam": 1,
            "lowBeam": 0,
            "positionLamp": 1,
            "leftTurn": 0,
            "rightTurn": 1,
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("car-1")
    await client.close()

    assert condition.speed_kmh == 42.5
    assert condition.gear == "D"
    assert condition.epb_status == 0
    assert condition.power_status == 2
    assert condition.vehicle_status == 1
    assert condition.engine_on is True
    assert condition.connected is True
    assert condition.climate.inside_temperature_c == 21.5
    assert condition.climate.outside_temperature_c == 18.0
    assert condition.climate.absolute_humidity == 8.4
    assert condition.climate.relative_humidity == 44.6
    assert condition.climate.inside_pm25 == 12
    assert condition.climate.air_quality_level == 3
    assert condition.climate.defrost_on is True
    assert condition.climate.fan_level is None
    assert condition.doors.hood_open is False
    assert condition.battery.dc_gun_connected is False
    assert condition.battery.ac_charge_current_a == 16.2
    assert condition.battery.charge_current_a == 16.2
    assert condition.battery.remaining_charge_time_min == 95
    assert condition.battery.charge_limit_percent == 80
    assert condition.battery.charge_schedule_enabled is True
    assert condition.battery.charge_schedule_start == "2300"
    assert condition.battery.charge_schedule_end == "0700"
    assert condition.doors.driver_locked is True
    assert condition.doors.passenger_locked is False
    assert condition.lamps.high_beam is True
    assert condition.lamps.position_lamp is True
    assert condition.lamps.right_turn is True
    assert condition.lamps.low_beam is False
    assert condition.lamps.front_fog is False
    assert condition.lamps.rear_fog is False


@pytest.mark.asyncio
async def test_get_vehicle_condition_selects_the_active_charge_plan():
    payload = {
        "vehicleStatus": {"soc": 38},
        "charge": {
            "soc": 38,
            "chargePlanList": [
                {
                    "planId": 1,
                    "isValid": 0,
                    "startSwitch": 1,
                    "endSwitch": 1,
                    "startTime": "0000",
                    "endTime": "0100",
                },
                {
                    "planId": 99,
                    "isValid": 1,
                    "startSwitch": 1,
                    "endSwitch": 1,
                    "startTime": "2300",
                    "endTime": "0700",
                },
            ],
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("car-1")
    await client.close()

    assert condition.battery.charge_plan_id == "99"
    assert condition.battery.charge_plan_valid is True
    assert condition.battery.charge_plans == payload["charge"]["chargePlanList"]
    assert condition.battery.charge_schedule_enabled is True
    assert condition.battery.charge_schedule_start == "2300"
    assert condition.battery.charge_schedule_end == "0700"


@pytest.mark.asyncio
async def test_get_vehicle_condition_uses_is_valid_for_a_disabled_plan():
    payload = {
        "vehicleStatus": {"soc": 38},
        "charge": {
            "soc": 38,
            "chargePlanList": [
                {
                    "planId": 1,
                    "isValid": 0,
                    "startSwitch": 1,
                    "endSwitch": 1,
                    "startTime": "0000",
                    "endTime": "0100",
                }
            ],
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("car-1")
    await client.close()

    assert condition.battery.charge_plan_id == "1"
    assert condition.battery.charge_plan_valid is False
    assert condition.battery.charge_schedule_enabled is False
    assert condition.battery.charge_schedule_start == "0000"
    assert condition.battery.charge_schedule_end == "0100"


@pytest.mark.asyncio
async def test_get_vehicle_condition_exposes_negative_charge_current_as_magnitude():
    payload = {
        "charge": {
            "chargeCurrent": -60.5,
            "acChargeCurrent": -16.2,
            "dcChargeCurrent": -60.5,
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("car-1")
    await client.close()

    assert condition.battery.charge_current_a == 60.5
    assert condition.battery.ac_charge_current_a == 16.2
    assert condition.battery.dc_charge_current_a == 60.5


@pytest.mark.asyncio
async def test_get_vehicle_condition_drops_the_negative_charge_current_sentinel():
    payload = {"charge": {"chargeCurrent": -2538}}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("car-1")
    await client.close()

    assert condition.battery.charge_current_a is None


@pytest.mark.asyncio
async def test_get_vehicle_condition_drops_a_phev_current_above_the_phev_ceiling():
    payload = {
        "charge": {
            "chargeStatus": 4,
            "chargeCurrent": 400,
            "acChargeCurrent": 0,
            "dcChargeCurrent": 400,
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition(
        "car-1", model_code="SC6460AAAA7HEV"
    )
    await client.close()

    assert condition.battery.charge_current_a is None
    assert condition.battery.ac_charge_current_a == 0.0
    assert condition.battery.dc_charge_current_a is None


@pytest.mark.asyncio
async def test_get_vehicle_condition_keeps_a_phev_real_current():
    payload = {
        "charge": {
            "chargeStatus": 4,
            "chargeCurrent": 200,
            "acChargeCurrent": 0,
            "dcChargeCurrent": 200,
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition(
        "car-1", model_code="SC6460AAAA7HEV"
    )
    await client.close()

    assert condition.battery.charge_current_a == 200.0
    assert condition.battery.ac_charge_current_a == 0.0
    assert condition.battery.dc_charge_current_a == 200.0


@pytest.mark.asyncio
async def test_get_vehicle_condition_keeps_a_bev_current_above_the_phev_ceiling():
    payload = {
        "charge": {
            "chargeStatus": 4,
            "chargeCurrent": 400,
            "acChargeCurrent": 0,
            "dcChargeCurrent": 400,
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition(
        "car-1", model_code="SC6464AAKBEV"
    )
    await client.close()

    assert condition.battery.charge_current_a == 400.0
    assert condition.battery.ac_charge_current_a == 0.0
    assert condition.battery.dc_charge_current_a == 400.0


@pytest.mark.asyncio
async def test_get_vehicle_condition_keeps_the_global_ceiling_without_a_model_code():
    payload = {
        "charge": {
            "chargeStatus": 4,
            "chargeCurrent": 400,
            "acChargeCurrent": 0,
            "dcChargeCurrent": 400,
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("car-1")
    await client.close()

    assert condition.battery.charge_current_a == 400.0
    assert condition.battery.ac_charge_current_a == 0.0
    assert condition.battery.dc_charge_current_a == 400.0


def test_parse_sda_rest_condition_keeps_the_non_s05_currents():
    payload = {
        **E07_SDA_CONDITION,
        "ObcChrgDcI": "8.5",
        "BcuBattI": "-8.4",
    }
    client = DeepalIntlClient.__new__(DeepalIntlClient)

    condition = client._parse_sda_rest_condition(payload, "car-1")

    assert condition.battery.charge_current_a is None
    assert condition.battery.ac_charge_current_a == 28.3
    assert condition.battery.dc_charge_current_a == 8.5


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (0, None),
        (0.0, None),
        (1, 0.1),
        (61, 6.1),
        (100, 10.0),
        (453, 45.3),
        (1000, 100.0),
        (-5, None),
        (1001, None),
        (None, None),
    ],
)
def test_parse_condition_converts_the_humidity_fixed_point_scale(raw, expected):
    client = _client(lambda request: httpx.Response(200, json={}))

    condition = client.parse_condition({"hvac": {"insideHumidity": raw}}, "car-1")

    assert condition.climate.absolute_humidity == expected
    # Without a cabin temperature the percentage cannot be derived.
    assert condition.climate.relative_humidity is None


def test_relative_humidity_requires_both_inputs():
    assert relative_humidity_from_absolute(None, 20.0) is None
    assert relative_humidity_from_absolute(11.1, None) is None
    assert relative_humidity_from_absolute(0, 20.0) is None


def test_relative_humidity_is_rounded_and_clamped():
    assert relative_humidity_from_absolute(11.1, 26.0) == 45.7
    assert relative_humidity_from_absolute(14.4, 23.0) == 70.2
    assert relative_humidity_from_absolute(100.0, 20.0) == 100.0


def test_parse_condition_converts_mqtt_humidity_exactly_once():
    client = _client(lambda request: httpx.Response(200, json={}))

    for raw, expected in ((61, 6.1), (453, 45.3), (1000, 100.0), (1001, None)):
        condition = client.parse_condition(
            normalize_s05_params({"innerHumidity": raw}), "car-1"
        )

        assert condition.climate.absolute_humidity == expected


def test_parse_condition_maps_the_vehicle_location():
    client = _client(lambda request: httpx.Response(200, json={}))

    condition = client.parse_condition(
        {"location": {"Lat": 41.65, "Lng": -0.89}}, "car-1"
    )

    assert condition.latitude == 41.65
    assert condition.longitude == -0.89


def test_parse_condition_without_location_leaves_it_unknown():
    client = _client(lambda request: httpx.Response(200, json={}))

    condition = client.parse_condition({"vehicleStatus": {}}, "car-1")

    assert condition.latitude is None
    assert condition.longitude is None


# The S05 PHEV lists its plans newest first and always keeps a default plan
# with id "1" (placeholder times). That is only known for the PHEV.
_PLAN_LIST = [
    {"planId": "1", "isValid": 0, "startTime": "0100", "endTime": "2300"},
]
_NEWEST_OFF_OLDER_ON = [
    {"planId": "300", "isValid": 0, "startTime": "0100", "endTime": "0200"},
    {"planId": "200", "isValid": 1, "startTime": "0300", "endTime": "0400"},
    {"planId": "1", "isValid": 0, "startTime": "0100", "endTime": "2300"},
]


def _plan_condition(plans, model_code):
    client = _client(lambda request: httpx.Response(200, json={}))
    return client.parse_condition(
        {"charge": {"chargePlanList": plans}},
        "car-1",
        model_code=model_code,
    )


def test_parse_condition_s05_phev_follows_the_newest_plan():
    battery = _plan_condition(_NEWEST_OFF_OLDER_ON, "SC6460AAAA7HEV").battery

    assert battery.charge_plan_id == "300"
    assert battery.charge_plan_valid is False
    assert battery.charge_schedule_enabled is False
    assert (battery.charge_schedule_start, battery.charge_schedule_end) == (
        "0100",
        "0200",
    )


def test_parse_condition_s05_phev_shows_the_times_of_an_off_plan_like_the_app():
    battery = _plan_condition(_PLAN_LIST, "SC6460AAAA7HEV").battery

    assert battery.charge_plan_id == "1"
    assert battery.charge_schedule_enabled is False
    assert (battery.charge_schedule_start, battery.charge_schedule_end) == ("0100", "2300")


# The official app writes its plan to planId 1 on the PHEV and turning it off
# only clears isValid, the times stay (live capture, PHEV SC6460AAAA7HEV).
_APP_PLAN_ON = {
    "planId": 1,
    "planType": 1,
    "isValid": 1,
    "startTime": "0300",
    "startSwitch": 1,
    "endTime": "0900",
    "endSwitch": 1,
}
_APP_PLAN_OFF = {**_APP_PLAN_ON, "isValid": 0}
_STUB = {"planId": 1, "planType": 1, "isValid": 0}


def test_parse_condition_s05_phev_uses_the_times_of_an_active_plan_1():
    battery = _plan_condition([_APP_PLAN_ON], "SC6460AAAA7HEV").battery

    assert battery.charge_plan_id == "1"
    assert battery.charge_plan_valid is True
    assert battery.charge_schedule_enabled is True
    assert (battery.charge_schedule_start, battery.charge_schedule_end) == (
        "0300",
        "0900",
    )


def test_parse_condition_s05_phev_off_plan_1_keeps_its_times():
    # Turning the plan off in the app keeps its times, and the app shows them.
    battery = _plan_condition([_APP_PLAN_OFF], "SC6460AAAA7HEV").battery

    assert battery.charge_plan_id == "1"
    assert battery.charge_plan_valid is False
    assert battery.charge_schedule_enabled is False
    assert (battery.charge_schedule_start, battery.charge_schedule_end) == ("0300", "0900")


def test_parse_condition_s05_phev_off_full_charge_plan_has_no_end():
    plan = {"planId": 1, "planType": 1, "isValid": 0, "startTime": "1402", "startSwitch": 1}
    battery = _plan_condition([plan, _APP_PLAN_OFF], "SC6460AAAA7HEV").battery

    assert battery.charge_schedule_start == "1402"
    assert battery.charge_schedule_end is None


def test_parse_condition_s05_phev_follows_the_first_entry_not_an_older_duplicate():
    # Live capture: the app wrote a "continue to full charge" plan (no end time)
    # in front of an older entry with the same id that stays isValid 1.
    full_charge = {"planId": 1, "planType": 1, "isValid": 1, "startTime": "0100", "startSwitch": 1}
    battery = _plan_condition([full_charge, _APP_PLAN_ON], "SC6460AAAA7HEV").battery

    assert battery.charge_schedule_enabled is True
    assert battery.charge_schedule_start == "0100"
    # No end time: the car charges to full, never the older entry's 09:00.
    assert battery.charge_schedule_end != "0900"
    assert battery.charge_plans == [full_charge, _APP_PLAN_ON]


def test_parse_condition_s05_phev_first_entry_off_wins_over_an_older_one_on():
    battery = _plan_condition([_STUB, _APP_PLAN_ON], "SC6460AAAA7HEV").battery

    assert battery.charge_plan_valid is False
    assert battery.charge_schedule_enabled is False


def test_parse_condition_s05_phev_with_only_a_stub_is_off_and_keeps_the_times():
    battery = _plan_condition([_STUB], "SC6460AAAA7HEV").battery

    assert battery.charge_plan_valid is False
    assert battery.charge_schedule_enabled is False
    assert battery.charge_schedule_start is None
    assert battery.charge_schedule_end is None


@pytest.mark.parametrize("model_code", ["SC6464AAKBEV", "SC6501ABABEV", None])
def test_parse_condition_other_models_keep_the_first_valid_plan(model_code):
    battery = _plan_condition(_NEWEST_OFF_OLDER_ON, model_code).battery

    assert battery.charge_plan_id == "200"
    assert battery.charge_plan_valid is True
    assert (battery.charge_schedule_start, battery.charge_schedule_end) == (
        "0300",
        "0400",
    )


@pytest.mark.parametrize("model_code", ["SC6464AAKBEV", "SC6501ABABEV", None])
def test_parse_condition_other_models_use_plan_id_1_times(model_code):
    battery = _plan_condition(_PLAN_LIST, model_code).battery

    assert battery.charge_plan_id == "1"
    assert (battery.charge_schedule_start, battery.charge_schedule_end) == (
        "0100",
        "2300",
    )


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ({"powerStatus": 2, "engineSts": 0}, True),
        ({"powerStatus": 0, "engineSts": 1}, False),
        ({"engineSts": 1}, True),
        ({"engineSts": 0}, False),
        ({}, False),
    ],
)
def test_parse_condition_ignition_prefers_power_status(status, expected):
    client = _client(lambda request: httpx.Response(200, json={}))

    condition = client.parse_condition({"vehicleStatus": status}, "car-1")

    assert condition.engine_on is expected


def test_parse_condition_maps_warnings_and_window_openings():
    client = _client(lambda request: httpx.Response(200, json={}))

    condition = client.parse_condition(
        {
            "warningLights": {
                "tpms": True,
                "battery12v": False,
                "airbag": True,
                "coolantTemperature": False,
            },
            "windowOpenings": {"frontLeft": 20, "rearRight": 92},
            "keyBatteryLow": True,
            "airRecirculation": False,
        },
        "car-1",
    )

    assert condition.warnings.tpms is True
    assert condition.warnings.battery_12v is False
    assert condition.warnings.airbag is True
    assert condition.warnings.coolant_temperature is False
    assert condition.warnings.abs is None
    assert condition.key_battery_low is True
    assert condition.air_recirculation is False
    assert condition.window_openings.front_left == 20
    assert condition.window_openings.rear_right == 92
    assert condition.window_openings.front_right is None


S07_MODEL_CODE = "C673"


def _parse_condition(raw, model_code):
    client = _client(lambda request: httpx.Response(200, json={}))
    return client.parse_condition(raw, "car-1", model_code=model_code)


def test_parse_condition_s07_maps_the_lamp_sentinel_to_unknown():
    condition = _parse_condition(
        {
            "lamp": {
                "highBeam": 3,
                "lowBeam": 1,
                "positionLamp": 1,
                "frontFoglamp": 0,
            }
        },
        S07_MODEL_CODE,
    )

    assert condition.lamps.high_beam is None
    assert condition.lamps.low_beam is True
    assert condition.lamps.position_lamp is True
    assert condition.lamps.front_fog is False
    # Absent on the S07: unknown, not off.
    assert condition.lamps.rear_fog is None
    assert condition.doors.hood_open is None
    assert condition.raw_data["lamp"]["highBeam"] == 3


@pytest.mark.parametrize("model_code", ["SC6464AAKBEV", "SC6501ABABEV", None])
def test_parse_condition_other_models_keep_the_lamp_mapping(model_code):
    condition = _parse_condition(
        {"lamp": {"highBeam": 3, "lowBeam": 0}}, model_code
    )

    assert condition.lamps.high_beam is True
    assert condition.lamps.low_beam is False


@pytest.mark.parametrize("raw", [1023, 1001, 1500])
def test_parse_condition_s07_maps_the_pm25_sentinel_to_unknown(raw):
    sentinel = _parse_condition({"hvac": {"insidePm25": raw}}, S07_MODEL_CODE)
    normal = _parse_condition({"hvac": {"insidePm25": 35}}, S07_MODEL_CODE)

    assert sentinel.climate.inside_pm25 is None
    assert normal.climate.inside_pm25 == 35


def test_parse_condition_other_models_keep_the_pm25_mapping():
    condition = _parse_condition({"hvac": {"insidePm25": 1023}}, "SC6464AAKBEV")

    assert condition.climate.inside_pm25 == 1023


def test_parse_condition_s07_maps_the_rest_opening_degrees():
    condition = _parse_condition(
        {"window": {"openDegree": [20, 0, 11, 0]}}, "C673-ASE"
    )

    assert (
        condition.window_openings.front_left,
        condition.window_openings.front_right,
        condition.window_openings.rear_left,
        condition.window_openings.rear_right,
    ) == (20, 0, 11, 0)


def test_parse_condition_s07_keeps_the_opening_degree_order():
    condition = _parse_condition(
        {"window": {"openDegree": [10, 20, 30, 40]}}, S07_MODEL_CODE
    )

    assert (
        condition.window_openings.front_left,
        condition.window_openings.front_right,
        condition.window_openings.rear_left,
        condition.window_openings.rear_right,
    ) == (10, 20, 30, 40)


def test_parse_condition_s07_without_opening_degrees_leaves_them_unknown():
    condition = _parse_condition({"window": {}}, S07_MODEL_CODE)

    assert condition.window_openings == WindowOpeningsCondition()


@pytest.mark.parametrize(
    "degrees",
    [
        [20, 0, 11],
        [20, 0, 11, 0, 5],
        [20, 0, "x", 0],
        [20, 0, None, 0],
        "20,0,11,0",
        None,
    ],
)
def test_parse_condition_s07_malformed_opening_degrees_are_unknown(degrees):
    condition = _parse_condition(
        {"window": {"openDegree": degrees}}, S07_MODEL_CODE
    )

    assert condition.window_openings == WindowOpeningsCondition()


def test_parse_condition_normalized_window_openings_win_over_rest_degrees():
    condition = _parse_condition(
        {
            "windowOpenings": {"frontLeft": 7},
            "window": {"openDegree": [20, 0, 11, 0]},
        },
        S07_MODEL_CODE,
    )

    assert condition.window_openings.front_left == 7
    assert condition.window_openings.front_right is None
    assert condition.window_openings.rear_left is None
    assert condition.window_openings.rear_right is None


def test_parse_condition_other_models_ignore_the_rest_opening_degrees():
    condition = _parse_condition(
        {"window": {"openDegree": [20, 0, 11, 0]}}, "SC6464AAKBEV"
    )

    assert condition.window_openings == WindowOpeningsCondition()


@pytest.mark.parametrize(
    ("reported", "expected"), [(12.0, 12.0), (43, 43.0), (453, 45.3), (0, None)]
)
def test_parse_condition_s07_reads_the_humidity_in_percent(reported, expected):
    condition = _parse_condition(
        {"hvac": {"insideHumidity": reported, "insideTemp": 180}}, S07_MODEL_CODE
    )

    assert condition.climate.inside_temperature_c == 18.0
    assert condition.climate.absolute_humidity is None
    assert condition.climate.relative_humidity == expected
    assert condition.raw_data["hvac"]["insideHumidity"] == reported


@pytest.mark.parametrize(
    ("gps_time", "expected"),
    [
        ("2026-01-02 03:04:05", 1767323045),
        (None, 1767323193),
    ],
)
def test_parse_condition_dates_the_position_with_its_gps_fix(gps_time, expected):
    condition = _parse_condition(
        {
            "lastUpdatedAt": 1767323193000,
            "location": {"lat": 41.65, "lng": -0.89, "gpsTime": gps_time},
        },
        S07_MODEL_CODE,
    )

    assert (condition.latitude, condition.longitude) == (41.65, -0.89)
    assert condition.location_timestamp == expected


def test_parse_condition_ignores_a_position_without_a_gps_fix():
    condition = _parse_condition(
        {
            "lastUpdatedAt": 1767323193000,
            "location": {
                "lat": 42.3167,
                "lng": -0.89,
                "gpsTime": "2000-01-01 00:00:12",
            },
        },
        S07_MODEL_CODE,
    )

    assert condition.latitude is None
    assert condition.longitude is None
    assert condition.location_timestamp is None


def test_parse_condition_without_a_position_has_no_fix_time():
    condition = _parse_condition(
        {
            "lastUpdatedAt": 1767323193000,
            "location": {"gpsTime": "2026-01-02 03:04:05"},
        },
        S07_MODEL_CODE,
    )

    assert condition.latitude is None
    assert condition.location_timestamp is None


def test_parse_condition_other_models_keep_the_humidity_mapping():
    condition = _parse_condition(
        {"hvac": {"insideHumidity": 111, "insideTemp": 260}}, "SC6464AAKBEV"
    )

    assert condition.climate.absolute_humidity == 11.1
    assert condition.climate.relative_humidity is not None


# Same shape as the Australian S07 report of 2026-12-11: car on, nothing charging.
_S07_NOT_CHARGING = {
    "charge": {
        "chargeStatus": 1,
        "chargeConStatus": 1,
        "acChargeCurrent": 0,
        "dcChargeGunConnectStatus": 1,
        "dcChargeCurrent": 5.1,
    }
}


def test_parse_condition_s07_code_one_is_not_connected():
    condition = _parse_condition(_S07_NOT_CHARGING, S07_MODEL_CODE)
    battery = condition.battery

    assert battery.charger_connected is False
    assert battery.ac_gun_connected is False
    assert battery.dc_gun_connected is False
    assert battery.dc_charge_current_a is None
    assert battery.ac_charge_current_a == 0.0
    assert battery.charging_status == "1"
    assert condition.raw_data["charge"]["dcChargeGunConnectStatus"] == 1
    assert condition.raw_data["charge"]["dcChargeCurrent"] == 5.1


def test_parse_condition_s07_ac_charge_does_not_show_a_dc_session():
    battery = _parse_condition(
        {
            "charge": {
                "chargeStatus": 6,
                "chargeConStatus": 3,
                "acChargeCurrent": 43.7,
                "dcChargeGunConnectStatus": 1,
                "dcChargeCurrent": -27.4,
            }
        },
        S07_MODEL_CODE,
    ).battery

    assert battery.charger_connected is True
    assert battery.ac_gun_connected is True
    assert battery.dc_gun_connected is False
    assert battery.ac_charge_current_a == 43.7
    # The pack current is not a DC charging current.
    assert battery.dc_charge_current_a is None


def test_parse_condition_s07_reports_a_dc_session():
    battery = _parse_condition(
        {
            "charge": {
                "chargeStatus": 6,
                "chargeConStatus": 1,
                "dcChargeGunConnectStatus": 3,
                "dcChargeCurrent": -120.5,
            }
        },
        S07_MODEL_CODE,
    ).battery

    assert battery.charger_connected is True
    assert battery.ac_gun_connected is False
    assert battery.dc_gun_connected is True
    assert battery.dc_charge_current_a == 120.5


def test_parse_condition_s07_complete_after_a_drive_is_not_connected():
    battery = _parse_condition(
        {
            "charge": {
                "chargeStatus": 0,
                "chargeConStatus": 1,
                "dcChargeGunConnectStatus": 1,
            }
        },
        S07_MODEL_CODE,
    ).battery

    assert battery.charger_connected is False


def test_parse_condition_s07_unrecognized_gun_codes_are_unknown():
    battery = _parse_condition(
        {
            "charge": {
                "chargeStatus": 2,
                "chargeConStatus": 2,
                "dcChargeGunConnectStatus": 2,
            }
        },
        S07_MODEL_CODE,
    ).battery

    assert battery.ac_gun_connected is None
    assert battery.dc_gun_connected is None
    assert battery.charger_connected is False


def test_parse_condition_s05_keeps_the_rest_dc_charging_mapping():
    battery = _parse_condition(_S07_NOT_CHARGING, "SC6464AAKBEV").battery

    assert battery.charger_connected is True
    assert battery.dc_gun_connected is True
    assert battery.dc_charge_current_a == 5.1


def test_parse_condition_gates_warnings_when_the_rest_reports_off():
    client = _client(lambda request: httpx.Response(200, json={}))

    condition = client.parse_condition(
        {
            "vehicleStatus": {"powerStatus": 0},
            "warningLights": {
                "abs": True,
                "airbag": True,
                "brake": True,
                "tpms": True,
                "coolantTemperature": True,
            },
        },
        "car-1",
    )

    assert condition.power_status == 0
    assert condition.warnings.abs is None
    assert condition.warnings.airbag is None
    assert condition.warnings.brake is None
    assert condition.warnings.tpms is None
    assert condition.warnings.coolant_temperature is None


def test_parse_condition_keeps_warnings_when_the_rest_reports_on():
    client = _client(lambda request: httpx.Response(200, json={}))

    condition = client.parse_condition(
        {
            "vehicleStatus": {"powerStatus": 2},
            "warningLights": {
                "abs": True,
                "airbag": True,
                "brake": False,
                "coolantTemperature": False,
            },
        },
        "car-1",
    )

    assert condition.warnings.abs is True
    assert condition.warnings.airbag is True
    assert condition.warnings.brake is False
    assert condition.warnings.coolant_temperature is False


def test_parse_condition_keeps_warnings_without_a_power_state():
    client = _client(lambda request: httpx.Response(200, json={}))

    condition = client.parse_condition(
        {
            "warningLights": {
                "abs": True,
                "airbag": True,
                "brake": False,
                "coolantTemperature": False,
            }
        },
        "car-1",
    )

    assert condition.warnings.abs is True
    assert condition.warnings.airbag is True
    assert condition.warnings.brake is False
    assert condition.warnings.coolant_temperature is False


@pytest.mark.asyncio
async def test_get_vehicle_condition_parked_without_gun():
    payload = {
        "charge": {
            "chargeStatus": 0,
            "chargeConStatus": 0,
            "dcChargeGunConnectStatus": 0,
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("test-car-1")
    await client.close()

    assert condition.battery.charger_connected is False
    assert condition.battery.dc_gun_connected is False


@pytest.mark.asyncio
async def test_get_vehicle_condition_maps_connected_guns():
    payload = {
        "charge": {
            "chargeStatus": 0,
            "chargeConStatus": 2,
            "dcChargeGunConnectStatus": 3,
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("test-car-1")
    await client.close()

    assert condition.battery.charger_connected is True
    assert condition.battery.dc_gun_connected is True


@pytest.mark.asyncio
async def test_get_vehicle_condition_maps_code_one_as_connected():
    payload = {
        "charge": {
            "chargeStatus": 0,
            "chargeConStatus": 1,
            "dcChargeGunConnectStatus": 1,
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("test-car-1")
    await client.close()

    assert condition.battery.charger_connected is True
    assert condition.battery.dc_gun_connected is True


@pytest.mark.asyncio
async def test_get_vehicle_condition_charging_wins_over_connection_state():
    payload = {
        "charge": {
            "chargeStatus": 2,
            "chargeConStatus": 0,
            "dcChargeGunConnectStatus": 0,
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("test-car-1")
    await client.close()

    assert condition.battery.charger_connected is True
    assert condition.battery.dc_gun_connected is False


@pytest.mark.asyncio
async def test_get_vehicle_condition_without_dc_gun_field():
    payload = {"charge": {"chargeStatus": 0}}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("test-car-1")
    await client.close()

    assert condition.battery.charger_connected is False
    assert condition.battery.dc_gun_connected is False
    assert condition.battery.ac_gun_connected is None


@pytest.mark.asyncio
async def test_get_vehicle_condition_accepts_normalized_gun_flags():
    payload = {
        "charge": {
            "chargeStatus": 2,
            "chargeConStatus": True,
            "acChargeGunConnectStatus": False,
            "dcChargeGunConnectStatus": True,
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("test-car-1")
    await client.close()

    assert condition.battery.charger_connected is True
    assert condition.battery.ac_gun_connected is False
    assert condition.battery.dc_gun_connected is True


def _command_handler(public_key, captured: dict):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == INTL_GET_SERIAL_NO:
            captured.setdefault("serial_bodies", []).append(
                json.loads(request.content)
            )
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0",
                    "data": _encrypted_serial(public_key, "SN123"),
                },
            )
        if path == INTL_GET_SECURITY_CODE_STATUS:
            captured["status_calls"] = captured.get("status_calls", 0) + 1
            return httpx.Response(200, json={"success": True, "code": "0", "data": {}})
        if path == INTL_CHECK_CONTROL_CODE:
            captured["check_calls"] = captured.get("check_calls", 0) + 1
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0",
                    "data": {"rcToken": "rc-1"},
                },
            )
        captured["path"] = path
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"success": True, "code": "0", "data": {"commandId": "cmd-1"}}
        )

    return handler


def _verify_signature(body: dict, canonical: str, public_key) -> None:
    public_key.verify(
        base64.b64decode(body["sign"]),
        canonical.encode(),
        padding.PKCS1v15(),
        hashes.SHA256(),
    )


@pytest.mark.asyncio
async def test_control_doors_payload_requires_rc_token():
    private_pem, public_key = _login_keypair()
    captured: dict = {}
    client = _client(_command_handler(public_key, captured))
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem
    client.control_pin = "1234"

    command_id = await client.control_doors("car-1", True)
    await client.close()

    assert command_id == "cmd-1"
    assert captured["path"] == INTL_CONTROL_DOORS
    body = captured["body"]
    assert body["command"] == "lock"
    assert body["open"] is True
    assert body["rcToken"] == "rc-1"
    assert body["seriralNo"] == "SN123"
    _verify_signature(
        body,
        "open=true&rcToken=rc-1&seriralNo=SN123&vehicleId=car-1",
        public_key,
    )


@pytest.mark.asyncio
async def test_control_windows_payload_omits_command():
    private_pem, public_key = _login_keypair()
    captured: dict = {}
    client = _client(_command_handler(public_key, captured))
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem
    client.rc_token = "rc-1"

    await client.control_windows("car-1", False)
    await client.close()

    assert captured["path"] == INTL_CONTROL_WINDOWS
    body = captured["body"]
    assert body["command"] == "window"
    assert body["open"] is False
    assert body["openType"] == 10
    _verify_signature(
        body,
        "open=false&openType=10&rcToken=rc-1&seriralNo=SN123&vehicleId=car-1",
        public_key,
    )


@pytest.mark.asyncio
async def test_control_trunk_payload_omits_command():
    private_pem, public_key = _login_keypair()
    captured: dict = {}
    client = _client(_command_handler(public_key, captured))
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem
    client.rc_token = "rc-1"

    await client.control_trunk("car-1", True)
    await client.close()

    assert captured["path"] == INTL_CONTROL_TRUNK
    body = captured["body"]
    assert body["command"] == "trunk"
    assert body["open"] is True
    _verify_signature(
        body,
        "open=true&rcToken=rc-1&seriralNo=SN123&vehicleId=car-1",
        public_key,
    )


@pytest.mark.asyncio
async def test_control_charge_limit_uses_serial_type_2():
    private_pem, public_key = _login_keypair()
    captured: dict = {}
    client = _client(_command_handler(public_key, captured))
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem

    await client.control_charge_limit("car-1", 80)
    await client.close()

    assert captured["serial_bodies"] == [{"type": "2"}]
    assert captured["path"] == INTL_CHARGE_PERCENTAGE
    body = captured["body"]
    assert body["chargePercentageMax"] == 80
    assert body["command"] == "charge_max"
    assert "rcToken" not in body
    _verify_signature(
        body,
        "chargePercentageMax=80&seriralNo=SN123&vehicleId=car-1",
        public_key,
    )


@pytest.mark.asyncio
async def test_control_charge_schedule_payload_uses_serial_type_2():
    private_pem, public_key = _login_keypair()
    captured: dict = {}
    client = _client(_command_handler(public_key, captured))
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem

    await client.control_charge_schedule(
        "car-1", "p1", "2300", "0700", True
    )
    await client.close()

    assert captured["serial_bodies"] == [{"type": "2"}]
    assert captured["path"] == INTL_CHARGE_MODIFY_PLAN
    body = captured["body"]
    assert body["command"] == "modify-plan"
    assert body["planId"] == "p1"
    assert body["startTime"] == "2300"
    assert body["endTime"] == "0700"
    assert body["endSwitch"] == 1
    assert body["timeZone"] == "GMT+08:00"
    _verify_signature(
        body,
        (
            "endSwitch=1&endTime=0700&planId=p1&planType=1&seriralNo=SN123"
                "&startTime=2300&timeFormat=1&timeZone=GMT+08:00&vehicleId=car-1"
        ),
        public_key,
    )


@pytest.mark.asyncio
async def test_control_flashing_honking_does_not_require_rc_token():
    private_pem, public_key = _login_keypair()
    captured: dict = {}
    client = _client(_command_handler(public_key, captured))
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem

    await client.control_flashing_honking("car-1", FLASH_HONK_FLASH_BEE)
    await client.close()

    assert "check_calls" not in captured
    assert captured["path"] == INTL_CONTROL_FLASHING_HONKING
    body = captured["body"]
    assert body["command"] == "flash_bee"
    assert body["type"] == 3
    assert "rcToken" not in body
    _verify_signature(
        body,
        "seriralNo=SN123&type=3&vehicleId=car-1",
        public_key,
    )


def test_flash_honk_action_codes_match_app_constants():
    assert FLASH_HONK_OFF == 0
    assert FLASH_HONK_FLASH == 1
    assert FLASH_HONK_BEE == 2
    assert FLASH_HONK_FLASH_BEE == 3


@pytest.mark.asyncio
async def test_control_flashing_honking_bee_and_flash_bee_types():
    private_pem, public_key = _login_keypair()
    captured: dict = {}
    client = _client(_command_handler(public_key, captured))
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem

    await client.control_flashing_honking("car-1", FLASH_HONK_BEE)
    assert captured["body"]["type"] == 2

    await client.control_flashing_honking("car-1", FLASH_HONK_FLASH_BEE)
    assert captured["body"]["type"] == 3
    await client.close()


def test_sign_payload_app_policy_excludes_sign_class_command():
    client = _client(lambda request: httpx.Response(200, json={}))
    client.private_key_pem, public_key = _login_keypair()

    signature = client.sign_payload(
        {
            "sign": "old",
            "class": "CarControlRequest.Air",
            "command": "air",
            "a": True,
            "rcToken": "",
        }
    )

    public_key.verify(
        base64.b64decode(signature),
        b"a=true&rcToken=",
        padding.PKCS1v15(),
        hashes.SHA256(),
    )


def test_sign_payload_unknown_policy_raises():
    with pytest.raises(ValueError):
        DeepalIntlClient(signing_policy="does_not_exist")


@pytest.mark.asyncio
async def test_app_signing_policy_canonical_strings_for_control_family():
    private_pem, public_key = _login_keypair()
    captured: dict = {}
    client = _client(_command_handler(public_key, captured))
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem
    client.control_pin = "1234"

    await client.control_doors("car-1", True)
    _verify_signature(
        captured["body"],
        "open=true&rcToken=rc-1&seriralNo=SN123&vehicleId=car-1",
        public_key,
    )

    await client.control_windows("car-1", False)
    _verify_signature(
        captured["body"],
        "open=false&openType=10&rcToken=rc-1&seriralNo=SN123&vehicleId=car-1",
        public_key,
    )

    await client.control_trunk("car-1", True)
    _verify_signature(
        captured["body"],
        "open=true&rcToken=rc-1&seriralNo=SN123&vehicleId=car-1",
        public_key,
    )

    await client.control_charge_limit("car-1", 80)
    assert "rcToken" not in captured["body"]
    _verify_signature(
        captured["body"],
        "chargePercentageMax=80&seriralNo=SN123&vehicleId=car-1",
        public_key,
    )

    await client.control_charge_schedule("car-1", "p1", "2300", "0700", True)
    assert "rcToken" not in captured["body"]
    _verify_signature(
        captured["body"],
        (
            "endSwitch=1&endTime=0700&planId=p1&planType=1&seriralNo=SN123"
            "&startTime=2300&timeFormat=1&timeZone=GMT+08:00&vehicleId=car-1"
        ),
        public_key,
    )
    await client.close()


@pytest.mark.asyncio
async def test_pin_free_command_omits_cached_rc_token():
    private_pem, public_key = _login_keypair()
    captured: dict = {}
    client = _client(_command_handler(public_key, captured))
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem
    client.control_pin = "1234"

    await client.control_doors("car-1", True)
    assert captured["body"]["rcToken"] == "rc-1"

    await client.control_air_conditioner("car-1", True, 22.0)
    assert "rcToken" not in captured["body"]
    _verify_signature(
        captured["body"],
        (
            "enabled=true&runTime=30&seriralNo=SN123&targetTemp=220"
            "&vehicleId=car-1&windMode=1"
        ),
        public_key,
    )

    await client.control_flashing_honking("car-1", FLASH_HONK_BEE)
    assert "rcToken" not in captured["body"]
    _verify_signature(
        captured["body"],
        "seriralNo=SN123&type=2&vehicleId=car-1",
        public_key,
    )

    await client.control_condition_inquiry("car-1")
    assert "rcToken" not in captured["body"]
    _verify_signature(
        captured["body"],
        "seriralNo=SN123&vehicleId=car-1",
        public_key,
    )
    await client.close()


@pytest.mark.asyncio
async def test_legacy_signing_policy_keeps_previous_canonical_strings():
    private_pem, public_key = _login_keypair()
    captured: dict = {}
    transport = httpx.MockTransport(_command_handler(public_key, captured))
    client = DeepalIntlClient(
        country="GB",
        device_id="test-device-id",
        signing_policy="legacy",
        httpx_client=httpx.AsyncClient(transport=transport),
    )
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem

    await client.control_air_conditioner("car-1", True, 22.0)
    _verify_signature(
        captured["body"],
        (
            "enabled=true&runTime=30&seriralNo=SN123&targetTemp=220"
            "&vehicleId=car-1&windMode=1"
        ),
        public_key,
    )

    await client.control_charge_limit("car-1", 80)
    _verify_signature(
        captured["body"],
        "chargePercentageMax=80&seriralNo=SN123&vehicleId=car-1",
        public_key,
    )

    await client.control_flashing_honking("car-1", FLASH_HONK_BEE)
    _verify_signature(
        captured["body"],
        "seriralNo=SN123&type=2&vehicleId=car-1",
        public_key,
    )
    await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("result_code", "expected_status"),
    [
        (None, CommandResultStatus.PENDING),
        (-100, CommandResultStatus.PENDING),
        (0, CommandResultStatus.SUCCESS),
        (1201, CommandResultStatus.SUCCESS),
        (1015, CommandResultStatus.ALREADY_DONE),
        (-1, CommandResultStatus.FAILED),
        (-2, CommandResultStatus.FAILED),
        (9999, CommandResultStatus.FAILED),
    ],
)
async def test_control_result_status_classifies_result_codes(
    result_code, expected_status
):
    data: dict = {"errorMsg": "boom"}
    if result_code is not None:
        data["resultCode"] = result_code

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": data})

    client = _client(handler)
    client.access_token = "test_token_123"
    result = await client.control_result_status("car-1", "cmd-1")
    await client.close()

    assert result.status is expected_status
    assert result.raw == data
    if expected_status is CommandResultStatus.FAILED:
        assert result.error_message == "boom"


OPTIONAL_COMMAND_CASES = [
    (
        "control_defrost",
        ("car-1", True),
        INTL_CONTROL_DEFROST,
        "defrost",
        {"enabled": True},
    ),
    (
        "control_seats_heat",
        ("car-1", 2, 3, 1, 0),
        INTL_CONTROL_SEATS_HEAT,
        "seats_heat",
        {
            "masterSwitch": 2,
            "masterLevel": 3,
            "copilotSwitch": 1,
        },
    ),
    (
        "control_seats_wind",
        ("car-1", 1, 2, None, None),
        INTL_CONTROL_SEATS_WIND,
        "seats_wind",
        {"masterSwitch": 1, "masterLevel": 2},
    ),
    (
        "control_steering_wheel_heat",
        ("car-1", False),
        INTL_CONTROL_STEERING_WHEEL_HEAT,
        "steering_wheel_heating",
        {"open": False},
    ),
    (
        "control_charge_plan_add",
        ("car-1", "2300", "0700", 1),
        INTL_CHARGE_ADD_PLAN,
        "add_charge_plan",
        {
            "startTime": "2300",
            "endTime": "0700",
            "endSwitch": 1,
            "planType": 1,
            "timeFormat": 1,
            "timeZone": "GMT+08:00",
        },
    ),
    (
        "control_charge_plan_delete",
        ("car-1", "plan-1"),
        INTL_CHARGE_DELETE_PLAN,
        "delete_charge_plan",
        {"planId": "plan-1"},
    ),
    (
        "control_charge_plan_validity",
        ("car-1", "plan-1", True),
        INTL_CHARGE_VALIDITY,
        "COMMAND_VALID_CHARGE_PLAN",
        {"enabled": True, "planId": "plan-1"},
    ),
    (
        "control_departure_plan_add",
        ("car-1", "0700", "1,2,3,4,5,6,7"),
        INTL_DEPARTURE_ADD_PLAN,
        "COMMAND_TRAVELPLAN_ADD",
        {
            "planType": 1,
            "startTime": "0700",
            "type": 1,
            "weeks": "1,2,3,4,5,6,7",
            "isValid": 1,
        },
    ),
    (
        "control_departure_plan_modify",
        ("car-1", 123, "0700", "1,2,3,4,5"),
        INTL_DEPARTURE_MODIFY_PLAN,
        "COMMAND_TRAVELPLAN_MODIFY_PLAN",
        {"planId": 123, "startTime": "0700", "weeks": "1,2,3,4,5"},
    ),
    (
        "control_departure_plan_delete",
        ("car-1", 123),
        INTL_DEPARTURE_DELETE,
        "COMMAND_TRAVELPLAN_DELETE",
        {"planId": 123},
    ),
    (
        "control_departure_plan_validity",
        ("car-1", 123, False),
        INTL_DEPARTURE_VALIDITY,
        "COMMAND_TRAVELPLAN_MODIFY_VALIDITY",
        {"planId": 123, "enabled": False},
    ),
    (
        "control_departure_plan_enabled",
        ("car-1", 123, True),
        INTL_DEPARTURE_ENABLED,
        "COMMAND_TRAVELPLAN_STARTSTOPPINGPLANNOW",
        {"planId": 123, "enabled": True},
    ),
    (
        "control_fota_plan",
        ("car-1", True, "1700000000000"),
        INTL_CONTROL_FOTA_PLAN,
        "COMMAND_APPOINT_UPGRADE",
        {"appointment": True, "timestamp": "1700000000000"},
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method_name", "args", "path", "command", "fields"),
    OPTIONAL_COMMAND_CASES,
)
async def test_optional_signed_commands_send_app_payload(
    method_name, args, path, command, fields
):
    private_pem, public_key = _login_keypair()
    captured: dict = {}
    client = _client(_command_handler(public_key, captured))
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem

    command_id = await getattr(client, method_name)(*args)
    await client.close()

    assert command_id == "cmd-1"
    assert captured["path"] == path
    body = captured["body"]
    assert body["command"] == command
    for key, value in fields.items():
        assert body[key] == value
    assert body["seriralNo"] == "SN123"
    assert body["vehicleId"] == "car-1"
    assert body["sign"]


@pytest.mark.asyncio
async def test_charge_plan_family_uses_serial_type_2():
    private_pem, public_key = _login_keypair()
    captured: dict = {}
    client = _client(_command_handler(public_key, captured))
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem

    await client.control_charge_plan_add("car-1", "2300", "0700", 1)
    await client.control_charge_plan_delete("car-1", "plan-1")
    await client.control_charge_plan_validity("car-1", "plan-1", True)
    await client.close()

    assert captured["serial_bodies"] == [{"type": "2"}, {"type": "2"}, {"type": "2"}]


@pytest.mark.asyncio
async def test_charge_plan_add_without_end_is_a_full_charge_plan():
    private_pem, public_key = _login_keypair()
    captured: dict = {}
    client = _client(_command_handler(public_key, captured))
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem

    await client.control_charge_plan_add("car-1", "0100", None, 0)
    await client.close()

    body = captured["body"]
    assert body["startTime"] == "0100"
    assert body["endSwitch"] == 0
    assert "endTime" not in body


@pytest.mark.asyncio
async def test_seats_heat_omits_unused_positions():
    private_pem, public_key = _login_keypair()
    captured: dict = {}
    client = _client(_command_handler(public_key, captured))
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem

    await client.control_seats_heat("car-1", master_switch=1, master_level=2)
    await client.close()

    body = captured["body"]
    assert body["command"] == "seats_heat"
    assert body["masterSwitch"] == 1
    assert body["masterLevel"] == 2
    assert "copilotSwitch" not in body
    assert "copilotLevel" not in body


@pytest.mark.asyncio
async def test_seat_off_omits_the_level():
    private_pem, public_key = _login_keypair()
    captured: dict = {}
    client = _client(_command_handler(public_key, captured))
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem

    await client.control_seats_wind("car-1", master_switch=0)
    await client.close()

    body = captured["body"]
    assert body["command"] == "seats_wind"
    assert body["masterSwitch"] == 0
    assert "masterLevel" not in body
    assert "copilotSwitch" not in body


@pytest.mark.asyncio
async def test_api_error_message_includes_gateway_code():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": False,
                "code": "HW_1_1_01_001",
                "msg": "Operation failed",
            },
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    with pytest.raises(DeepalAPIError) as err:
        await client.get_vehicles()
    await client.close()

    assert "HW_1_1_01_001" in str(err.value)
    assert err.value.code == "HW_1_1_01_001"


@pytest.mark.asyncio
async def test_condition_without_ac_status_reports_unknown_power():
    payload = {"hvac": {"remoteTemp": 250, "insideTemp": 270}}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("car-1")
    await client.close()

    assert condition.climate.power_on is None
    assert condition.climate.target_temperature_c == 25.0
    assert condition.climate.inside_temperature_c == 27.0


@pytest.mark.asyncio
async def test_out_of_range_seat_levels_are_unknown():
    payload = {
        "seat": {
            "leftFront": {"heatStatus": -1, "ventStatus": 6},
            "rightFront": {"heatStatus": 0, "ventStatus": 1},
            "leftBack": {"level": 4},
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("car-1")
    await client.close()

    assert condition.seats.front_left.heating_level is None
    assert condition.seats.front_left.ventilation_level is None
    assert condition.seats.rear_left.heating_level is None
    assert condition.seats.front_right.ventilation_level == 1


def _jwt_with_exp(exp: int) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"HS512"}').rstrip(b"=").decode()
    payload = (
        base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode())
        .rstrip(b"=")
        .decode()
    )
    return f"{header}.{payload}.signature"


@pytest.mark.asyncio
async def test_access_token_expiry_parsed_and_checked():
    client = _client(lambda request: httpx.Response(200, json={}))
    expires = int(time.time()) + 3600

    assert client._jwt_expiry("not-a-jwt") is None
    assert client._jwt_expiry(_jwt_with_exp(expires)) == expires

    client.access_token_expires_at = expires
    assert client.access_token_expires_soon(300) is False

    client.access_token_expires_at = int(time.time()) + 60
    assert client.access_token_expires_soon(300) is True

    client.access_token_expires_at = None
    assert client.access_token_expires_soon(300) is False
    await client.close()


@pytest.mark.asyncio
async def test_login_stores_access_token_expiry():
    expires = int(time.time()) + 3600

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": {"token": _jwt_with_exp(expires), "refreshToken": "r"},
            },
        )

    client = _client(handler)
    await client.login_with_email_code(EMAIL, CODE)
    await client.close()

    assert client.access_token_expires_at == expires


@pytest.mark.asyncio
async def test_diagnostic_os_version_header_override():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["xos"] = request.headers.get("x-os-version")
        return httpx.Response(200, json={"success": True, "code": "0", "data": []})

    transport = httpx.MockTransport(handler)
    client = DeepalIntlClient(
        country="ES",
        device_id="test-device-id",
        os_version="9",
        httpx_client=httpx.AsyncClient(transport=transport),
    )
    client.access_token = "test_token_123"
    await client.get_vehicles()
    await client.close()

    assert captured["xos"] == "9"


@pytest.mark.asyncio
async def test_diagnostic_app_type_and_device_type_overrides():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["apptype"] = request.headers.get("apptype")
        captured["devicetype"] = request.headers.get("devicetype")
        return httpx.Response(200, json={"success": True, "code": "0", "data": []})

    transport = httpx.MockTransport(handler)
    client = DeepalIntlClient(
        country="ES",
        device_id="test-device-id",
        app_type="iPhone",
        device_type="pixel",
        httpx_client=httpx.AsyncClient(transport=transport),
    )
    client.access_token = "test_token_123"
    await client.get_vehicles()
    await client.close()

    assert captured["apptype"] == "iPhone"
    assert captured["devicetype"] == "pixel"


@pytest.mark.asyncio
async def test_identity_header_set_on_every_request():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["headers"] = request.headers
        return httpx.Response(200, json={"success": True, "code": "0", "data": []})

    client = _client(handler)
    client.access_token = "test_token_123"
    await client.get_vehicles()
    await client.close()

    headers = captured["headers"]
    assert headers["appid"] == "ca"
    assert headers["apptype"] == "Android"
    assert headers["appversion"] == "V1.12.0"
    assert headers["deviceid"] == "test-device-id"
    assert headers["devicetype"] == "samsung"
    assert headers["selectcountry"] == "GB"
    assert headers["language"] == "en_GB"
    assert headers["accept-language"] == "en_GB"
    assert headers["x-os-version"] == "9"
    assert "X-VCS-Nonce" not in headers
    assert "X-VCS-Hu-Token" not in headers
    assert "X-Pkg-Id" not in headers


@pytest.mark.asyncio
async def test_refresh_logs_when_cac_token_not_renewed(caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"success": True, "code": "0", "data": {"token": "new_token"}},
        )

    client = _client(handler)
    client.access_token = "old_token"
    client.refresh_token = "old_refresh"

    with caplog.at_level(logging.WARNING, logger="deepal_sdk"):
        await client.refresh_tokens()
    await client.close()

    assert "did not return a new CAC token" in caplog.text


@pytest.mark.asyncio
async def test_refresh_logs_when_cac_token_renewed(caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": {"token": "new_token", "cacToken": "new_cac"},
            },
        )

    client = _client(handler)
    client.access_token = "old_token"
    client.refresh_token = "old_refresh"

    with caplog.at_level(logging.INFO, logger="deepal_sdk"):
        await client.refresh_tokens()
    await client.close()

    assert "returned a new CAC token" in caplog.text
    assert "new_cac" not in caplog.text


@pytest.mark.asyncio
async def test_refresh_kept_token_does_not_repeat_cac_warning(caplog):
    expires = int(time.time()) + 60
    token = _jwt_with_exp(expires)
    counter: dict = {}
    client = _client(_refresh_request_counter(counter, token=token))
    client.access_token = token
    client.access_token_expires_at = expires
    client.refresh_token = "old_refresh"

    with caplog.at_level(logging.WARNING, logger="deepal_sdk"):
        await client.refresh_tokens()
        await client.refresh_tokens()
    await client.close()

    assert counter["requests"] == 1
    assert "did not return a new CAC token" not in caplog.text


@pytest.mark.asyncio
async def test_forced_refresh_runs_after_a_kept_token_attempt():
    expires = int(time.time()) + 60
    token = _jwt_with_exp(expires)
    counter: dict = {}
    client = _client(_refresh_request_counter(counter, token=token))
    client.access_token = token
    client.access_token_expires_at = expires
    client.refresh_token = "old_refresh"

    await client.refresh_tokens()
    await client.refresh_tokens(force=True)
    await client.close()

    assert counter["requests"] == 2


@pytest.mark.asyncio
async def test_tsp_token_source_override():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["tsp"] = request.headers.get("X-Tsp-User-Token")
        captured["vcs"] = request.headers.get("X-VCS-User-Token")
        captured["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"success": True, "code": "0", "data": []})

    transport = httpx.MockTransport(handler)
    client = DeepalIntlClient(
        country="ES",
        device_id="test-device-id",
        tsp_token_source="cac_user_id",
        httpx_client=httpx.AsyncClient(transport=transport),
    )
    client.access_token = "test_token_123"
    client.cac_token = "cac_value"
    client.cac_user_id = "cac_user_value"
    await client.get_vehicles()
    await client.close()

    assert captured["tsp"] == "cac_user_value"
    assert captured["vcs"] == "cac_user_value"
    assert captured["auth"] == "test_token_123|cac_value"


@pytest.mark.asyncio
async def test_login_logs_session_fields_without_values(caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": {
                    "token": "SECRET_TOKEN",
                    "refreshToken": "SECRET_REFRESH",
                    "cacToken": "SECRET_CAC",
                    "caUserId": "SECRET_CA_USER",
                    "cacUserId": "SECRET_CAC_USER",
                    "userId": "SECRET_USER",
                },
            },
        )

    client = _client(handler)
    with caplog.at_level(logging.DEBUG, logger="deepal_sdk"):
        await client.login_with_email_code(EMAIL, CODE)
    await client.close()

    assert "cacToken=True" in caplog.text
    assert "caUserId=True" in caplog.text
    assert "cacUserId=True" in caplog.text
    assert "SECRET_CAC" not in caplog.text
    assert "SECRET_CA_USER" not in caplog.text


@pytest.mark.asyncio
async def test_environment_selects_regional_gateways():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = request.url
        captured["appid"] = request.headers.get("appid")
        return httpx.Response(200, json={"success": True, "code": "0", "data": []})

    transport = httpx.MockTransport(handler)
    client = DeepalIntlClient(
        country="MX",
        environment="release_znm",
        device_id="test-device-id",
        httpx_client=httpx.AsyncClient(transport=transport),
    )
    client.access_token = "test_token_123"

    assert client.ca_base_url == "https://m.mx.changanauto.link"
    await client.get_vehicles()
    await client.close()

    assert captured["url"].host == "m.mx.changanauto.link"
    assert captured["url"].path == "/intl-app-gw/intl-app-user/api/car/vehicles"
    assert captured["appid"] == "ca"


def test_supported_environments_use_the_ca_app_id():
    from deepal.endpoints import INTL_ENVIRONMENTS

    for environment in INTL_ENVIRONMENTS.values():
        expected = "changan" if environment.id == "release_ase_connect" else "ca"
        assert environment.app_id == expected


def test_unknown_environment_raises():
    with pytest.raises(ValueError):
        DeepalIntlClient(environment="does_not_exist")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "legacy",
    [
        "release_eu_mix",
        "preprod_eu",
        "release_dlt",
        "release_st",
        "release_alq",
    ],
)
async def test_removed_environments_fall_back_to_eu(legacy):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        return httpx.Response(200, json={"success": True, "code": "0", "data": {}})

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = DeepalIntlClient(environment=legacy, httpx_client=http_client)
    try:
        client.access_token = "test_token_123"
        await client.get_vehicles()
    finally:
        await client.close()
        await http_client.aclose()

    assert client.environment == "release_eu"
    assert captured["url"].startswith("https://m.iov.changanauto.com.de/intl-app-gw/")


def test_environment_labels_have_no_production_suffix():
    from deepal.endpoints import INTL_ENVIRONMENTS

    assert sorted(INTL_ENVIRONMENTS) == [
        "release_ase",
        "release_ase_connect",
        "release_eu",
        "release_znm",
    ]
    assert all("(" not in env.label for env in INTL_ENVIRONMENTS.values())


@pytest.mark.parametrize(
    ("environment", "app_id", "prefix", "sda_url"),
    [
        ("release_ase", "ca", "/appgw", "https://prod-m.sda.changanauto.sg"),
        (
            "release_ase_connect",
            "changan",
            "/ca-appgw",
            "https://prod-m.sda.changanauto.sg",
        ),
    ],
)
@pytest.mark.asyncio
async def test_asean_environments_resolve_the_app_gateways(
    environment, app_id, prefix, sda_url
):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["appid"] = request.headers.get("appid")
        return httpx.Response(200, json={"success": True, "code": "0", "data": {}})

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = DeepalIntlClient(environment=environment, httpx_client=http_client)
    try:
        assert client.base_url == "https://m.iov.changanauto.sg"
        assert client.ca_base_url == "https://ca-m.iov.changanauto.sg"
        assert client.sda_base_url == sda_url
        assert client.app_id == app_id
        client.access_token = "test_token_123"
        await client.get_vehicles()
    finally:
        await client.close()
        await http_client.aclose()

    assert captured["url"] == (
        f"https://m.iov.changanauto.sg{prefix}/intl-app-user/api/car/vehicles"
    )
    assert captured["appid"] == app_id


@pytest.mark.asyncio
async def test_timestamp_headers_are_never_sent():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["tsp"] = request.headers.get("X-Tsp-Timestamp")
        captured["vcs"] = request.headers.get("X-VCS-Timestamp")
        return httpx.Response(200, json={"success": True, "code": "0", "data": []})

    client = _client(handler)
    client.access_token = "test_token_123"
    await client.get_vehicles()
    await client.close()
    assert captured["tsp"] is None
    assert captured["vcs"] is None


@pytest.mark.asyncio
async def test_get_mqtt_config_does_not_fall_back_to_app_endpoint():
    paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(
            200,
            json={
                "success": False,
                "code": "APIGW_-1_7_01_004",
                "msg": "invalided token",
            },
        )

    client = _client(handler)
    client.access_token = "test_token_123"

    with pytest.raises(DeepalSessionInvalidated) as err:
        await client.get_mqtt_config("car-1")
    await client.close()

    assert "APIGW_-1_7_01_004" in str(err.value)
    assert len(paths) == 1
    assert paths[0].endswith("getConnConf")
    assert INTL_CA_GET_CAR_CONF_FUNC not in paths


@pytest.mark.asyncio
async def test_get_car_function_config_uses_the_app_endpoint():
    paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": {"confList": ["#driverSeatHeat"]},
            },
        )

    client = _client(handler)
    client.access_token = "test_token_123"

    data = await client.get_car_function_config("car-1")
    await client.close()

    assert data == {"confList": ["#driverSeatHeat"]}
    assert paths == [INTL_CA_GET_CAR_CONF_FUNC]


@pytest.mark.asyncio
async def test_get_mqtt_token_keeps_the_ca_error_without_an_sda_fallback():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "success": False,
                "code": "APIGW_-1_7_01_004",
                "msg": "gateway rejected the request",
            },
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    client.user_id = "user-1"

    with pytest.raises(DeepalAPIError) as err:
        await client.get_mqtt_token()
    await client.close()

    assert err.value.code == "APIGW_-1_7_01_004"
    assert len(requests) == 1
    assert requests[0].url.host == "ca-m.iov.changanauto.com.de"
    assert requests[0].url.path == INTL_CA_GET_AUTH_TOKEN


@pytest.mark.asyncio
async def test_get_mqtt_token_does_not_fallback_on_session_invalidation():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={"success": False, "msg": "invalided token"},
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    client.user_id = "user-1"

    with pytest.raises(DeepalSessionInvalidated):
        await client.get_mqtt_token()
    await client.close()

    assert len(requests) == 1
    assert requests[0].url.path == INTL_CA_GET_AUTH_TOKEN


@pytest.mark.asyncio
async def test_mqtt_fallbacks_skip_rate_limit():
    paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(
            200,
            json={"success": False, "code": "CAC_1_1_01_033", "msg": "slow down"},
        )

    client = _client(handler)
    client.access_token = "test_token_123"

    with pytest.raises(DeepalRateLimitError):
        await client.get_mqtt_config("car-1")
    await client.close()
    assert len(paths) == 1


@pytest.mark.asyncio
async def test_http_429_is_a_rate_limit_with_retry_after():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "120"}, text="<html>")

    client = _client(handler)
    client.access_token = "test_token_123"

    with pytest.raises(DeepalRateLimitError) as err:
        await client.get_vehicles()
    await client.close()

    assert err.value.status_code == 429
    assert err.value.retry_after == 120


@pytest.mark.asyncio
async def test_http_429_without_valid_retry_after():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "soon"}, json={})

    client = _client(handler)
    client.access_token = "test_token_123"

    with pytest.raises(DeepalRateLimitError) as err:
        await client.get_vehicles()
    await client.close()

    assert err.value.status_code == 429
    assert err.value.retry_after is None


@pytest.mark.asyncio
async def test_condition_request_includes_location_only_when_enabled():
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"success": True, "code": "0", "data": {}})

    client = _client(handler)
    client.access_token = "test_token_123"

    await client.get_vehicle_condition("car-1")
    assert "location" not in bodies[-1]["vechileCriteria"]

    client.location_enabled = True
    await client.get_vehicle_condition("car-1")
    assert bodies[-1]["vechileCriteria"]["location"] == "1"

    await client.close()


@pytest.mark.asyncio
async def test_mqtt_fallbacks_skip_auth_errors():
    paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(
            200,
            json={"success": False, "code": "AUTH_1_1_01_001", "msg": "auth"},
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    client.user_id = "user-1"

    with pytest.raises(DeepalAuthError):
        await client.get_mqtt_token()
    await client.close()
    assert len(paths) == 1


@pytest.mark.asyncio
async def test_tsp_headers_default_to_access_token():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["tsp"] = request.headers.get("X-Tsp-User-Token")
        captured["vcs"] = request.headers.get("X-VCS-User-Token")
        return httpx.Response(200, json={"success": True, "code": "0", "data": []})

    client = _client(handler)
    client.access_token = "test_token_123"
    client.cac_token = "test_cac_123"
    await client.get_vehicles()
    await client.close()

    assert captured["tsp"] == "test_token_123"
    assert captured["vcs"] == "test_token_123"


@pytest.mark.asyncio
async def test_tsp_headers_can_be_forced_to_cac_token():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["tsp"] = request.headers.get("X-Tsp-User-Token")
        return httpx.Response(200, json={"success": True, "code": "0", "data": []})

    transport = httpx.MockTransport(handler)
    client = DeepalIntlClient(
        country="ES",
        device_id="test-device-id",
        tsp_token_source="cac",
        httpx_client=httpx.AsyncClient(transport=transport),
    )
    client.access_token = "test_token_123"
    client.cac_token = "test_cac_123"
    await client.get_vehicles()
    await client.close()

    assert captured["tsp"] == "test_cac_123"


@pytest.mark.asyncio
async def test_managed_http_client_is_created_lazily():
    client = DeepalIntlClient(country="GB", device_id="test-device-id")
    assert client._client is None

    http_client = await client._http_client()
    assert isinstance(http_client, httpx.AsyncClient)
    assert await client._http_client() is http_client

    await client.close()
    assert http_client.is_closed


@pytest.mark.asyncio
async def test_first_request_creates_the_managed_client(monkeypatch):
    import deepal.intl as intl_module

    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        return httpx.Response(200, json={"success": True, "code": "0", "data": []})

    real_client = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        created = real_client(*args, **kwargs)
        captured["client"] = created
        return created

    monkeypatch.setattr(intl_module.httpx, "AsyncClient", factory)
    client = DeepalIntlClient(device_id="test-device-id")
    assert client._client is None
    try:
        client.access_token = "test_token_123"
        await client.get_vehicles()
        assert client._client is captured["client"]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_close_without_requests_is_a_noop():
    client = DeepalIntlClient(country="GB", device_id="test-device-id")
    await client.close()
    assert client._client is None


@pytest.mark.asyncio
async def test_injected_client_is_never_closed():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": []})

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = DeepalIntlClient(httpx_client=http_client)
    client.access_token = "test_token_123"
    try:
        await client.get_vehicles()
        await client.close()
        assert not http_client.is_closed
    finally:
        await http_client.aclose()


def test_access_token_expiry_is_computed_lazily():
    client = DeepalIntlClient(country="GB", device_id="test-device-id")
    client.access_token = _jwt_with_exp(int(time.time()) - 10)
    assert client.access_token_expires_soon() is True

    valid = DeepalIntlClient(country="GB", device_id="test-device-id")
    valid.access_token = _jwt_with_exp(int(time.time()) + 3600)
    assert valid.access_token_expires_soon() is False

    opaque = DeepalIntlClient(country="GB", device_id="test-device-id")
    opaque.access_token = "opaque-token"
    assert opaque.access_token_expires_soon() is False
    assert opaque.access_token_expires_at is None


@pytest.mark.asyncio
async def test_forced_refresh_bypasses_the_throttle_window():
    captured = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request.url.path)
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": {"token": "test_token_new", "refreshToken": "test_refresh_new"},
            },
        )

    client = _client(handler)
    client.access_token = "test_token_old"
    client.refresh_token = "test_refresh_old"
    client._last_refresh_attempt_at = time.monotonic()
    try:
        token = await client.refresh_tokens(force=True)
    finally:
        await client.close()

    assert captured == [INTL_REFRESH_TOKEN]
    assert token.access_token == "test_token_new"
    assert client.access_token == "test_token_new"


@pytest.mark.asyncio
async def test_periodic_refresh_respects_the_throttle_window():
    captured = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request.url.path)
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": {"token": "test_token_new", "refreshToken": "test_refresh_new"},
            },
        )

    client = _client(handler)
    client.access_token = _jwt_with_exp(int(time.time()) + 3600)
    client.refresh_token = "test_refresh_old"
    client._last_refresh_attempt_at = time.monotonic()
    try:
        token = await client.refresh_tokens()
    finally:
        await client.close()

    assert captured == []
    assert token.access_token == client.access_token


@pytest.mark.asyncio
async def test_check_control_code_refuses_when_no_attempts_remain():
    captured = {"paths": []}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["paths"].append(request.url.path)
        return httpx.Response(
            200,
            json={"success": True, "code": "0", "data": {"retryQuantity": 0}},
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    try:
        with pytest.raises(DeepalRateLimitError):
            await client.check_control_code("1234")
    finally:
        await client.close()

    assert captured["paths"] == [INTL_GET_SECURITY_CODE_STATUS]


@pytest.mark.asyncio
async def test_control_code_lockout_code_maps_to_rate_limit():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": False,
                "code": "HW_1_1_01_047",
                "msg": "Too many attempts. Please try again later.",
            },
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    try:
        with pytest.raises(DeepalRateLimitError) as err:
            await client.check_control_code("1234")
    finally:
        await client.close()

    assert "wait" in str(err.value).lower()
    assert "HW_1_1_01_047" in str(err.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["HW_1_1_01_073", "HW_1_1_01_074"])
async def test_control_code_state_codes_map_to_command_auth(code):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": False, "code": code, "msg": "state"})

    client = _client(handler)
    client.access_token = "test_token_123"
    try:
        with pytest.raises(DeepalCommandAuthError):
            await client.check_control_code("1234")
    finally:
        await client.close()


class _RecordingHttpxClient:
    """HTTP client double capturing the request arguments."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def request(self, **kwargs) -> httpx.Response:
        self.calls.append(kwargs)
        return httpx.Response(200, json={"success": True, "code": "0", "data": []})


@pytest.mark.asyncio
async def test_requests_pass_the_client_timeout():
    http_client = _RecordingHttpxClient()
    client = DeepalIntlClient(
        country="GB", device_id="test-device-id", httpx_client=http_client
    )
    client.access_token = "test_token_123"

    try:
        await client.get_vehicles()
    finally:
        await client.close()

    assert http_client.calls
    assert http_client.calls[0]["timeout"] == client.timeout


# SDA broker bootstrap and session (change add-sda-remote-controls).


def _sda_bootstrap_handler(captured: dict[str, Any]):
    """MockTransport handler covering the SDA bootstrap and the DID sources."""

    def handler(request: httpx.Request) -> httpx.Response:
        captured.setdefault("calls", []).append(
            {
                "method": request.method,
                "path": request.url.path,
                "host": request.url.host,
                "query": dict(request.url.params),
            }
        )
        path = request.url.path
        if path == INTL_SDA_GET_MQTT_SERVER_CONFIG:
            return httpx.Response(
                200,
                json={
                    "code": "0",
                    "data": {
                        "host": "prod-appmq.sda.changanauto.sg",
                        "port": 8883,
                        "clusterName": "APN1",
                        "authType": 2,
                    },
                },
            )
        if path == INTL_SDA_GET_AUTH_TOKEN:
            return httpx.Response(
                200, json={"code": "0", "data": {"authToken": "sda-token-123"}}
            )
        if path == INTL_CA_GET_CONN_CONF:
            return httpx.Response(
                200,
                json={
                    "code": "0",
                    "data": {
                        "mqttConnectionInfos": [
                            {
                                "clientId": "did-ca",
                                "clusterInfos": [
                                    {"brokerUrl": "ssl://ca-rtm", "brokerPort": 8883}
                                ],
                            }
                        ]
                    },
                },
            )
        if path == INTL_CA_GET_CAR_CONF_FUNC:
            return httpx.Response(
                200, json={"data": {"nodes": [{"deviceId": "did-tree"}]}}
            )
        return httpx.Response(200, json={})

    return handler


@pytest.mark.asyncio
async def test_sda_broker_config_uses_the_sda_gateway_endpoint():
    captured: dict[str, Any] = {}
    client = _client(_sda_bootstrap_handler(captured))
    client.access_token = "test_token_123"

    try:
        config = await client.get_sda_broker_config("car-1")
    finally:
        await client.close()

    call = captured["calls"][0]
    assert call["method"] == "GET"
    assert call["path"] == INTL_SDA_GET_MQTT_SERVER_CONFIG
    assert call["host"] == "sda-m.iov.changanauto.com.de"
    assert call["query"] == {"carId": "car-1"}
    assert config.usable is True
    assert config.host == "prod-appmq.sda.changanauto.sg"
    assert config.port == 8883
    assert config.cluster_name == "APN1"
    assert config.auth_type == 2


@pytest.mark.asyncio
async def test_sda_auth_token_uses_the_parameter_less_app_call():
    captured: dict[str, Any] = {}
    client = _client(_sda_bootstrap_handler(captured))
    client.access_token = "test_token_123"

    try:
        token = await client.get_sda_auth_token()
    finally:
        await client.close()

    call = captured["calls"][0]
    assert token == "sda-token-123"
    assert call["method"] == "GET"
    assert call["path"] == INTL_SDA_GET_AUTH_TOKEN
    assert call["host"] == "sda-m.iov.changanauto.com.de"
    assert call["query"] == {}


@pytest.mark.asyncio
async def test_sda_auth_token_accepts_wrapped_responses():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": {"authToken": "wrapped-token"}})

    client = _client(handler)
    client.access_token = "test_token_123"

    try:
        token = await client.get_sda_auth_token()
    finally:
        await client.close()

    assert token == "wrapped-token"


@pytest.mark.asyncio
async def test_sda_auth_token_raises_without_the_token():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": "0"})

    client = _client(handler)
    client.access_token = "test_token_123"

    try:
        with pytest.raises(DeepalAuthError):
            await client.get_sda_auth_token()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_open_sda_session_wires_bootstrap_identity_and_topics(monkeypatch):
    captured_calls: dict[str, Any] = {}
    captured: dict[str, Any] = {}

    async def fake_session(
        host, port, *, device_ids, password, topics, seconds, timeout, keepalive,
        ssl_context, login,
    ):
        captured.update(
            host=host,
            port=port,
            device_ids=tuple(device_ids),
            password=password,
            topics=tuple(topics("did-tree") if callable(topics) else topics),
            seconds=seconds,
            timeout=timeout,
            keepalive=keepalive,
            ssl_context=ssl_context,
            login=login,
        )
        return SdaSessionResult(connected=True, device_id="did-tree")

    monkeypatch.setattr("deepal.intl.sda_broker_session", fake_session)
    client = _client(_sda_bootstrap_handler(captured_calls))
    client.access_token = "test_token_123"

    try:
        result = await client.open_sda_session("car-1", seconds=0.25)
    finally:
        await client.close()

    assert result.connected is True
    assert result.device_id == "did-tree"
    assert captured["host"] == "prod-appmq.sda.changanauto.sg"
    assert captured["port"] == 8883
    assert captured["device_ids"] == ("did-ca", "did-tree")
    assert captured["password"] == "sda-token-123"
    # The topics follow the DID the broker accepted, not the first candidate.
    assert "$vdp/did-tree/car-1/server/event" in captured["topics"]
    assert "$vdp/did-tree/client/loginout" in captured["topics"]
    assert not any("did-ca" in topic for topic in captured["topics"])
    assert captured["seconds"] == 0.25
    assert captured["login"] is False
    assert captured["ssl_context"] is not None


@pytest.mark.asyncio
async def test_open_sda_session_maps_a_rejection_to_the_auth_error(monkeypatch):
    async def fake_session(host, port, **kwargs):
        return SdaSessionResult(
            connected=False,
            connack_reason=0x87,
            attempts=({"device_id": "did-ca", "connack_reason": 0x87},),
        )

    monkeypatch.setattr("deepal.intl.sda_broker_session", fake_session)
    client = _client(_sda_bootstrap_handler({}))
    client.access_token = "test_token_123"

    try:
        with pytest.raises(DeepalAuthError) as error:
            await client.open_sda_session("car-1", seconds=0.1)
    finally:
        await client.close()

    assert "135" in str(error.value)
    assert "not authorized" in str(error.value)


@pytest.mark.asyncio
async def test_open_sda_session_maps_a_transport_failure_to_connection_error(monkeypatch):
    async def fake_session(host, port, **kwargs):
        return SdaSessionResult(
            connected=False,
            attempts=({"device_id": "did-ca", "error": "OSError"},),
        )

    monkeypatch.setattr("deepal.intl.sda_broker_session", fake_session)
    client = _client(_sda_bootstrap_handler({}))
    client.access_token = "test_token_123"

    try:
        with pytest.raises(DeepalConnectionError):
            await client.open_sda_session("car-1", seconds=0.1)
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_open_sda_session_requires_a_device_did():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == INTL_SDA_GET_MQTT_SERVER_CONFIG:
            return httpx.Response(
                200,
                json={"code": "0", "data": {"host": "prod-appmq", "port": 8883}},
            )
        if request.url.path == INTL_SDA_GET_AUTH_TOKEN:
            return httpx.Response(
                200, json={"code": "0", "data": {"authToken": "sda-token-123"}}
            )
        return httpx.Response(200, json={"code": "0", "data": {}})

    client = _client(handler)
    client.access_token = "test_token_123"

    try:
        with pytest.raises(DeepalAPIError) as error:
            await client.open_sda_session("car-1", seconds=0.1)
    finally:
        await client.close()

    assert "device DID" in str(error.value)


@pytest.mark.asyncio
async def test_intl_exchange_callback_reports_rest_exchange():
    events: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "data": []})

    client = DeepalIntlClient(
        country="GB",
        language="en_GB",
        device_id="test-device-id",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        on_exchange=events.append,
    )
    client.access_token = "test_token_123"
    try:
        await client.get_vehicles()
    finally:
        await client.close()
        await client._client.aclose()

    assert len(events) == 1
    event = events[0]
    assert event["kind"] == "rest"
    assert event["client"] == "intl"
    assert event["method"] == "POST"
    assert event["path"] == "/intl-app-gw/intl-app-user/api/car/vehicles"
    assert event["status"] == 200
    assert event["response"] == {"success": True, "data": []}
    assert "authorization" in event["headers"]


@pytest.mark.asyncio
async def test_intl_exchange_callback_reports_mqtt_exchange(monkeypatch):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS)
    _install_fake_broker(monkeypatch, broker)
    events: list[dict[str, Any]] = []
    client = _client(lambda request: httpx.Response(200, json={}))
    client.user_id = "test-user-1"
    client.on_exchange = events.append

    await client._read_s05_params(
        _mqtt_config(), "test-mqtt-token", vehicle_id="car-1"
    )
    await client.close()

    names = [event.get("event") for event in events]
    assert "session_open" in names
    assert "publish" in names
    assert "receive" in names
    condition = next(
        event
        for event in events
        if event.get("event") == "publish" and event.get("stage") == "condition"
    )
    assert condition["topic"] == "$vdp/device-did/properties/get/req"
    assert condition["services"][0]["service_code"] == "car_condition"
    receive = next(
        event
        for event in events
        if event.get("event") == "receive" and event.get("stage") == "condition"
    )
    assert receive["params"]["soc"] == 71
    assert receive["decoded"] is True


def test_model_code_from_payload_reads_the_mqtt_envelope():
    assert (
        DeepalIntlClient._model_code_from_payload({"b": {"mc": "SC6460AAAA7HEV"}})
        == "SC6460AAAA7HEV"
    )
    assert (
        DeepalIntlClient._model_code_from_payload(
            {"b": {"modelCode": "SC6464AAKBEV"}}
        )
        == "SC6464AAKBEV"
    )
    assert DeepalIntlClient._model_code_from_payload({"b": {}}) is None
    assert DeepalIntlClient._model_code_from_payload({"b": None}) is None
    assert DeepalIntlClient._model_code_from_payload({}) is None


@pytest.mark.parametrize(
    "model_code", ["SC6460AAAA7HEV", "SC6464AAKBEV", None]
)
@pytest.mark.asyncio
async def test_s05_mqtt_condition_ignores_the_stale_ac_field(model_code):
    raw_params = {
        "soc": 71,
        "ChrgSts": 0,
        "acChargeGunConnectionState": 1,
        "dcChargeGunConnectionState": 0,
    }

    async def fake_config(vehicle_id: str) -> dict:
        return {}

    async def fake_token() -> str:
        return "tsp-token"

    async def fake_params(config: dict, token: str, **kwargs) -> MqttExchangeResult:
        return MqttExchangeResult(
            params=dict(raw_params),
            source="legacy-mqtt",
            variants={"legacy-mqtt": dict(raw_params)},
            model_code=model_code,
        )

    client = _client(lambda request: httpx.Response(200, json={}))
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    client.get_mqtt_config = fake_config
    client.get_mqtt_token = fake_token
    client._read_s05_params = fake_params
    condition = await client.s05_mqtt_condition("car-1")
    await client.close()

    assert condition.battery.charger_connected is False
    assert condition.battery.ac_gun_connected is False
    assert condition.battery.dc_gun_connected is False


def test_parse_condition_ignores_the_s05_rest_charge_connection():
    client = _client(lambda request: httpx.Response(200, json={}))
    raw = {
        "vehicleStatus": {"soc": 25},
        "charge": {"chargeConStatus": 3},
    }

    phev = client.parse_condition(raw, "car-1", model_code="SC6460AAAA7HEV")
    assert phev.battery.charger_connected is False
    assert phev.battery.ac_gun_connected is None
    assert phev.battery.dc_gun_connected is False
    assert phev.raw_data["charge"]["chargeConStatus"] == 3

    bev = client.parse_condition(raw, "car-1", model_code="SC6464AAKBEV")
    assert bev.battery.charger_connected is False
    assert bev.battery.ac_gun_connected is None
    assert bev.battery.dc_gun_connected is False
    assert bev.raw_data["charge"]["chargeConStatus"] == 3

    generic = client.parse_condition(raw, "car-1")
    assert generic.battery.charger_connected is True

    state_zero = client.parse_condition(
        {"charge": {"chargeStatus": 0, "chargeConStatus": True}},
        "car-1",
        model_code="SC6464AAKBEV",
    )
    assert state_zero.battery.charger_connected is False

    unknown_unplugged = client.parse_condition(
        {"charge": {"chargeStatus": 9, "chargeConStatus": False}},
        "car-1",
        model_code="SC6460AAAA7HEV",
    )
    assert unknown_unplugged.battery.charger_connected is False

    unknown_dc = client.parse_condition(
        {"charge": {"chargeStatus": 9, "chargeConStatus": True}},
        "car-1",
        model_code="SC6460AAAA7HEV",
    )
    assert unknown_dc.battery.charger_connected is True


# ---------------------------------------------------------------------------
# Live MQTT session
# ---------------------------------------------------------------------------


async def _wait_until(predicate, timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached before the timeout")


def _feed_live_report(
    broker: Any,
    *,
    car_id: str,
    request_id: str,
    params: dict[str, Any],
) -> None:
    encrypted = aes_cbc_encrypt(
        [{"service_code": "car_condition", "params": params}],
        broker.secret_key,
        request_id,
    )
    broker.reader.feed_data(
        build_publish_packet(
            "$vdp/device-did/properties/report",
            {
                "r": request_id,
                "b": {"cid": car_id},
                "rs": encrypted,
            },
        )
    )


def _feed_plain_s07_report(
    broker: Any,
    *,
    request_id: str,
    params: dict[str, Any],
    model_code: Optional[str] = "SC6471EAHBEV",
    topic: str = "$vdp/device-did/properties/report",
    sent_at: Optional[str] = None,
) -> None:
    payload: dict[str, Any] = {
        "r": request_id,
        "e": 0,
        "z": "unzip",
        "sers": [{"service_code": "car_condition", "params": params}],
    }
    if model_code:
        payload["b"] = {"mc": model_code}
    if sent_at:
        payload["dt"] = sent_at
    broker.reader.feed_data(build_publish_packet(topic, payload))


def _live_vehicle() -> Vehicle:
    return Vehicle(
        car_id="car-1",
        vin="VIN-PLACEHOLDER-1",
        series_name="S05",
        model_code="SC6464AAKBEV",
        protocol_type="MQTT",
    )


def _live_s07_vehicle() -> Vehicle:
    return Vehicle(
        car_id="car-1",
        vin="VIN-PLACEHOLDER-1",
        series_name="S07",
        model_code="SC6471EAHBEV",
        protocol_type="TLV",
    )


_THREE_DID_TOPICS = [
    {
        "msgType": "loginout",
        "pubTopics": ["$vdp/login-did/client/loginout"],
        "subTopics": ["$vdp/login-did/server/loginout"],
    },
    {
        "msgType": "properties",
        "pubTopics": ["$vdp/device-did/properties/get/req"],
        "subTopics": [
            "$vdp/device-did/properties/get/res",
            "$vdp/third-did/properties/report",
        ],
    },
    {
        "msgType": "event",
        "subTopics": ["$vdp/third-did/third-did/server/event"],
    },
]


def _three_did_handler():
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/getConnConf"):
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "000000",
                    "data": _mqtt_config(topicInfos=_THREE_DID_TOPICS),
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


def _live_session_recorder(
    monkeypatch: Any, broker: Any
) -> tuple[Any, Any, list[tuple[str, Any]]]:
    """Start a fake-broker live session that records the pushed conditions."""
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    received: list[tuple[str, Any]] = []
    session = client.create_mqtt_session(
        [_live_vehicle()],
        on_condition=lambda vehicle_id, condition: received.append(
            (vehicle_id, condition)
        ),
    )
    return client, session, received


@pytest.mark.asyncio
async def test_live_session_accumulates_partial_reports(monkeypatch):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS)
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    events: list[dict[str, Any]] = []
    client.on_exchange = events.append
    received: list[tuple[str, Any]] = []
    session = client.create_mqtt_session(
        [_live_vehicle()],
        on_condition=lambda vehicle_id, condition: received.append(
            (vehicle_id, condition)
        ),
    )
    await session.start()
    await _wait_until(lambda: session.is_connected)
    # The transport lock is released once the reader loop runs, so a one-shot
    # can acquire it and delegate instead of blocking for the whole session.
    assert client._live_mqtt_lock.locked() is False

    full = {
        **S05_BROKER_PARAMS,
        "latestDate": "2026-11-19T22:00:00Z",
        "soc": 71,
        "driverDoor": 0,
        "leftAnteriorWindowDegree": 0,
    }
    _feed_live_report(
        broker, car_id="car-1", request_id="report-1", params=full
    )
    await _wait_until(lambda: len(received) >= 1)
    assert received[-1][0] == "car-1"
    assert received[-1][1].battery.soc_percentage == 71
    assert received[-1][1].window_openings.front_left == 0

    _feed_live_report(
        broker,
        car_id="car-1",
        request_id="report-2",
        params={
            "latestDate": "2026-11-19T22:00:01Z",
            "leftAnteriorWindowDegree": 42,
        },
    )
    await _wait_until(lambda: len(received) >= 2)
    condition = received[-1][1]
    assert condition.window_openings.front_left == 42
    assert condition.battery.soc_percentage == 71
    assert condition.doors.driver_door_open is False

    assert any(
        event.get("event") == "session_state" for event in events
    )

    await session.stop()
    await client.close()
    assert session.state == "stopped"
    names = [event.get("event") for event in events]
    assert "session_open" in names
    assert "receive" in names
    assert "session_close" in names


@pytest.mark.asyncio
async def test_s07_live_push_routes_a_report_from_the_third_device_id(monkeypatch):
    broker = _FakeMqttBroker({})
    _install_fake_broker(monkeypatch, broker)
    client = _client(_three_did_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    received: list[tuple[str, Any]] = []
    session = client.create_mqtt_session(
        [_live_s07_vehicle()],
        on_condition=lambda vehicle_id, condition: received.append(
            (vehicle_id, condition)
        ),
    )
    await session.start()
    await _wait_until(lambda: session.is_connected)

    assert "$vdp/third-did/properties/report" in session.stats().subscriptions
    assert "$vdp/third-did/third-did/server/event" in session.stats().subscriptions

    broker.reader.feed_data(
        build_publish_packet(
            "$vdp/third-did/properties/report",
            {
                "r": "s07-report-1",
                "dt": "2026-12-11T10:00:00Z",
                "e": 0,
                "z": "unzip",
                "b": {"mc": "SC6471EAHBEV"},
                "sers": [
                    {
                        "service_code": "car_condition",
                        "params": {
                            "soc": 48,
                            "vehicleSpeed": 72,
                            "chargeSoc": 90,
                            "chargeStatus": 3,
                        },
                    }
                ],
            },
        )
    )
    await _wait_until(lambda: len(received) >= 1)

    vehicle_id, condition = received[-1]
    assert vehicle_id == "car-1"
    assert condition.condition_source == "mqtt-push"
    assert condition.battery.soc_percentage == 48
    assert condition.speed_kmh == 72
    assert condition.battery.charge_limit_percent == 90
    assert condition.battery.charging_status is None
    assert condition.last_updated_timestamp == 1796983200
    assert condition.mqtt_raw_data["chargeStatus"] == 3
    # The S07 live push never requests a condition or wakes the car.
    assert broker.condition_topic is None
    assert broker.wake_topic is None
    assert session.stats().reports >= 1

    await session.stop()
    await client.close()


@pytest.mark.asyncio
async def test_s07_live_session_accumulates_and_stamps_arrival_time(monkeypatch):
    broker = _FakeMqttBroker({})
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    received: list[tuple[str, Any]] = []
    session = client.create_mqtt_session(
        [_live_s07_vehicle()],
        on_condition=lambda vehicle_id, condition: received.append(
            (vehicle_id, condition)
        ),
    )
    await session.start()
    await _wait_until(lambda: session.is_connected)

    _feed_plain_s07_report(
        broker,
        request_id="s07-full",
        params={
            "soc": 48,
            "vehicleSpeed": 72,
            "chargeSoc": 90,
            "insidePm25": 35,
            "lat": 41.65,
            "lng": -0.89,
            "gpsTime": "2026-01-02 03:04:05",
        },
    )
    await _wait_until(lambda: len(received) >= 1)
    first = received[-1][1]
    assert first.last_updated_timestamp is not None
    assert abs(first.last_updated_timestamp - time.time()) < 10
    assert first.battery.soc_percentage == 48
    assert first.speed_kmh == 72
    assert first.battery.charge_limit_percent == 90
    assert first.climate.inside_pm25 == 35
    assert first.location_timestamp == 1767323045

    # A delta without a timestamp gets the arrival time and is not dropped.
    _feed_plain_s07_report(
        broker,
        request_id="s07-delta",
        params={"driverDoor": 1},
    )
    await _wait_until(lambda: len(received) >= 2)
    latest = received[-1][1]
    assert latest.battery.soc_percentage == 48
    assert latest.speed_kmh == 72
    assert latest.battery.charge_limit_percent == 90
    assert latest.doors.driver_door_open is True
    assert latest.last_updated_timestamp is not None
    assert abs(latest.last_updated_timestamp - time.time()) < 10
    # The position did not change, so it keeps the time of its own fix.
    assert (latest.latitude, latest.longitude) == (41.65, -0.89)
    assert latest.location_timestamp == 1767323045

    await session.stop()
    await client.close()


@pytest.mark.asyncio
async def test_s07_live_session_ignores_keepalive_reports(monkeypatch):
    broker = _FakeMqttBroker({})
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    received: list[tuple[str, Any]] = []
    session = client.create_mqtt_session(
        [_live_s07_vehicle()],
        on_condition=lambda vehicle_id, condition: received.append(
            (vehicle_id, condition)
        ),
    )
    await session.start()
    await _wait_until(lambda: session.is_connected)

    _feed_plain_s07_report(
        broker,
        request_id="keepalive-1",
        params={"latestDate": "2026-12-11T06:11:57Z", "connectStatus": 1},
    )
    await asyncio.sleep(0.05)
    assert received == []
    assert session.stats().pushes == 0

    _feed_plain_s07_report(
        broker,
        request_id="real-1",
        params={
            "latestDate": "2026-12-11T06:11:57Z",
            "connectStatus": 1,
            "vehicleSpeed": 0,
        },
    )
    await _wait_until(lambda: len(received) >= 1)
    assert received[-1][1].speed_kmh == 0
    assert session.stats().pushes == 1
    assert session.stats().last_push_at is not None

    await session.stop()
    await client.close()


@pytest.mark.asyncio
async def test_s07_live_accumulation_survives_a_new_context(monkeypatch):
    broker = _FakeMqttBroker({})
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    session = client.create_mqtt_session([_live_s07_vehicle()])

    contexts = await session._bootstrap_contexts()
    assert session._accumulate(
        contexts[0], {"soc": 48, "vehicleSpeed": 72}, "SC6471EAHBEV"
    )
    contexts = await session._bootstrap_contexts()
    assert contexts[0].accumulated["soc"] == 48
    assert contexts[0].accumulated["vehicleSpeed"] == 72

    await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("quiet_seconds", "kept"), [(60.0, True), (S07_LIVE_STALE_SECONDS + 1, False)]
)
async def test_s07_partial_report_does_not_repeat_old_signals(
    monkeypatch, quiet_seconds, kept
):
    _install_fake_broker(monkeypatch, _FakeMqttBroker({}))
    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    session = client.create_mqtt_session([_live_s07_vehicle()])
    context = (await session._bootstrap_contexts())[0]
    volatile = {
        "acChargeGunConnectionState": 1,
        "dcDhargeGunConnectionState": 0,
        "totalCurrent": -27.4,
        "innerHumidity": 22,
        "soc": 48,
        "lat": 41.65,
        "lng": -0.89,
    }
    session._accumulate(context, {**volatile, "trunk": 1}, "SC6471EAHBEV")

    session._accumulated_at["car-1"] -= quiet_seconds
    session._accumulate(context, {"driverDoor": 1}, "SC6471EAHBEV")

    expected = {"trunk": 1, "driverDoor": 1, **(volatile if kept else {})}
    assert context.accumulated == expected
    await client.close()


@pytest.mark.asyncio
async def test_s05_partial_report_keeps_the_signals_of_before_a_gap(monkeypatch):
    _install_fake_broker(monkeypatch, _FakeMqttBroker(S05_BROKER_PARAMS))
    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    session = client.create_mqtt_session([_live_vehicle()])
    context = (await session._bootstrap_contexts())[0]
    session._accumulate(context, {"soc": 48}, "SC6464AAKBEV")

    session._accumulated_at["car-1"] -= S07_LIVE_STALE_SECONDS + 1
    session._accumulate(context, {"driverDoor": 1}, "SC6464AAKBEV")

    assert context.accumulated == {"soc": 48, "driverDoor": 1}
    await client.close()


@pytest.mark.asyncio
async def test_s07_live_pushes_respect_the_drive_side(monkeypatch):
    broker = _FakeMqttBroker({})
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    received: list[tuple[str, Any]] = []
    vehicle = _live_s07_vehicle()
    vehicle.drive_seat_position = "RHD"
    session = client.create_mqtt_session(
        [vehicle],
        on_condition=lambda vehicle_id, condition: received.append(
            (vehicle_id, condition)
        ),
    )
    await session.start()
    await _wait_until(lambda: session.is_connected)

    _feed_plain_s07_report(
        broker,
        request_id="rhd-doors",
        params={
            "driverDoor": 1,
            "passengerDoor": 0,
            "leftRearDoor": 0,
            "rightRearDoor": 0,
        },
    )
    await _wait_until(lambda: len(received) >= 1)
    condition = received[-1][1]
    assert condition.doors.passenger_door_open is True
    assert condition.doors.driver_door_open is False

    await session.stop()
    await client.close()


def test_drop_stale_s05_light_bits_only_on_the_ready_transition():
    self_check = {
        "powerStatusFeedBack": "0",
        "brakeLightStatus": "1",
        "absLightStatus": "1",
        "tpmsLightStatus": "0",
    }

    accumulated = dict(self_check)
    assert (
        drop_stale_s05_light_bits(
            accumulated,
            {
                "latestDate": "2026-11-21T18:06:25Z",
                "powerStatusFeedBack": 2,
                "brakeLightStatus": "1",
            },
        )
        is True
    )
    # The bit the ready report carries is kept; the rest of the self-check goes.
    assert accumulated["brakeLightStatus"] == "1"
    assert "absLightStatus" not in accumulated
    assert "tpmsLightStatus" not in accumulated

    steady = {**self_check, "powerStatusFeedBack": 2}
    assert drop_stale_s05_light_bits(steady, {"powerStatusFeedBack": 2}) is False
    assert steady["brakeLightStatus"] == "1"

    off = dict(self_check)
    assert drop_stale_s05_light_bits(off, {"powerStatusFeedBack": 0}) is False
    assert off["brakeLightStatus"] == "1"


@pytest.mark.asyncio
async def test_live_session_drops_the_self_check_bits_on_ready(monkeypatch):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS)
    client, session, received = _live_session_recorder(monkeypatch, broker)
    await session.start()
    await _wait_until(lambda: session.is_connected)

    # Wake self-check: the bulbs are on while the car still reports off.
    _feed_live_report(
        broker,
        car_id="car-1",
        request_id="self-check",
        params={
            **S05_BROKER_PARAMS,
            "latestDate": "2026-11-21T18:06:25Z",
            "powerStatusFeedBack": "0",
            "brakeLightStatus": "1",
            "absLightStatus": "1",
            "aebLightStatus": "0",
        },
    )
    await _wait_until(lambda: len(received) >= 1)
    assert received[-1][1].warnings.brake is None
    assert received[-1][1].warnings.abs is None

    # One second later the power state turns ready without the light fields.
    _feed_live_report(
        broker,
        car_id="car-1",
        request_id="ready",
        params={
            "latestDate": "2026-11-21T18:06:26Z",
            "powerStatusFeedBack": 2,
            "turnLndicatorLeft": 1,
            "turnLndicatorRight": 1,
        },
    )
    await _wait_until(lambda: len(received) >= 2)
    assert received[-1][1].warnings.brake is None
    assert received[-1][1].warnings.abs is None

    # The next snapshot reads the bits healthy with the car ready.
    _feed_live_report(
        broker,
        car_id="car-1",
        request_id="correction",
        params={
            **S05_BROKER_PARAMS,
            "latestDate": "2026-11-21T18:06:31Z",
            "powerStatusFeedBack": "2",
            "brakeLightStatus": "0",
            "absLightStatus": "0",
        },
    )
    await _wait_until(lambda: len(received) >= 3)
    assert received[-1][1].warnings.brake is False
    assert received[-1][1].warnings.abs is False

    await session.stop()
    await client.close()


@pytest.mark.asyncio
async def test_live_session_keeps_a_bit_reported_ready(monkeypatch):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS)
    client, session, received = _live_session_recorder(monkeypatch, broker)
    await session.start()
    await _wait_until(lambda: session.is_connected)

    # A coherent ready report that carries the bit is a fault.
    _feed_live_report(
        broker,
        car_id="car-1",
        request_id="ready-fault",
        params={
            **S05_BROKER_PARAMS,
            "latestDate": "2026-11-21T19:00:00Z",
            "powerStatusFeedBack": "2",
            "brakeLightStatus": "1",
        },
    )
    await _wait_until(lambda: len(received) >= 1)
    assert received[-1][1].warnings.brake is True

    # A later delta without the field does not discard the reported bit.
    _feed_live_report(
        broker,
        car_id="car-1",
        request_id="delta",
        params={
            "latestDate": "2026-11-21T19:00:01Z",
            "turnLndicatorLeft": 0,
        },
    )
    await _wait_until(lambda: len(received) >= 2)
    assert received[-1][1].warnings.brake is True

    await session.stop()
    await client.close()


@pytest.mark.asyncio
async def test_live_session_condition_and_wake_correlation(monkeypatch):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS)
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    session = client.create_mqtt_session([_live_vehicle()])
    await session.start()
    await _wait_until(lambda: session.is_connected)

    condition = await session.request_condition("car-1", timeout=1.0)
    assert condition.battery.soc_percentage == 71
    assert condition.condition_source == "legacy-mqtt"

    await session.wake("car-1", timeout=1.0)

    await session.stop()
    await client.close()
    assert broker.logout_payload is not None
    assert session._task is None
    assert session._writer is None
    assert session._keepalive_task is None


@pytest.mark.asyncio
async def test_live_session_keepalive_pings_without_traffic(monkeypatch):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS)
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    client.mqtt_keepalive = 0.1
    events: list[dict[str, Any]] = []
    client.on_exchange = events.append
    session = client.create_mqtt_session(
        [_live_vehicle()],
        backoff_initial=0.01,
        backoff_max=0.02,
    )
    await session.start()
    await _wait_until(lambda: session.is_connected)
    await asyncio.sleep(2.0)
    assert broker.pings >= 1
    assert broker.close_count >= 1
    assert "PINGRESP" in (session.stats().last_error or "")
    assert any(
        event.get("event") == "timeout"
        and event.get("stage") == "live_keepalive"
        for event in events
    )
    assert any(
        event.get("event") == "session_state"
        and event.get("state") in ("backoff", "connecting")
        for event in events
    )
    await session.stop()
    await client.close()


@pytest.mark.asyncio
async def test_live_session_accepts_a_pingresp(monkeypatch):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS, reply_pingresp=True)
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    client.mqtt_keepalive = 0.1
    session = client.create_mqtt_session([_live_vehicle()])
    await session.start()
    await _wait_until(lambda: session.is_connected)
    await asyncio.sleep(0.5)

    assert broker.pings >= 1
    assert session.is_connected is True
    assert session.stats().last_error is None
    assert broker.close_count == 0

    await session.stop()
    await client.close()


@pytest.mark.asyncio
async def test_live_session_conflict_backoff(monkeypatch):
    from deepal.intl_mqtt import _SessionOutcome

    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    states: list[str] = []
    repeated: list[bool] = []
    events: list[dict[str, Any]] = []
    client.on_exchange = events.append

    def on_state(state: str, details: dict[str, Any]) -> None:
        states.append(state)
        if state == "conflict":
            repeated.append(details["repeated"])

    session = client.create_mqtt_session(
        [_live_vehicle()],
        on_state=on_state,
        backoff_initial=0.01,
        backoff_max=0.02,
        conflict_window=10.0,
        conflict_threshold=2,
        conflict_delay=0.05,
    )

    async def fake_connect():
        return _SessionOutcome(
            error=DeepalAPIError("closed"), duration=0.1, connected=True
        )

    monkeypatch.setattr(session, "_connect_once", fake_connect)
    await session.start()
    await _wait_until(lambda: len(repeated) >= 2, timeout=4.0)
    assert repeated[:2] == [False, True]
    assert any(
        event.get("event") == "session_conflict" for event in events
    )
    await session.stop()
    await client.close()


def _live_warnings(caplog) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "deepal_sdk" and record.levelno == logging.WARNING
    ]


@pytest.mark.asyncio
async def test_live_session_warns_once_about_a_failure_that_repeats(
    monkeypatch, caplog
):
    from deepal.intl_mqtt import _SessionOutcome

    caplog.set_level(logging.DEBUG, logger="deepal_sdk")
    client = _client(_mqtt_http_handler())
    refused = DeepalAPIError("refused")

    def dropped(after: float) -> _SessionOutcome:
        return _SessionOutcome(
            error=DeepalAPIError("closed"), duration=after, connected=True
        )

    outcomes = [
        refused,
        refused,
        # Neither carries a message: the type tells them apart.
        asyncio.TimeoutError(),
        ConnectionResetError(),
        # A broker that drops a working session again and again.
        dropped(after=90.0),
        dropped(after=90.0),
        refused,
        dropped(after=7200.0),
    ]
    calls: list[int] = []

    async def fake_connect():
        calls.append(1)
        outcome = (
            outcomes[len(calls) - 1] if len(calls) <= len(outcomes) else refused
        )
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    session = client.create_mqtt_session(
        [_live_s07_vehicle()], backoff_initial=0.01, backoff_max=0.02
    )
    monkeypatch.setattr(session, "_connect_once", fake_connect)
    await session.start()
    await _wait_until(lambda: len(calls) >= len(outcomes) + 3)
    await session.stop()
    await client.close()

    # Each failure once, and again after a connection that lasted.
    assert _live_warnings(caplog) == [
        f"Deepal live MQTT session error: {reason}"
        for reason in (
            "DeepalAPIError: refused",
            "TimeoutError",
            "ConnectionResetError",
            "DeepalAPIError: closed",
            "DeepalAPIError: closed",
            "DeepalAPIError: refused",
        )
    ]
    repeated = [
        record
        for record in caplog.records
        if record.levelno == logging.DEBUG
        and record.getMessage()
        == "Deepal live MQTT session error: DeepalAPIError: refused"
    ]
    assert len(repeated) >= 3


@pytest.mark.asyncio
async def test_live_session_without_a_broker_warns_once(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger="deepal_sdk")
    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    calls: list[str] = []

    async def no_config(vehicle_id: str):
        calls.append(vehicle_id)
        raise DeepalAPIError("no MQTT configuration")

    monkeypatch.setattr(client, "get_mqtt_config", no_config)
    session = client.create_mqtt_session(
        [_live_s07_vehicle()], backoff_initial=0.01, backoff_max=0.02
    )
    await session.start()
    await _wait_until(lambda: len(calls) >= 4)
    await session.stop()
    await client.close()

    assert _live_warnings(caplog) == [
        "Deepal live MQTT session error: DeepalAPIError: no MQTT configuration"
    ]


@pytest.mark.asyncio
async def test_live_session_names_every_vehicle_when_none_can_start(
    monkeypatch, caplog
):
    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"

    async def no_config(vehicle_id: str):
        raise DeepalAPIError(f"no configuration for {vehicle_id}")

    monkeypatch.setattr(client, "get_mqtt_config", no_config)
    other = _live_s07_vehicle()
    other.car_id = "car-2"
    session = client.create_mqtt_session([_live_vehicle(), other])

    for _ in range(2):
        with pytest.raises(DeepalAPIError, match="car-1"):
            await session._bootstrap_contexts()

    assert _live_warnings(caplog) == [
        f"Deepal live MQTT bootstrap failed for {car_id}: "
        f"DeepalAPIError: no configuration for {car_id}"
        for car_id in ("car-1", "car-2")
    ]
    await client.close()


@pytest.mark.asyncio
async def test_live_session_names_the_vehicle_it_leaves_out(monkeypatch, caplog):
    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    get_config = client.get_mqtt_config

    async def config_for(vehicle_id: str):
        if vehicle_id == "car-2":
            raise DeepalAPIError("no MQTT configuration")
        return await get_config(vehicle_id)

    monkeypatch.setattr(client, "get_mqtt_config", config_for)
    other = _live_s07_vehicle()
    other.car_id = "car-2"
    session = client.create_mqtt_session([_live_vehicle(), other])

    for _ in range(2):
        contexts = await session._bootstrap_contexts()
        assert [context.vehicle.car_id for context in contexts] == ["car-1"]

    assert _live_warnings(caplog) == [
        "Deepal live MQTT bootstrap failed for car-2: "
        "DeepalAPIError: no MQTT configuration"
    ]
    await client.close()


@pytest.mark.asyncio
async def test_live_session_delegates_condition_wake_and_wait():
    from deepal import VehicleCondition

    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    condition = VehicleCondition(car_id="car-1", vin="VIN-PLACEHOLDER-1")

    class FakeSession:
        is_connected = True
        is_active = True

        def __init__(self):
            self.called: list[str] = []
            self.stopped = False

        def supports(self, vehicle_id):
            return vehicle_id == "car-1"

        async def request_condition(self, vehicle_id, **kwargs):
            self.called.append("condition")
            return condition

        async def wake(self, vehicle_id, **kwargs):
            self.called.append("wake")

        async def wait_for_report(self, vehicle_id, **kwargs):
            self.called.append("wait")
            return condition

        async def stop(self):
            self.stopped = True

    session = FakeSession()
    client.mqtt_session = session

    assert await client.s05_mqtt_condition("car-1") is condition
    await client.wake_vehicle("car-1")
    assert await client.s05_wait_for_report("car-1") is condition
    assert session.called == ["condition", "wake", "wait"]

    await client.close()
    assert session.stopped is True
    assert client.mqtt_session is None


@pytest.mark.asyncio
async def test_live_session_refreshes_once_after_authentication_rejection(monkeypatch):
    from deepal.intl_mqtt import _SessionOutcome

    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    calls: list[int] = []
    refreshes: list[str] = []

    async def fake_connect():
        calls.append(1)
        if len(calls) == 1:
            raise DeepalMqttAuthRejected("rejected", reason_code=0x86)
        return _SessionOutcome(
            error=DeepalAPIError("closed"), duration=0.1, connected=True
        )

    async def fake_refresh(reason: str) -> bool:
        refreshes.append(reason)
        return True

    session = client.create_mqtt_session(
        [_live_vehicle()],
        refresh_session=fake_refresh,
        backoff_initial=0.01,
        backoff_max=0.02,
    )
    monkeypatch.setattr(session, "_connect_once", fake_connect)
    await session.start()
    await _wait_until(lambda: len(refreshes) == 1 and len(calls) >= 2)
    assert len(refreshes) == 1
    await session.stop()
    await client.close()


@pytest.mark.asyncio
async def test_live_session_covers_two_mqtt_vehicles_and_skips_sda(monkeypatch):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS)
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    vehicles = [
        _live_vehicle(),
        Vehicle(
            car_id="car-2",
            vin="VIN-PLACEHOLDER-2",
            series_name="S05",
            model_code="SC6464AAKBEV",
            protocol_type="MQTT",
        ),
        Vehicle(
            car_id="car-3",
            vin="VIN-PLACEHOLDER-3",
            series_name="E07",
            protocol_type="SDA-MQTT",
        ),
    ]
    received: list[tuple[str, Any]] = []
    session = client.create_mqtt_session(
        vehicles,
        on_condition=lambda vehicle_id, condition: received.append(
            (vehicle_id, condition)
        ),
    )
    await session.start()
    await _wait_until(lambda: session.is_connected)

    assert session.supports("car-1") is True
    assert session.supports("car-2") is True
    assert session.supports("car-3") is False

    _feed_live_report(
        broker,
        car_id="car-2",
        request_id="report-car-2",
        params={
            "latestDate": "2026-11-19T22:00:00Z",
            "soc": 55,
        },
    )
    await _wait_until(lambda: any(vehicle_id == "car-2" for vehicle_id, _ in received))
    assert received[-1][0] == "car-2"
    assert received[-1][1].battery.soc_percentage == 55

    await session.stop()
    await client.close()


@pytest.mark.asyncio
async def test_live_session_condition_request_resolves_with_an_async_report(monkeypatch):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS, condition_sequence=[])
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    session = client.create_mqtt_session([_live_vehicle()])
    await session.start()
    await _wait_until(lambda: session.is_connected)

    pending = asyncio.create_task(
        session.request_condition("car-1", timeout=2.0)
    )
    await asyncio.sleep(0.1)
    _feed_live_report(
        broker,
        car_id="car-1",
        request_id="async-report",
        params={
            **S05_BROKER_PARAMS,
            "latestDate": "2026-11-19T22:00:00Z",
            "soc": 66,
        },
    )
    condition = await pending
    assert condition.battery.soc_percentage == 66

    await session.stop()
    await client.close()


@pytest.mark.asyncio
async def test_live_session_second_authentication_rejection_does_not_refresh_again(
    monkeypatch,
):
    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    calls: list[int] = []
    refreshes: list[str] = []

    async def fake_connect():
        calls.append(1)
        raise DeepalMqttAuthRejected("rejected", reason_code=0x87)

    async def fake_refresh(reason: str) -> bool:
        refreshes.append(reason)
        return True

    session = client.create_mqtt_session(
        [_live_vehicle()],
        refresh_session=fake_refresh,
        backoff_initial=0.01,
        backoff_max=0.02,
    )
    monkeypatch.setattr(session, "_connect_once", fake_connect)
    await session.start()
    await _wait_until(lambda: len(refreshes) == 1 and len(calls) >= 2)
    await asyncio.sleep(0.05)
    assert len(refreshes) == 1
    await session.stop()
    await client.close()


@pytest.mark.asyncio
async def test_live_session_refreshes_on_ca_gateway_token_rejection(monkeypatch):
    from deepal.intl_mqtt import _SessionOutcome

    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    calls: list[int] = []
    refreshes: list[str] = []

    async def fake_connect():
        calls.append(1)
        if len(calls) == 1:
            raise DeepalAPIError(
                "rejected", code="APIGW_-1_7_01_004"
            )
        return _SessionOutcome(
            error=DeepalAPIError("closed"), duration=0.1, connected=True
        )

    async def fake_refresh(reason: str) -> bool:
        refreshes.append(reason)
        return True

    session = client.create_mqtt_session(
        [_live_vehicle()],
        refresh_session=fake_refresh,
        backoff_initial=0.01,
        backoff_max=0.02,
    )
    monkeypatch.setattr(session, "_connect_once", fake_connect)
    await session.start()
    await _wait_until(lambda: len(refreshes) == 1 and len(calls) >= 2)
    assert len(refreshes) == 1
    await session.stop()
    await client.close()


@pytest.mark.asyncio
async def test_live_session_drops_a_stale_report(monkeypatch):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS)
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    received: list[Any] = []
    session = client.create_mqtt_session(
        [_live_vehicle()],
        on_condition=lambda vehicle_id, condition: received.append(condition),
    )
    await session.start()
    await _wait_until(lambda: session.is_connected)

    _feed_live_report(
        broker,
        car_id="car-1",
        request_id="report-new",
        params={
            **S05_BROKER_PARAMS,
            "latestDate": "2026-11-19T22:00:00Z",
            "soc": 71,
        },
    )
    await _wait_until(lambda: len(received) == 1)
    assert received[0].condition_source == "mqtt-push"
    _feed_live_report(
        broker,
        car_id="car-1",
        request_id="report-stale",
        params={
            "latestDate": "2026-11-19T21:00:00Z",
            "soc": 10,
        },
    )
    await asyncio.sleep(0.05)
    assert len(received) == 1
    assert received[0].battery.soc_percentage == 71

    _feed_live_report(
        broker,
        car_id="car-1",
        request_id="report-newer",
        params={
            "latestDate": "2026-11-19T23:00:00Z",
            "soc": 72,
        },
    )
    await _wait_until(lambda: len(received) == 2)
    assert received[-1].battery.soc_percentage == 72

    await session.stop()
    await client.close()


@pytest.mark.asyncio
async def test_live_session_does_not_publish_a_solicited_condition(monkeypatch):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS)
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    received: list[Any] = []
    session = client.create_mqtt_session(
        [_live_vehicle()],
        on_condition=lambda vehicle_id, condition: received.append(condition),
    )
    await session.start()
    await _wait_until(lambda: session.is_connected)

    condition = await session.request_condition("car-1", timeout=1.0)

    assert condition.condition_source == "legacy-mqtt"
    assert received == []
    assert session.stats().reports == 1

    await session.stop()
    await client.close()


@pytest.mark.asyncio
async def test_live_session_without_a_login_secret_never_reports_connected(
    monkeypatch,
):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS, secret_key="")
    _install_fake_broker(monkeypatch, broker)
    monkeypatch.setattr(intl_module, "MQTT_EXCHANGE_TIMEOUT", 0.2)
    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    session = client.create_mqtt_session(
        [_live_vehicle()],
        backoff_initial=0.01,
        backoff_max=0.02,
    )
    await session.start()
    await _wait_until(lambda: session.stats().last_error is not None)
    await asyncio.sleep(0.1)
    assert session.is_connected is False
    assert session.stats().connects == 0
    assert "secret key" in (session.stats().last_error or "")
    await session.stop()
    await client.close()


@pytest.mark.asyncio
async def test_condition_falls_back_to_one_shot_when_the_session_is_in_backoff():
    from deepal import VehicleCondition

    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    expected = VehicleCondition(car_id="car-1", vin="VIN-PLACEHOLDER-1")

    class BackoffSession:
        is_connected = False
        is_connecting = False
        is_active = True
        state = "backoff"

        @staticmethod
        def supports(vehicle_id: str) -> bool:
            return vehicle_id == "car-1"

        async def wait_connected(self, timeout: float) -> bool:
            return False

        async def request_condition(self, vehicle_id: str, **kwargs: Any) -> Any:
            raise AssertionError("a reconnecting session must not be used")

    client.mqtt_session = BackoffSession()

    async def fake_locked(vehicle_id: str, vin: Any = None, *, sda: bool = False):
        assert sda is False
        return expected

    client._s05_mqtt_condition_locked = fake_locked
    assert await client.s05_mqtt_condition("car-1") is expected


@pytest.mark.asyncio
async def test_condition_waits_for_a_connecting_session_and_delegates():
    from deepal import VehicleCondition

    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    expected = VehicleCondition(car_id="car-1", vin="VIN-PLACEHOLDER-1")
    calls: list[str] = []

    class ConnectingSession:
        is_connected = False
        is_connecting = True
        is_active = True
        state = "connecting"

        @staticmethod
        def supports(vehicle_id: str) -> bool:
            return vehicle_id == "car-1"

        async def wait_connected(self, timeout: float) -> bool:
            self.is_connected = True
            self.is_connecting = False
            return True

        async def request_condition(self, vehicle_id: str, **kwargs: Any) -> Any:
            calls.append(vehicle_id)
            return expected

    client.mqtt_session = ConnectingSession()
    assert await client.s05_mqtt_condition("car-1") is expected
    assert calls == ["car-1"]


@pytest.mark.asyncio
async def test_live_session_filters_duplicates_and_routes_events_and_unknown_vehicles(
    monkeypatch,
):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS)
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    events: list[dict[str, Any]] = []
    received: list[Any] = []
    session = client.create_mqtt_session(
        [_live_vehicle()],
        on_condition=lambda vehicle_id, condition: received.append(condition),
        on_event=lambda vehicle_id, event: events.append(event),
    )
    await session.start()
    await _wait_until(lambda: session.is_connected)

    full = {
        **S05_BROKER_PARAMS,
        "latestDate": "2026-11-19T22:00:00Z",
        "soc": 71,
    }
    _feed_live_report(
        broker, car_id="car-1", request_id="report-1", params=full
    )
    await _wait_until(lambda: len(received) == 1)

    # Same timestamp and the same parameters: an exact duplicate is ignored.
    _feed_live_report(
        broker,
        car_id="car-1",
        request_id="report-2",
        params=dict(full),
    )
    await asyncio.sleep(0.05)
    assert len(received) == 1

    # Same timestamp but a new fragment: the car splits a snapshot into
    # several messages that share one second, so it must be merged.
    _feed_live_report(
        broker,
        car_id="car-1",
        request_id="report-2b",
        params={"latestDate": "2026-11-19T22:00:00Z", "passengerDoor": 1},
    )
    await _wait_until(lambda: len(received) == 2)
    assert received[-1].doors.passenger_door_open is True

    # Unknown vehicle: counted as dropped, never emitted.
    _feed_live_report(
        broker,
        car_id="car-unknown",
        request_id="report-3",
        params={"latestDate": "2026-11-19T23:00:00Z", "soc": 50},
    )
    await asyncio.sleep(0.05)
    assert all(condition.car_id == "car-1" for condition in received)

    # An event topic reaches the event callback.
    encrypted = aes_cbc_encrypt(
        [{"service_code": "event", "params": {"kind": "test"}}],
        broker.secret_key,
        "event-1",
    )
    broker.reader.feed_data(
        build_publish_packet(
            "$vdp/device-did/events/up",
            {"r": "event-1", "b": {"cid": "car-1"}, "rs": encrypted},
        )
    )
    await _wait_until(lambda: len(events) == 1)

    # The configuration fallback topic also reaches the event callback.
    encrypted_server = aes_cbc_encrypt(
        [{"service_code": "event", "params": {"kind": "server"}}],
        broker.secret_key,
        "event-2",
    )
    broker.reader.feed_data(
        build_publish_packet(
            "$vdp/device-did/server/event",
            {"r": "event-2", "b": {"cid": "car-1"}, "rs": encrypted_server},
        )
    )
    await _wait_until(lambda: len(events) == 2)

    # An undecryptable report is dropped, not raised.
    broker.reader.feed_data(
        build_publish_packet(
            "$vdp/device-did/properties/report",
            {"r": "broken", "b": {"cid": "car-1"}, "rs": "not-base64"},
        )
    )
    await asyncio.sleep(0.05)
    assert session.stats().dropped >= 2

    await session.stop()
    await client.close()


@pytest.mark.asyncio
async def test_live_session_condition_timeout_clears_the_pending_request(monkeypatch):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS, condition_sequence=[])
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    session = client.create_mqtt_session([_live_vehicle()])
    await session.start()
    await _wait_until(lambda: session.is_connected)

    with pytest.raises(DeepalAPIError):
        await session.request_condition("car-1", timeout=0.05)

    assert session._pending == {}
    await session.stop()
    await client.close()


@pytest.mark.asyncio
async def test_live_session_wait_ignores_a_response_without_a_timestamp(monkeypatch):
    broker = _FakeMqttBroker(
        S05_BROKER_PARAMS,
        condition_sequence=[
            {"service_code": "car_condition", "params": {"soc": 55}}
        ],
    )
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    session = client.create_mqtt_session([_live_vehicle()])
    await session.start()
    await _wait_until(lambda: session.is_connected)

    result = await session.wait_for_report(
        "car-1", previous_timestamp=1000, interval=0.01, timeout=0.15
    )

    assert result is None
    await session.stop()
    await client.close()


def test_live_session_types_are_public():
    assert DeepalIntlMqttSession.__name__ == "DeepalIntlMqttSession"
    assert MqttSessionState.CONNECTED.value == "connected"
    assert MqttSessionStats().state == "stopped"


@pytest.mark.asyncio
async def test_live_session_stop_fails_a_pending_condition_request(monkeypatch):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS, condition_sequence=[])
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    session = client.create_mqtt_session([_live_vehicle()])
    await session.start()
    await _wait_until(lambda: session.is_connected)

    pending = asyncio.create_task(
        session.request_condition("car-1", timeout=5.0)
    )
    await asyncio.sleep(0.05)
    await session.stop()

    with pytest.raises(DeepalAPIError):
        await pending
    assert session._pending == {}


@pytest.mark.asyncio
async def test_live_session_translates_a_write_failure(monkeypatch):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS)
    _install_fake_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    session = client.create_mqtt_session([_live_vehicle()])
    await session.start()
    await _wait_until(lambda: session.is_connected)

    async def fail_write(data: bytes) -> None:
        raise ConnectionResetError("peer reset")

    monkeypatch.setattr(session, "_write", fail_write)
    with pytest.raises(DeepalAPIError):
        await session.request_condition("car-1", timeout=1.0)

    await session.stop()
    await client.close()


@pytest.mark.asyncio
async def test_live_session_detects_a_competing_client_with_a_doubling_delay(
    monkeypatch,
):
    from deepal.intl_mqtt import _SessionOutcome

    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    conflicts: list[int] = []

    def on_state(state: str, details: dict[str, Any]) -> None:
        if state == "conflict":
            conflicts.append(details["short_lived"])

    session = client.create_mqtt_session(
        [_live_vehicle()],
        on_state=on_state,
        backoff_initial=0.01,
        backoff_max=0.02,
        conflict_delay=0.05,
    )
    durations = iter((5.0, 10.0, 20.0))

    async def fake_connect():
        return _SessionOutcome(
            error=DeepalAPIError("closed"),
            duration=next(durations, 61.0),
            connected=True,
        )

    monkeypatch.setattr(session, "_connect_once", fake_connect)
    await session.start()
    await _wait_until(lambda: bool(conflicts), timeout=4.0)
    assert conflicts[0] == 3
    await session.stop()
    await client.close()


# --- harden-mqtt-sessions -------------------------------------------------


def _feed_plain_live_report(
    broker: Any, params: dict[str, Any], *, request_id: str = "push"
) -> None:
    broker.reader.feed_data(
        build_publish_packet(
            "$vdp/device-did/properties/report",
            {
                "r": request_id,
                "e": 0,
                "b": {"cid": "car-1"},
                "sers": [{"service_code": "car_condition", "params": params}],
            },
        )
    )


def _install_reconnecting_broker(monkeypatch, broker: _FakeMqttBroker) -> None:
    """Give every connection a fresh stream on the same fake broker."""

    async def fake_open_connection(host, port, *, ssl=None, server_hostname=None):
        broker.reader = asyncio.StreamReader()
        return broker.reader, broker

    monkeypatch.setattr(asyncio, "open_connection", fake_open_connection)


@pytest.mark.asyncio
async def test_get_car_function_config_keeps_a_list_tree():
    calls: list[str] = []
    nodes = [
        {
            "id": "1",
            "parentId": "0",
            "applicationFuncCode": "#carCondition",
            "deviceId": "did-x",
        }
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json={"success": True, "code": "0", "data": nodes})

    client = _client(handler)
    client.access_token = "test_token_123"
    tree = await client.get_car_function_config("car-1")
    await client.close()

    assert tree == {"functionList": nodes}
    assert len(calls) == 1
    assert sda_condition_plan({"functionConfig": tree}).device_did == "did-x"


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["get_car_function_config", "get_sda_vehicle_condition"])
async def test_sda_fallback_loops_stop_on_a_rate_limit(method):
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(
            200,
            json={"success": False, "code": "CAC_1_1_01_033", "msg": "slow down"},
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    with pytest.raises(DeepalRateLimitError):
        await getattr(client, method)("car-1")
    await client.close()

    assert len(paths) == 1


@pytest.mark.asyncio
async def test_open_sda_session_maps_other_rejections_to_a_connection_error(monkeypatch):
    async def fake_session(host, port, **kwargs):
        return SdaSessionResult(connected=False, connack_reason=0x88)

    monkeypatch.setattr("deepal.intl.sda_broker_session", fake_session)
    client = _client(_sda_bootstrap_handler({}))
    client.access_token = "test_token_123"
    try:
        with pytest.raises(DeepalConnectionError) as error:
            await client.open_sda_session("car-1", seconds=0.1)
    finally:
        await client.close()

    assert not isinstance(error.value, DeepalAuthError)


@pytest.mark.asyncio
async def test_open_sda_session_maps_a_broker_close_to_a_connection_error(monkeypatch):
    async def fake_session(host, port, **kwargs):
        raise asyncio.IncompleteReadError(b"", 2)

    monkeypatch.setattr("deepal.intl.sda_broker_session", fake_session)
    client = _client(_sda_bootstrap_handler({}))
    client.access_token = "test_token_123"
    try:
        with pytest.raises(DeepalConnectionError):
            await client.open_sda_session("car-1", seconds=0.1)
    finally:
        await client.close()


def test_s05_rest_waiting_for_schedule_reads_as_connected():
    client = DeepalIntlClient.__new__(DeepalIntlClient)
    for model_code in ("SC6464AAKBEV", "SC6460AAAA7HEV"):
        condition = client.parse_condition(
            {"charge": {"chargeStatus": 8, "chargeConStatus": 3}},
            "car-1",
            model_code=model_code,
        )
        assert condition.battery.charger_connected is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_params",
    [
        {"lastUpdatedTime": float("nan"), "soc": 40},
        {"lfTyrePressure": 10**400, "soc": 40},
    ],
)
async def test_live_session_survives_an_unparseable_report(monkeypatch, bad_params):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS)
    _install_reconnecting_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    pushed: list[Optional[int]] = []
    session = client.create_mqtt_session(
        [_live_vehicle()],
        on_condition=lambda _car, condition: pushed.append(
            condition.battery.soc_percentage
        ),
    )
    await session.start()
    await _wait_until(lambda: session.is_connected)

    _feed_plain_live_report(broker, bad_params)
    await asyncio.sleep(0.1)
    _feed_plain_live_report(broker, {"soc": 41})
    await _wait_until(lambda: 41 in pushed)

    assert session.stats().connects == 1
    assert session.is_connected
    await session.stop()
    await client.close()


@pytest.mark.asyncio
async def test_live_session_survives_a_corrupt_gzip_report(monkeypatch):
    import gzip

    broker = _FakeMqttBroker(S05_BROKER_PARAMS)
    _install_reconnecting_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    session = client.create_mqtt_session([_live_vehicle()])
    await session.start()
    await _wait_until(lambda: session.is_connected)

    from cryptography.hazmat.primitives import padding as sym_padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    compressed = gzip.compress(
        json.dumps([{"service_code": "car_condition", "params": {"soc": 50}}]).encode()
    )
    padder = sym_padding.PKCS7(128).padder()
    data = padder.update(base64.b64encode(compressed[:-12])) + padder.finalize()
    encryptor = Cipher(
        algorithms.AES(broker.secret_key.encode()),
        modes.CBC(hashlib.md5(b"r1").digest()),
    ).encryptor()
    truncated = base64.b64encode(encryptor.update(data) + encryptor.finalize()).decode()
    broker.reader.feed_data(
        build_publish_packet(
            "$vdp/device-did/properties/report",
            {"r": "r1", "b": {"cid": "car-1"}, "sers": truncated},
        )
    )
    _feed_plain_live_report(broker, {"soc": 41})
    await _wait_until(lambda: session.stats().pushes >= 1)

    assert session.stats().connects == 1
    await session.stop()
    await client.close()


@pytest.mark.asyncio
async def test_live_session_acknowledges_a_qos1_payload_that_is_not_json(monkeypatch):
    from deepal.mqtt import mqtt_remaining_length, mqtt_string

    broker = _FakeMqttBroker(S05_BROKER_PARAMS)
    _install_reconnecting_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    session = client.create_mqtt_session([_live_vehicle()])
    await session.start()
    await _wait_until(lambda: session.is_connected)

    body = mqtt_string("$vdp/device-did/properties/report") + b"\x00\x07\x00\x01\x02binary"
    broker.reader.feed_data(bytes([0x32]) + mqtt_remaining_length(len(body)) + body)
    await _wait_until(lambda: b"\x40\x04\x00\x07\x00\x00" in broker.writes)

    assert session.is_connected
    await session.stop()
    await client.close()


@pytest.mark.asyncio
async def test_live_session_drops_an_older_report_after_a_reconnect(monkeypatch):
    broker = _FakeMqttBroker(S05_BROKER_PARAMS)
    _install_reconnecting_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    pushed: list[Optional[int]] = []
    session = client.create_mqtt_session(
        [_live_vehicle()],
        on_condition=lambda _car, condition: pushed.append(
            condition.battery.soc_percentage
        ),
        backoff_initial=0.05,
        backoff_max=0.05,
    )
    await session.start()
    await _wait_until(lambda: session.is_connected)
    _feed_plain_live_report(broker, {"lastUpdatedTime": 2_000_000, "soc": 50})
    await _wait_until(lambda: pushed == [50])

    broker.reader.feed_eof()
    await _wait_until(lambda: session.stats().connects == 2 and session.is_connected)
    _feed_plain_live_report(broker, {"lastUpdatedTime": 1_000_000, "soc": 40})
    _feed_plain_live_report(broker, {"lastUpdatedTime": 3_000_000, "soc": 60})
    await _wait_until(lambda: 60 in pushed)

    assert 40 not in pushed
    await session.stop()
    await client.close()


@pytest.mark.asyncio
async def test_live_session_waits_for_a_snapshot_before_a_push_answers_a_poll(
    monkeypatch,
):
    class _SilentConditionBroker(_FakeMqttBroker):
        def _on_publish(self, first: int, body: bytes) -> None:
            if b"properties/get/req" in body:
                topic, payload, _packet_id = parse_publish(first, body)
                self.condition_payload = payload
                return
            super()._on_publish(first, body)

    broker = _SilentConditionBroker(S05_BROKER_PARAMS)
    _install_reconnecting_broker(monkeypatch, broker)
    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    session = client.create_mqtt_session([_live_vehicle()])
    await session.start()
    await _wait_until(lambda: session.is_connected)

    pending = asyncio.create_task(session.request_condition("car-1", timeout=2.0))
    await _wait_until(lambda: broker.condition_payload is not None)
    _feed_live_report(
        broker, car_id="car-1", request_id="push", params={"driverDoor": 1}
    )
    await asyncio.sleep(0.1)
    assert not pending.done()

    broker._feed_condition_response()
    condition = await pending
    assert condition.battery.soc_percentage == 71
    await session.stop()
    await client.close()


def _two_car_handler():
    def topics(device: str) -> list[dict[str, Any]]:
        return [
            {
                "msgType": "loginout",
                "pubTopics": ["$vdp/acct-did/client/loginout"],
                "subTopics": ["$vdp/acct-did/server/loginout"],
            },
            {
                "msgType": "properties",
                "pubTopics": [f"$vdp/{device}/properties/get/req"],
                "subTopics": [
                    f"$vdp/{device}/properties/get/res",
                    f"$vdp/{device}/properties/report",
                ],
            },
        ]

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/getConnConf"):
            car = json.loads(request.content)["carId"]
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0",
                    "data": _mqtt_config(topicInfos=topics(f"dev-{car}")),
                },
            )
        if path.endswith("/getAuthTokenByUserId"):
            return httpx.Response(
                200, json={"success": True, "code": "0", "data": {"authToken": "x"}}
            )
        return httpx.Response(200, json={"success": True, "code": "0", "data": {}})

    return handler


@pytest.mark.asyncio
async def test_live_session_routes_a_response_by_its_pending_request(monkeypatch):
    from deepal.mqtt import aes_cbc_encrypt as encrypt

    class _TwoCarBroker(_FakeMqttBroker):
        def write(self, data: bytes) -> None:
            if data[0] == 0x82:
                self.writes.append(data)
                _first, body = _split_mqtt_packet(data)
                self.reader.feed_data(b"\x90\x04" + body[:2] + b"\x00\x01")
                return
            super().write(data)

        def _on_publish(self, first: int, body: bytes) -> None:
            topic, payload, _packet_id = parse_publish(first, body)
            if "properties/get/req" in topic:
                request_id = payload["r"]
                encrypted = encrypt(
                    [
                        {
                            "service_code": "car_condition",
                            "params": {**S05_BROKER_PARAMS, "soc": 99},
                        }
                    ],
                    self.secret_key,
                    request_id,
                )
                # No ``cid``; ``did`` is the login DID every car shares.
                self.reader.feed_data(
                    build_publish_packet(
                        topic.replace("/req", "/res"),
                        {"r": request_id, "did": "acct-did", "rs": encrypted},
                    )
                )
                return
            super()._on_publish(first, body)

    def vehicle(car_id: str) -> Vehicle:
        return Vehicle(
            car_id=car_id,
            vin="VIN-PLACEHOLDER-1",
            series_name="S05",
            model_code="SC6464AAKBEV",
            protocol_type="MQTT",
        )

    broker = _TwoCarBroker({})
    _install_reconnecting_broker(monkeypatch, broker)
    client = _client(_two_car_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    pushed: list[str] = []
    session = client.create_mqtt_session(
        [vehicle("car-1"), vehicle("car-2")],
        on_condition=lambda car, _condition: pushed.append(car),
    )
    await session.start()
    await _wait_until(lambda: session.is_connected)

    condition = await session.request_condition("car-2", timeout=1.0)

    assert condition.car_id == "car-2"
    assert condition.battery.soc_percentage == 99
    assert pushed == []
    assert session._contexts["car-1"].accumulated == {}
    await session.stop()
    await client.close()


@pytest.mark.asyncio
async def test_live_session_conflict_counts_only_recent_short_sessions(monkeypatch):
    from deepal.intl_mqtt import _SessionOutcome

    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    states: list[str] = []
    session = client.create_mqtt_session(
        [_live_vehicle()],
        on_state=lambda state, _details: states.append(state),
        backoff_initial=0.01,
        backoff_max=0.02,
        conflict_delay=0.05,
    )
    clock = {"now": 0.0}
    session._clock = lambda: clock["now"]
    calls = {"count": 0}

    async def fake_connect():
        calls["count"] += 1
        # Short sessions half an hour apart: network drops, not a client.
        clock["now"] += 1800.0
        return _SessionOutcome(
            error=DeepalAPIError("closed"), duration=20.0, connected=True
        )

    monkeypatch.setattr(session, "_connect_once", fake_connect)
    await session.start()
    await _wait_until(lambda: calls["count"] >= 6, timeout=4.0)
    await session.stop()
    await client.close()

    assert "conflict" not in states


@pytest.mark.asyncio
async def test_live_session_conflict_after_three_short_sessions_in_the_period(
    monkeypatch,
):
    from deepal.intl_mqtt import _SessionOutcome

    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    conflicts: list[int] = []

    def on_state(state: str, details: dict[str, Any]) -> None:
        if state == "conflict":
            conflicts.append(details["short_lived"])

    session = client.create_mqtt_session(
        [_live_vehicle()],
        on_state=on_state,
        backoff_initial=0.01,
        backoff_max=0.02,
        conflict_delay=0.05,
    )
    clock = {"now": 0.0}
    session._clock = lambda: clock["now"]

    async def fake_connect():
        clock["now"] += 120.0
        return _SessionOutcome(
            error=DeepalAPIError("closed"), duration=45.0, connected=True
        )

    monkeypatch.setattr(session, "_connect_once", fake_connect)
    await session.start()
    await _wait_until(lambda: bool(conflicts), timeout=4.0)
    await session.stop()
    await client.close()

    assert conflicts[0] == 3


@pytest.mark.asyncio
async def test_one_shot_calls_queue_behind_a_longer_one_shot(monkeypatch):
    monkeypatch.setattr(intl_module, "MQTT_LIVE_FALLBACK_WAIT", 0.05)
    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    order: list[str] = []

    async def slow_condition(vehicle_id, vin=None, *, sda=False):
        order.append("condition-start")
        await asyncio.sleep(0.3)
        order.append("condition-end")
        raise DeepalAPIError("no condition for the test")

    async def wake(vehicle_id):
        order.append("wake")

    monkeypatch.setattr(client, "_s05_mqtt_condition_locked", slow_condition)
    monkeypatch.setattr(client, "_wake_vehicle_oneshot", wake)

    async def read() -> None:
        with pytest.raises(DeepalAPIError, match="no condition"):
            await client.s05_mqtt_condition("car-1")

    async def wake_later() -> None:
        await asyncio.sleep(0.05)
        await client.wake_vehicle("car-1")

    await asyncio.gather(read(), wake_later())
    await client.close()

    assert order == ["condition-start", "condition-end", "wake"]


@pytest.mark.asyncio
async def test_one_shot_fails_fast_while_the_live_session_connects(monkeypatch):
    monkeypatch.setattr(intl_module, "MQTT_LIVE_FALLBACK_WAIT", 0.05)
    client = _client(_mqtt_http_handler())
    client.access_token = "test_token_123"
    await client._live_mqtt_lock.acquire()
    try:
        with pytest.raises(DeepalAPIError, match="transport is busy"):
            await client.wake_vehicle("car-1")
    finally:
        client._live_mqtt_lock.release()
        await client.close()
    assert client._mqtt_oneshot_lock.locked() is False


@pytest.mark.asyncio
async def test_keepalive_timeout_aborts_the_transport():
    aborted: list[bool] = []

    class _Transport:
        def abort(self) -> None:
            aborted.append(True)

    class _Writer:
        transport = _Transport()

        def close(self) -> None:
            raise AssertionError("close() would wait for the silent peer")

    client = _client(_mqtt_http_handler())
    session = client.create_mqtt_session([_live_vehicle()])
    session._writer = _Writer()
    await session._on_keepalive_timeout("PINGRESP not received")
    session._writer = None
    await client.close()

    assert aborted == [True]


# --- harden-sdk-requests-and-redaction: request path ---------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403, 429])
async def test_json_error_bodies_are_captured_as_objects(status):
    from deepal.redact import redact_for_log

    events: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status, json={"vin": "VIN-PLACEHOLDER-1", "phone": "+34000000000"}
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    client.on_exchange = events.append
    with pytest.raises((DeepalAuthError, DeepalRateLimitError)):
        await client.get_vehicles()
    await client.close()

    assert events[-1]["response"] == {
        "vin": "VIN-PLACEHOLDER-1",
        "phone": "+34000000000",
    }
    serialized = json.dumps(redact_for_log(events[-1]))
    assert "VIN-PLACEHOLDER-1" not in serialized
    assert "+34000000000" not in serialized


@pytest.mark.asyncio
async def test_text_error_bodies_stay_text():
    events: list[dict] = []
    client = _client(lambda request: httpx.Response(403, text="forbidden"))
    client.access_token = "test_token_123"
    client.on_exchange = events.append
    with pytest.raises(DeepalAuthError):
        await client.get_vehicles()
    await client.close()

    assert events[-1]["response"] == "forbidden"


@pytest.mark.asyncio
async def test_rest_events_carry_a_correlation_id():
    events: list[dict] = []
    client = _client(
        lambda request: httpx.Response(
            200, json={"success": True, "code": "0", "data": []}
        )
    )
    client.access_token = "test_token_123"
    client.on_exchange = events.append
    await client.get_vehicles()
    await client.get_vehicles()
    await client.close()

    ids = [event["exchange_id"] for event in events]
    assert all(isinstance(value, str) and value for value in ids)
    assert len(set(ids)) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [46000, "46000", "APP_1_1_02_004", "AUTH_EXPIRED"])
async def test_flagless_auth_codes_raise(code):
    client = _client(
        lambda request: httpx.Response(200, json={"code": code, "msg": "token expired"})
    )
    client.access_token = "test_token_123"
    with pytest.raises(DeepalAuthError, match="token expired"):
        await client.get_vehicles()
    await client.close()


@pytest.mark.asyncio
async def test_flagless_unknown_codes_are_not_errors():
    client = _client(
        lambda request: httpx.Response(
            200, json={"code": "12345", "msg": "ok", "data": [{"carId": "car-1"}]}
        )
    )
    client.access_token = "test_token_123"
    vehicles = await client.get_vehicles()
    await client.close()

    assert [vehicle.car_id for vehicle in vehicles] == ["car-1"]


@pytest.mark.asyncio
async def test_non_2xx_body_with_auth_code_raises_auth_error():
    client = _client(
        lambda request: httpx.Response(
            400, json={"code": "APP_1_1_02_004", "msg": "kicked out"}
        )
    )
    client.access_token = "test_token_123"
    with pytest.raises(DeepalAuthError, match="kicked out"):
        await client.get_vehicles()
    await client.close()


@pytest.mark.asyncio
async def test_non_2xx_body_keeps_the_gateway_code_and_message():
    client = _client(
        lambda request: httpx.Response(400, json={"code": "X_1", "msg": "bad thing"})
    )
    client.access_token = "test_token_123"
    with pytest.raises(DeepalAPIError) as err:
        await client.get_vehicles()
    await client.close()

    assert not isinstance(err.value, DeepalAuthError)
    assert err.value.status_code == 400
    assert err.value.code == "X_1"
    assert "X_1" in str(err.value) and "bad thing" in str(err.value)


@pytest.mark.asyncio
async def test_non_2xx_body_with_rate_limit_code_is_a_rate_limit():
    client = _client(
        lambda request: httpx.Response(
            502, json={"code": "CAC_1_1_01_033", "msg": "too many"}
        )
    )
    client.access_token = "test_token_123"
    with pytest.raises(DeepalRateLimitError):
        await client.get_vehicles()
    await client.close()


# --- harden-sdk-requests-and-redaction: PIN-gated commands ---------------


def _cached_token_command_handler(counts: dict, first_response: httpx.Response):
    private_pem, public_key = _login_keypair()

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == INTL_GET_SERIAL_NO:
            return httpx.Response(
                200,
                json={"success": True, "data": _encrypted_serial(public_key, "SN123")},
            )
        if path in (INTL_GET_SECURITY_CODE_STATUS, INTL_CHECK_CONTROL_CODE):
            counts["pin"] = counts.get("pin", 0) + 1
            return httpx.Response(
                200, json={"success": True, "data": {"rcToken": "fresh-token"}}
            )
        counts["command"] = counts.get("command", 0) + 1
        if counts["command"] == 1:
            return first_response
        return httpx.Response(200, json={"success": True, "data": {"commandId": "c2"}})

    return private_pem, handler


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first_response",
    [
        httpx.Response(504, text="<html>gateway timeout</html>"),
        httpx.Response(502, json={"code": "X_1", "msg": "bad gateway"}),
        httpx.Response(500, json={"success": False, "code": "E_1", "msg": "boom"}),
        httpx.Response(200, json={"success": False, "msg": "no code"}),
        httpx.Response(200, text="not json"),
    ],
    ids=["504-html", "502-json", "500-coded", "200-codeless", "200-invalid-json"],
)
async def test_pin_command_is_not_replayed_without_a_coded_rejection(first_response):
    counts: dict = {}
    private_pem, handler = _cached_token_command_handler(counts, first_response)
    client = _client(handler)
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem
    client.rc_token = "cached-token"
    client.control_pin = "1234"

    with pytest.raises(DeepalAPIError):
        await client.control_trunk("car-1", True)
    await client.close()

    assert counts["command"] == 1
    assert "pin" not in counts
    assert client.rc_token == "cached-token"


@pytest.mark.asyncio
async def test_pin_command_offline_rejection_is_still_retried():
    counts: dict = {}
    private_pem, handler = _cached_token_command_handler(
        counts,
        httpx.Response(200, json={"success": False, "code": "TBOX_2001", "msg": "offline"}),
    )
    client = _client(handler)
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem
    client.rc_token = "cached-token"
    client.control_pin = "1234"

    assert await client.control_trunk("car-1", True) == "c2"
    await client.close()

    assert counts["command"] == 2
    assert client.rc_token == "fresh-token"


@pytest.mark.asyncio
async def test_concurrent_pin_commands_share_one_token_exchange():
    private_pem, public_key = _login_keypair()
    bodies: list[tuple[str, str]] = []
    checks: list[int] = []
    serials: list[int] = []
    gate = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.005)
        path = request.url.path
        if path == INTL_GET_SERIAL_NO:
            serials.append(1)
            if len(serials) == 2:
                await gate.wait()
            return httpx.Response(
                200,
                json={"success": True, "data": _encrypted_serial(public_key, "SN123")},
            )
        if path == INTL_GET_SECURITY_CODE_STATUS:
            gate.set()
            await asyncio.sleep(0.05)
            return httpx.Response(200, json={"success": True, "data": {"retryQuantity": 5}})
        if path == INTL_CHECK_CONTROL_CODE:
            checks.append(1)
            return httpx.Response(
                200, json={"success": True, "data": {"rcToken": f"rc{len(checks)}"}}
            )
        body = json.loads(request.content)
        bodies.append((body["vehicleId"], body.get("rcToken", "<missing>")))
        if body.get("rcToken") in (None, "", "cached"):
            return httpx.Response(
                200,
                json={"success": False, "code": "COMMON_1_1_01_008", "msg": "Operation failed"},
            )
        return httpx.Response(200, json={"success": True, "data": {"commandId": "c"}})

    client = _client(handler)
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem
    client.rc_token = "cached"
    client.control_pin = "1234"

    results = await asyncio.gather(
        client.control_doors("car-a", False), client.control_doors("car-b", False)
    )
    await client.close()

    assert results == ["c", "c"]
    assert all(token != "<missing>" for _, token in bodies)
    assert len(checks) == 1
    assert client.rc_token == "rc1"


def test_malformed_serial_raises_a_command_auth_error():
    client = _client(lambda request: httpx.Response(200, json={}))
    client.private_key_pem, _ = _login_keypair()

    with pytest.raises(DeepalCommandAuthError):
        client.decrypt_serial_no("not base64 !!!")


@pytest.mark.parametrize("serial", ["", "   ", "SN\x00\x01"])
def test_unusable_decrypted_serial_raises_a_command_auth_error(serial):
    client = _client(lambda request: httpx.Response(200, json={}))
    client.private_key_pem, public_key = _login_keypair()

    with pytest.raises(DeepalCommandAuthError):
        client.decrypt_serial_no(_encrypted_serial(public_key, serial))


# --- harden-sdk-requests-and-redaction: session state --------------------


def _refresh_handler(counter: dict, token: str = "test_token_new"):
    async def handler(request: httpx.Request) -> httpx.Response:
        counter["requests"] = counter.get("requests", 0) + 1
        await asyncio.sleep(0)
        return httpx.Response(
            200,
            json={"success": True, "data": {"token": token, "refreshToken": "test_refresh_new"}},
        )

    return handler


@pytest.mark.asyncio
async def test_late_rejection_of_a_replaced_token_does_not_refresh_again():
    counter: dict = {}
    client = _client(_refresh_handler(counter))
    client.access_token = "test_token_t2"
    client.refresh_token = "test_refresh_old"

    token = await client.refresh_tokens(force=True, rejected_token="test_token_t1")
    await client.close()

    assert "requests" not in counter
    assert token.access_token == "test_token_t2"


@pytest.mark.asyncio
async def test_rejection_of_the_current_token_refreshes():
    counter: dict = {}
    client = _client(_refresh_handler(counter))
    client.access_token = "test_token_t1"
    client.refresh_token = "test_refresh_old"

    token = await client.refresh_tokens(force=True, rejected_token="test_token_t1")
    await client.close()

    assert counter["requests"] == 1
    assert token.access_token == "test_token_new"


@pytest.mark.asyncio
async def test_login_clears_the_previous_account_command_and_mqtt_state():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"success": True, "data": {"token": "test_token_b", "userId": 12345}},
        )

    client = _client(handler)
    client.access_token = "test_token_a"
    client.rc_token = "rc-account-a"
    client._mqtt_token = "mqtt-account-a"
    client._mqtt_token_expires_at = time.monotonic() + 60
    client._mqtt_configs["car-a"] = ({"broker": "x"}, time.monotonic() + 60)

    token = await client.login_with_email_code("user@example.invalid", "123456")
    await client.close()

    assert client.rc_token is None
    assert client._mqtt_token is None
    assert client._mqtt_configs == {}
    assert token.user_id == "12345"
    assert client.user_id == "12345"


@pytest.mark.asyncio
async def test_refresh_accepts_numeric_ids():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": {"token": "test_token_new", "userId": 1, "caUserId": 2, "cacUserId": 3},
            },
        )

    client = _client(handler)
    client.access_token = "test_token_old"
    client.refresh_token = "test_refresh_old"
    token = await client.refresh_tokens(force=True)
    await client.close()

    assert (token.user_id, token.ca_user_id, token.cac_user_id) == ("1", "2", "3")


@pytest.mark.asyncio
async def test_logout_waits_for_an_in_flight_refresh():
    release = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == INTL_REFRESH_TOKEN:
            await release.wait()
            return httpx.Response(
                200, json={"success": True, "data": {"token": "test_token_new"}}
            )
        return httpx.Response(200, json={"success": True, "data": None})

    client = _client(handler)
    client.access_token = "test_token_old"
    client.refresh_token = "test_refresh_old"

    refresh = asyncio.create_task(client.refresh_tokens(force=True))
    await asyncio.sleep(0.01)
    logout = asyncio.create_task(client.logout())
    await asyncio.sleep(0.01)
    release.set()
    await refresh
    await logout
    await client.close()

    assert client.access_token is None
    assert client.refresh_token is None


def test_auth_token_repr_hides_tokens():
    from deepal.models import AuthToken

    token = AuthToken(
        access_token="test_token_123",
        refresh_token="test_refresh_123",
        cac_token="test_cac_123",
        user_id="user-1",
    )

    text = repr(token) + str(token)
    for secret in ("test_token_123", "test_refresh_123", "test_cac_123"):
        assert secret not in text


# --- harden-sdk-requests-and-redaction: logs and input edges --------------


@pytest.mark.asyncio
async def test_unexpected_capabilities_response_is_logged_redacted(caplog):
    client = _client(
        lambda request: httpx.Response(
            200, json={"success": True, "data": {"vin": "VIN-PLACEHOLDER-1"}}
        )
    )
    client.access_token = "test_token_123"
    with caplog.at_level(logging.DEBUG, logger="deepal_sdk"):
        assert await client.get_vehicle_capabilities("car-1") is None
    await client.close()

    assert "VIN-PLACEHOLDER-1" not in caplog.text


@pytest.mark.asyncio
async def test_unexpected_digital_key_response_is_logged_redacted(caplog):
    client = _client(
        lambda request: httpx.Response(
            200, json={"success": True, "data": {"phone": "+34000000000"}}
        )
    )
    client.access_token = "test_token_123"
    client.user_id = "user-1"
    with caplog.at_level(logging.DEBUG, logger="deepal_sdk"):
        assert await client.get_digital_key_support("car-1") is None
    await client.close()

    assert "+34000000000" not in caplog.text


@pytest.mark.asyncio
async def test_malformed_model_url_is_an_api_error():
    client = _client(
        lambda request: httpx.Response(
            200, json={"success": True, "data": {"modelUrl": "https://[::1/model.zip"}}
        )
    )
    client.access_token = "test_token_123"
    with pytest.raises(DeepalAPIError):
        await client.download_vehicle_model_archive("car-1", 2)
    await client.close()


@pytest.mark.asyncio
async def test_model_download_network_error_log_masks_the_vehicle_id(caplog, monkeypatch):
    async def public(host, resolver=None):
        return True

    monkeypatch.setattr(intl_module, "_async_host_is_public", public)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(
                200,
                json={"success": True, "data": {"modelUrl": "https://cdn.example/model.zip"}},
            )
        raise httpx.ConnectError("boom", request=request)

    client = _client(handler)
    client.access_token = "test_token_123"
    with caplog.at_level(logging.ERROR, logger="deepal_sdk"):
        with pytest.raises(DeepalConnectionError):
            await client.download_vehicle_model_archive("vehicle-000000000001234", 2)
    await client.close()

    assert "vehicle-000000000001234" not in caplog.text
    assert "1234" in caplog.text
