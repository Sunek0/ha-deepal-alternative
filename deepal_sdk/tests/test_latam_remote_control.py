"""Latin American gateway without a remote control service (GitHub issue #16).

Every answer is simulated through ``mock_api``: the nginx 404 copies the shape
the reporter's capture recorded as ``invalid_json``.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

import custom_components.deepal.deepal as sdk
from custom_components.deepal.diagnostics import async_get_config_entry_diagnostics
from custom_components.deepal.diagnostics_capture import redact_event
from custom_components.deepal.deepal.redact import redact_for_log

COMPONENT = Path(__file__).resolve().parents[2] / "custom_components" / "deepal"

CAR_CONTROL = "/intl-app-gw/intl-app-car-control/api"
PIN_STATUS = f"{CAR_CONTROL}/security-code/get-status"
PIN_CHECK = f"{CAR_CONTROL}/security-code/check-code"
SERIAL_NO = f"{CAR_CONTROL}/serial-no/get"
USER_PIN_STATUS = "/intl-app-gw/intl-app-user/api/security-code/get-status"
CATALOG = "/user-apigw/vot-connect-conf-center/api/device/appGetCarConfFunc"
REFRESH = "/intl-app-gw/intl-app-auth/api/auth/refresh-token"
SDA_FUNCTION_CONFIGS = (
    "/app-apigw/sda-app-control/api/v1/sda-app/car-ctrl/get-function-config",
    "/app-apigw/vot-app-conf/api/v1/app/config/get-function-config",
)

NGINX_404 = (
    "<html>\r\n<head><title>404 Not Found</title></head>\r\n<body>\r\n"
    "<center><h1>404 Not Found</h1></center>\r\n<hr><center>nginx</center>\r\n"
    "</body>\r\n</html>\r\n"
)

CATALOG_DATA = [
    {
        "id": "10",
        "parentId": "0",
        "applicationFuncCode": "remote_control",
        "serviceCode": "VehicleControl",
        "deviceId": "device-did-placeholder",
        "carId": "car-1",
        "vin": "VIN-PLACEHOLDER-1",
        "unknownOwnerField": "owner-placeholder-77",
        "children": [{"id": "11", "parentId": "10", "commandCode": "Cmd_Lock"}],
    }
]


def _nginx_404(request: httpx.Request) -> httpx.Response:
    return httpx.Response(404, text=NGINX_404, headers={"content-type": "text/html"})


def _missing_car_control(mock_api, environment: str = "release_znm") -> None:
    """Answer the car-control routes the tests touch like the gateway does."""
    mock_api.client.environment = environment
    for path in (PIN_STATUS, PIN_CHECK, SERIAL_NO):
        mock_api.override_handler(path, _nginx_404)


def _working_queries(mock_api) -> None:
    mock_api.override_response(
        USER_PIN_STATUS,
        {
            "success": True,
            "code": "0",
            "data": {"retryQuantity": 5, "status": 1, "userId": "test-user-1"},
        },
    )
    mock_api.override_response(
        CATALOG, {"success": True, "code": "0", "data": CATALOG_DATA}
    )


def _entity_id(hass: HomeAssistant, platform: str, unique_id: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(platform, "deepal", unique_id)
    assert entity_id is not None, f"missing {platform} entity {unique_id}"
    return entity_id


async def _save_pin(hass: HomeAssistant, entry, pin: str):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    return await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "control_pin": pin,
            "mqtt_live_session": False,
            "diagnostics": {"diagnostics_action": "none"},
        },
    )


async def _background(hass: HomeAssistant) -> None:
    await hass.async_block_till_done(wait_background_tasks=True)


COMMANDS = {
    "with_pin": ("lock", "unlock", "deepal_car-1_doors_lock"),
    "without_pin": ("button", "press", "deepal_car-1_flash_lights"),
    "climate": ("climate", "turn_on", "deepal_car-1_cabin_climate"),
    "charge_schedule": ("switch", "turn_off", "deepal_car-1_charge_schedule"),
    "refresh": ("button", "press", "deepal_car-1_refresh"),
}


async def _command(hass: HomeAssistant, name: str) -> HomeAssistantError:
    domain, service, unique_id = COMMANDS[name]
    with pytest.raises(HomeAssistantError) as raised:
        await hass.services.async_call(
            domain,
            service,
            {"entity_id": _entity_id(hass, domain, unique_id)},
            blocking=True,
        )
    return raised.value


# --------------------------------------------------------------------------- SDK


async def test_sdk_types_only_the_latam_route_404(mock_api) -> None:
    """Only a non-JSON 404 of car-control on Latin America is a missing route."""
    client = mock_api.client
    _missing_car_control(mock_api)

    with pytest.raises(sdk.DeepalRouteNotFoundError) as raised:
        await client.get_security_code_status()
    assert raised.value.status_code == 404
    assert isinstance(raised.value, sdk.DeepalAPIError)

    for environment in ("release_eu", "release_ase"):
        client.environment = environment
        with pytest.raises(sdk.DeepalAPIError) as other:
            await client.get_security_code_status()
        assert type(other.value) is sdk.DeepalAPIError

    client.environment = "release_znm"
    body = {"success": False, "code": "X_1", "msg": "no"}
    mock_api.override_response(PIN_STATUS, body, status=404)
    with pytest.raises(sdk.DeepalRouteNotFoundError):
        await client.get_security_code_status()
    mock_api.override_response(SERIAL_NO, body, status=404)
    with pytest.raises(sdk.DeepalAPIError) as business:
        await client.get_serial_data()
    assert type(business.value) is sdk.DeepalAPIError


async def test_sdk_keeps_other_latam_services_unchanged(mock_api) -> None:
    mock_api.client.environment = "release_znm"
    mock_api.override_handler(
        "/intl-app-gw/intl-app-car-condition/api/vehicle/condition", _nginx_404
    )
    with pytest.raises(sdk.DeepalAPIError) as raised:
        await mock_api.client.get_vehicle_condition("car-1")
    assert type(raised.value) is sdk.DeepalAPIError


# ---------------------------------------------------------------------- PIN form


async def test_pin_form_reports_the_missing_service(
    hass: HomeAssistant, init_integration, mock_api
) -> None:
    entry = init_integration.entry
    _missing_car_control(mock_api)
    _working_queries(mock_api)

    result = await _save_pin(hass, entry, "9999")
    await _background(hass)

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "remote_control_unavailable"}
    assert entry.options.get("control_pin") != "9999"
    assert mock_api.calls(PIN_CHECK) == 0
    assert all(b"safeCode" not in request.content for request in mock_api.requests)


async def test_wrong_pin_on_latam_is_still_invalid(
    hass: HomeAssistant, init_integration, mock_api
) -> None:
    mock_api.client.environment = "release_znm"
    mock_api.override_response(
        PIN_CHECK, {"success": False, "code": "HW_X", "msg": "wrong code"}
    )

    result = await _save_pin(hass, init_integration.entry, "9999")
    await _background(hass)

    assert result["errors"] == {"base": "invalid_pin"}
    assert mock_api.calls(USER_PIN_STATUS) == 0
    assert mock_api.calls(CATALOG) == 0


@pytest.mark.parametrize("failure", ["server_error", "server_html", "network"])
async def test_latam_pin_server_and_network_errors_are_unchanged(
    hass: HomeAssistant, init_integration, mock_api, failure
) -> None:
    mock_api.client.environment = "release_znm"
    if failure == "server_error":
        mock_api.override_response(PIN_STATUS, {"success": False}, status=503)
    elif failure == "server_html":
        mock_api.override_handler(
            PIN_STATUS, lambda request: httpx.Response(502, text="<html>bad</html>")
        )
    else:
        mock_api.override_error(PIN_STATUS, httpx.ConnectError("offline"))

    result = await _save_pin(hass, init_integration.entry, "9999")
    await _background(hass)

    assert result["errors"] == {"base": "cannot_connect"}
    assert mock_api.calls(USER_PIN_STATUS) == 0


@pytest.mark.parametrize("environment", ["release_eu", "release_ase"])
async def test_other_regions_keep_the_old_behaviour(
    hass: HomeAssistant, init_integration, mock_api, environment
) -> None:
    """The same 404 elsewhere: same errors as 1.11.1-b1 and no new queries."""
    entry = init_integration.entry
    _missing_car_control(mock_api, environment)
    # ASEAN serves the international routes under its own prefix.
    if environment == "release_ase":
        mock_api.client._intl_path_prefix = "/appgw"
        for path in (PIN_STATUS, SERIAL_NO):
            mock_api.override_handler(
                path.replace("/intl-app-gw", "/appgw"), _nginx_404
            )

    result = await _save_pin(hass, entry, "9999")
    assert result["errors"] == {"base": "invalid_pin"}

    for name, key in (
        ("with_pin", "command_failed"),
        ("without_pin", "command_failed"),
        ("climate", "climate_command_failed"),
        ("refresh", "refresh_command_failed"),
    ):
        mock_api.client.rc_token = "cached-token" if name == "with_pin" else None
        error = await _command(hass, name)
        assert error.translation_key == key, name
    await _background(hass)

    assert not [
        request
        for request in mock_api.requests
        if request.url.path.endswith("intl-app-user/api/security-code/get-status")
        or request.url.path == CATALOG
    ]
    report = await async_get_config_entry_diagnostics(hass, entry)
    assert "latam_remote_control_probe" not in report


# ---------------------------------------------------------------------- commands


@pytest.mark.parametrize("name", sorted(COMMANDS))
async def test_latam_commands_report_the_missing_service(
    hass: HomeAssistant, init_integration, mock_api, name
) -> None:
    _missing_car_control(mock_api)
    _working_queries(mock_api)

    error = await _command(hass, name)
    await _background(hass)

    assert error.translation_key == "remote_control_unavailable"
    assert mock_api.calls(USER_PIN_STATUS) == 1
    assert mock_api.calls(CATALOG) == 1


async def test_latam_command_with_a_cached_token_reports_the_missing_service(
    hass: HomeAssistant, init_integration, mock_api
) -> None:
    _missing_car_control(mock_api)
    mock_api.client.rc_token = "cached-token"

    error = await _command(hass, "with_pin")
    await _background(hass)

    assert error.translation_key == "remote_control_unavailable"
    assert mock_api.calls(PIN_CHECK) == 0


@pytest.mark.parametrize("failure", ["server_html", "network"])
async def test_latam_command_server_and_network_errors_are_unchanged(
    hass: HomeAssistant, init_integration, mock_api, failure
) -> None:
    mock_api.client.environment = "release_znm"
    if failure == "server_html":
        mock_api.override_handler(
            SERIAL_NO, lambda request: httpx.Response(502, text="<html>bad</html>")
        )
    else:
        mock_api.override_error(SERIAL_NO, httpx.ConnectError("offline"))

    error = await _command(hass, "without_pin")
    await _background(hass)

    assert error.translation_key == "command_failed"
    assert mock_api.calls(USER_PIN_STATUS) == 0
    assert mock_api.calls(CATALOG) == 0


# ----------------------------------------------------------------------- queries


async def test_queries_run_once_also_with_simultaneous_actions(
    hass: HomeAssistant, init_integration, mock_api
) -> None:
    entry = init_integration.entry
    _missing_car_control(mock_api)
    _working_queries(mock_api)

    await asyncio.gather(
        _command(hass, "with_pin"),
        _command(hass, "without_pin"),
        _save_pin(hass, entry, "9999"),
    )
    await _background(hass)
    await _command(hass, "climate")
    await _background(hass)

    assert mock_api.calls(USER_PIN_STATUS) == 1
    assert mock_api.calls(CATALOG) == 1
    for path in SDA_FUNCTION_CONFIGS:
        assert mock_api.calls(path) == 0
    status = next(
        request
        for request in mock_api.requests
        if request.url.path == USER_PIN_STATUS
    )
    assert status.method == "POST"
    assert json.loads(status.content) == {}
    # serial-no/get is only asked by the commands themselves.
    assert mock_api.calls(SERIAL_NO) == 2


def _garbage(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, text="VIN-PLACEHOLDER-1 is not json")


def _unexpected(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json=[1, 2, 3])


def _unauthorized(request: httpx.Request) -> httpx.Response:
    return httpx.Response(401, json={"success": False, "code": "401"})


def _offline(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("slow")


def _crash(request: httpx.Request) -> httpx.Response:
    raise RuntimeError("unexpected")


@pytest.mark.parametrize(
    "handler", [_garbage, _unexpected, _unauthorized, _offline, _crash, _nginx_404]
)
async def test_failing_queries_change_nothing_and_are_not_retried(
    hass: HomeAssistant, init_integration, mock_api, handler
) -> None:
    entry = init_integration.entry
    _missing_car_control(mock_api)
    mock_api.override_handler(USER_PIN_STATUS, handler)
    mock_api.override_handler(CATALOG, handler)
    token = mock_api.client.access_token

    result = await _save_pin(hass, entry, "9999")
    await _background(hass)
    error = await _command(hass, "without_pin")
    await _background(hass)

    assert result["errors"] == {"base": "remote_control_unavailable"}
    assert error.translation_key == "remote_control_unavailable"
    assert mock_api.calls(USER_PIN_STATUS) == 1
    assert mock_api.calls(CATALOG) == 1
    assert mock_api.calls(REFRESH) == 0
    assert mock_api.client.access_token == token
    assert not list(entry.async_get_active_flows(hass, {"reauth"}))
    report = await async_get_config_entry_diagnostics(hass, entry)
    queries = report["latam_remote_control_probe"]["queries"]
    assert [queries[key]["ok"] for key in ("security_code_status", "function_catalog")] == [
        False,
        False,
    ]
    assert "VIN-PLACEHOLDER-1" not in json.dumps(report["latam_remote_control_probe"])


async def test_slow_queries_do_not_delay_the_form_or_the_command(
    hass: HomeAssistant, init_integration, mock_api
) -> None:
    entry = init_integration.entry
    _missing_car_control(mock_api)
    release = asyncio.Event()

    async def _slow(request: httpx.Request) -> httpx.Response:
        await release.wait()
        return httpx.Response(200, json={"success": True, "data": {}})

    mock_api.override_handler(USER_PIN_STATUS, _slow)
    mock_api.override_handler(CATALOG, _slow)

    async with asyncio.timeout(5):
        result = await _save_pin(hass, entry, "9999")
        error = await _command(hass, "without_pin")

    assert result["errors"] == {"base": "remote_control_unavailable"}
    assert error.translation_key == "remote_control_unavailable"
    report = await async_get_config_entry_diagnostics(hass, entry)
    assert report["latam_remote_control_probe"]["status"] == "running"
    release.set()
    await _background(hass)
    report = await async_get_config_entry_diagnostics(hass, entry)
    assert report["latam_remote_control_probe"]["status"] == "done"


async def test_queries_are_masked_in_diagnostics_and_capture(
    hass: HomeAssistant, init_integration, mock_api
) -> None:
    entry = init_integration.entry
    _missing_car_control(mock_api)
    _working_queries(mock_api)
    events: list[dict] = []
    mock_api.client.on_exchange = events.append

    await _save_pin(hass, entry, "9999")
    await _background(hass)

    report = await async_get_config_entry_diagnostics(hass, entry)
    captured = [
        redact_event(event)
        for event in events
        if event["path"] in (USER_PIN_STATUS, CATALOG)
    ]
    assert len(captured) == 2
    for output in (
        json.dumps(report["latam_remote_control_probe"]),
        json.dumps(captured),
    ):
        for secret in (
            "device-did-placeholder",
            "VIN-PLACEHOLDER-1",
            "owner-placeholder-77",
            "test-user-1",
            "test-device-id",
            "test_token_123",
        ):
            assert secret not in output
        for code in ("remote_control", "VehicleControl", "Cmd_Lock"):
            assert code in output
        assert "retryQuantity" in output


# --------------------------------------------------------------------- redaction


def test_authorisation_times_and_model_url_are_masked() -> None:
    payload = {
        "createAt": 1700000000000,
        "authInfo": {"startTime": 1700000000001, "authStatus": 1},
        "modelUrl": "https://cdn.example/model.zip",
        "chargePlanList": [{"startTime": "0100"}],
    }
    for redact in (redact_event, redact_for_log):
        result = redact(payload)
        assert result["createAt"] == "[redacted]"
        assert result["modelUrl"] == "[redacted]"
        assert result["authInfo"] == {"startTime": "[redacted]", "authStatus": 1}
        assert result["chargePlanList"] == [{"startTime": "0100"}]


async def test_diagnostics_mask_the_three_values(
    hass: HomeAssistant, init_integration
) -> None:
    entry, coordinator = init_integration
    coordinator.data["car-1"].raw_data.update(
        {
            "createAt": 1700000000000,
            "authInfo": {"startTime": 1700000000001},
            "modelUrl": "https://cdn.example/model.zip",
        }
    )

    report = await async_get_config_entry_diagnostics(hass, entry)

    text = json.dumps(report, default=str)
    for value in ("1700000000000", "1700000000001", "cdn.example"):
        assert value not in text
    assert report["raw_rest"]["vehicle_1"]["charge"]["chargePlanList"][0][
        "startTime"
    ] == "0100"


async def test_model_download_keeps_the_url_but_not_in_the_capture(
    mock_api, monkeypatch
) -> None:
    url = "https://cdn.example/private/model.zip?sig=abc"
    mock_api.override_response(
        "/intl-app-gw/intl-app-user/api/car/get-vehicle-model",
        {"success": True, "data": {"modelUrl": url}},
    )
    mock_api.override_handler(
        "/private/model.zip", lambda request: httpx.Response(200, content=b"zip")
    )
    monkeypatch.setattr(
        "custom_components.deepal.deepal.intl._async_host_is_public",
        lambda host, resolver=None: asyncio.sleep(0, result=True),
    )
    events: list[dict] = []
    mock_api.client.on_exchange = events.append

    assert await mock_api.client.download_vehicle_model_archive("car-1") == b"zip"

    assert any(request.url.path == "/private/model.zip" for request in mock_api.requests)
    assert "cdn.example" not in json.dumps([redact_event(event) for event in events])


# ------------------------------------------------------------------ translations


def test_every_language_translates_the_missing_service() -> None:
    files = [COMPONENT / "strings.json", *sorted((COMPONENT / "translations").glob("*.json"))]
    assert len(files) == 8
    for path in files:
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["options"]["error"]["remote_control_unavailable"], path.name
        assert data["exceptions"]["remote_control_unavailable"]["message"], path.name


# ------------------------------------------------------------ review: masking

# All invented. None of them is one of the session values unless noted.
EMAIL = "persona.inventada@example.com"
PHONE = "+52 (55) 5555-0142"
LONG_NUMBER = 5215555550142
OPAQUE_TOKEN = "zz9FakeToken0001aaaa2222bbbb"
TYPED_PIN = "8642"
SECRETS = (
    EMAIL,
    PHONE,
    str(LONG_NUMBER),
    OPAQUE_TOKEN,
    TYPED_PIN,
    "test_token_123",
    "test_refresh_123",
    "test_cac_123",
    "test-rc-token",
    "TEST-USER-1",
    "vin-placeholder-1",
    "VIN-PLACEHOLDER-1",
)
HOSTILE_VALUES = [
    EMAIL,
    PHONE,
    LONG_NUMBER,
    str(LONG_NUMBER),
    OPAQUE_TOKEN,
    TYPED_PIN,
    int(TYPED_PIN),
    f"pin {TYPED_PIN}",
    "test_token_123",
    "test_refresh_123",
    "test_cac_123",
    "test-rc-token",
    "TEST-USER-1",
    "vin-placeholder-1",
]
#: Function codes that must survive, one of them containing the typed PIN.
FUNCTION_CODES = (
    "#socLeft",
    "remote_control",
    "Cnr_AllAcON",
    f"Seat_{TYPED_PIN}_Heat",
    "AirConditionerControlV2",
    "COMMON_1_1_01_001",
)


def _hostile_status() -> dict:
    return {
        "status": TYPED_PIN,
        "retryQuantity": LONG_NUMBER,
        "expireTime": PHONE,
        "id": EMAIL,
        "commandName": "kept-only-in-the-catalog",
        EMAIL: 1,
    }


def _hostile_catalog() -> list:
    nodes: list[dict] = [
        {"id": value, "applicationFuncCode": value, "strategyName": value}
        for value in HOSTILE_VALUES
    ]
    nodes.append({EMAIL: 1, OPAQUE_TOKEN: 2, PHONE: 3, "test_token_123": 4})
    nodes.extend({"propertyCode": code} for code in FUNCTION_CODES)
    return nodes


async def _capture_to_disk(entry, mock_api, directory: Path):
    capture = entry.runtime_data.capture
    capture.enabled = True
    capture._directory = directory
    await capture.async_start()
    mock_api.client.on_exchange = capture.record
    return capture


async def _probe_outputs(hass, entry, capture) -> dict[str, str]:
    """Return what each output says about the two queries."""
    # The capture writer is a background task that never ends, so waiting for
    # every background task would hang.
    async with asyncio.timeout(30):
        while (entry.runtime_data.coordinator.latam_probe or {}).get(
            "status"
        ) != "done":
            await asyncio.sleep(0.01)
    report = await async_get_config_entry_diagnostics(hass, entry)
    await capture.async_flush()
    lines = [
        json.loads(line)
        for path in sorted(capture._directory.glob("deepal_*.jsonl"))
        for line in path.read_text(encoding="utf-8").splitlines()
    ]

    def _responses(events: list) -> str:
        found = [
            event["response"]
            for event in events
            if event.get("path") in (USER_PIN_STATUS, CATALOG)
        ]
        assert found, "no probe exchange recorded"
        return json.dumps(found)

    return {
        "report": json.dumps(report["latam_remote_control_probe"]["queries"]),
        "recent_events": _responses(report["diagnostics_capture"]["recent_events"]),
        "capture_file": _responses(lines),
    }


async def test_probe_answers_hide_personal_values_in_every_output(
    hass: HomeAssistant, init_integration, mock_api, caplog, tmp_path
) -> None:
    entry = init_integration.entry
    _missing_car_control(mock_api)
    mock_api.client.rc_token = "test-rc-token"
    mock_api.client.enable_api_logging = True
    mock_api.override_response(
        USER_PIN_STATUS, {"success": True, "code": "0", "data": _hostile_status()}
    )
    mock_api.override_response(
        CATALOG, {"success": True, "code": TYPED_PIN, "data": _hostile_catalog()}
    )
    capture = await _capture_to_disk(entry, mock_api, tmp_path)

    await _save_pin(hass, entry, TYPED_PIN)

    outputs = await _probe_outputs(hass, entry, capture)
    outputs["debug_log"] = "\n".join(
        record.getMessage()
        for record in caplog.records
        if "API response path" in record.getMessage()
        and ("intl-app-user/api/security-code" in record.getMessage()
             or CATALOG in record.getMessage())
    )
    assert outputs["debug_log"]
    for name, text in outputs.items():
        # The function codes are the point of the beta.
        for code in FUNCTION_CODES:
            assert code in text, (name, code)
        for code in FUNCTION_CODES:
            text = text.replace(code, "")
        for secret in SECRETS:
            assert secret not in text, (name, secret)
        assert "kept-only-in-the-catalog" not in text, name


@pytest.mark.parametrize("status", [400, 401, 500])
async def test_probe_error_bodies_and_codes_hide_personal_values(
    hass: HomeAssistant, init_integration, mock_api, status, tmp_path
) -> None:
    entry = init_integration.entry
    _missing_car_control(mock_api)
    body = {
        "success": False,
        "code": {"userId": "test-user-1", "token": "test_token_123", "note": EMAIL},
        "msg": f"{EMAIL} {OPAQUE_TOKEN}",
        "data": {"id": EMAIL},
    }
    mock_api.override_response(USER_PIN_STATUS, body, status=status)
    mock_api.override_response(
        CATALOG, {**body, "code": f"denied {OPAQUE_TOKEN} {PHONE}"}, status=status
    )
    capture = await _capture_to_disk(entry, mock_api, tmp_path)

    await _save_pin(hass, entry, TYPED_PIN)

    for name, text in (await _probe_outputs(hass, entry, capture)).items():
        for secret in (*SECRETS, "test-user-1"):
            assert secret not in text, (name, secret)


async def test_probe_keeps_business_codes(
    hass: HomeAssistant, init_integration, mock_api
) -> None:
    entry = init_integration.entry
    _missing_car_control(mock_api)
    for path in (USER_PIN_STATUS, CATALOG):
        mock_api.override_response(
            path, {"success": False, "code": "COMMON_1_1_01_001"}
        )

    await _save_pin(hass, entry, TYPED_PIN)
    await _background(hass)

    report = await async_get_config_entry_diagnostics(hass, entry)
    for query in report["latam_remote_control_probe"]["queries"].values():
        assert query["code"] == "COMMON_1_1_01_001"


async def test_probe_hides_car_id_and_vin_inside_kept_fields(
    hass: HomeAssistant, init_integration, mock_api
) -> None:
    entry = init_integration.entry
    _missing_car_control(mock_api)
    mock_api.override_response(
        CATALOG,
        {
            "success": True,
            "data": [{"id": "car-1", "strategyName": "plan for VIN-PLACEHOLDER-1"}],
        },
    )

    await _save_pin(hass, entry, TYPED_PIN)
    await _background(hass)

    probe = init_integration.coordinator.latam_probe
    assert probe["queries"]["function_catalog"]["data"] == [
        {"id": "[redacted]", "strategyName": "[redacted]"}
    ]


# ------------------------------------------------------- review: JSON 404


@pytest.mark.parametrize(
    "body",
    [
        {"success": False, "code": "X_1", "msg": "no"},
        {"timestamp": 1, "status": 404, "error": "Not Found"},
    ],
    ids=["business_code", "no_code"],
)
async def test_latam_json_404_on_the_pin_status_is_unavailable(
    hass: HomeAssistant, init_integration, mock_api, body
) -> None:
    entry = init_integration.entry
    mock_api.client.environment = "release_znm"
    mock_api.override_response(PIN_STATUS, body, status=404)

    result = await _save_pin(hass, entry, TYPED_PIN)
    error = await _command(hass, "with_pin")
    await _background(hass)

    assert result["errors"] == {"base": "remote_control_unavailable"}
    assert error.translation_key == "remote_control_unavailable"
    assert mock_api.calls(PIN_CHECK) == 0
    assert mock_api.calls(USER_PIN_STATUS) == 1


async def test_europe_json_404_on_the_pin_status_is_unchanged(
    hass: HomeAssistant, init_integration, mock_api
) -> None:
    mock_api.override_response(
        PIN_STATUS, {"success": False, "code": "X_1"}, status=404
    )

    result = await _save_pin(hass, init_integration.entry, TYPED_PIN)
    error = await _command(hass, "with_pin")
    await _background(hass)

    assert result["errors"] == {"base": "invalid_pin"}
    assert error.translation_key == "command_failed"
    assert mock_api.calls(USER_PIN_STATUS) == 0


async def test_latam_json_404_on_check_code_is_unchanged(
    hass: HomeAssistant, init_integration, mock_api
) -> None:
    mock_api.client.environment = "release_znm"
    mock_api.override_response(
        PIN_CHECK, {"success": False, "code": "X_1"}, status=404
    )

    result = await _save_pin(hass, init_integration.entry, TYPED_PIN)
    await _background(hass)

    assert result["errors"] == {"base": "invalid_pin"}
    assert mock_api.calls(USER_PIN_STATUS) == 0


# ------------------------------------------------ review: unload and reload


def _held_route(mock_api, path: str, answer: httpx.Response):
    """Hold the answers of one route until released; count cancellations."""
    started, release, cancelled = asyncio.Event(), asyncio.Event(), []

    async def _handler(request: httpx.Request) -> httpx.Response:
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.append(request.url.path)
            raise
        return answer

    mock_api.override_handler(path, _handler)
    return started, release, cancelled


@pytest.mark.parametrize("action", ["unload", "reload"])
async def test_form_waiting_for_the_404_does_not_start_queries_afterwards(
    hass: HomeAssistant, init_integration, mock_api, action
) -> None:
    entry = init_integration.entry
    _missing_car_control(mock_api)
    started, release, _ = _held_route(
        mock_api, PIN_STATUS, httpx.Response(404, text=NGINX_404)
    )

    form = asyncio.create_task(_save_pin(hass, entry, TYPED_PIN))
    await started.wait()
    assert await getattr(hass.config_entries, f"async_{action}")(entry.entry_id)
    release.set()
    result = await form
    await _background(hass)

    assert result["errors"] == {"base": "remote_control_unavailable"}
    assert mock_api.calls(USER_PIN_STATUS) == 0
    assert mock_api.calls(CATALOG) == 0


async def test_command_waiting_for_the_404_does_not_start_queries_after_unload(
    hass: HomeAssistant, init_integration, mock_api
) -> None:
    entry = init_integration.entry
    _missing_car_control(mock_api)
    started, release, _ = _held_route(
        mock_api, SERIAL_NO, httpx.Response(404, text=NGINX_404)
    )

    command = asyncio.create_task(_command(hass, "without_pin"))
    await started.wait()
    assert await hass.config_entries.async_unload(entry.entry_id)
    release.set()
    error = await command
    await _background(hass)

    assert error.translation_key == "remote_control_unavailable"
    assert mock_api.calls(USER_PIN_STATUS) == 0
    assert mock_api.calls(CATALOG) == 0


@pytest.mark.parametrize("action", ["unload", "reload"])
async def test_running_queries_are_cancelled_with_the_entry(
    hass: HomeAssistant, init_integration, mock_api, action
) -> None:
    entry, coordinator = init_integration
    _missing_car_control(mock_api)
    started, release, cancelled = _held_route(
        mock_api, USER_PIN_STATUS, httpx.Response(200, json={"success": True})
    )
    await _command(hass, "without_pin")
    await started.wait()

    assert await getattr(hass.config_entries, f"async_{action}")(entry.entry_id)

    assert cancelled == [USER_PIN_STATUS]
    release.set()
    await _background(hass)
    assert coordinator.latam_probe["status"] == "running"
    assert "security_code_status" not in coordinator.latam_probe["queries"]
