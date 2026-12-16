"""Shared pytest setup, Home Assistant harness fixtures and network isolation."""

import asyncio
import contextlib
from functools import lru_cache
from typing import Any, NamedTuple

# Home Assistant aliases ``httpx`` to ``httpx2`` when its package is imported, and
# raises RuntimeError if ``httpx`` is already loaded. Import it before any test
# module, so each file also runs alone and always on the client HA uses.
with contextlib.suppress(ModuleNotFoundError):
    import homeassistant  # noqa: F401

import httpx
import pytest

from pytest_homeassistant.common import MockConfigEntry

from custom_components.deepal.deepal.endpoints import (
    INTL_CHECK_CONTROL_CODE,
    INTL_CONTROL_RESULT,
    INTL_GET_FUNCTION_CONFIG,
    INTL_GET_MY_CARS,
    INTL_GET_SECURITY_CODE_STATUS,
    INTL_GET_SERIAL_NO,
    INTL_GET_VEHICLE_CONDITION,
    INTL_GET_VEHICLE_MODEL,
    INTL_LOGIN_BY_EMAIL_CODE,
    INTL_LOGIN_BY_MOBILE_CODE,
    INTL_LOGOUT,
    INTL_SEND_EMAIL_CODE,
    INTL_SEND_SMS_CODE,
)
from custom_components.deepal.deepal import DeepalIntlClient


DOMAIN = "deepal"


@lru_cache(maxsize=1)
def _test_keypair() -> tuple[str, str]:
    """Return one placeholder command-signing keypair for the test session."""
    return DeepalIntlClient.generate_login_keypair()


def _vehicle_payload(
    *,
    car_id: str = "car-1",
    vin: str = "VIN-PLACEHOLDER-1",
    series_name: str = "Deepal S07",
    series_code: str = "C673",
    model_name: str = "S07 Max",
    model_code: str = "C673-G2",
    protocol_type: str = "REST",
    license_plate: str = "TEST-1234",
) -> dict[str, Any]:
    """Return one canned vehicle-list entry."""
    return {
        "carId": car_id,
        "vin": vin,
        "seriesName": series_name,
        "seriesCode": series_code,
        "modelName": model_name,
        "modelCode": model_code,
        "nickName": "Test Car",
        "licensePlate": license_plate,
        "carPlatform": 2,
        "protocolType": protocol_type,
    }


def _condition_payload(
    *,
    soc: int = 82,
    remaining_range: int = 410,
    odometer: int = 12450,
    timestamp: str = "2023-11-14T22:13:20Z",
) -> dict[str, Any]:
    """Return one canned international REST condition payload."""
    return {
        "lastUpdatedAt": timestamp,
        "vehicleStatus": {
            "soc": soc,
            "drvMileage": remaining_range,
            "totalMileage": odometer,
            "speed": 0,
            "powerStatus": 2,
            "status": 2,
            "steeringWheelHeater": 0,
            "steeringWheelHeaterLevel": 0,
            "gearSignal": "P",
            "epbSts": 1,
            "connectStatus": 1,
        },
        "door": {
            "doors": [0, 0, 0, 0],
            "trunk": 0,
            "hood": 0,
            "driverLock": 0,
            "passengerLock": 0,
        },
        "hvac": {
            "acStatus": 1,
            "remoteTemp": 225,
            "insideTemp": 215,
            "outsideTemp": 180,
            "defrostStatus": 0,
            "fanLevel": 3,
            "relativeHumidity": 45,
        },
        "charge": {
            "chargeStatus": 0,
            "chargeConStatus": 0,
            "maxSocPercent": 80,
            "chargePlanList": [
                {
                    "planId": 1,
                    "planType": 1,
                    "isValid": 1,
                    "startTime": "0100",
                    "endTime": "0800",
                    "timeFormat": 1,
                    "timeZone": "GMT+01:00",
                }
            ],
        },
        "tire": {
            "leftFront": {"pressure": 240, "alarm": 0},
            "rightFront": {"pressure": 245, "alarm": 0},
            "leftBack": {"pressure": 250, "alarm": 0},
            "rightBack": {"pressure": 255, "alarm": 0},
        },
        "seat": {
            "leftFront": {"heatStatus": 0, "ventStatus": 0},
            "rightFront": {"heatStatus": 0, "ventStatus": 0},
            "leftBack": {"heatStatus": 0, "ventStatus": 0},
            "rightBack": {"heatStatus": 0, "ventStatus": 0},
        },
        "window": {"windows": [0, 0, 0, 0]},
        "lamp": {
            "highBeam": 0,
            "lowBeam": 0,
            "positionLamp": 0,
            "frontFoglamp": 0,
            "rearFoglamp": 0,
            "leftTurn": 0,
            "rightTurn": 0,
        },
    }


def _envelope(data: Any, *, success: bool = True, code: str = "0") -> dict[str, Any]:
    """Return a gateway response envelope."""
    return {"success": success, "code": code, "data": data}


class MockDeepalAPI:
    """In-memory Deepal gateway backed by ``httpx.MockTransport``.

    Every HTTP request made by the SDK through the fixture client lands in
    :meth:`route`. Individual routes can be replaced with
    :meth:`override_response`, :meth:`override_error` or :meth:`override_handler`
    without constructing another HTTP client.
    """

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.vehicles: list[dict[str, Any]] = [_vehicle_payload()]
        self.condition: dict[str, Any] = _condition_payload()
        self.condition_sequence: list[dict[str, Any]] = []
        self.capabilities: list[str] = []
        self.condition_calls = 0
        self.overrides: dict[str, Any] = {}
        self.client: DeepalIntlClient | None = None

    def override_response(
        self,
        path: str,
        payload: Any,
        *,
        status: int = 200,
    ) -> None:
        """Serve a fixed JSON payload for one gateway path."""
        self.overrides[path] = ("response", payload, status)

    def override_error(self, path: str, error: Exception) -> None:
        """Raise a transport error for one gateway path."""
        self.overrides[path] = ("error", error)

    def override_handler(self, path: str, handler) -> None:
        """Delegate one gateway path to a custom handler."""
        self.overrides[path] = ("handler", handler)

    def clear_overrides(self) -> None:
        """Drop every route override."""
        self.overrides.clear()

    def calls(self, path: str) -> int:
        """Return how many requests reached one gateway path."""
        return sum(1 for request in self.requests if request.url.path == path)

    def set_condition(self, condition: dict[str, Any]) -> None:
        """Replace the current condition served to REST polls."""
        self.condition = condition

    def _next_condition(self) -> dict[str, Any]:
        if self.condition_sequence:
            if len(self.condition_sequence) > 1:
                return self.condition_sequence.pop(0)
            return self.condition_sequence[0]
        return self.condition

    def _default_payload(self, path: str) -> httpx.Response:
        if path in (INTL_SEND_EMAIL_CODE, INTL_SEND_SMS_CODE):
            return httpx.Response(200, json=_envelope({}))
        if path in (INTL_LOGIN_BY_EMAIL_CODE, INTL_LOGIN_BY_MOBILE_CODE):
            return httpx.Response(
                200,
                json=_envelope(
                    {
                        "token": "test_token_123",
                        "refreshToken": "test_refresh_123",
                        "cacToken": "test_cac_123",
                        "userId": "test-user-1",
                    }
                ),
            )
        if path == INTL_GET_MY_CARS:
            return httpx.Response(200, json=_envelope(self.vehicles))
        if path == INTL_GET_FUNCTION_CONFIG:
            return httpx.Response(
                200, json=_envelope({"confList": self.capabilities})
            )
        if path == INTL_GET_VEHICLE_CONDITION:
            self.condition_calls += 1
            return httpx.Response(200, json=_envelope(self._next_condition()))
        if path == INTL_GET_SERIAL_NO:
            return httpx.Response(200, json=_envelope(""))
        if path == INTL_GET_SECURITY_CODE_STATUS:
            return httpx.Response(200, json=_envelope({"retryQuantity": 5}))
        if path == INTL_CHECK_CONTROL_CODE:
            return httpx.Response(200, json=_envelope({"rcToken": "test-rc-token"}))
        if path == INTL_CONTROL_RESULT:
            return httpx.Response(200, json=_envelope({"resultCode": 0}))
        if path == INTL_LOGOUT:
            return httpx.Response(200, json=_envelope({}))
        if path == INTL_GET_VEHICLE_MODEL:
            return httpx.Response(
                200,
                json={
                    "success": False,
                    "code": "TEST_MODEL_UNAVAILABLE",
                    "msg": "No model archive in tests",
                },
            )
        return httpx.Response(
            404,
            json={
                "success": False,
                "code": "TEST_UNHANDLED",
                "msg": f"Unhandled test route {path}",
            },
        )

    def route(self, request: httpx.Request) -> httpx.Response:
        """Serve one SDK HTTP request from the canned responses."""
        self.requests.append(request)
        path = request.url.path
        if path in self.overrides:
            kind = self.overrides[path][0]
            if kind == "response":
                _, payload, status = self.overrides[path]
                return httpx.Response(status, json=payload)
            if kind == "error":
                raise self.overrides[path][1]
            return self.overrides[path][1](request)
        return self._default_payload(path)


def assert_mock_http_client(client: Any) -> bool:
    """Reject an HTTP client that is not backed by ``httpx.MockTransport``."""
    transport = getattr(client, "_transport", None)
    if not isinstance(transport, httpx.MockTransport):
        raise AssertionError(
            "Home Assistant tests must use an httpx.MockTransport-backed client"
        )
    return True


_GUARD_CANARY_ACTIVE = False


async def guard_canary() -> bool:
    """Prove the autouse network guard blocks a live broker connection."""
    global _GUARD_CANARY_ACTIVE
    _GUARD_CANARY_ACTIVE = True
    try:
        with pytest.raises(AssertionError, match="network connection"):
            await asyncio.open_connection("127.0.0.1", 1883)
    finally:
        _GUARD_CANARY_ACTIVE = False
    return True


@pytest.fixture(autouse=True)
def _network_guard(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
):
    """Fail the suite on live sockets or real clients in HA component tests."""
    violations: list[str] = []

    async def _blocked_open_connection(*args: Any, **kwargs: Any) -> None:
        message = (
            "Tests must not open a network connection; use the fake MQTT "
            "transport instead"
        )
        if not _GUARD_CANARY_ACTIVE:
            violations.append(message)
        raise AssertionError(message)

    monkeypatch.setattr(asyncio, "open_connection", _blocked_open_connection)

    if "hass" in request.fixturenames or "init_integration" in request.fixturenames:
        from custom_components.deepal.deepal import DeepalClient, DeepalIntlClient

        for client_class in (DeepalClient, DeepalIntlClient):
            original_init = client_class.__init__

            def _guarded_init(
                self,
                *args: Any,
                __orig=original_init,
                __class=client_class,
                **kwargs: Any,
            ):
                http_client = kwargs.get("httpx_client")
                if http_client is None:
                    message = (
                        f"{__class.__name__} must be built with an "
                        "httpx.MockTransport client in Home Assistant tests"
                    )
                    violations.append(message)
                    raise AssertionError(message)
                transport = getattr(http_client, "_transport", None)
                if not isinstance(transport, httpx.MockTransport):
                    message = (
                        f"{__class.__name__} must use httpx.MockTransport in "
                        "Home Assistant tests"
                    )
                    violations.append(message)
                    raise AssertionError(message)
                return __orig(self, *args, **kwargs)

            monkeypatch.setattr(client_class, "__init__", _guarded_init)

    yield
    if violations:
        raise AssertionError("; ".join(violations))


def _patch_helpers(
    monkeypatch: pytest.MonkeyPatch, mock_api: MockDeepalAPI
) -> None:
    """Return the mocked API client from the integration ``_build_client``."""
    import custom_components.deepal as deepal_integration

    def _build_client(hass, entry, *, on_exchange=None):
        return mock_api.client

    monkeypatch.setattr(deepal_integration, "_build_client", _build_client)


@pytest.fixture
async def mock_api():
    """Return a real SDK client wired to a mocked HTTP transport."""
    api = MockDeepalAPI()
    private_key, public_key = _test_keypair()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(api.route)
    ) as http_client:
        client = DeepalIntlClient(
            country="ES",
            environment="release_eu",
            device_id="test-device-id",
            httpx_client=http_client,
        )
        client.access_token = "test_token_123"
        client.refresh_token = "test_refresh_123"
        client.cac_token = "test_cac_123"
        client.user_id = "test-user-1"
        client.control_pin = "1234"
        client.set_login_keypair(private_key, public_key)
        api.client = client
        yield api


@pytest.fixture
def config_entry() -> MockConfigEntry:
    """Return a populated international config entry."""
    private_key, public_key = _test_keypair()
    return MockConfigEntry(
        domain=DOMAIN,
        title="Deepal S07",
        unique_id="VIN-PLACEHOLDER-1",
        data={
            "platform": "intl",
            "country": "ES",
            "environment": "release_eu",
            "access_token": "test_token_123",
            "refresh_token": "test_refresh_123",
            "cac_token": "test_cac_123",
            "user_id": "test-user-1",
            "vehicle_id": "car-1",
            "device_id": "test-device-id",
            "private_key": private_key,
            "public_key": public_key,
            "control_pin": "1234",
        },
        options={"mqtt_live_session": False},
    )


class InitIntegration(NamedTuple):
    """The loaded config entry and its coordinator."""

    entry: MockConfigEntry
    coordinator: Any


@pytest.fixture
async def init_integration(
    hass,
    config_entry: MockConfigEntry,
    mock_api: MockDeepalAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> InitIntegration:
    """Load the integration with its API client replaced by ``mock_api``."""
    import custom_components.deepal as deepal_integration
    from pytest_homeassistant.common import mock_component

    # The frontend component needs the optional ``homeassistant-frontend``
    # wheel, which the test extra does not install. The integration's frontend
    # registration is contained and still exercised, so mark the dependency as
    # set up like Home Assistant's own component tests do.
    if "frontend" not in hass.config.components:
        mock_component(hass, "frontend")

    def _build_client(hass, entry, *, on_exchange=None):
        client = mock_api.client
        client.location_enabled = bool(
            entry.options.get(
                "enable_location", deepal_integration.DEFAULT_ENABLE_LOCATION
            )
        )
        return client

    monkeypatch.setattr(deepal_integration, "_build_client", _build_client)
    if hass.config_entries.async_get_entry(config_entry.entry_id) is None:
        config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    coordinator = config_entry.runtime_data.coordinator
    return InitIntegration(config_entry, coordinator)
