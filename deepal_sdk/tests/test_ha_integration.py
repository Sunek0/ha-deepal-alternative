"""End-to-end Home Assistant tests driven by ``pytest-homeassistant``.

These tests exercise the integration through the official ``hass`` fixture,
``MockConfigEntry``, the config-entry manager, the entity platforms, the issue
registry and the coordinator timers. HTTP always goes through the shared
``mock_api`` fixture (``httpx.MockTransport``); MQTT tests keep the fake
transport and the suite never opens a real socket.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import timedelta
from enum import Enum
from unittest.mock import AsyncMock

import httpx
import pytest

from homeassistant import config_entries
from homeassistant.components.climate import HVACMode
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
    mock_component,
)

import custom_components.deepal as deepal_integration
from custom_components.deepal import config_flow
from custom_components.deepal.const import (
    CONF_ACCESS_TOKEN,
    CONF_ENVIRONMENT,
    CONF_REFRESH_TOKEN,
    CONF_SCAN_INTERVAL,
    CONF_VEHICLE_ID,
    CONF_WAKE,
    DOMAIN,
)
from custom_components.deepal.deepal import CommandResult, CommandResultStatus
from custom_components.deepal.deepal.endpoints import (
    INTL_CA_GET_AUTH_TOKEN,
    INTL_CA_GET_CONN_CONF,
    INTL_GET_MY_CARS,
    INTL_GET_VEHICLE_CONDITION,
    INTL_GET_VEHICLE_MODEL,
    INTL_LOGIN_BY_EMAIL_CODE,
    INTL_REFRESH_TOKEN,
)

from conftest import _condition_payload, _vehicle_payload


def _patch_config_flow_client(
    monkeypatch: pytest.MonkeyPatch, mock_api
) -> None:
    """Make config flow and entry setup use the shared mocked client."""
    monkeypatch.setattr(
        config_flow,
        "DeepalIntlClient",
        lambda **kwargs: mock_api.client,
    )

    def _build_client(hass, entry, *, on_exchange=None):
        return mock_api.client

    monkeypatch.setattr(deepal_integration, "_build_client", _build_client)


async def _run_intl_email_flow_to_code_step(
    hass: HomeAssistant,
) -> tuple[str, dict]:
    """Drive the user flow to the verification-code entry step."""
    if "frontend" not in hass.config.components:
        mock_component(hass, "frontend")
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"platform": "intl"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "intl_method"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"login_method": "email"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "intl_email"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            "country": "ES",
            "environment": "auto",
            "email": "test.user@example.com",
        },
    )
    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "intl_code_menu"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "intl_email_code"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "intl_email_code"
    return result["flow_id"], result


def _entity_id(hass: HomeAssistant, platform: str, unique_id: str) -> str:
    """Return the registered entity id for one unique id."""
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(platform, DOMAIN, unique_id)
    assert entity_id is not None, f"missing {platform} entity {unique_id}"
    return entity_id


def _stub_commands(
    monkeypatch: pytest.MonkeyPatch,
    mock_api,
) -> None:
    """Replace signed command calls with spies returning a success result."""
    client = mock_api.client

    async def _listing_vehicle(*args, **kwargs):
        return "cmd-inquiry"

    async def _result(*args, **kwargs):
        return CommandResult(
            status=CommandResultStatus.SUCCESS, code=0, raw={"resultCode": 0}
        )

    async def _send(*args, **kwargs):
        return "cmd-1"

    monkeypatch.setattr(
        client, "control_result_status", AsyncMock(side_effect=_result)
    )
    monkeypatch.setattr(
        client, "control_condition_inquiry", AsyncMock(side_effect=_listing_vehicle)
    )
    for name in (
        "control_air_conditioner",
        "control_charge_limit",
        "control_charge_plan_validity",
        "control_charge_schedule",
        "control_doors",
        "control_flashing_honking",
        "control_seats_heat",
        "control_seats_wind",
        "control_steering_wheel_heat",
        "control_windows",
        "control_trunk",
    ):
        monkeypatch.setattr(client, name, AsyncMock(side_effect=_send))


# ------------------------------------------------------------------ config flow


async def test_config_flow_success_creates_entry(
    hass: HomeAssistant,
    mock_api,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A valid login creates the config entry in the config-entry manager."""
    _patch_config_flow_client(monkeypatch, mock_api)
    flow_id, _ = await _run_intl_email_flow_to_code_step(hass)

    result = await hass.config_entries.flow.async_configure(
        flow_id, {"auth_code": "123456"}
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Test Car"
    entries = hass.config_entries.async_entries(DOMAIN)
    assert len(entries) == 1
    entry = entries[0]
    assert entry.data[CONF_VEHICLE_ID] == "car-1"
    assert entry.data[CONF_ACCESS_TOKEN] == "test_token_123"
    assert entry.unique_id == "VIN-PLACEHOLDER-1"
    await hass.async_block_till_done()


async def test_config_flow_invalid_credentials_surfaces_error(
    hass: HomeAssistant,
    mock_api,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rejected credentials keep the user on the code form with the auth error."""
    _patch_config_flow_client(monkeypatch, mock_api)
    mock_api.override_response(
        INTL_LOGIN_BY_EMAIL_CODE,
        {"success": False, "code": "401", "msg": "invalid credentials"},
        status=401,
    )
    flow_id, _ = await _run_intl_email_flow_to_code_step(hass)

    result = await hass.config_entries.flow.async_configure(
        flow_id, {"auth_code": "000000"}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "intl_email_code"
    assert result["errors"] == {"base": "invalid_auth"}
    assert hass.config_entries.async_entries(DOMAIN) == []


async def test_config_flow_unexpected_error_surfaces_error(
    hass: HomeAssistant,
    mock_api,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-auth gateway error maps to the generic form error."""
    _patch_config_flow_client(monkeypatch, mock_api)
    mock_api.override_response(
        INTL_LOGIN_BY_EMAIL_CODE,
        {"success": False, "code": "COMMON_1_1_01_005", "msg": "boom"},
        status=500,
    )
    flow_id, _ = await _run_intl_email_flow_to_code_step(hass)

    result = await hass.config_entries.flow.async_configure(
        flow_id, {"auth_code": "123456"}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "intl_email_code"
    assert result["errors"] == {"base": "cannot_connect"}
    assert hass.config_entries.async_entries(DOMAIN) == []


async def test_reauth_flow_recovers_from_coordinator_auth_failure(
    hass: HomeAssistant,
    init_integration,
    mock_api,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ConfigEntryAuthFailed starts reauth and a successful flow updates the entry."""
    entry, coordinator = init_integration
    _patch_config_flow_client(monkeypatch, mock_api)

    # Both the condition read and the reactive refresh are rejected.
    mock_api.override_response(
        INTL_GET_VEHICLE_CONDITION,
        {"success": False, "code": "401", "msg": "expired"},
        status=401,
    )
    mock_api.override_response(
        INTL_REFRESH_TOKEN,
        {"success": False, "code": "401", "msg": "expired"},
        status=401,
    )
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert coordinator.last_update_success is False
    reauth_flows = [
        flow
        for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        if flow["context"].get("source") == config_entries.SOURCE_REAUTH
    ]
    assert len(reauth_flows) == 1
    flow_id = reauth_flows[0]["flow_id"]

    # The condition route works again and the reauth login issues a new token.
    mock_api.clear_overrides()
    mock_api.override_response(
        INTL_LOGIN_BY_EMAIL_CODE,
        {
            "success": True,
            "code": "0",
            "data": {
                "token": "reauth_token_456",
                "refreshToken": "reauth_refresh_456",
                "cacToken": "reauth_cac_456",
                "userId": "test-user-1",
            },
        },
    )

    result = await hass.config_entries.flow.async_configure(
        flow_id, {"login_method": "email"}
    )
    assert result["step_id"] == "intl_email"
    result = await hass.config_entries.flow.async_configure(
        flow_id,
        {
            "country": "ES",
            "environment": "auto",
            "email": "test.user@example.com",
        },
    )
    assert result["step_id"] == "intl_code_menu"
    result = await hass.config_entries.flow.async_configure(
        flow_id, {"next_step_id": "intl_email_code"}
    )
    assert result["step_id"] == "intl_email_code"
    result = await hass.config_entries.flow.async_configure(
        flow_id, {"auth_code": "123456"}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data[CONF_ACCESS_TOKEN] == "reauth_token_456"
    assert entry.data[CONF_REFRESH_TOKEN] == "reauth_refresh_456"


async def test_options_flow_updates_options_and_reloads(
    hass: HomeAssistant,
    init_integration,
) -> None:
    """Saving options updates the entry and reloads the integration."""
    entry, coordinator = init_integration
    old_coordinator = coordinator

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_SCAN_INTERVAL: 120,
            CONF_WAKE: False,
            "mqtt_live_session": False,
            "enable_location": False,
            CONF_ENVIRONMENT: "release_eu",
            "control_pin": "1234",
            "diagnostics": {
                "enable_diagnostics_capture": False,
                "diagnostics_action": "none",
                "diagnostics_confirm_delete": False,
            },
        },
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options[CONF_SCAN_INTERVAL] == 120
    assert entry.options[CONF_WAKE] is False
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.coordinator is not old_coordinator
    assert entry.runtime_data.coordinator.update_interval == timedelta(seconds=120)


# ------------------------------------------------------------------ coordinator


async def test_init_integration_populates_coordinator_data(
    hass: HomeAssistant,
    init_integration,
    mock_api,
) -> None:
    """The shared fixture sets up the entry and the first refresh fills data."""
    entry, coordinator = init_integration

    assert entry.state is ConfigEntryState.LOADED
    assert list(coordinator.data) == ["car-1"]
    condition = coordinator.data["car-1"]
    assert condition.battery.soc_percentage == 82
    assert condition.battery.remaining_range_km == 410
    assert condition.total_odometer_km == 12450
    assert condition.condition_source == "rest"
    assert mock_api.calls(INTL_GET_MY_CARS) >= 1
    assert mock_api.calls(INTL_GET_VEHICLE_CONDITION) >= 1
    assert mock_api.calls(INTL_GET_VEHICLE_MODEL) >= 1
    # The designed empty response is handled without a real model download.
    assert hass.states.get("sensor.test_car_battery_level").state == "82"


async def test_unload_removes_entities_and_reload_does_not_duplicate(
    hass: HomeAssistant,
    init_integration,
) -> None:
    """Unload stops the coordinator and removes states; reload re-creates once."""
    entry, coordinator = init_integration
    registry = er.async_get(hass)
    before = er.async_entries_for_config_entry(registry, entry.entry_id)
    before_unique = {
        (entity_entry.domain, entity_entry.unique_id) for entity_entry in before
    }
    assert hass.states.get("sensor.test_car_battery_level").state == "82"

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.NOT_LOADED
    unloaded_state = hass.states.get("sensor.test_car_battery_level")
    assert unloaded_state is None or unloaded_state.state == "unavailable"
    assert coordinator._unsub_refresh is None
    assert coordinator._shutdown_requested is True

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    new_coordinator = entry.runtime_data.coordinator
    assert new_coordinator is not coordinator
    assert hass.states.get("sensor.test_car_battery_level").state == "82"
    after = er.async_entries_for_config_entry(registry, entry.entry_id)
    after_unique = {
        (entity_entry.domain, entity_entry.unique_id) for entity_entry in after
    }
    assert after_unique == before_unique
    assert len(after) == len(before)


async def test_auth_failure_puts_entry_in_reauth_while_staying_loaded(
    hass: HomeAssistant,
    init_integration,
    mock_api,
) -> None:
    """An auth failure while polling starts reauth without unloading the entry."""
    entry, coordinator = init_integration
    mock_api.override_response(
        INTL_GET_VEHICLE_CONDITION,
        {"success": False, "code": "401"},
        status=401,
    )
    mock_api.override_response(
        INTL_REFRESH_TOKEN,
        {"success": False, "code": "401"},
        status=401,
    )

    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert coordinator.last_update_success is False
    assert isinstance(coordinator.last_exception, ConfigEntryAuthFailed)
    reauth_flows = [
        flow
        for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        if flow["context"].get("source") == config_entries.SOURCE_REAUTH
    ]
    assert len(reauth_flows) == 1


async def test_api_failure_keeps_last_data(
    hass: HomeAssistant,
    init_integration,
    mock_api,
) -> None:
    """A gateway error raises UpdateFailed and keeps the last published data."""
    entry, coordinator = init_integration
    previous = coordinator.data
    mock_api.override_response(
        INTL_GET_VEHICLE_CONDITION,
        {"success": False, "code": "401", "msg": "expired"},
        status=401,
    )
    mock_api.override_response(
        INTL_REFRESH_TOKEN,
        {"success": False, "code": "COMMON_1_1_01_005", "msg": "server error"},
        status=500,
    )

    await coordinator.async_refresh()

    assert entry.state is ConfigEntryState.LOADED
    assert coordinator.last_update_success is False
    assert isinstance(coordinator.last_exception, UpdateFailed)
    assert coordinator.data is previous
    assert coordinator.data["car-1"].battery.soc_percentage == 82
    assert hass.states.get("sensor.test_car_battery_level").state == "unavailable"


async def test_transport_failure_keeps_last_data(
    hass: HomeAssistant,
    init_integration,
    mock_api,
) -> None:
    """A transport failure raises UpdateFailed and keeps the last published data."""
    entry, coordinator = init_integration
    previous = coordinator.data
    mock_api.override_response(
        INTL_GET_VEHICLE_CONDITION,
        {"success": False, "code": "401", "msg": "expired"},
        status=401,
    )
    mock_api.override_error(
        INTL_REFRESH_TOKEN, httpx.ConnectError("network down")
    )

    await coordinator.async_refresh()

    assert entry.state is ConfigEntryState.LOADED
    assert coordinator.last_update_success is False
    assert isinstance(coordinator.last_exception, UpdateFailed)
    assert coordinator.data is previous
    assert coordinator.data["car-1"].battery.soc_percentage == 82
    assert hass.states.get("sensor.test_car_battery_level").state == "unavailable"


async def test_time_driven_refresh_updates_coordinator_and_state(
    hass: HomeAssistant,
    init_integration,
    mock_api,
) -> None:
    """Advancing the harness clock triggers the scheduled poll."""
    entry, coordinator = init_integration
    before_calls = mock_api.condition_calls
    updated = _condition_payload(
        soc=64,
        remaining_range=355,
        odometer=12500,
        timestamp="2023-11-14T22:23:20Z",
    )
    mock_api.set_condition(updated)

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=305))
    await hass.async_block_till_done()

    assert mock_api.condition_calls == before_calls + 1
    assert coordinator.data["car-1"].battery.soc_percentage == 64
    assert hass.states.get("sensor.test_car_battery_level").state == "64"
    assert hass.states.get("sensor.test_car_remaining_range").state == "355"


# ------------------------------------------------------------------ entities


async def test_sensor_and_binary_sensor_states_use_translated_names(
    hass: HomeAssistant,
    init_integration,
) -> None:
    """Sensors and binary sensors are registered with unique ids and names."""
    entry, _ = init_integration
    registry = er.async_get(hass)

    battery_id = _entity_id(hass, "sensor", "deepal_car-1_battery_soc")
    battery_state = hass.states.get(battery_id)
    assert battery_state.state == "82"
    assert battery_state.attributes["friendly_name"] == "Test Car Battery level"
    assert battery_state.attributes["unit_of_measurement"] == "%"
    assert battery_state.attributes["device_class"] == "battery"
    battery_entry = registry.async_get(battery_id)
    assert battery_entry.unique_id == "deepal_car-1_battery_soc"
    assert battery_entry.translation_key == "battery_level"

    vin_id = _entity_id(hass, "sensor", "deepal_car-1_vin")
    vin_state = hass.states.get(vin_id)
    assert vin_state.state == "VIN-PLACEHOLDER-1"
    assert vin_state.attributes["friendly_name"] == "Test Car VIN"

    charger_id = _entity_id(hass, "binary_sensor", "deepal_car-1_charger_plugged")
    charger_state = hass.states.get(charger_id)
    assert charger_state.state == STATE_OFF
    assert charger_state.attributes["friendly_name"] == "Test Car Charger plugged in"
    assert charger_state.attributes["device_class"] == "plug"


async def test_entity_state_updates_after_coordinator_refresh(
    hass: HomeAssistant,
    init_integration,
    mock_api,
) -> None:
    """A newer condition updates the state registered in ``hass.states``."""
    entry, coordinator = init_integration
    battery_id = _entity_id(hass, "sensor", "deepal_car-1_battery_soc")
    charger_id = _entity_id(hass, "binary_sensor", "deepal_car-1_charger_plugged")
    assert hass.states.get(battery_id).state == "82"
    assert hass.states.get(charger_id).state == STATE_OFF

    updated = _condition_payload(
        soc=57,
        timestamp="2023-11-14T22:23:20Z",
    )
    updated["charge"]["chargeStatus"] = 1
    updated["charge"]["chargeConStatus"] = 3
    mock_api.set_condition(updated)
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert hass.states.get(battery_id).state == "57"
    assert hass.states.get(charger_id).state == STATE_ON


async def test_entity_platforms_are_registered(
    hass: HomeAssistant,
    init_integration,
) -> None:
    """Every supported platform creates its entity and exposes a state."""
    entry, _ = init_integration
    registry = er.async_get(hass)

    expected = {
        ("climate", "deepal_car-1_cabin_climate"): "heat_cool",
        ("cover", "deepal_car-1_boot_cover"): "closed",
        ("cover", "deepal_car-1_windows_cover"): "closed",
        ("lock", "deepal_car-1_doors_lock"): "locked",
        ("number", "deepal_car-1_charge_limit"): "80",
        ("number", "deepal_car-1_seat_front_left_heating_control"): "0",
        ("switch", "deepal_car-1_charge_schedule"): STATE_ON,
        ("switch", "deepal_car-1_steering_wheel_heating"): STATE_OFF,
        ("time", "deepal_car-1_charge_schedule_start"): "01:00:00",
        ("time", "deepal_car-1_charge_schedule_end"): "08:00:00",
    }
    for (platform, unique_id), expected_state in expected.items():
        entity_id = _entity_id(hass, platform, unique_id)
        state = hass.states.get(entity_id)
        assert state is not None, entity_id
        assert state.state == expected_state
        assert state.attributes["friendly_name"]

    for unique_id in (
        "deepal_car-1_refresh",
        "deepal_car-1_flash_lights",
        "deepal_car-1_honk_horn",
        "deepal_car-1_flash_and_honk",
    ):
        assert registry.async_get_entity_id("button", DOMAIN, unique_id)

    image_id = _entity_id(hass, "image", "deepal_car-1_vehicle_image")
    image_state = hass.states.get(image_id)
    assert image_state is not None
    assert image_state.attributes["friendly_name"] == "Test Car Vehicle image"


def _snapshot_plain(value):
    """Normalize Home Assistant enum keys and values to stable primitives."""
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Mapping):
        return {str(_snapshot_plain(key)): _snapshot_plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_snapshot_plain(item) for item in value]
    return value


async def test_loaded_entry_entity_state_snapshot(
    hass: HomeAssistant,
    init_integration,
    snapshot,
) -> None:
    """The enabled entity states of a loaded entry match the stored snapshot."""
    entry, _ = init_integration
    registry = er.async_get(hass)
    states = {}
    for entity_entry in sorted(
        er.async_entries_for_config_entry(registry, entry.entry_id),
        key=lambda item: item.entity_id,
    ):
        state = hass.states.get(entity_entry.entity_id)
        if state is None:
            continue
        attributes = dict(state.attributes)
        # The image entity mints a random access token on every setup; keep the
        # stable proxy path in the snapshot and drop the per-run token.
        attributes.pop("access_token", None)
        if "entity_picture" in attributes:
            attributes["entity_picture"] = (
                "/api/image_proxy/image.test_car_vehicle_image"
            )
        states[entity_entry.entity_id] = {
            "state": state.state,
            "attributes": _snapshot_plain(attributes),
        }
    assert states == snapshot


async def test_entity_actions_dispatch_through_hass_services(
    hass: HomeAssistant,
    init_integration,
    mock_api,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Service calls update the state and dispatch the SDK command."""
    entry, coordinator = init_integration
    _stub_commands(monkeypatch, mock_api)
    client = mock_api.client

    switch_id = _entity_id(hass, "switch", "deepal_car-1_steering_wheel_heating")
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": switch_id}, blocking=True
    )
    await hass.async_block_till_done()
    client.control_steering_wheel_heat.assert_awaited_with("car-1", True)
    assert hass.states.get(switch_id).state == STATE_ON

    number_id = _entity_id(hass, "number", "deepal_car-1_charge_limit")
    await hass.services.async_call(
        "number", "set_value", {"entity_id": number_id, "value": 90}, blocking=True
    )
    await hass.async_block_till_done()
    client.control_charge_limit.assert_awaited_with("car-1", 90)
    assert hass.states.get(number_id).state == "90"

    climate_id = _entity_id(hass, "climate", "deepal_car-1_cabin_climate")
    await hass.services.async_call(
        "climate",
        "set_hvac_mode",
        {"entity_id": climate_id, "hvac_mode": HVACMode.OFF},
        blocking=True,
    )
    await hass.async_block_till_done()
    client.control_air_conditioner.assert_awaited_with("car-1", False, 22.5)
    assert hass.states.get(climate_id).state == "off"

    lock_id = _entity_id(hass, "lock", "deepal_car-1_doors_lock")
    await hass.services.async_call(
        "lock", "unlock", {"entity_id": lock_id}, blocking=True
    )
    await hass.async_block_till_done()
    client.control_doors.assert_awaited_with("car-1", True)
    assert hass.states.get(lock_id).state == "unlocked"

    cover_id = _entity_id(hass, "cover", "deepal_car-1_boot_cover")
    await hass.services.async_call(
        "cover", "open_cover", {"entity_id": cover_id}, blocking=True
    )
    await hass.async_block_till_done()
    client.control_trunk.assert_awaited_with("car-1", True)
    assert hass.states.get(cover_id).state == "open"

    button_id = _entity_id(hass, "button", "deepal_car-1_honk_horn")
    await hass.services.async_call(
        "button", "press", {"entity_id": button_id}, blocking=True
    )
    await hass.async_block_till_done()
    client.control_flashing_honking.assert_awaited_with("car-1", 2)

    time_id = _entity_id(hass, "time", "deepal_car-1_charge_schedule_start")
    await hass.services.async_call(
        "time",
        "set_value",
        {"entity_id": time_id, "time": "02:30:00"},
        blocking=True,
    )
    await hass.async_block_till_done()
    client.control_charge_schedule.assert_awaited()
    assert hass.states.get(time_id).state == "02:30:00"

    image_id = _entity_id(hass, "image", "deepal_car-1_vehicle_image")
    old_image_state = hass.states.get(image_id).state
    updated = _condition_payload(
        timestamp="2023-11-14T22:23:20Z",
    )
    mock_api.set_condition(updated)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(image_id).state != old_image_state
    assert hass.states.get(image_id).state == "2023-11-14T22:23:20+00:00"


# ------------------------------------------------------------------ repairs / guard


async def test_repair_issue_is_created_and_cleared_through_hass(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_api,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The MQTT reauth repair is visible in the issue registry and clears."""
    from conftest import _patch_helpers

    _patch_helpers(monkeypatch, mock_api)
    if "frontend" not in hass.config.components:
        mock_component(hass, "frontend")
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry, data={**config_entry.data, "user_id": ""}
    )
    mock_api.client.user_id = None
    # TLV is an MQTT-capable vehicle but keeps the REST condition path, so the
    # reload after clearing the repair never opens a broker connection.
    mock_api.vehicles = [_vehicle_payload(protocol_type="TLV")]
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    issue_id = f"mqtt_user_id_missing_{config_entry.entry_id}"
    registry = ir.async_get(hass)
    assert registry.async_get_issue(DOMAIN, issue_id) is not None

    mock_api.client.user_id = "test-user-1"
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()

    assert registry.async_get_issue(DOMAIN, issue_id) is None
    assert config_entry.state is ConfigEntryState.LOADED
    assert (
        config_entry.runtime_data.coordinator.vehicles[0].protocol_type == "TLV"
    )


async def test_mqtt_vehicle_without_any_account_id_explains_the_failed_setup(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_api,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A gateway without a REST condition still gets the repair (issue #16)."""
    from conftest import _patch_helpers

    _patch_helpers(monkeypatch, mock_api)
    if "frontend" not in hass.config.components:
        mock_component(hass, "frontend")
    config_entry.add_to_hass(hass)
    mock_api.client.user_id = None
    mock_api.vehicles = [_vehicle_payload(protocol_type="MQTT")]
    mock_api.override_handler(
        "/intl-app-gw/intl-app-car-condition/api/vehicle/condition",
        lambda request: httpx.Response(
            404, text="<html><title>404 Not Found</title></html>"
        ),
    )

    assert not await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert "the login returned no account id" in (config_entry.reason or "")
    issue_id = f"mqtt_user_id_missing_{config_entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None


async def test_mqtt_setup_uses_the_second_account_id_after_a_refused_subscription(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_api,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first setup already tries both Latin American account ids."""
    from conftest import _patch_helpers
    from test_intl_client import (
        _account_token_handler,
        _install_account_id_brokers,
        _mqtt_config,
        _opened,
    )

    events = _install_account_id_brokers(monkeypatch, {"ca-1": "suback"})
    requested: list[str] = []
    _patch_helpers(monkeypatch, mock_api)
    if "frontend" not in hass.config.components:
        mock_component(hass, "frontend")
    config_entry.add_to_hass(hass)
    mock_api.client.user_id = None
    mock_api.client.ca_user_id = "ca-1"
    mock_api.client.cac_user_id = "cac-1"
    mock_api.vehicles = [_vehicle_payload(protocol_type="MQTT")]
    mock_api.override_response(
        INTL_CA_GET_CONN_CONF, {"success": True, "code": "0", "data": _mqtt_config()}
    )
    mock_api.override_handler(
        INTL_CA_GET_AUTH_TOKEN, _account_token_handler(requested)
    )
    mock_api.override_handler(
        INTL_GET_VEHICLE_CONDITION,
        lambda request: httpx.Response(
            404, text="<html><title>404 Not Found</title></html>"
        ),
    )

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.LOADED
    condition = config_entry.runtime_data.coordinator.data["car-1"]
    assert condition.battery.soc_percentage == 71
    assert requested == ["ca-1", "cac-1"]
    assert _opened(events) == ["ca-1", "cac-1"]


async def test_entry_account_ids_reach_the_client(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """The alternative account ids survive a restart through the entry."""
    from custom_components.deepal import _build_client

    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry,
        data={
            **config_entry.data,
            "user_id": "",
            "ca_user_id": "ca-1",
            "cac_user_id": "cac-1",
        },
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={}))
    ) as http_client:
        monkey = pytest.MonkeyPatch()
        monkey.setattr(
            "custom_components.deepal.get_async_client", lambda hass: http_client
        )
        try:
            client = _build_client(hass, config_entry)
        finally:
            monkey.undo()
    assert client.mqtt_user_ids == ("ca-1", "cac-1")


async def test_real_network_guard_is_active(hass: HomeAssistant) -> None:
    """The suite's network guard rejects a real transport or MQTT socket."""
    from conftest import assert_mock_http_client, guard_canary

    client = httpx.AsyncClient(transport=httpx.AsyncHTTPTransport())
    try:
        with pytest.raises(AssertionError, match="MockTransport"):
            assert_mock_http_client(client)
    finally:
        await client.aclose()
    assert await guard_canary() is True
