"""Home Assistant integration regression tests (2026.11 baseline).

The tests exercise units, device information, unique ids and the
duplicate-vehicle guard without starting a Home Assistant runtime.
"""

# The imports below must follow ``pytest.importorskip`` and the ``sys.path``
# bootstrap, so they intentionally are not at the top of the module.
# ruff: noqa: E402

import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("homeassistant")

from homeassistant.const import (
    CONCENTRATION_MICROGRAMS_PER_CUBIC_METER,
    UnitOfDensity,
    UnitOfRatio,
    UnitOfVolume,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import custom_components.deepal as deepal_integration
from custom_components.deepal import (
    binary_sensor,
    button,
    climate,
    config_flow,
    cover,
    diagnostics,
    entity,
    image,
    lock,
    number,
    repairs,
    sensor,
    switch,
)
from custom_components.deepal import async_remove_config_entry_device
from custom_components.deepal import time as time_platform
from custom_components.deepal.charging import ChargingSessionManager
from custom_components.deepal.coordinator import WakeResult
from custom_components.deepal.const import (
    CONF_ACCESS_TOKEN,
    CONF_CONTROL_PIN,
    CONF_ENVIRONMENT,
    CONF_VEHICLE_ID,
    CONF_WAKE,
    ENVIRONMENT_AUTO,
    POWER_STATUS_ON_VALUES,
    environment_for_country,
    resolve_environment,
)
from custom_components.deepal.deepal import (
    DeepalAPIError,
    DeepalAuthError,
    DeepalError,
    DeepalIntlClient,
    DeepalRateLimitError,
    VehicleCapabilities,
)
from custom_components.deepal.deepal.mqtt import MqttExchangeResult, normalize_s07_params
from custom_components.deepal.vehicle_model import (
    display_model_name,
    is_bev,
    is_phev,
    is_s05,
    is_s05_phev,
    supports_charge_limit,
    supports_fuel,
    uses_s05_charge_enum,
)
from deepal.models import Vehicle, VehicleCondition

from homeassistant.components.diagnostics.const import REDACTED
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.httpx_client import DATA_ASYNC_CLIENT
from homeassistant.util.ssl import SSL_ALPN_HTTP11

INTEGRATION_DIR = REPO_ROOT / "custom_components" / "deepal"
HACS_METADATA = REPO_ROOT / "hacs.json"
TRANSLATION_FILES = [
    INTEGRATION_DIR / "strings.json",
    INTEGRATION_DIR / "translations" / "en.json",
    INTEGRATION_DIR / "translations" / "es.json",
    INTEGRATION_DIR / "translations" / "de.json",
    INTEGRATION_DIR / "translations" / "fr.json",
    INTEGRATION_DIR / "translations" / "it.json",
    INTEGRATION_DIR / "translations" / "pl.json",
    INTEGRATION_DIR / "translations" / "pt.json",
]

ALLOWED_DEVICE_INFO_FIELDS = {"identifiers", "name", "manufacturer", "model"}


def _fake_hass() -> SimpleNamespace:
    """Minimal hass double for entities that initialize their HTTP client."""

    async def async_add_executor_job(func, *args):
        return func(*args)

    return SimpleNamespace(
        data={
            DATA_ASYNC_CLIENT: {
                (False, SSL_ALPN_HTTP11): SimpleNamespace(),
                (True, SSL_ALPN_HTTP11): SimpleNamespace(),
            }
        },
        async_add_executor_job=async_add_executor_job,
    )


class FakeCoordinator:
    """Minimal coordinator double for entity construction."""

    def __init__(self) -> None:
        self.data: dict = {}
        self.update_interval = None
        self.client = None
        self.hass = _fake_hass()
        self.mqtt_vehicles: set[str] = set()
        self.capabilities: dict = {}
        self.entry = SimpleNamespace(options={})

    def vehicle_capabilities(self, car_id: str):
        """Return the cached capabilities for a vehicle, if any."""
        return self.capabilities.get(car_id)


def _fake_vehicle() -> SimpleNamespace:
    return SimpleNamespace(
        car_id="car-1",
        vin="test-vin",
        series_name="Deepal S05 Max",
        series_code=None,
        car_name=None,
        model_name=None,
        model_code=None,
        thumbnail_url=None,
        license_plate=None,
        car_platform=None,
    )


def _entities_by_platform() -> dict[str, list]:
    coordinator = FakeCoordinator()
    vehicle = _fake_vehicle()
    return {
        "sensor": [
            sensor.DeepalBatterySocSensor(coordinator, vehicle),
            sensor.DeepalRemainingRangeSensor(coordinator, vehicle),
            sensor.DeepalOdometerSensor(coordinator, vehicle),
            sensor.DeepalVinSensor(coordinator, vehicle),
            sensor.DeepalTirePressureSensor(coordinator, vehicle, "front_left"),
            sensor.DeepalSeatLevelSensor(
                coordinator, vehicle, "front_left", "heating_level"
            ),
            sensor.DeepalChargeStatusSensor(coordinator, vehicle),
            sensor.DeepalPowerStatusSensor(coordinator, vehicle),
            sensor.DeepalChargeModeSensor(coordinator, vehicle),
            *(
                sensor.DeepalSensor(coordinator, vehicle, description)
                for description in sensor.SENSORS
                if description.key != "charge_status"
            ),
        ],
        "binary_sensor": [
            binary_sensor.DeepalChargerPluggedBinarySensor(coordinator, vehicle),
            binary_sensor.DeepalDoorsLockedBinarySensor(coordinator, vehicle),
            binary_sensor.DeepalTireAlarmBinarySensor(
                coordinator, vehicle, "front_left"
            ),
            binary_sensor.DeepalWindowBinarySensor(
                coordinator, vehicle, "front_left_open"
            ),
            binary_sensor.DeepalSteeringWheelHeaterBinarySensor(coordinator, vehicle),
            *(
                binary_sensor.DeepalBinarySensor(coordinator, vehicle, description)
                for description in binary_sensor.BINARY_SENSORS
            ),
        ],
        "climate": [climate.DeepalCabinClimateEntity(coordinator, vehicle)],
        "button": [
            button.DeepalRefreshButton(coordinator, vehicle),
            button.DeepalFlashLightsButton(coordinator, vehicle),
            button.DeepalHonkHornButton(coordinator, vehicle),
            button.DeepalFlashAndHonkButton(coordinator, vehicle),
        ],
        "lock": [lock.DeepalDoorsLock(coordinator, vehicle)],
        "cover": [
            cover.DeepalWindowsCover(coordinator, vehicle),
            cover.DeepalTrunkCover(coordinator, vehicle),
        ],
        "switch": [
            switch.DeepalChargeScheduleSwitch(coordinator, vehicle),
            switch.DeepalSteeringWheelHeatSwitch(coordinator, vehicle),
        ],
        "number": [
            number.DeepalChargeLimitNumber(coordinator, vehicle),
            number.DeepalSeatLevelNumber(
                coordinator, vehicle, "front_left", "heating"
            ),
            number.DeepalSeatLevelNumber(
                coordinator, vehicle, "front_left", "ventilation"
            ),
            number.DeepalSeatLevelNumber(
                coordinator, vehicle, "front_right", "heating"
            ),
            number.DeepalSeatLevelNumber(
                coordinator, vehicle, "front_right", "ventilation"
            ),
        ],
        "time": [
            time_platform.DeepalChargeScheduleTime(
                coordinator,
                vehicle,
                "charge_schedule_start",
                "start",
            )
        ],
        "image": [image.DeepalVehicleImage(coordinator, vehicle)],
    }


@pytest.mark.asyncio
async def test_refresh_button_skips_the_full_poll_after_a_fresh_wake() -> None:
    coordinator = FakeCoordinator()
    vehicle = _fake_vehicle()
    refresh = button.DeepalRefreshButton(coordinator, vehicle)
    calls: list[str] = []

    async def refresh_vehicle(car_id: str) -> WakeResult:
        calls.append("refresh")
        return WakeResult.FRESH

    async def request_refresh() -> None:
        calls.append("poll")

    coordinator.async_refresh_vehicle = refresh_vehicle
    coordinator.async_request_refresh = request_refresh

    await refresh.async_press()

    assert calls == ["refresh"]


@pytest.mark.asyncio
async def test_refresh_button_does_not_inquire_when_the_wake_is_not_needed() -> None:
    coordinator = FakeCoordinator()
    vehicle = _fake_vehicle()
    refresh = button.DeepalRefreshButton(coordinator, vehicle)
    calls: list[str] = []

    async def refresh_vehicle(car_id: str) -> WakeResult:
        calls.append("refresh")
        return WakeResult.NOT_NEEDED

    async def condition_inquiry(car_id: str) -> None:
        calls.append("inquiry")

    async def request_refresh() -> None:
        calls.append("poll")

    coordinator.async_refresh_vehicle = refresh_vehicle
    coordinator.async_condition_inquiry = condition_inquiry
    coordinator.async_request_refresh = request_refresh

    await refresh.async_press()

    assert calls == ["refresh", "poll"]


@pytest.mark.asyncio
async def test_refresh_button_falls_back_after_a_failed_wake() -> None:
    coordinator = FakeCoordinator()
    vehicle = _fake_vehicle()
    refresh = button.DeepalRefreshButton(coordinator, vehicle)
    calls: list[str] = []

    async def refresh_vehicle(car_id: str) -> WakeResult:
        calls.append("refresh")
        return WakeResult.FAILED

    async def condition_inquiry(car_id: str) -> None:
        calls.append("inquiry")

    async def request_refresh() -> None:
        calls.append("poll")

    coordinator.async_refresh_vehicle = refresh_vehicle
    coordinator.async_condition_inquiry = condition_inquiry
    coordinator.async_request_refresh = request_refresh

    await refresh.async_press()

    assert calls == ["refresh", "inquiry", "poll"]


@pytest.mark.asyncio
async def test_refresh_button_falls_back_when_the_wake_is_throttled() -> None:
    coordinator = FakeCoordinator()
    vehicle = _fake_vehicle()
    refresh = button.DeepalRefreshButton(coordinator, vehicle)
    calls: list[str] = []

    async def refresh_vehicle(car_id: str) -> WakeResult:
        calls.append("refresh")
        return WakeResult.THROTTLED

    async def condition_inquiry(car_id: str) -> None:
        calls.append("inquiry")

    async def request_refresh() -> None:
        calls.append("poll")

    coordinator.async_refresh_vehicle = refresh_vehicle
    coordinator.async_condition_inquiry = condition_inquiry
    coordinator.async_request_refresh = request_refresh

    await refresh.async_press()

    assert calls == ["refresh", "inquiry", "poll"]


@pytest.mark.asyncio
async def test_refresh_button_reports_no_fresh_report() -> None:
    coordinator = FakeCoordinator()
    vehicle = _fake_vehicle()
    refresh = button.DeepalRefreshButton(coordinator, vehicle)

    async def refresh_vehicle(car_id: str) -> WakeResult:
        return WakeResult.NO_REPORT

    coordinator.async_refresh_vehicle = refresh_vehicle

    with pytest.raises(HomeAssistantError) as err:
        await refresh.async_press()

    assert err.value.translation_key == "wake_no_fresh_report"


def test_hacs_metadata_declares_supported_baseline() -> None:
    metadata = json.loads(HACS_METADATA.read_text(encoding="utf-8"))
    assert metadata["name"] == "Deepal Alternative"
    assert metadata["homeassistant"] == "2026.11.0"
    assert set(metadata["country"]) == {
        "ES",
        "PT",
        "GB",
        "IE",
        "FR",
        "BE",
        "LU",
        "DE",
        "AT",
        "CH",
        "IT",
        "GR",
        "PL",
    }


def test_manifest_metadata_follows_ha_conventions() -> None:
    manifest = json.loads(
        (INTEGRATION_DIR / "manifest.json").read_text(encoding="utf-8")
    )

    assert manifest["domain"] == "deepal"
    assert manifest["integration_type"] == "hub"
    assert manifest["loggers"] == ["deepal_sdk"]
    assert manifest["version"]
    assert manifest["requirements"] == ["pydantic>=2.14.0"]


def test_country_options_have_dial_codes() -> None:
    assert set(config_flow.COUNTRY_OPTIONS) == set(config_flow.COUNTRY_DIAL_CODES)
    assert config_flow.COUNTRY_OPTIONS["GR"] == "Greece (+30)"
    assert config_flow.COUNTRY_DIAL_CODES["GR"] == "30"
    assert config_flow.COUNTRY_OPTIONS["NO"] == "Norway (+47)"
    assert config_flow.COUNTRY_DIAL_CODES["NO"] == "47"
    assert config_flow.COUNTRY_OPTIONS["PL"] == "Polska (+48)"
    assert config_flow.COUNTRY_DIAL_CODES["PL"] == "48"


def test_build_client_injects_the_shared_httpx_client(monkeypatch) -> None:
    shared = object()
    monkeypatch.setattr(deepal_integration, "get_async_client", lambda hass: shared)
    hass = SimpleNamespace()

    intl_entry = SimpleNamespace(
        data={"platform": "intl", "access_token": "test_token_123"},
        options={},
    )
    intl_client = deepal_integration._build_client(hass, intl_entry)
    assert intl_client._client is shared
    assert intl_client._external_client is True

    sda_entry = SimpleNamespace(
        data={"platform": "sda", "access_token": "test_token_123"},
        options={},
    )
    sda_client = deepal_integration._build_client(hass, sda_entry)
    assert sda_client._client is shared
    assert sda_client._external_client is True


def test_build_client_resolves_an_automatic_environment(monkeypatch) -> None:
    monkeypatch.setattr(deepal_integration, "get_async_client", lambda hass: object())
    entry = SimpleNamespace(
        data={
            "platform": "intl",
            "access_token": "test_token_123",
            "country": "EC",
            "environment": "auto",
        },
        options={},
    )

    client = deepal_integration._build_client(SimpleNamespace(), entry)

    assert client.country == "EC"
    assert client.environment == "release_znm"
    assert client.base_url == "https://m.mx.changanauto.link"


def test_build_client_ignores_a_stored_api_logging_option(monkeypatch) -> None:
    monkeypatch.setattr(deepal_integration, "get_async_client", lambda hass: object())
    entry = SimpleNamespace(
        data={"platform": "intl", "access_token": "test_token_123"},
        options={"enable_api_logging": True},
    )

    client = deepal_integration._build_client(SimpleNamespace(), entry)

    assert client.enable_api_logging is False


def test_build_client_without_access_token_requests_reauth() -> None:
    entry = SimpleNamespace(data={}, options={})

    with pytest.raises(ConfigEntryAuthFailed):
        deepal_integration._build_client(SimpleNamespace(), entry)


def test_build_client_drops_an_unusable_private_key(monkeypatch) -> None:
    shared = object()
    monkeypatch.setattr(deepal_integration, "get_async_client", lambda hass: shared)
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={
            "platform": "intl",
            "access_token": "test_token_123",
            "private_key": "not-a-pem",
            "public_key": "test-public-key",
        },
        options={},
    )

    client = deepal_integration._build_client(SimpleNamespace(), entry)

    assert client.private_key_pem is None
    assert client.public_key is None


@pytest.mark.asyncio
async def test_unload_uses_the_platforms_recorded_at_setup() -> None:
    from homeassistant.const import Platform

    captured: dict[str, list[Platform]] = {}
    closed: list[bool] = []

    async def unload_platforms(entry, platforms):
        captured["platforms"] = list(platforms)
        return True

    async def close() -> None:
        closed.append(True)

    platforms = [
        Platform.SENSOR,
        Platform.BINARY_SENSOR,
        Platform.IMAGE,
        Platform.DEVICE_TRACKER,
    ]
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={"platform": "intl", "private_key": "test-private-key"},
        options={"enable_location": False},
        runtime_data=SimpleNamespace(
            platforms=platforms,
            client=SimpleNamespace(close=close),
            coordinator=SimpleNamespace(model_assets=None),
            model_assets=None,
        ),
    )
    hass = SimpleNamespace(
        config_entries=SimpleNamespace(async_unload_platforms=unload_platforms)
    )

    assert await deepal_integration.async_unload_entry(hass, entry) is True
    assert captured["platforms"] == platforms
    assert closed == [True]



@pytest.mark.asyncio
async def test_unload_flushes_the_stores() -> None:
    from homeassistant.const import Platform

    flushed: list[str] = []

    async def unload_platforms(entry, platforms):
        return True

    async def close() -> None:
        flushed.append("client closed")

    async def flush() -> None:
        flushed.append("stores flushed")

    entry = SimpleNamespace(
        entry_id="entry-1",
        data={"platform": "intl"},
        options={},
        runtime_data=SimpleNamespace(
            platforms=[Platform.SENSOR],
            client=SimpleNamespace(close=close),
            coordinator=SimpleNamespace(
                model_assets=None, async_flush_stores=flush
            ),
            model_assets=None,
        ),
    )
    hass = SimpleNamespace(
        config_entries=SimpleNamespace(async_unload_platforms=unload_platforms)
    )

    assert await deepal_integration.async_unload_entry(hass, entry) is True
    assert flushed == ["stores flushed", "client closed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("loaded", [False, True], ids=["unloaded", "runtime data"])
async def test_remove_entry_deletes_both_stores(monkeypatch, loaded) -> None:
    removed: list[str] = []

    class FakeStore:
        def __init__(self, hass, version, key) -> None:
            self.key = key

        async def async_remove(self) -> None:
            removed.append(self.key)

    async def noop(*args, **kwargs) -> None:
        return None

    async def remove_runtime_stores() -> None:
        removed.append("runtime")

    monkeypatch.setattr(deepal_integration, "Store", FakeStore)
    monkeypatch.setattr(deepal_integration, "async_remove_capture", noop)
    monkeypatch.setattr(deepal_integration, "async_unregister_frontend", noop)
    monkeypatch.setattr(
        deepal_integration.ir, "async_delete_issue", lambda *args: None
    )
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={})
    if loaded:
        entry.runtime_data = SimpleNamespace(
            model_assets=None,
            coordinator=SimpleNamespace(async_remove_stores=remove_runtime_stores),
        )
    hass = SimpleNamespace(
        data={},
        config_entries=SimpleNamespace(async_entries=lambda domain: []),
    )

    await deepal_integration.async_remove_entry(hass, entry)

    expected = {"deepal.charging.entry-1", "deepal.entry-1.last_condition"}
    assert expected <= set(removed)
    assert ("runtime" in removed) is loaded


def _patch_issue_registry(monkeypatch) -> tuple[list[dict], list[str]]:
    created: list[dict] = []
    deleted: list[str] = []
    monkeypatch.setattr(
        deepal_integration.ir,
        "async_create_issue",
        lambda hass, domain, issue_id, **kwargs: created.append(
            {"domain": domain, "issue_id": issue_id, **kwargs}
        ),
    )
    monkeypatch.setattr(
        deepal_integration.ir,
        "async_delete_issue",
        lambda hass, domain, issue_id: deleted.append(issue_id),
    )
    return created, deleted


def test_mqtt_reauth_issue_is_created_without_a_user_id(monkeypatch) -> None:
    created, deleted = _patch_issue_registry(monkeypatch)
    client = object.__new__(DeepalIntlClient)
    client.user_id = None
    client.ca_user_id = client.cac_user_id = None
    coordinator = SimpleNamespace(
        client=client, vehicles=[SimpleNamespace(protocol_type="MQTT")]
    )
    entry = SimpleNamespace(entry_id="entry-1", title="Deepal S05")

    deepal_integration._sync_mqtt_reauth_issue(SimpleNamespace(), entry, coordinator)

    assert deleted == []
    assert created == [
        {
            "domain": "deepal",
            "issue_id": "mqtt_user_id_missing_entry-1",
            "data": {"entry_id": "entry-1"},
            "is_fixable": True,
            "severity": deepal_integration.ir.IssueSeverity.WARNING,
            "translation_key": "mqtt_user_id_missing",
            "translation_placeholders": {"name": "Deepal S05"},
        }
    ]


def test_mqtt_reauth_issue_is_cleared_with_a_user_id(monkeypatch) -> None:
    created, deleted = _patch_issue_registry(monkeypatch)
    client = object.__new__(DeepalIntlClient)
    client.user_id = "user-1"
    coordinator = SimpleNamespace(
        client=client, vehicles=[SimpleNamespace(protocol_type="MQTT")]
    )
    entry = SimpleNamespace(entry_id="entry-1", title="Deepal S05")

    deepal_integration._sync_mqtt_reauth_issue(SimpleNamespace(), entry, coordinator)

    assert created == []
    assert deleted == ["mqtt_user_id_missing_entry-1"]


def test_mqtt_reauth_issue_is_not_created_for_sda_entries(monkeypatch) -> None:
    created, deleted = _patch_issue_registry(monkeypatch)
    client = object.__new__(deepal_integration.DeepalClient)
    coordinator = SimpleNamespace(
        client=client, vehicles=[SimpleNamespace(protocol_type="MQTT")]
    )
    entry = SimpleNamespace(entry_id="entry-1", title="Deepal S05")

    deepal_integration._sync_mqtt_reauth_issue(SimpleNamespace(), entry, coordinator)

    assert created == []
    assert deleted == ["mqtt_user_id_missing_entry-1"]


def test_mqtt_reauth_issue_is_not_created_without_mqtt_vehicles(monkeypatch) -> None:
    created, deleted = _patch_issue_registry(monkeypatch)
    client = object.__new__(DeepalIntlClient)
    client.user_id = None
    client.ca_user_id = client.cac_user_id = None
    coordinator = SimpleNamespace(
        client=client, vehicles=[SimpleNamespace(protocol_type=None)]
    )
    entry = SimpleNamespace(entry_id="entry-1", title="Deepal S05")

    deepal_integration._sync_mqtt_reauth_issue(SimpleNamespace(), entry, coordinator)

    assert created == []
    assert deleted == ["mqtt_user_id_missing_entry-1"]


@pytest.mark.asyncio
async def test_mqtt_repair_flow_starts_the_reauth_flow() -> None:
    started: list[str] = []

    class FakeEntry:
        entry_id = "entry-1"

        def async_start_reauth(self, hass) -> None:
            started.append(self.entry_id)

    hass = SimpleNamespace(
        config_entries=SimpleNamespace(async_get_entry=lambda entry_id: FakeEntry())
    )
    flow = repairs.MqttReauthRepairFlow()
    flow.hass = hass
    flow.data = {"entry_id": "entry-1"}
    flow.flow_id = "test-flow"
    flow.handler = "deepal"

    result = await flow.async_step_init({})

    assert started == ["entry-1"]
    assert result["type"] is FlowResultType.CREATE_ENTRY


def _removal_entry(car_ids: list[str]):
    vehicles = [SimpleNamespace(car_id=car_id) for car_id in car_ids]
    return SimpleNamespace(
        runtime_data=SimpleNamespace(
            coordinator=SimpleNamespace(vehicles=vehicles)
        )
    )


@pytest.mark.asyncio
async def test_remove_device_allows_stale_vehicles() -> None:
    entry = _removal_entry([])

    assert (
        await async_remove_config_entry_device(
            object(), entry, SimpleNamespace(identifiers={("deepal", "car-1")})
        )
        is True
    )


@pytest.mark.asyncio
async def test_remove_device_rejects_active_vehicles() -> None:
    entry = _removal_entry(["car-1", "car-2"])

    assert (
        await async_remove_config_entry_device(
            object(), entry, SimpleNamespace(identifiers={("deepal", "car-1")})
        )
        is False
    )


@pytest.mark.asyncio
async def test_remove_device_allows_devices_without_a_deepal_identifier() -> None:
    entry = _removal_entry(["car-1"])
    device = SimpleNamespace(identifiers={("other_domain", "thing")})

    assert await async_remove_config_entry_device(object(), entry, device) is True


@pytest.mark.asyncio
async def test_remove_device_allows_entries_without_runtime_data() -> None:
    entry = SimpleNamespace()

    assert (
        await async_remove_config_entry_device(
            object(), entry, SimpleNamespace(identifiers={("deepal", "car-1")})
        )
        is True
    )


def test_percentage_entities_use_ratio_enumerator() -> None:
    coordinator = FakeCoordinator()
    vehicle = _fake_vehicle()
    battery = sensor.DeepalBatterySocSensor(coordinator, vehicle)
    charge_limit = number.DeepalChargeLimitNumber(coordinator, vehicle)
    descriptions = {description.key: description for description in sensor.SENSORS}

    assert battery._attr_native_unit_of_measurement is UnitOfRatio.PERCENTAGE
    assert charge_limit._attr_native_unit_of_measurement is UnitOfRatio.PERCENTAGE
    assert (
        descriptions["cabin_humidity"].native_unit_of_measurement
        is UnitOfRatio.PERCENTAGE
    )
    assert (
        descriptions["charge_limit"].native_unit_of_measurement
        is UnitOfRatio.PERCENTAGE
    )


def test_absolute_humidity_sensor_contract() -> None:
    descriptions = {description.key: description for description in sensor.SENSORS}
    absolute = descriptions["absolute_humidity"]

    assert absolute.device_class is sensor.SensorDeviceClass.ABSOLUTE_HUMIDITY
    assert absolute.native_unit_of_measurement is UnitOfDensity.GRAMS_PER_CUBIC_METER
    assert absolute.state_class is sensor.SensorStateClass.MEASUREMENT
    assert descriptions["cabin_humidity"].device_class is sensor.SensorDeviceClass.HUMIDITY


def test_power_status_accepts_the_transitional_on_value() -> None:
    options = sensor.POWER_STATUS_OPTION_BY_VALUE

    assert options[0] == "off"
    assert options[2] == "on"
    assert options[3] == "on"
    assert 3 in POWER_STATUS_ON_VALUES


def test_platforms_declare_no_parallel_update_limit() -> None:
    platforms = (
        binary_sensor,
        button,
        climate,
        cover,
        image,
        lock,
        number,
        sensor,
        switch,
        time_platform,
    )

    for platform in platforms:
        assert platform.PARALLEL_UPDATES == 0, platform.__name__


def test_density_entity_uses_density_enumerator() -> None:
    descriptions = {description.key: description for description in sensor.SENSORS}
    assert (
        descriptions["inside_pm25"].native_unit_of_measurement
        is CONCENTRATION_MICROGRAMS_PER_CUBIC_METER
    )


def test_setup_reconciliation_removes_stale_entities_and_devices(monkeypatch) -> None:
    removed_entities: list[str] = []
    removed_devices: list[str] = []

    class FakeEntityRegistry:
        def async_remove(self, entity_id):
            removed_entities.append(entity_id)

    class FakeDeviceRegistry:
        def async_remove_device(self, device_id):
            removed_devices.append(device_id)

    monkeypatch.setattr(
        deepal_integration.er, "async_get", lambda hass: FakeEntityRegistry()
    )
    monkeypatch.setattr(
        deepal_integration.er,
        "async_entries_for_config_entry",
        lambda registry, entry_id: [
            SimpleNamespace(
                unique_id="deepal_car-1_battery_soc", entity_id="sensor.keep"
            ),
            SimpleNamespace(
                unique_id="deepal_car-9_battery_soc", entity_id="sensor.stale"
            ),
            SimpleNamespace(unique_id="other_unique_id", entity_id="sensor.foreign"),
        ],
    )
    monkeypatch.setattr(
        deepal_integration.dr, "async_get", lambda hass: FakeDeviceRegistry()
    )
    monkeypatch.setattr(
        deepal_integration.dr,
        "async_entries_for_config_entry",
        lambda registry, entry_id: [
            SimpleNamespace(id="dev-keep", identifiers={("deepal", "car-1")}),
            SimpleNamespace(id="dev-stale", identifiers={("deepal", "car-9")}),
            SimpleNamespace(id="dev-foreign", identifiers={("other", "thing")}),
        ],
    )

    coordinator = SimpleNamespace(vehicles=[SimpleNamespace(car_id="car-1")])
    entry = SimpleNamespace(entry_id="entry-1")
    hass = SimpleNamespace(data={})

    deepal_integration._remove_stale_vehicle_registry(hass, entry, coordinator, now=0.0)

    assert removed_entities == []
    assert removed_devices == []

    deepal_integration._remove_stale_vehicle_registry(
        hass, entry, coordinator, now=deepal_integration.VEHICLE_REMOVAL_GRACE
    )

    assert removed_entities == ["sensor.stale"]
    assert removed_devices == ["dev-stale"]


def test_setup_reconciliation_clears_the_grace_when_the_vehicle_returns(
    monkeypatch,
) -> None:
    removed_entities: list[str] = []
    removed_devices: list[str] = []

    class FakeEntityRegistry:
        def async_remove(self, entity_id):
            removed_entities.append(entity_id)

    class FakeDeviceRegistry:
        def async_remove_device(self, device_id):
            removed_devices.append(device_id)

    monkeypatch.setattr(
        deepal_integration.er, "async_get", lambda hass: FakeEntityRegistry()
    )
    monkeypatch.setattr(
        deepal_integration.er,
        "async_entries_for_config_entry",
        lambda registry, entry_id: [
            SimpleNamespace(
                unique_id="deepal_car-9_battery_soc", entity_id="sensor.stale"
            ),
        ],
    )
    monkeypatch.setattr(
        deepal_integration.dr, "async_get", lambda hass: FakeDeviceRegistry()
    )
    monkeypatch.setattr(
        deepal_integration.dr,
        "async_entries_for_config_entry",
        lambda registry, entry_id: [
            SimpleNamespace(id="dev-9", identifiers={("deepal", "car-9")}),
        ],
    )
    entry = SimpleNamespace(entry_id="entry-1")
    hass = SimpleNamespace(data={})
    missing = SimpleNamespace(vehicles=[SimpleNamespace(car_id="car-1")])
    returned = SimpleNamespace(
        vehicles=[SimpleNamespace(car_id="car-1"), SimpleNamespace(car_id="car-9")]
    )

    deepal_integration._remove_stale_vehicle_registry(
        hass, entry, missing, now=0.0
    )
    deepal_integration._remove_stale_vehicle_registry(
        hass, entry, returned, now=10.0
    )

    assert removed_entities == []
    assert removed_devices == []
    assert hass.data[deepal_integration.DOMAIN].get(
        deepal_integration.DATA_PENDING_VEHICLE_REMOVALS
    ) == {}


@pytest.mark.asyncio
async def test_delayed_registry_cleanup_removes_after_the_grace(monkeypatch) -> None:
    removed_entities: list[str] = []
    removed_devices: list[str] = []
    reloads: list[str] = []

    class FakeEntityRegistry:
        def async_remove(self, entity_id):
            removed_entities.append(entity_id)

    class FakeDeviceRegistry:
        def async_remove_device(self, device_id):
            removed_devices.append(device_id)

    monkeypatch.setattr(
        deepal_integration.er, "async_get", lambda hass: FakeEntityRegistry()
    )
    monkeypatch.setattr(
        deepal_integration.er,
        "async_entries_for_config_entry",
        lambda registry, entry_id: [
            SimpleNamespace(
                unique_id="deepal_car-9_battery_soc", entity_id="sensor.stale"
            ),
        ],
    )
    monkeypatch.setattr(
        deepal_integration.dr, "async_get", lambda hass: FakeDeviceRegistry()
    )
    monkeypatch.setattr(
        deepal_integration.dr,
        "async_entries_for_config_entry",
        lambda registry, entry_id: [
            SimpleNamespace(id="dev-9", identifiers={("deepal", "car-9")}),
        ],
    )
    monkeypatch.setattr(deepal_integration._time, "monotonic", lambda: 2000.0)
    coordinator = SimpleNamespace(
        vehicles=[SimpleNamespace(car_id="car-1")]
    )
    entry = SimpleNamespace(
        entry_id="entry-1",
        runtime_data=SimpleNamespace(coordinator=coordinator),
    )
    hass = SimpleNamespace(
        data={
            deepal_integration.DOMAIN: {
                deepal_integration.DATA_PENDING_VEHICLE_REMOVALS: {
                    "entry-1": {"car-9": 0.0}
                }
            }
        },
        config_entries=SimpleNamespace(
            async_schedule_reload=reloads.append
        ),
    )

    await deepal_integration._async_remove_stale_after_grace(hass, entry)

    assert removed_entities == ["sensor.stale"]
    assert removed_devices == ["dev-9"]
    assert reloads == ["entry-1"]
    assert deepal_integration._has_pending_vehicle_removals(hass, entry) is False


def test_setup_reconciliation_keeps_current_entities_and_devices(monkeypatch) -> None:
    removed_entities: list[str] = []
    removed_devices: list[str] = []

    class FakeEntityRegistry:
        def async_remove(self, entity_id):
            removed_entities.append(entity_id)

    class FakeDeviceRegistry:
        def async_remove_device(self, device_id):
            removed_devices.append(device_id)

    monkeypatch.setattr(
        deepal_integration.er, "async_get", lambda hass: FakeEntityRegistry()
    )
    monkeypatch.setattr(
        deepal_integration.er,
        "async_entries_for_config_entry",
        lambda registry, entry_id: [
            SimpleNamespace(
                unique_id="deepal_car-1_battery_soc", entity_id="sensor.keep"
            ),
        ],
    )
    monkeypatch.setattr(
        deepal_integration.dr, "async_get", lambda hass: FakeDeviceRegistry()
    )
    monkeypatch.setattr(
        deepal_integration.dr,
        "async_entries_for_config_entry",
        lambda registry, entry_id: [
            SimpleNamespace(id="dev-keep", identifiers={("deepal", "car-1")}),
        ],
    )

    coordinator = SimpleNamespace(vehicles=[SimpleNamespace(car_id="car-1")])
    entry = SimpleNamespace(entry_id="entry-1")

    deepal_integration._remove_stale_vehicle_registry(
        SimpleNamespace(data={}), entry, coordinator
    )

    assert removed_entities == []
    assert removed_devices == []


def test_setup_reconciliation_keeps_everything_with_empty_vehicle_list(monkeypatch) -> None:
    """An empty freshly fetched list is an anomaly, never a removal event."""
    removed_entities: list[str] = []
    removed_devices: list[str] = []

    class FakeEntityRegistry:
        def async_remove(self, entity_id):
            removed_entities.append(entity_id)

    class FakeDeviceRegistry:
        def async_remove_device(self, device_id):
            removed_devices.append(device_id)

    monkeypatch.setattr(
        deepal_integration.er, "async_get", lambda hass: FakeEntityRegistry()
    )
    monkeypatch.setattr(
        deepal_integration.er,
        "async_entries_for_config_entry",
        lambda registry, entry_id: [
            SimpleNamespace(
                unique_id="deepal_car-1_battery_soc", entity_id="sensor.keep"
            ),
        ],
    )
    monkeypatch.setattr(
        deepal_integration.dr, "async_get", lambda hass: FakeDeviceRegistry()
    )
    monkeypatch.setattr(
        deepal_integration.dr,
        "async_entries_for_config_entry",
        lambda registry, entry_id: [
            SimpleNamespace(id="dev-keep", identifiers={("deepal", "car-1")}),
        ],
    )

    coordinator = SimpleNamespace(vehicles=[])
    entry = SimpleNamespace(entry_id="entry-1")

    deepal_integration._remove_stale_vehicle_registry(
        SimpleNamespace(data={}), entry, coordinator
    )

    assert removed_entities == []
    assert removed_devices == []


def test_entities_only_expose_allowed_device_info_fields() -> None:
    for platform, entities in _entities_by_platform().items():
        for ha_entity in entities:
            info = ha_entity.device_info
            # Home Assistant 2026.11 replaced the DeviceInfo TypedDict with a slotted
            # dataclass that is not iterable, so read the keys instead of the mapping.
            assert set(info.keys()) <= ALLOWED_DEVICE_INFO_FIELDS, platform
            assert info["identifiers"] == {("deepal", "car-1")}


def test_device_name_prefers_the_nickname_and_maps_the_model_brand() -> None:
    from custom_components.deepal.const import DEFAULT_MODEL
    from custom_components.deepal.entity import vehicle_device_info

    def info(**changes):
        vehicle = _fake_vehicle()
        for key, value in changes.items():
            setattr(vehicle, key, value)
        return vehicle_device_info(vehicle)

    assert display_model_name("S05") == "Deepal S05"
    assert display_model_name("S07") == "Deepal S07"
    assert display_model_name("S05 PHEV") == "Deepal S05 PHEV"
    assert display_model_name("Deepal S05 Max") == "Deepal S05 Max"
    assert display_model_name(" deepal s07 ") == "deepal s07"
    for missing in (None, "", "   ", "Deepal"):
        assert display_model_name(missing) == DEFAULT_MODEL

    nicknamed = info(car_name="  Casa ", series_name="S05")
    assert (nicknamed["name"], nicknamed["model"]) == ("Casa", "Deepal S05")
    for blank in (None, "", "   "):
        fallback = info(car_name=blank, series_name="S05")
        assert (fallback["name"], fallback["model"]) == ("Deepal S05", "Deepal S05")
    branded = info(car_name="Casa", series_name="Deepal S05 Max")
    assert (branded["name"], branded["model"]) == ("Casa", "Deepal S05 Max")
    bare = info(car_name=None, series_name=None)
    assert (bare["name"], bare["model"]) == (DEFAULT_MODEL, DEFAULT_MODEL)
    assert nicknamed["identifiers"] == {("deepal", "car-1")}


def test_every_platform_names_its_device_after_the_nickname() -> None:
    nickname = "Casa"
    seen = set()
    for platform, entities in _entities_by_platform().items():
        for ha_entity in entities:
            ha_entity.vehicle.car_name = nickname
            ha_entity.vehicle.series_name = "S05"
            info = ha_entity.device_info
            assert (info["name"], info["model"]) == (nickname, "Deepal S05"), platform
            seen.add(platform)
    assert {"sensor", "binary_sensor", "climate"} <= seen


def test_entities_have_distinct_unique_ids_per_platform() -> None:
    for platform, entities in _entities_by_platform().items():
        unique_ids = [entity._attr_unique_id for entity in entities]
        assert all(unique_ids), platform
        assert len(unique_ids) == len(set(unique_ids)), platform


def test_duplicate_vehicle_guard_returns_owning_entry(monkeypatch) -> None:
    owner_entry = SimpleNamespace(entry_id="entry-1")

    class FakeDevice:
        # Deliberately no primary_config_entry: the modern lookup must not read
        # the deprecated compatibility property.
        config_entry_id = "entry-1"

    class FakeRegistry:
        def async_get_devices(self, *, identifiers):
            if identifiers == {("deepal", "car-1")}:
                return [FakeDevice()]
            return []

    class FakeConfigEntries:
        def async_get_entry(self, entry_id):
            assert entry_id == "entry-1"
            return owner_entry

    monkeypatch.setattr(config_flow.dr, "async_get", lambda hass: FakeRegistry())
    hass = SimpleNamespace(config_entries=FakeConfigEntries())

    owner = config_flow._vehicle_device_entry(hass, "car-1")
    assert owner is owner_entry
    assert owner.entry_id != "current-entry"
    assert config_flow._vehicle_device_entry(hass, "car-unknown") is None


def test_sda_unique_id_prefers_the_digit_only_phone() -> None:
    vehicles = [SimpleNamespace(vin="VIN-1")]

    unique_id = config_flow._sda_unique_id(
        " +34 600-000-000 ", vehicles, "tok123456789"
    )

    assert unique_id == "sda_phone_34600000000"


def test_sda_unique_id_falls_back_to_a_vin() -> None:
    vehicles = [SimpleNamespace(vin=""), SimpleNamespace(vin="VIN-2")]

    assert config_flow._sda_unique_id("", vehicles, "tok123456789") == "sda_vin_VIN-2"
    assert (
        config_flow._sda_unique_id("not-a-number", vehicles, "tok123456789")
        == "sda_vin_VIN-2"
    )


def test_sda_unique_id_falls_back_to_an_opaque_token_digest() -> None:
    import hashlib

    token = "tok123456789"
    expected = "sda_token_" + hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]

    unique_id = config_flow._sda_unique_id("", [], token)

    assert unique_id == expected
    assert token[:10] not in unique_id


def test_odometer_sensor_name() -> None:
    coordinator = FakeCoordinator()
    vehicle = _fake_vehicle()
    odometer = sensor.DeepalOdometerSensor(coordinator, vehicle)

    assert odometer._attr_has_entity_name is True
    assert odometer._attr_translation_key == "total_odometer"
    assert odometer._attr_unique_id == "deepal_car-1_total_odometer"


def test_vin_sensor_reports_the_account_vin() -> None:
    from homeassistant.const import EntityCategory

    coordinator = FakeCoordinator()
    vehicle = _fake_vehicle()
    vin = sensor.DeepalVinSensor(coordinator, vehicle)

    assert vin._attr_has_entity_name is True
    assert vin._attr_translation_key == "vin"
    assert vin._attr_unique_id == "deepal_car-1_vin"
    assert vin.entity_category is EntityCategory.DIAGNOSTIC
    assert vin.native_value == "test-vin"


def test_license_plate_sensor_is_a_diagnostic_entity() -> None:
    from homeassistant.const import EntityCategory

    description = next(item for item in sensor.SENSORS if item.key == "license_plate")
    entity = sensor.DeepalSensor(FakeCoordinator(), _fake_vehicle(), description)

    assert entity.entity_category is EntityCategory.DIAGNOSTIC
    assert entity.unique_id == "deepal_car-1_license_plate"


def test_license_plate_sensor_follows_the_coordinator_vehicle_list() -> None:
    coordinator = FakeCoordinator()
    vehicle = _fake_vehicle()
    vehicle.license_plate = "OLD-0000"
    coordinator.vehicles = [vehicle]
    coordinator.data = {"car-1": SimpleNamespace()}
    description = next(item for item in sensor.SENSORS if item.key == "license_plate")
    entity = sensor.DeepalSensor(coordinator, vehicle, description)
    assert entity.native_value == "OLD-0000"

    refreshed = _fake_vehicle()
    refreshed.license_plate = "NEW-1111"
    coordinator.vehicles = [refreshed]

    assert entity.native_value == "NEW-1111"


def test_vin_sensor_falls_back_to_the_condition_vin() -> None:
    coordinator = FakeCoordinator()
    vehicle = _fake_vehicle()
    vehicle.vin = ""
    coordinator.data["car-1"] = VehicleCondition(
        car_id="car-1", vin="condition-vin"
    )

    vin = sensor.DeepalVinSensor(coordinator, vehicle)

    assert vin.native_value == "condition-vin"


def test_vin_sensor_reports_the_list_value_without_coordinator_data() -> None:
    coordinator = FakeCoordinator()
    coordinator.data = None

    vin = sensor.DeepalVinSensor(coordinator, _fake_vehicle())

    assert vin.native_value == "test-vin"


def test_vin_sensor_is_unknown_without_a_vin() -> None:
    coordinator = FakeCoordinator()
    vehicle = _fake_vehicle()
    vehicle.vin = " "

    vin = sensor.DeepalVinSensor(coordinator, vehicle)

    assert vin.native_value is None
    assert vin.available is True


def test_vin_sensor_is_built_for_international_and_sda_entries() -> None:
    for client in (None, object.__new__(DeepalIntlClient)):
        coordinator = FakeCoordinator()
        coordinator.client = client

        entities = sensor.build_sensors(coordinator, _fake_vehicle())
        vin = next(
            entity for entity in entities if entity.translation_key == "vin"
        )

        assert vin.unique_id == "deepal_car-1_vin"
        assert vin.native_value == "test-vin"


def test_mileage_sensors_are_retired_for_every_vehicle() -> None:
    coordinator = FakeCoordinator()
    coordinator.client = object.__new__(DeepalIntlClient)
    coordinator.mqtt_vehicles = {"car-1"}

    for vehicle in (
        _fake_vehicle(),
        _model_vehicle("car-1", series_name="Deepal S07"),
    ):
        keys = {
            entity.translation_key for entity in sensor.build_sensors(coordinator, vehicle)
        }

        assert "mileage_yesterday" not in keys
        assert "trip_mileage" not in keys


def test_entity_description_cached_properties_resolve() -> None:
    coordinator = FakeCoordinator()
    vehicle = _fake_vehicle()
    sensor_entity = sensor.DeepalSensor(
        coordinator, vehicle, sensor.SENSORS[0]
    )
    binary_entity = binary_sensor.DeepalBinarySensor(
        coordinator, vehicle, binary_sensor.BINARY_SENSORS[0]
    )

    assert sensor_entity.entity_registry_enabled_default is True
    assert sensor_entity.entity_registry_visible_default is True
    assert sensor_entity.suggested_unit_of_measurement is None
    assert sensor_entity.force_update is False
    assert binary_entity.entity_registry_enabled_default is True
    assert binary_entity.entity_registry_visible_default is True


def test_charging_binary_sensor_exposes_the_session_attributes() -> None:
    class _Store:
        async def async_load(self):
            return None

        def async_delay_save(self, data, delay):
            pass

        async def async_remove(self):
            pass

    coordinator = FakeCoordinator()
    vehicle = _fake_vehicle()
    manager = ChargingSessionManager(_Store())
    coordinator.charging = manager
    manager.apply("car-1", True, 40, 210, datetime(2026, 10, 13, 12, 0, tzinfo=UTC))

    descriptions = {d.key: d for d in binary_sensor.BINARY_SENSORS}
    charging = binary_sensor.DeepalBinarySensor(
        coordinator, vehicle, descriptions["charging"]
    )

    assert charging._attr_unique_id == "deepal_car-1_charging"
    assert charging.device_class is binary_sensor.BinarySensorDeviceClass.BATTERY_CHARGING
    assert charging.extra_state_attributes["current_charge"]["start_level"] == 40

    other = binary_sensor.DeepalBinarySensor(
        coordinator, vehicle, descriptions["front_left_seat_heating"]
    )
    assert other.extra_state_attributes is None


def _s07_charge_entities(charge, **condition_fields) -> dict:
    """Return the S07 charge entity states for one REST charge block."""
    client = DeepalIntlClient.__new__(DeepalIntlClient)
    condition = client.parse_condition(
        {"charge": charge}, "car-1", model_code="C673"
    )
    for field, value in condition_fields.items():
        setattr(condition, field, value)
    coordinator = FakeCoordinator()
    coordinator.data["car-1"] = condition
    vehicle = _model_vehicle("car-1", series_name="S07", series_code="C673-ASE")
    binary = {d.key: d for d in binary_sensor.BINARY_SENSORS}
    sensors = {d.key: d for d in sensor.SENSORS}

    def is_on(key):
        return binary_sensor.DeepalBinarySensor(
            coordinator, vehicle, binary[key]
        ).is_on

    return {
        "charging": is_on("charging"),
        "ac_gun": is_on("ac_gun_connected"),
        "dc_gun": is_on("dc_gun_connected"),
        "cable": binary_sensor.DeepalChargerPluggedBinarySensor(
            coordinator, vehicle
        ).is_on,
        "dc_current": sensor.DeepalSensor(
            coordinator, vehicle, sensors["dc_charge_current"]
        ).native_value,
        "power": sensor.DeepalChargingPowerSensor(
            coordinator, vehicle
        ).native_value,
    }


def test_s07_rest_codes_of_an_unplugged_car_turn_the_charge_entities_off() -> None:
    assert _s07_charge_entities(
        {
            "chargeStatus": 1,
            "chargeConStatus": 1,
            "acChargeCurrent": 0,
            "dcChargeGunConnectStatus": 1,
            "dcChargeCurrent": 5.1,
        }
    ) == {
        "charging": False,
        "ac_gun": False,
        "dc_gun": False,
        "cable": False,
        "dc_current": None,
        "power": 0.0,
    }


def test_s07_ac_charging_snapshot_does_not_show_a_dc_gun_or_current() -> None:
    states = _s07_charge_entities(
        {
            "chargeStatus": 6,
            "chargeConStatus": 3,
            "acChargeCurrent": 43.7,
            "dcChargeGunConnectStatus": 1,
            "dcChargeCurrent": -27.4,
        }
    )

    assert states["charging"] is True
    assert states["cable"] is True
    assert states["ac_gun"] is True
    assert states["dc_gun"] is False
    assert states["dc_current"] is None


def test_s07_charge_codes_do_not_apply_to_the_domestic_payload() -> None:
    vehicle = _model_vehicle("car-1", series_name="S07")
    condition = VehicleCondition(car_id="car-1", vin="test-vin")
    condition.battery.charging_status = "1"

    assert binary_sensor._charging(condition, vehicle) is False
    condition.raw_data = {"ChargingState": 1}
    assert binary_sensor._charging(condition, vehicle) is True
    condition.raw_data = {}
    condition.condition_source = "sda-rest"
    assert binary_sensor._charging(condition, vehicle) is True


def test_s07_mqtt_snapshot_feeds_confirmed_entities_and_keeps_raw_values() -> None:
    client = DeepalIntlClient.__new__(DeepalIntlClient)
    raw = {
        "soc": 48,
        "vehicleSpeed": 72,
        "chargeSoc": 90,
        "obcChrgInpAcI": 6.2,
        "environmentalTemp": 155,
        "innerHumidity": 12,
        "totalCurrent": 8.5,
        "totalVoltage": 395,
    }
    condition = client.parse_condition(
        normalize_s07_params(raw),
        "car-1",
        model_code="SC6471EAHBEV",
    )
    condition.mqtt_raw_data = raw
    coordinator = FakeCoordinator()
    coordinator.data["car-1"] = condition
    vehicle = _model_vehicle(
        "car-1",
        series_name="S07",
        series_code="C673-EU",
        model_code="SC6471EAHBEV",
    )
    descriptions = {d.key: d for d in sensor.SENSORS}

    def value(key: str):
        return sensor.DeepalSensor(
            coordinator, vehicle, descriptions[key]
        ).native_value

    assert value("speed") == 72
    assert value("charge_limit") == 90
    assert value("outside_temperature") is None
    assert value("cabin_humidity") == 12.0
    assert value("absolute_humidity") is None
    assert value("inside_temperature") is None
    assert value("battery_voltage") == 395
    assert value("battery_current") == 8.5
    assert value("charge_status") is None
    assert condition.mqtt_raw_data["environmentalTemp"] == 155
    assert condition.mqtt_raw_data["innerHumidity"] == 12
    assert condition.mqtt_raw_data["totalCurrent"] == 8.5
    assert condition.mqtt_raw_data["totalVoltage"] == 395


def test_unknown_lamp_and_dc_gun_render_unknown() -> None:
    coordinator = FakeCoordinator()
    vehicle = _fake_vehicle()
    condition = VehicleCondition(car_id="car-1", vin="test-vin")
    coordinator.data["car-1"] = condition
    descriptions = {d.key: d for d in binary_sensor.BINARY_SENSORS}

    high_beam = binary_sensor.DeepalBinarySensor(
        coordinator, vehicle, descriptions["high_beam"]
    )
    position_lamp = binary_sensor.DeepalBinarySensor(
        coordinator, vehicle, descriptions["position_lamp"]
    )
    dc_gun = binary_sensor.DeepalBinarySensor(
        coordinator, vehicle, descriptions["dc_gun_connected"]
    )

    condition.lamps.high_beam = None
    condition.lamps.position_lamp = None
    condition.battery.dc_gun_connected = None
    assert high_beam.is_on is None
    assert position_lamp.is_on is None
    assert dc_gun.is_on is None

    condition.lamps.high_beam = True
    condition.lamps.position_lamp = False
    condition.battery.dc_gun_connected = False
    assert high_beam.is_on is True
    assert position_lamp.is_on is False
    assert dc_gun.is_on is False


def test_seat_and_steering_entity_contract() -> None:
    coordinator = FakeCoordinator()
    vehicle = _fake_vehicle()
    driver_heat = number.DeepalSeatLevelNumber(
        coordinator, vehicle, "front_left", "heating"
    )
    passenger_wind = number.DeepalSeatLevelNumber(
        coordinator, vehicle, "front_right", "ventilation"
    )
    steering = switch.DeepalSteeringWheelHeatSwitch(coordinator, vehicle)

    assert driver_heat._attr_unique_id == (
        "deepal_car-1_seat_front_left_heating_control"
    )
    assert driver_heat._attr_translation_key == "seat_heating_level_front_left"
    assert driver_heat._attr_native_min_value == 0
    assert driver_heat._attr_native_max_value == 3
    assert driver_heat._attr_native_step == 1
    assert passenger_wind._attr_unique_id == (
        "deepal_car-1_seat_front_right_ventilation_control"
    )
    assert passenger_wind._attr_translation_key == (
        "seat_ventilation_level_front_right"
    )
    assert steering._attr_unique_id == "deepal_car-1_steering_wheel_heating"
    assert steering._attr_translation_key == "steering_wheel_heating"


def test_seat_level_unknown_and_out_of_range_are_hidden() -> None:
    coordinator = FakeCoordinator()
    condition = VehicleCondition(car_id="car-1", vin="test-vin")
    condition.seats.front_left.heating_level = None
    condition.seats.front_right.ventilation_level = 6
    coordinator.data["car-1"] = condition
    vehicle = _fake_vehicle()

    driver_heat = number.DeepalSeatLevelNumber(
        coordinator, vehicle, "front_left", "heating"
    )
    passenger_wind = number.DeepalSeatLevelNumber(
        coordinator, vehicle, "front_right", "ventilation"
    )
    descriptions = {d.key: d for d in binary_sensor.BINARY_SENSORS}
    heating_binary = binary_sensor.DeepalBinarySensor(
        coordinator, vehicle, descriptions["front_left_seat_heating"]
    )
    ventilation_binary = binary_sensor.DeepalBinarySensor(
        coordinator, vehicle, descriptions["front_right_seat_ventilation"]
    )

    assert driver_heat.native_value is None
    assert passenger_wind.native_value is None
    assert heating_binary.is_on is None
    assert ventilation_binary.is_on is None


def test_retired_entities_are_removed() -> None:
    keys = {description.key for description in binary_sensor.BINARY_SENSORS}
    assert {"warning_airbag", "warning_coolant_temperature"} <= keys
    assert {
        "defrost",
        "driver_door_unlocked",
        "passenger_door_unlocked",
    }.isdisjoint(keys)

    removed: list[str] = []

    class _Registry:
        def async_get_entity_id(self, platform, domain, unique_id):
            assert (platform, domain) == ("binary_sensor", "deepal")
            return f"binary_sensor.{unique_id}"

        def async_remove(self, entity_id):
            removed.append(entity_id)

    binary_sensor._remove_retired_entities(
        _Registry(), SimpleNamespace(car_id="car-1")
    )

    assert sorted(removed) == [
        "binary_sensor.deepal_car-1_defrost",
        "binary_sensor.deepal_car-1_driver_door_unlocked",
        "binary_sensor.deepal_car-1_passenger_door_unlocked",
    ]


def test_ac_gun_binary_sensor_follows_the_model() -> None:
    coordinator = FakeCoordinator()
    condition = VehicleCondition(car_id="car-1", vin="test-vin")
    coordinator.data["car-1"] = condition
    descriptions = {description.key: description for description in binary_sensor.BINARY_SENSORS}
    entity = binary_sensor.DeepalBinarySensor(
        coordinator, _fake_vehicle(), descriptions["ac_gun_connected"]
    )

    assert entity._attr_unique_id == "deepal_car-1_ac_gun_connected"
    assert entity._attr_translation_key == "ac_gun_connected"
    assert entity.device_class is binary_sensor.BinarySensorDeviceClass.PLUG

    condition.battery.ac_gun_connected = True
    assert entity.is_on is True
    condition.battery.ac_gun_connected = False
    assert entity.is_on is False
    condition.battery.ac_gun_connected = None
    assert entity.is_on is None


def test_new_telemetry_entities_are_created() -> None:
    sensor_keys = {description.key for description in sensor.SENSORS}
    assert {
        "climate_target_temperature",
        "fan_level",
        "outside_temperature",
        "license_plate",
        "window_opening_front_left",
        "window_opening_front_right",
        "window_opening_rear_left",
        "window_opening_rear_right",
    } <= sensor_keys

    binary_keys = {description.key for description in binary_sensor.BINARY_SENSORS}
    assert {
        "key_battery_low",
        "air_recirculation",
        "rear_fog_lamp",
        "warning_12v_battery",
        "warning_tpms",
        "warning_abs",
        "warning_airbag",
        "warning_brake_fluid",
        "warning_brake",
        "warning_eps",
        "warning_power_limit",
        "warning_power_system",
        "warning_traction_battery_low",
        "warning_coolant_temperature",
        "ac_gun_connected",
        "dc_gun_connected",
    } <= binary_keys


def test_restored_warning_entities_are_enabled_diagnostics() -> None:
    coordinator = FakeCoordinator()
    condition = VehicleCondition(
        car_id="car-1",
        vin="test-vin",
        warnings={"airbag": True, "coolant_temperature": False},
    )
    coordinator.data["car-1"] = condition
    vehicle = _fake_vehicle()
    descriptions = {d.key: d for d in binary_sensor.BINARY_SENSORS}

    airbag = binary_sensor.DeepalBinarySensor(
        coordinator, vehicle, descriptions["warning_airbag"]
    )
    coolant = binary_sensor.DeepalBinarySensor(
        coordinator, vehicle, descriptions["warning_coolant_temperature"]
    )

    assert airbag.unique_id == "deepal_car-1_warning_airbag"
    assert coolant.unique_id == "deepal_car-1_warning_coolant_temperature"
    assert airbag.entity_registry_enabled_default is True
    assert coolant.entity_registry_enabled_default is True
    assert (
        descriptions["warning_airbag"].entity_category
        is binary_sensor.EntityCategory.DIAGNOSTIC
    )
    assert (
        descriptions["warning_coolant_temperature"].entity_category
        is binary_sensor.EntityCategory.DIAGNOSTIC
    )
    assert airbag.is_on is True
    assert coolant.is_on is False


def test_window_opening_sensors_are_disabled_by_default() -> None:
    coordinator = FakeCoordinator()
    vehicle = _fake_vehicle()
    descriptions = {description.key: description for description in sensor.SENSORS}

    opening = sensor.DeepalSensor(
        coordinator, vehicle, descriptions["window_opening_front_left"]
    )
    target = sensor.DeepalSensor(
        coordinator, vehicle, descriptions["climate_target_temperature"]
    )

    assert opening.entity_registry_enabled_default is False
    assert opening.unique_id == "deepal_car-1_window_opening_front_left"
    assert target.entity_registry_enabled_default is True
    assert target.unique_id == "deepal_car-1_climate_target_temperature"


def test_warning_entities_stay_unknown_when_not_reported() -> None:
    coordinator = FakeCoordinator()
    condition = VehicleCondition(car_id="car-1", vin="test-vin")
    coordinator.data["car-1"] = condition
    vehicle = _fake_vehicle()
    descriptions = {description.key: description for description in binary_sensor.BINARY_SENSORS}

    warning = binary_sensor.DeepalBinarySensor(
        coordinator, vehicle, descriptions["warning_tpms"]
    )
    key_battery = binary_sensor.DeepalBinarySensor(
        coordinator, vehicle, descriptions["key_battery_low"]
    )

    assert warning.is_on is None
    assert key_battery.is_on is None


def _model_vehicle(car_id: str, **fields) -> SimpleNamespace:
    values = {
        "car_id": car_id,
        "vin": "test-vin",
        "series_name": None,
        "series_code": None,
        "model_name": None,
        "model_code": None,
        "car_name": None,
        "thumbnail_url": None,
    }
    values.update(fields)
    return SimpleNamespace(**values)


def test_charge_limit_is_not_offered_on_the_s05_without_the_capability() -> None:
    s05 = _model_vehicle(
        "car-1",
        series_name="S05",
        series_code="C857-EU",
        model_code="SC6464AAKBEV",
    )
    s05_by_code = _model_vehicle("car-2", series_code="c857-eu")
    s05_by_name = _model_vehicle("car-3", model_name="Deepal S05")
    no_code = VehicleCapabilities.from_codes(["#battery", "#chargingInfo"])

    assert supports_charge_limit(s05, None) is False
    assert supports_charge_limit(s05_by_code, None) is False
    assert supports_charge_limit(s05_by_name, None) is False
    assert supports_charge_limit(s05, no_code) is False
    assert supports_charge_limit(s05_by_code, no_code) is False


def test_charge_limit_is_disabled_on_the_s05_phev_by_capabilities() -> None:
    phev = _model_vehicle("car-1", series_name="Deepal S05 PHEV", series_code="C857-EU")
    phev_by_code = _model_vehicle("car-2", series_code="c857-phev")
    capabilities = VehicleCapabilities.from_codes(["#oilMileage", "#chargeSet"])

    assert supports_charge_limit(phev, capabilities) is False
    assert supports_charge_limit(phev_by_code, capabilities) is False


def test_charge_limit_is_kept_for_other_and_unknown_models() -> None:
    s07 = _model_vehicle("car-1", series_name="S07", series_code="C673-EU")
    unknown = _model_vehicle("car-2", series_name="Deepal X")
    missing = _model_vehicle("car-3")
    no_code = VehicleCapabilities.from_codes(["#ota"])

    assert supports_charge_limit(s07, None) is True
    assert supports_charge_limit(unknown, None) is True
    assert supports_charge_limit(missing, None) is True
    assert supports_charge_limit(s07, no_code) is True
    assert supports_charge_limit(unknown, no_code) is True


def test_uses_s05_charge_enum_is_scoped_to_the_ca_broker_s05_conditions() -> None:
    s05 = _model_vehicle("car-1", series_name="S05", series_code="C857-EU")
    s07 = _model_vehicle("car-2", series_name="S07", series_code="C673-EU")
    mqtt = VehicleCondition(
        car_id="car-1", vin="", condition_source="legacy-mqtt"
    )
    push = VehicleCondition(
        car_id="car-1", vin="", condition_source="mqtt-push"
    )
    rest = VehicleCondition(car_id="car-1", vin="", condition_source="rest")

    assert uses_s05_charge_enum(s05, mqtt) is True
    assert uses_s05_charge_enum(s05, push) is True
    assert uses_s05_charge_enum(s05, rest) is False
    assert uses_s05_charge_enum(s07, mqtt) is False
    assert uses_s05_charge_enum(None, mqtt) is False


def test_build_control_numbers_skips_the_charge_limit_on_the_s05() -> None:
    coordinator = FakeCoordinator()
    s05 = _model_vehicle("car-1", series_name="S05", series_code="C857-EU")
    s07 = _model_vehicle("car-2", series_name="S07", series_code="C673-EU")

    s05_ids = [
        entity.unique_id
        for entity in number.build_control_numbers(coordinator, s05)
    ]
    s07_ids = [
        entity.unique_id
        for entity in number.build_control_numbers(coordinator, s07)
    ]

    assert "deepal_car-1_charge_limit" not in s05_ids
    assert len(s05_ids) == 4
    assert any(uid.endswith("seat_front_left_heating_control") for uid in s05_ids)
    assert "deepal_car-2_charge_limit" in s07_ids
    assert len(s07_ids) == 5


def test_build_control_numbers_skip_the_charge_limit_on_the_s05_phev() -> None:
    coordinator = FakeCoordinator()
    coordinator.capabilities["car-1"] = VehicleCapabilities.from_codes(
        ["#oilMileage", "#chargeSet"]
    )
    phev = _model_vehicle("car-1", series_name="Deepal S05 PHEV", series_code="C857-EU")

    phev_ids = [
        entity.unique_id
        for entity in number.build_control_numbers(coordinator, phev)
    ]

    assert "deepal_car-1_charge_limit" not in phev_ids
    assert len(phev_ids) == 4


def test_build_control_numbers_follow_the_reported_seat_capabilities() -> None:
    coordinator = FakeCoordinator()
    coordinator.capabilities["car-1"] = VehicleCapabilities.from_codes(
        ["#driverSeatHeat", "#driverSeatVent"]
    )
    vehicle = _model_vehicle("car-1", series_name="S07", series_code="C673-EU")

    ids = [
        entity.unique_id
        for entity in number.build_control_numbers(coordinator, vehicle)
    ]

    assert "deepal_car-1_seat_front_left_heating_control" in ids
    assert "deepal_car-1_seat_front_left_ventilation_control" in ids
    assert "deepal_car-1_seat_front_right_heating_control" not in ids
    assert not any("rear" in unique_id for unique_id in ids)


def test_build_control_numbers_keep_the_model_seats_without_seat_codes() -> None:
    coordinator = FakeCoordinator()
    coordinator.capabilities["car-1"] = VehicleCapabilities.from_codes(["#ota"])
    vehicle = _model_vehicle("car-1", series_name="S07", series_code="C673-EU")

    ids = [
        entity.unique_id
        for entity in number.build_control_numbers(coordinator, vehicle)
    ]

    assert len([unique_id for unique_id in ids if "_seat_" in unique_id]) == 4
    assert "deepal_car-1_seat_front_left_heating_control" in ids
    assert "deepal_car-1_seat_front_left_ventilation_control" in ids


def test_is_s05_matches_name_and_code() -> None:
    assert is_s05(_model_vehicle("car-1", series_name="S05")) is True
    assert is_s05(_model_vehicle("car-2", series_code="c857-eu")) is True
    assert is_s05(_model_vehicle("car-3", model_name="Deepal S05")) is True
    assert (
        is_s05(_model_vehicle("car-4", series_name="S07", series_code="C673-EU"))
        is False
    )
    assert is_s05(_model_vehicle("car-5")) is False


def test_is_s05_matches_the_sdk_model_codes() -> None:
    assert is_s05(_model_vehicle("car-1", model_code="SC6460AAAA7HEV")) is True
    assert is_s05(_model_vehicle("car-2", model_code="SC6464AAKBEV")) is True
    assert is_s05(_model_vehicle("car-3", model_code="SC6501ABABEV")) is False


def test_build_sensors_skips_s05_unsupported_entities() -> None:
    coordinator = FakeCoordinator()
    coordinator.client = object.__new__(DeepalIntlClient)
    coordinator.mqtt_vehicles = {"car-1", "car-2"}
    s05 = _model_vehicle("car-1", series_name="S05", series_code="C857-EU")
    s07 = _model_vehicle("car-2", series_name="S07", series_code="C673-EU")

    s05_entities = sensor.build_sensors(coordinator, s05)
    s07_entities = sensor.build_sensors(coordinator, s07)
    s05_keys = {entity.translation_key for entity in s05_entities}
    s07_keys = {entity.translation_key for entity in s07_entities}

    assert sensor.S05_UNSUPPORTED_SENSOR_KEYS.isdisjoint(s05_keys)
    assert sensor.S05_UNSUPPORTED_SENSOR_KEYS <= s07_keys
    assert "inside_temperature" in s05_keys
    assert "outside_temperature" not in s05_keys
    assert "outside_temperature" in s07_keys
    assert {"mileage_yesterday", "trip_mileage"}.isdisjoint(s05_keys)
    assert {"mileage_yesterday", "trip_mileage"}.isdisjoint(s07_keys)
    rear_seats = {"seat_heating_level_rear_left", "seat_heating_level_rear_right"}
    assert rear_seats.isdisjoint(s05_keys)
    assert rear_seats <= s07_keys
    assert "power_status" in s05_keys and "power_status" in s07_keys
    assert "charge_mode" in s05_keys
    assert "charge_mode" not in s07_keys
    assert {"battery_current", "battery_voltage"}.isdisjoint(s05_keys)
    assert {"battery_current", "battery_voltage"} <= s07_keys
    assert {"battery_power", "charging_power"} <= s07_keys
    assert {"battery_power", "charging_power"}.isdisjoint(s05_keys)
    assert "mqtt_data" in s05_keys and "mqtt_data" in s07_keys
    assert isinstance(
        next(
            entity
            for entity in s05_entities
            if entity.translation_key == "charge_status"
        ),
        sensor.DeepalChargeStatusSensor,
    )
    assert type(
        next(
            entity
            for entity in s07_entities
            if entity.translation_key == "charge_status"
        )
    ) is sensor.DeepalSensor


def test_s07_power_sensors_use_the_pack_readings() -> None:
    coordinator = FakeCoordinator()
    condition = VehicleCondition(car_id="car-1", vin="test-vin")
    condition.battery.battery_voltage_v = 363.2
    condition.battery.battery_current_a = -27.4
    condition.battery.charging_active = True
    coordinator.data["car-1"] = condition
    vehicle = _model_vehicle("car-1", series_name="S07", series_code="C673-EU")

    charging = sensor.DeepalChargingPowerSensor(coordinator, vehicle)
    battery = sensor.DeepalBatteryPowerSensor(coordinator, vehicle)

    assert charging.native_value == 9952
    assert battery.native_value == -9.95
    assert charging.extra_state_attributes["battery_voltage"] == 363.2

    condition.speed_kmh = 40.0
    assert charging.native_value == 0.0
    condition.speed_kmh = 0.0
    condition.battery.ac_gun_connected = False
    condition.battery.dc_gun_connected = False
    assert charging.native_value == 0.0


def test_mqtt_data_sensor_lists_and_redacts_unmapped_signals() -> None:
    coordinator = FakeCoordinator()
    condition = VehicleCondition(car_id="car-1", vin="test-vin")
    condition.mqtt_raw_data = {
        "carStatus": 2,
        "chargeStatus": 3,
        "environmentalTemp": 155,
        "lat": 41.65,
        "heading": 90,
        "sentryModeSwitchSts": 1,
    }
    coordinator.data["car-1"] = condition
    vehicle = _model_vehicle("car-1", series_name="S07", series_code="C673-EU")
    entity = sensor.DeepalMqttDataSensor(coordinator, vehicle)

    assert entity.native_value == 4
    attrs = entity.extra_state_attributes
    assert attrs["chargeStatus"] == 3
    assert attrs["sentryModeSwitchSts"] == 1
    assert "lat" not in attrs  # mapped to the tracker
    assert attrs["heading"] == "[redacted]"


def test_s07_front_boot_and_front_fog_entities() -> None:
    coordinator = FakeCoordinator()
    coordinator.client = object.__new__(DeepalIntlClient)
    condition = VehicleCondition(car_id="car-1", vin="test-vin")
    condition.doors.front_trunk_open = True
    condition.lamps.front_fog = False
    coordinator.data["car-1"] = condition
    vehicle = _model_vehicle("car-1", series_name="S07", series_code="C673-EU")
    entities = {
        entity.translation_key: entity
        for entity in binary_sensor.build_binary_sensors(coordinator, vehicle)
    }

    assert entities["front_trunk"].is_on is True
    assert entities["front_fog_lamp"].is_on is False


def test_build_sensors_follow_the_reported_seat_capabilities() -> None:
    coordinator = FakeCoordinator()
    coordinator.client = object.__new__(DeepalIntlClient)
    coordinator.capabilities["car-1"] = VehicleCapabilities.from_codes(
        ["#driverSeatHeat", "#driverSeatVent"]
    )
    vehicle = _model_vehicle("car-1", series_name="S07", series_code="C673-EU")

    keys = {
        entity.translation_key for entity in sensor.build_sensors(coordinator, vehicle)
    }

    assert "seat_heating_level_front_left" in keys
    assert "seat_ventilation_level_front_left" in keys
    assert "seat_heating_level_front_right" not in keys
    assert "seat_ventilation_level_front_right" not in keys
    assert "seat_heating_level_rear_left" not in keys
    assert "seat_heating_level_rear_right" not in keys


def test_build_sensors_keep_the_model_seats_without_seat_codes() -> None:
    coordinator = FakeCoordinator()
    coordinator.client = object.__new__(DeepalIntlClient)
    coordinator.capabilities["car-1"] = VehicleCapabilities.from_codes(["#ota"])
    vehicle = _model_vehicle("car-1", series_name="S07", series_code="C673-EU")

    keys = {
        entity.translation_key for entity in sensor.build_sensors(coordinator, vehicle)
    }

    assert "seat_heating_level_front_left" in keys
    assert "seat_ventilation_level_front_left" in keys
    assert "seat_heating_level_rear_left" in keys
    assert "seat_heating_level_rear_right" in keys


def test_is_bev_matches_the_model_token() -> None:
    assert (
        is_bev(_model_vehicle("car-1", model_code="SC6464AAKBEV", series_name="S05"))
        is True
    )
    assert (
        is_bev(_model_vehicle("car-2", model_code="SC6464AAKPHEV", series_name="S05"))
        is False
    )
    assert is_bev(_model_vehicle("car-3", series_name="Deepal S07")) is False


def test_supports_fuel_requires_capability_and_non_bev_model() -> None:
    phev = _model_vehicle("car-1", series_name="S05", model_code="SC6464AAKPHEV")
    bev = _model_vehicle("car-2", series_name="S05", model_code="SC6464AAKBEV")
    unknown = _model_vehicle("car-3", series_name="Deepal X")
    fuel_capabilities = VehicleCapabilities.from_codes(["#oilMileage"])
    no_fuel_capabilities = VehicleCapabilities.from_codes(["#ota"])

    assert fuel_capabilities.has_fuel is True
    assert no_fuel_capabilities.has_fuel is False
    assert supports_fuel(phev, fuel_capabilities) is True
    assert supports_fuel(unknown, fuel_capabilities) is True
    assert supports_fuel(bev, fuel_capabilities) is False
    assert supports_fuel(phev, no_fuel_capabilities) is False
    assert supports_fuel(phev, None) is False


def test_build_sensors_adds_fuel_only_for_fuel_vehicles() -> None:
    coordinator = FakeCoordinator()
    coordinator.client = object.__new__(DeepalIntlClient)
    coordinator.capabilities = {
        "car-1": VehicleCapabilities.from_codes(["#oilMileage", "#chargeSet"]),
        "car-2": VehicleCapabilities.from_codes(["#oilMileage"]),
        "car-3": VehicleCapabilities.from_codes(["#ota"]),
    }
    phev = _model_vehicle("car-1", series_name="S05", model_code="SC6464AAKPHEV")
    bev = _model_vehicle("car-2", series_name="S05", model_code="SC6464AAKBEV")
    electric_without_codes = _model_vehicle("car-3", series_name="Deepal S07")
    s05_without_codes = _model_vehicle("car-4", series_name="S05", series_code="C857-EU")

    phev_keys = {
        entity.translation_key for entity in sensor.build_sensors(coordinator, phev)
    }
    bev_keys = {
        entity.translation_key for entity in sensor.build_sensors(coordinator, bev)
    }
    electric_keys = {
        entity.translation_key
        for entity in sensor.build_sensors(coordinator, electric_without_codes)
    }
    s05_keys = {
        entity.translation_key
        for entity in sensor.build_sensors(coordinator, s05_without_codes)
    }

    assert sensor.FUEL_SENSOR_KEYS - sensor.S05_PHEV_UNSUPPORTED_SENSOR_KEYS <= (
        phev_keys
    )
    assert sensor.S05_PHEV_UNSUPPORTED_SENSOR_KEYS.isdisjoint(phev_keys)
    assert sensor.FUEL_SENSOR_KEYS.isdisjoint(bev_keys)
    assert sensor.FUEL_SENSOR_KEYS.isdisjoint(electric_keys)
    assert "charge_limit" not in phev_keys
    assert "charge_limit" not in bev_keys
    assert "charge_limit" not in s05_keys


def test_fuel_volume_sensor_exposes_litres() -> None:
    coordinator = FakeCoordinator()
    condition = VehicleCondition(car_id="car-1", vin="test-vin")
    condition.fuel.volume_l = 28.5
    coordinator.data["car-1"] = condition
    vehicle = _fake_vehicle()
    descriptions = {description.key: description for description in sensor.SENSORS}
    entity = sensor.DeepalSensor(
        coordinator, vehicle, descriptions["fuel_volume"]
    )

    assert entity.native_value == 28.5
    assert entity._attr_unique_id == "deepal_car-1_fuel_volume"
    assert entity._attr_device_class is sensor.SensorDeviceClass.VOLUME_STORAGE
    assert entity._attr_state_class is sensor.SensorStateClass.MEASUREMENT
    assert entity._attr_native_unit_of_measurement is UnitOfVolume.LITERS


def test_s05_phev_has_no_fuel_tank_capacity_sensor() -> None:
    coordinator = FakeCoordinator()
    coordinator.client = object.__new__(DeepalIntlClient)
    coordinator.capabilities = {
        "car-1": VehicleCapabilities.from_codes(["#oilMileage"]),
        "car-2": VehicleCapabilities.from_codes(["#oilMileage"]),
    }
    phev = _model_vehicle(
        "car-1", series_name="S05", series_code="C857P1", model_code="SC6460AAAA7HEV"
    )
    other_fuel_vehicle = _model_vehicle("car-2", series_name="Deepal S07")

    phev_keys = {
        entity.translation_key for entity in sensor.build_sensors(coordinator, phev)
    }
    other_keys = {
        entity.translation_key
        for entity in sensor.build_sensors(coordinator, other_fuel_vehicle)
    }

    assert sensor.S05_PHEV_UNSUPPORTED_SENSOR_KEYS == frozenset({"fuel_tank_capacity"})
    assert {"fuel_level", "fuel_range", "fuel_volume"} <= phev_keys
    assert "fuel_tank_capacity" not in phev_keys
    # Other fuel vehicles keep the sensor, so the REST tank volume still shows.
    assert sensor.FUEL_SENSOR_KEYS <= other_keys


@pytest.mark.asyncio
async def test_s05_phev_fuel_tank_capacity_entry_is_removed_from_the_registry(
    monkeypatch,
) -> None:
    coordinator = FakeCoordinator()
    client = object.__new__(DeepalIntlClient)
    client.private_key_pem = "test-private-key"
    coordinator.client = client
    coordinator.capabilities = {
        "car-1": VehicleCapabilities.from_codes(["#oilMileage"]),
        "car-2": VehicleCapabilities.from_codes(["#oilMileage"]),
    }
    phev = _model_vehicle(
        "car-1", series_name="S05", series_code="C857P1", model_code="SC6460AAAA7HEV"
    )
    other_fuel_vehicle = _model_vehicle("car-2", series_name="Deepal S07")
    coordinator.vehicles = [phev, other_fuel_vehicle]
    entry = SimpleNamespace(runtime_data=SimpleNamespace(coordinator=coordinator))
    removed: list[str] = []

    class _Registry:
        def async_get_entity_id(self, platform, domain, unique_id):
            assert (platform, domain) == ("sensor", "deepal")
            return f"sensor.{unique_id}"

        def async_remove(self, entity_id):
            removed.append(entity_id)

    registry = _Registry()
    monkeypatch.setattr(sensor.er, "async_get", lambda hass: registry)

    await sensor.async_setup_entry(None, entry, [].extend)

    assert "sensor.deepal_car-1_fuel_tank_capacity" in removed
    assert "sensor.deepal_car-2_fuel_tank_capacity" not in removed
    assert "sensor.deepal_car-1_fuel_volume" not in removed
    assert "sensor.deepal_car-1_fuel_level" not in removed


def test_fuel_tank_capacity_uses_stored_volume_semantics() -> None:
    descriptions = {description.key: description for description in sensor.SENSORS}
    description = descriptions["fuel_tank_capacity"]

    assert description.device_class is sensor.SensorDeviceClass.VOLUME_STORAGE
    assert description.state_class is None
    assert description.native_unit_of_measurement is UnitOfVolume.LITERS


def test_sensor_descriptions_use_valid_ha_state_classes() -> None:
    from homeassistant.components.sensor.const import DEVICE_CLASS_STATE_CLASSES

    for description in sensor.SENSORS:
        if description.device_class is None or description.state_class is None:
            continue
        allowed = DEVICE_CLASS_STATE_CLASSES.get(description.device_class)
        assert allowed is None or description.state_class in allowed, (
            f"{description.key} uses {description.state_class} with "
            f"{description.device_class}"
        )


def test_build_binary_sensors_skips_s05_unsupported_entities() -> None:
    coordinator = FakeCoordinator()
    coordinator.client = object.__new__(DeepalIntlClient)
    s05 = _model_vehicle("car-1", series_name="S05", series_code="C857-EU")
    s07 = _model_vehicle("car-2", series_name="S07", series_code="C673-EU")

    s05_keys = {
        entity.translation_key
        for entity in binary_sensor.build_binary_sensors(coordinator, s05)
    }
    s07_keys = {
        entity.translation_key
        for entity in binary_sensor.build_binary_sensors(coordinator, s07)
    }

    assert binary_sensor.S05_UNSUPPORTED_BINARY_SENSOR_KEYS.isdisjoint(s05_keys)
    assert binary_sensor.S05_UNSUPPORTED_BINARY_SENSOR_KEYS <= s07_keys
    assert "front_left_seat_heating" in s05_keys
    assert "front_left_seat_heating" in s07_keys
    assert "front_trunk" not in s05_keys
    assert "front_trunk" in s07_keys
    assert "front_fog_lamp" in s05_keys
    assert "front_fog_lamp" in s07_keys


def test_sda_entries_get_the_charging_binary_sensor() -> None:
    coordinator = FakeCoordinator()
    coordinator.client = object()

    entities = binary_sensor.build_binary_sensors(
        coordinator, _model_vehicle("car-1", series_name="S07", series_code="C673-EU")
    )
    keys = {entity.translation_key for entity in entities}
    charging = next(
        entity for entity in entities if entity.translation_key == "charging"
    )

    assert keys == {"charger_plugged", "doors_lock_state", "charging"}
    assert charging.device_class is (
        binary_sensor.BinarySensorDeviceClass.BATTERY_CHARGING
    )
    assert charging.unique_id == "deepal_car-1_charging"


def test_charge_schedule_entity_gates() -> None:
    coordinator = FakeCoordinator()
    coordinator.client = object.__new__(DeepalIntlClient)
    vehicles = (
        (
            _model_vehicle(
                "car-1", series_name="S05", model_code="SC6464AAKBEV"
            ),
            True,
            True,
        ),
        (
            _model_vehicle(
                "car-2", series_name="S05", model_code="SC6460AAAA7HEV"
            ),
            True,
            True,
        ),
        (
            _model_vehicle("car-3", series_name="S07", series_code="C673-EU"),
            True,
            True,
        ),
    )

    for vehicle, plan_expected, control_expected in vehicles:
        sensor_keys = {
            entity.translation_key
            for entity in sensor.build_sensors(coordinator, vehicle)
        }
        binary_keys = {
            entity.translation_key
            for entity in binary_sensor.build_binary_sensors(coordinator, vehicle)
        }
        switch_keys = {
            entity.translation_key
            for entity in switch.build_switches(coordinator, vehicle)
        }
        time_keys = {
            entity.translation_key
            for entity in time_platform.build_times(coordinator, vehicle)
        }

        assert ("charge_schedule_start" in sensor_keys) is plan_expected
        assert ("charge_schedule_end" in sensor_keys) is plan_expected
        assert ("charge_schedule_enabled" in binary_keys) is plan_expected
        assert ("charge_schedule" in switch_keys) is control_expected
        assert ("charge_schedule_start" in time_keys) is control_expected
        assert ("charge_schedule_end" in time_keys) is control_expected
        assert "steering_wheel_heating" in switch_keys


def _control_client(control_pin: str | None) -> DeepalIntlClient:
    client = object.__new__(DeepalIntlClient)
    client.private_key_pem = "test-private-key"
    client.control_pin = control_pin
    return client


@pytest.mark.parametrize(
    ("control_pin", "requires_pin", "expected"),
    [
        (None, True, 0),
        (None, False, 1),
        ("1234", True, 1),
    ],
)
def test_control_entities_require_the_control_pin(
    control_pin: str | None, requires_pin: bool, expected: int
) -> None:
    coordinator = FakeCoordinator()
    coordinator.client = _control_client(control_pin)
    coordinator.vehicles = [_fake_vehicle()]
    entry = SimpleNamespace(runtime_data=SimpleNamespace(coordinator=coordinator))
    added: list = []

    entity.async_setup_control_entities(
        None,
        entry,
        added.extend,
        lambda coordinator, vehicle: [object()],
        requires_control_pin=requires_pin,
    )

    assert len(added) == expected


class _FakeCommandClient:
    """Capture the comfort commands sent by the entities."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.control_pin: str | None = None
        self.rc_token: str | None = None

    async def control_seats_heat(self, vehicle_id: str, **kwargs: Any) -> str:
        self.calls.append(("heat", vehicle_id, kwargs))
        return "cmd-1"

    async def control_seats_wind(self, vehicle_id: str, **kwargs: Any) -> str:
        self.calls.append(("wind", vehicle_id, kwargs))
        return "cmd-1"

    async def control_steering_wheel_heat(
        self, vehicle_id: str, open_value: bool
    ) -> str:
        self.calls.append(("steer", vehicle_id, open_value))
        return "cmd-1"

    async def control_doors(self, vehicle_id: str, open_value: bool) -> str:
        self.calls.append(("doors", vehicle_id, open_value))
        return "cmd-1"

    async def control_windows(self, vehicle_id: str, open_value: bool) -> str:
        self.calls.append(("windows", vehicle_id, open_value))
        return "cmd-1"

    async def control_trunk(self, vehicle_id: str, open_value: bool) -> str:
        self.calls.append(("trunk", vehicle_id, open_value))
        return "cmd-1"

    async def control_air_conditioner(
        self, vehicle_id: str, enabled: bool, target_temp_c: float
    ) -> str:
        self.calls.append(("air", vehicle_id, enabled, target_temp_c))
        return "cmd-1"


class _FakeCommandCoordinator(FakeCoordinator):
    """Run commands synchronously and apply the optimistic update."""

    def __init__(self, condition) -> None:
        super().__init__()
        self.data = {condition.car_id: condition}
        self.client = _FakeCommandClient()
        self.last_wake_first: bool | None = None

    async def async_execute_command(
        self,
        vehicle_id,
        send_command,
        *,
        is_done=None,
        optimistic_update=None,
        cooldown_key=None,
        wake_first=None,
        timeout=None,
        interval=None,
    ) -> None:
        self.last_cooldown_key = cooldown_key
        self.last_wake_first = wake_first
        await send_command()
        if optimistic_update is not None:
            current = self.data.get(vehicle_id)
            if current is not None:
                self.data[vehicle_id] = optimistic_update(current)


@pytest.mark.asyncio
async def test_entity_command_failures_are_translated() -> None:
    class FailingCoordinator(_FakeCommandCoordinator):
        async def async_execute_command(self, *args, **kwargs):
            raise DeepalError("boom")

    condition = VehicleCondition(car_id="car-1", vin="test-vin")
    coordinator = FailingCoordinator(condition)
    doors = lock.DeepalDoorsLock(coordinator, _fake_vehicle())

    with pytest.raises(HomeAssistantError) as err:
        await doors.async_lock()

    assert err.value.translation_domain == "deepal"
    assert err.value.translation_key == "command_failed"
    assert err.value.translation_placeholders == {"error": "boom"}


@pytest.mark.asyncio
async def test_seat_and_steering_controls_send_app_payloads() -> None:
    condition = VehicleCondition(car_id="car-1", vin="test-vin")
    coordinator = _FakeCommandCoordinator(condition)
    vehicle = _fake_vehicle()
    driver_heat = number.DeepalSeatLevelNumber(
        coordinator, vehicle, "front_left", "heating"
    )
    passenger_wind = number.DeepalSeatLevelNumber(
        coordinator, vehicle, "front_right", "ventilation"
    )
    steering = switch.DeepalSteeringWheelHeatSwitch(coordinator, vehicle)

    await driver_heat.async_set_native_value(2)
    await passenger_wind.async_set_native_value(0)
    await steering.async_turn_on()
    assert coordinator.last_cooldown_key is None

    assert coordinator.client.calls[0] == (
        "heat",
        "car-1",
        {"master_switch": 1, "master_level": 2},
    )
    assert coordinator.client.calls[1] == (
        "wind",
        "car-1",
        {"copilot_switch": 0, "copilot_level": None},
    )
    assert coordinator.client.calls[2] == ("steer", "car-1", True)
    assert condition.seats.front_left.heating_level == 2
    assert condition.seats.front_right.ventilation_level == 0
    assert condition.climate.steering_wheel_heater_on is True


def test_climate_supports_the_power_actions() -> None:
    from homeassistant.components.climate import ClimateEntityFeature

    condition = VehicleCondition(car_id="car-1", vin="test-vin")
    entity = climate.DeepalCabinClimateEntity(
        _FakeCommandCoordinator(condition), _fake_vehicle()
    )

    assert entity.supported_features == (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF
    )


@pytest.mark.parametrize(
    ("power_on", "sent"), [(False, True), (True, False), (None, False)]
)
@pytest.mark.asyncio
async def test_climate_toggle_sends_the_opposite_state(power_on, sent) -> None:
    condition = VehicleCondition(car_id="car-1", vin="test-vin")
    condition.climate.power_on = power_on
    condition.climate.target_temperature_c = 22.5
    coordinator = _FakeCommandCoordinator(condition)
    entity = climate.DeepalCabinClimateEntity(coordinator, _fake_vehicle())

    await entity.async_toggle()

    assert coordinator.client.calls == [("air", "car-1", sent, 22.5)]


@pytest.mark.asyncio
async def test_climate_clamps_the_target_to_the_supported_range() -> None:
    condition = VehicleCondition(car_id="car-1", vin="test-vin")
    condition.climate.target_temperature_c = 17.0
    coordinator = _FakeCommandCoordinator(condition)
    entity = climate.DeepalCabinClimateEntity(coordinator, _fake_vehicle())

    assert entity.min_temp == 18.0
    assert entity.max_temp == 32.0
    await entity.async_turn_on()

    assert coordinator.client.calls == [("air", "car-1", True, 18.0)]
    assert condition.climate.target_temperature_c == 18.0

    # The climate is on now, so a temperature change is sent, clamped.
    await entity.async_set_temperature(temperature=16.0)
    assert coordinator.client.calls[-1] == ("air", "car-1", True, 18.0)

    await entity.async_set_temperature(temperature=31.0)
    assert coordinator.client.calls[-1] == ("air", "car-1", True, 31.0)

    await entity.async_set_temperature(temperature=33.0)
    assert coordinator.client.calls[-1] == ("air", "car-1", True, 32.0)

    # While off, the clamped value is only stored and shown.
    await entity.async_turn_off()
    sent = len(coordinator.client.calls)
    await entity.async_set_temperature(temperature=40.0)
    assert len(coordinator.client.calls) == sent
    assert entity.target_temperature == 32.0


def _climate(power_on: bool | None, target: float | None = 22.0):
    condition = VehicleCondition(car_id="car-1", vin="test-vin")
    condition.climate.power_on = power_on
    condition.climate.target_temperature_c = target
    coordinator = _FakeCommandCoordinator(condition)
    entity = climate.DeepalCabinClimateEntity(coordinator, _fake_vehicle())
    return entity, coordinator, condition


@pytest.mark.parametrize("power_on", [False, None])
@pytest.mark.asyncio
async def test_climate_temperature_while_off_is_only_stored(power_on) -> None:
    entity, coordinator, _ = _climate(power_on)

    await entity.async_set_temperature(temperature=24.5)

    assert coordinator.client.calls == []
    assert entity.target_temperature == 24.5


@pytest.mark.asyncio
async def test_climate_temperature_while_on_is_sent() -> None:
    entity, coordinator, _ = _climate(True)

    await entity.async_set_temperature(temperature=24.5)

    assert coordinator.client.calls == [("air", "car-1", True, 24.5)]
    assert entity.target_temperature == 24.5


@pytest.mark.parametrize("power_on", [False, True, None])
@pytest.mark.asyncio
async def test_climate_temperature_with_heat_cool_turns_on(power_on) -> None:
    from homeassistant.components.climate import HVACMode

    entity, coordinator, _ = _climate(power_on)

    await entity.async_set_temperature(temperature=25.0, hvac_mode=HVACMode.HEAT_COOL)

    assert coordinator.client.calls == [("air", "car-1", True, 25.0)]


@pytest.mark.parametrize(
    ("power_on", "calls"), [(False, []), (True, [("air", "car-1", False, 22.0)]),
                            (None, [("air", "car-1", False, 22.0)])]
)
@pytest.mark.asyncio
async def test_climate_temperature_with_off_never_turns_on(power_on, calls) -> None:
    from homeassistant.components.climate import HVACMode

    entity, coordinator, _ = _climate(power_on)

    await entity.async_set_temperature(temperature=25.0, hvac_mode=HVACMode.OFF)

    assert coordinator.client.calls == calls
    assert entity.target_temperature == 25.0


@pytest.mark.asyncio
async def test_climate_scene_saved_as_off_does_not_start_the_ac() -> None:
    from homeassistant.components.climate import HVACMode

    entity, coordinator, _ = _climate(True)

    # climate/reproduce_state.py: set_hvac_mode first, then set_temperature.
    await entity.async_set_hvac_mode(HVACMode.OFF)
    await entity.async_set_temperature(temperature=23.0)

    assert coordinator.client.calls == [("air", "car-1", False, 22.0)]
    assert entity.hvac_mode == HVACMode.OFF
    assert entity.target_temperature == 23.0


@pytest.mark.parametrize(
    ("chosen", "car", "sent"), [(24.0, 22.0, 24.0), (None, 22.5, 22.5), (None, None, 21.0)]
)
@pytest.mark.parametrize("action", ["turn_on", "toggle", "hvac_mode"])
@pytest.mark.asyncio
async def test_climate_turn_on_uses_stored_then_car_then_default(
    action, chosen, car, sent
) -> None:
    from homeassistant.components.climate import HVACMode

    entity, coordinator, _ = _climate(False, car)
    if chosen is not None:
        await entity.async_set_temperature(temperature=chosen)

    if action == "turn_on":
        await entity.async_turn_on()
    elif action == "toggle":
        await entity.async_toggle()
    else:
        await entity.async_set_hvac_mode(HVACMode.HEAT_COOL)

    assert coordinator.client.calls == [("air", "car-1", True, sent)]


@pytest.mark.asyncio
async def test_climate_stored_temperature_is_dropped_after_a_successful_turn_on() -> None:
    entity, coordinator, condition = _climate(False, 22.0)
    await entity.async_set_temperature(temperature=26.0)

    await entity.async_turn_on()

    assert entity._chosen_temperature is None
    assert entity.target_temperature == condition.climate.target_temperature_c == 26.0


@pytest.mark.asyncio
async def test_climate_stored_temperature_is_kept_after_a_failed_turn_on() -> None:
    class FailingCoordinator(_FakeCommandCoordinator):
        async def async_execute_command(self, vehicle_id, send_command, **kwargs):
            # The optimistic state is published before the car answers.
            current = self.data[vehicle_id]
            kwargs["optimistic_update"](current)
            raise DeepalError("boom")

    condition = VehicleCondition(car_id="car-1", vin="test-vin")
    condition.climate.power_on = False
    condition.climate.target_temperature_c = 22.0
    entity = climate.DeepalCabinClimateEntity(
        FailingCoordinator(condition), _fake_vehicle()
    )
    await entity.async_set_temperature(temperature=26.0)

    with pytest.raises(HomeAssistantError):
        await entity.async_turn_on()

    assert entity._chosen_temperature == 26.0


@pytest.mark.asyncio
async def test_climate_report_with_the_ac_on_and_another_target_drops_the_stored_value() -> None:
    entity, _, condition = _climate(False, 22.0)
    entity.async_write_ha_state = lambda: None
    await entity.async_set_temperature(temperature=26.0)

    # A poll with the AC still off keeps the stored value.
    condition.climate.target_temperature_c = 21.0
    entity._handle_coordinator_update()
    assert entity.target_temperature == 26.0

    # Started from the app at another target: the car's value wins.
    condition.climate.power_on = True
    entity._handle_coordinator_update()
    assert entity._chosen_temperature is None
    assert entity.target_temperature == 21.0


@pytest.mark.asyncio
async def test_climate_stored_temperature_survives_a_restart() -> None:
    from homeassistant.helpers.restore_state import RestoredExtraData

    entity, _, _ = _climate(False, 22.0)
    await entity.async_set_temperature(temperature=27.5)
    saved = entity.extra_restore_state_data.as_dict()

    restored, _, _ = _climate(False, 22.0)

    async def _last_extra_data():
        return RestoredExtraData(saved)

    restored.async_get_last_extra_data = _last_extra_data
    await restored._async_restore_chosen_temperature()

    assert restored.target_temperature == 27.5


@pytest.mark.asyncio
async def test_pin_entities_request_a_wake_before_the_command() -> None:
    condition = VehicleCondition(car_id="car-1", vin="test-vin")
    coordinator = _FakeCommandCoordinator(condition)
    vehicle = _fake_vehicle()
    doors = lock.DeepalDoorsLock(coordinator, vehicle)
    windows = cover.DeepalWindowsCover(coordinator, vehicle)
    trunk = cover.DeepalTrunkCover(coordinator, vehicle)

    await doors.async_unlock()
    assert coordinator.last_wake_first is True

    await windows.async_open_cover()
    assert coordinator.last_wake_first is True

    await trunk.async_open_cover()
    assert coordinator.last_wake_first is True

    assert [call[0] for call in coordinator.client.calls] == [
        "doors",
        "windows",
        "trunk",
    ]


def test_icons_are_translated() -> None:
    icons = json.loads(
        (INTEGRATION_DIR / "icons.json").read_text(encoding="utf-8")
    )["entity"]

    assert icons["binary_sensor"]["trunk"]["default"] == "mdi:car-select"
    assert icons["binary_sensor"]["hood"]["default"] == "mdi:car-select"
    assert icons["cover"]["trunk"]["default"] == "mdi:car-select"
    assert icons["binary_sensor"]["high_beam"]["default"] == "mdi:car-light-high"
    assert icons["binary_sensor"]["low_beam"]["default"] == "mdi:car-light-dimmed"
    assert (
        icons["binary_sensor"]["left_turn_signal"]["default"]
        == "mdi:car-arrow-left"
    )
    assert (
        icons["binary_sensor"]["right_turn_signal"]["default"]
        == "mdi:car-arrow-right"
    )
    assert (
        icons["binary_sensor"]["climate_on"]["default"]
        == icons["climate"]["cabin_climate"]["default"]
        == "mdi:air-conditioner"
    )
    assert (
        icons["binary_sensor"]["front_left_seat_heating"]["default"]
        == "mdi:car-seat-heater"
    )
    assert (
        icons["binary_sensor"]["front_right_seat_heating"]["default"]
        == "mdi:car-seat-heater"
    )
    assert (
        icons["binary_sensor"]["front_left_seat_ventilation"]["default"]
        == "mdi:car-seat-cooler"
    )
    assert (
        icons["binary_sensor"]["front_right_seat_ventilation"]["default"]
        == "mdi:car-seat-cooler"
    )
    assert (
        icons["sensor"]["seat_heating_level_front_left"]["default"]
        == "mdi:car-seat-heater"
    )
    assert (
        icons["sensor"]["seat_heating_level_front_right"]["default"]
        == "mdi:car-seat-heater"
    )
    assert (
        icons["sensor"]["seat_ventilation_level_front_left"]["default"]
        == "mdi:car-seat-cooler"
    )
    assert (
        icons["sensor"]["seat_ventilation_level_front_right"]["default"]
        == "mdi:car-seat-cooler"
    )
    assert icons["number"]["charge_limit"]["default"] == "mdi:battery-heart"
    assert (
        icons["sensor"]["climate_target_temperature"]["default"]
        == "mdi:sun-snowflake-variant"
    )
    assert icons["sensor"]["tire_pressure_front_left"]["default"] == "mdi:tire"
    assert {
        icons["binary_sensor"][key]["default"]
        for key in (
            "tire_alarm_front_left",
            "tire_alarm_front_right",
            "tire_alarm_rear_left",
            "tire_alarm_rear_right",
        )
    } == {"mdi:car-tire-alert"}
    assert not any(
        key.startswith("window_open_") for key in icons["binary_sensor"]
    )


def test_device_tracker_platform_is_gated_by_the_option() -> None:
    from homeassistant.const import Platform

    from custom_components.deepal import _platforms
    from custom_components.deepal.const import (
        CONF_ENABLE_LOCATION,
        CONF_PRIVATE_KEY,
        CONF_PLATFORM,
        PLATFORM_INTL,
    )

    entry = SimpleNamespace(
        data={CONF_PLATFORM: PLATFORM_INTL, CONF_PRIVATE_KEY: "key"},
        options={},
    )
    assert Platform.DEVICE_TRACKER not in _platforms(entry)

    entry.options = {CONF_ENABLE_LOCATION: True}
    assert Platform.DEVICE_TRACKER in _platforms(entry)


def test_device_tracker_is_not_forwarded_for_sda_entries() -> None:
    from homeassistant.const import Platform

    from custom_components.deepal import _platforms
    from custom_components.deepal.const import (
        CONF_ENABLE_LOCATION,
        CONF_PLATFORM,
        PLATFORM_INTL,
        PLATFORM_SDA,
    )

    entry = SimpleNamespace(
        data={CONF_PLATFORM: PLATFORM_SDA},
        options={CONF_ENABLE_LOCATION: True},
    )
    assert Platform.DEVICE_TRACKER not in _platforms(entry)

    entry.data = {CONF_PLATFORM: PLATFORM_INTL}
    assert Platform.DEVICE_TRACKER in _platforms(entry)


def test_platform_helper_defaults_to_sda() -> None:
    from custom_components.deepal.const import CONF_PLATFORM, PLATFORM_INTL
    from custom_components.deepal.entry_platform import is_international

    entry = SimpleNamespace(data={})
    assert not is_international(entry)

    entry.data = {CONF_PLATFORM: PLATFORM_INTL}
    assert is_international(entry)


def test_sda_entries_drop_a_leftover_location_tracker(monkeypatch) -> None:
    from custom_components.deepal import device_tracker as tracker_platform
    from custom_components.deepal.const import (
        CONF_ENABLE_LOCATION,
        CONF_PLATFORM,
        PLATFORM_INTL,
        PLATFORM_SDA,
    )

    removed: list[str] = []

    class _Registry:
        def async_get_entity_id(self, platform, domain, unique_id):
            if (platform, unique_id) == ("device_tracker", "deepal_car-1_location"):
                return "device_tracker.deepal_car_1"
            return None

        def async_remove(self, entity_id):
            removed.append(entity_id)

    monkeypatch.setattr(tracker_platform.er, "async_get", lambda hass: _Registry())
    coordinator = SimpleNamespace(vehicles=[SimpleNamespace(car_id="car-1")])
    hass = SimpleNamespace()

    sda_entry = SimpleNamespace(
        data={CONF_PLATFORM: PLATFORM_SDA, CONF_ENABLE_LOCATION: True}
    )
    tracker_platform.remove_location_trackers(hass, sda_entry, coordinator)
    assert removed == ["device_tracker.deepal_car_1"]

    removed.clear()
    international_entry = SimpleNamespace(
        data={CONF_PLATFORM: PLATFORM_INTL, CONF_ENABLE_LOCATION: True}
    )
    tracker_platform.remove_location_trackers(hass, international_entry, coordinator)
    assert removed == []


def test_location_tracker_exposes_the_condition_coordinates() -> None:
    from custom_components.deepal import device_tracker as tracker_platform

    coordinator = FakeCoordinator()
    condition = VehicleCondition(
        car_id="car-1", vin="test-vin", latitude=41.65, longitude=-0.89
    )
    coordinator.data["car-1"] = condition

    entity = tracker_platform.DeepalLocationTracker(coordinator, _fake_vehicle())

    assert entity.unique_id == "deepal_car-1_location"
    assert entity.translation_key == "location"
    assert entity.source_type is tracker_platform.SourceType.GPS
    assert entity.latitude == 41.65
    assert entity.longitude == -0.89

    condition.latitude = None
    condition.longitude = None
    assert entity.latitude is None
    assert entity.longitude is None


_HOME = (41.65, -0.89)
_GLITCH = (42.3167, -0.89)  # 40 arc-minutes of latitude north, 74 km


def _jump_filter(*, parked: bool = True, moving: bool = False):
    """Return a filter reader; a fix is read when it is taken unless told."""
    from custom_components.deepal.device_tracker import _JumpFilter

    jumps = _JumpFilter()

    def read(position, at, *, read_at=None, odometer=None, **state):
        return jumps.update(
            *position,
            at,
            read_at=at if read_at is None else read_at,
            odometer=odometer,
            **{"parked": parked, "moving": moving, **state},
        )

    return read


def test_location_jump_filter_holds_a_parked_wake_glitch() -> None:
    read = _jump_filter()

    assert read(_HOME, 100.0) == _HOME
    assert read(_GLITCH, 130.0) == _HOME
    assert read(_GLITCH, 160.0) == _HOME
    # A minute of agreeing fixes is believed.
    assert read(_GLITCH, 195.0) == _GLITCH


def test_location_jump_filter_holds_a_parked_glitch_after_a_long_sleep() -> None:
    read = _jump_filter()

    read(_HOME, 100.0)
    # 30 minutes later: the parked car wakes and its first fix is 74 km off.
    assert read(_GLITCH, 1900.0) == _HOME
    assert read(_GLITCH, 1960.0) == _GLITCH


def test_location_jump_filter_does_not_count_sleep_as_travel_time() -> None:
    # The car does not say it is parked, and polls kept reading its last fix.
    read = _jump_filter(parked=False)

    for polled_at in range(0, 2100, 300):
        assert read(_HOME, 100.0, read_at=100.0 + polled_at) == _HOME
    assert read(_GLITCH, 1900.0, read_at=2200.0) == _HOME


def test_location_jump_filter_lets_a_drive_move_at_once() -> None:
    read = _jump_filter()
    far = (41.75, -0.89)

    read(_HOME, 100.0)
    assert read(far, 110.0, moving=True) == far


def test_location_jump_filter_holds_an_impossible_speed() -> None:
    read = _jump_filter(parked=False)

    read(_HOME, 100.0)
    assert read(_GLITCH, 110.0) == _HOME
    assert read(_GLITCH, 170.0) == _GLITCH


def test_location_jump_filter_ignores_a_fix_older_than_the_accepted_one() -> None:
    read = _jump_filter()
    work = (41.75, -0.89)

    read(_HOME, 1000.0)
    # REST keeps serving a position from before the last live one.
    for polled_at in range(1000, 9000, 300):
        assert read(work, 400.0, read_at=float(polled_at), odometer=9.0) == _HOME
    assert read(work, 400.0, read_at=9000.0, moving=True) == _HOME


def test_location_jump_filter_believes_a_drive_the_odometer_shows() -> None:
    read = _jump_filter()
    work = (41.75, -0.89)  # 11 km from home

    assert read(work, 100.0, odometer=5000.0) == work
    # The whole drive happened between two polls.
    assert read(_HOME, 400.0, odometer=5014.0) == _HOME
    # A short drive does not explain a 74 km jump.
    assert read(_GLITCH, 700.0, odometer=5017.0) == _HOME


def test_location_jump_filter_keeps_the_odometer_of_an_old_fix() -> None:
    read = _jump_filter()
    work = (41.75, -0.89)

    read(work, 100.0, odometer=5000.0)
    # The odometer arrives before the position catches up with it.
    assert read(work, 100.0, read_at=400.0, odometer=5014.0) == work
    assert read(_HOME, 700.0, odometer=5014.0) == _HOME


@pytest.mark.parametrize("power_status", [0, 2, None])
def test_location_tracker_does_not_confirm_a_jump_with_the_same_fix(
    monkeypatch: pytest.MonkeyPatch, power_status: int | None
) -> None:
    from custom_components.deepal import device_tracker

    start = 1767323000
    clock = {"now": 0.0}
    monkeypatch.setattr(
        device_tracker,
        "time",
        SimpleNamespace(
            monotonic=lambda: clock["now"],
            time=lambda: start + clock["now"],
        ),
    )
    coordinator = FakeCoordinator()
    entity = device_tracker.DeepalLocationTracker(coordinator, _fake_vehicle())

    def read(position: tuple[float, float], fixed_at: int, after: float):
        clock["now"] += after
        coordinator.data["car-1"] = VehicleCondition(
            car_id="car-1",
            vin="test-vin",
            latitude=position[0],
            longitude=position[1],
            location_timestamp=start + fixed_at,
            vehicle_status=2,
            power_status=power_status,
            total_odometer_km=5000.0,
        )
        return (entity.latitude, entity.longitude)

    assert read(_HOME, 0, after=0) == _HOME
    # The car wakes with a bad fix and sleeps again: every poll reads it back.
    for _ in range(6):
        assert read(_GLITCH, 1800, after=300) == _HOME
    # The next wake-up fixes it.
    assert read(_HOME, 3600, after=300) == _HOME

    # New fixes at the same place are believed after a minute of GPS time.
    assert read(_GLITCH, 3700, after=300) == _HOME
    assert read(_GLITCH, 3730, after=300) == _HOME
    assert read(_GLITCH, 3760, after=300) == _GLITCH

    # A single fix that nothing replaces is believed in the end.
    for _ in range(12):
        assert read(_HOME, 3800, after=300) == _GLITCH
    assert read(_HOME, 3800, after=300) == _HOME


def test_tire_alarm_sensors_are_diagnostic() -> None:
    from homeassistant.const import EntityCategory

    coordinator = FakeCoordinator()
    coordinator.data["car-1"] = VehicleCondition(car_id="car-1", vin="test-vin")

    entity = binary_sensor.DeepalTireAlarmBinarySensor(
        coordinator, _fake_vehicle(), "front_left"
    )

    assert entity.entity_category is EntityCategory.DIAGNOSTIC
    assert entity.unique_id == "deepal_car-1_tire_front_left_alarm"


def test_climate_on_binary_sensor_mirrors_the_climate_state() -> None:
    coordinator = FakeCoordinator()
    condition = VehicleCondition(
        car_id="car-1", vin="test-vin", climate={"power_on": True}
    )
    coordinator.data["car-1"] = condition
    descriptions = {
        description.key: description for description in binary_sensor.BINARY_SENSORS
    }

    entity = binary_sensor.DeepalBinarySensor(
        coordinator, _fake_vehicle(), descriptions["climate_on"]
    )

    assert entity.is_on is True

    condition.climate.power_on = False
    assert entity.is_on is False

    condition.climate.power_on = None
    assert entity.is_on is None


def test_entities_have_no_hardcoded_icons() -> None:
    for platform, entities in _entities_by_platform().items():
        for ha_entity in entities:
            assert ha_entity.icon is None, f"{platform}:{ha_entity.translation_key}"


def _translation_key_tree(data, prefix: str = "") -> set[str]:
    keys: set[str] = set()
    if isinstance(data, dict):
        for key, value in data.items():
            keys.add(prefix + key)
            keys |= _translation_key_tree(value, prefix + key + ".")
    return keys


def test_translation_files_share_the_same_key_tree() -> None:
    trees = [
        _translation_key_tree(json.loads(path.read_text(encoding="utf-8")))
        for path in TRANSLATION_FILES
    ]
    for tree in trees[1:]:
        assert tree == trees[0]


def test_common_translations_are_flat_strings() -> None:
    """Hassfest rejects nested objects and dotted slugs under `common`."""
    for path in TRANSLATION_FILES:
        data = json.loads(path.read_text(encoding="utf-8"))
        values = data.get("common", {})
        assert all(isinstance(value, str) for value in values.values()), path.name
        assert all(
            re.fullmatch(r"[a-z0-9_]+", key) for key in values
        ), path.name


def test_exception_translations_are_complete() -> None:
    languages = {
        path.name: json.loads(path.read_text(encoding="utf-8"))
        for path in TRANSLATION_FILES
    }
    source = "\n".join(
        path.read_text(encoding="utf-8")
        for path in sorted(INTEGRATION_DIR.rglob("*.py"))
    )
    keys = set(re.findall(r'translation_key="(\w+)"', source))

    assert keys
    for name, data in languages.items():
        exceptions = data.get("exceptions", {})
        for key in keys:
            message = exceptions.get(key, {}).get("message")
            assert message, f"{name}:exceptions.{key}"


def test_spanish_entity_names_are_corrected() -> None:
    data = json.loads(
        (INTEGRATION_DIR / "translations" / "es.json").read_text(encoding="utf-8")
    )
    assert (
        data["entity"]["button"]["flash_lights"]["name"]
        == "Encender luces de emergencia"
    )
    assert data["entity"]["sensor"]["total_odometer"]["name"] == "Kilometraje total"
    assert data["entity"]["binary_sensor"]["tire_alarm_front_left"]["name"] == (
        "Testigo de presión neumático delantero izquierdo"
    )
    assert data["entity"]["binary_sensor"]["tire_alarm_rear_right"]["name"] == (
        "Testigo de presión neumático trasero derecho"
    )
    assert data["entity"]["binary_sensor"]["warning_brake"]["name"] == (
        "Testigo de frenos"
    )
    assert data["entity"]["binary_sensor"]["warning_eps"]["name"] == (
        "Testigo de dirección asistida"
    )
    assert data["entity"]["binary_sensor"]["rear_fog_lamp"]["name"] == (
        "Luz antiniebla trasera"
    )
    assert data["entity"]["binary_sensor"]["window_open_front_left"]["name"] == (
        "Ventanilla delantera izquierda"
    )
    assert data["entity"]["binary_sensor"]["doors_lock_state"]["name"] == (
        "Cierre centralizado"
    )
    assert data["entity"]["climate"]["cabin_climate"]["name"] == "Climatización"
    assert data["entity"]["sensor"]["charge_mode"]["state"] == {
        "ac": "CA",
        "dc": "CC",
    }


def test_diagnostic_telemetry_is_categorized() -> None:
    from homeassistant.const import EntityCategory

    descriptions = {d.key: d for d in binary_sensor.BINARY_SENSORS}
    assert descriptions["connected"].entity_category is EntityCategory.DIAGNOSTIC
    assert descriptions["hood"].entity_category is None

    entity = sensor.DeepalSeatLevelSensor(
        FakeCoordinator(), _fake_vehicle(), "front_left", "heating_level"
    )
    assert entity.entity_category is EntityCategory.DIAGNOSTIC

    for key in (
        "front_left_seat_heating",
        "front_right_seat_heating",
        "front_left_seat_ventilation",
        "front_right_seat_ventilation",
    ):
        assert descriptions[key].entity_category is EntityCategory.DIAGNOSTIC

    steering = binary_sensor.DeepalSteeringWheelHeaterBinarySensor(
        FakeCoordinator(), _fake_vehicle()
    )
    assert steering.entity_category is EntityCategory.DIAGNOSTIC


def test_engine_binary_sensor_uses_the_power_device_class() -> None:
    descriptions = {d.key: d for d in binary_sensor.BINARY_SENSORS}
    assert (
        descriptions["engine"].device_class
        is binary_sensor.BinarySensorDeviceClass.POWER
    )


def test_steering_wheel_heater_level_sensor_is_retired() -> None:
    assert sensor.REMOVED_SENSOR_KEYS == frozenset(
        {"steering_wheel_heater_level", "mileage_yesterday", "trip_mileage"}
    )
    assert "steering_wheel_heater_level" not in {
        description.key for description in sensor.SENSORS
    }

    coordinator = FakeCoordinator()
    coordinator.client = object.__new__(DeepalIntlClient)
    keys = {
        entity.translation_key
        for entity in sensor.build_sensors(
            coordinator, _model_vehicle("car-1", series_name="Deepal S07")
        )
    }
    assert "steering_wheel_heater_level" not in keys

    removed: list[str] = []

    class _Registry:
        def async_get_entity_id(self, platform, domain, unique_id):
            assert (platform, domain) == ("sensor", "deepal")
            return f"sensor.{unique_id}"

        def async_remove(self, entity_id):
            removed.append(entity_id)

    sensor._remove_retired_entities(
        _Registry(), SimpleNamespace(car_id="car-1")
    )

    assert set(removed) == {
        "sensor.deepal_car-1_steering_wheel_heater_level",
        "sensor.deepal_car-1_mileage_yesterday",
        "sensor.deepal_car-1_trip_mileage",
    }


def test_every_entity_translation_key_ships_in_every_language() -> None:
    languages = {
        path.name: json.loads(path.read_text(encoding="utf-8"))
        for path in TRANSLATION_FILES
    }
    entities = _entities_by_platform()

    for platform, platform_entities in entities.items():
        for ha_entity in platform_entities:
            assert ha_entity.has_entity_name is True, f"{platform}: entity naming disabled"
            key = ha_entity.translation_key
            assert key, f"{platform}: entity without a translation key"
            for name, data in languages.items():
                translated = data.get("entity", {}).get(platform, {}).get(key)
                assert translated and translated.get(
                    "name"
                ), f"{name}:{platform}.{key}"


def test_config_and_options_help_is_complete() -> None:
    for path in TRANSLATION_FILES:
        data = json.loads(path.read_text(encoding="utf-8"))
        for step_id, step in data["config"]["step"].items():
            assert step.get("title"), f"{path.name}:{step_id} title"
            assert step.get("description"), f"{path.name}:{step_id} description"
            assert set(step.get("data", {})) == set(
                step.get("data_description", {})
            ), f"{path.name}:{step_id} field help"
        init = data["options"]["step"]["init"]
        assert init.get("title") and init.get("description")
        assert set(init["data"]) == set(init["data_description"])
        for section in init.get("sections", {}).values():
            assert section.get("name") and section.get("description")
            assert set(section.get("data", {})) == set(
                section.get("data_description", {})
            )


def test_diagnostics_status_sits_in_the_diagnostics_section() -> None:
    for path in TRANSLATION_FILES:
        init = json.loads(path.read_text(encoding="utf-8"))["options"]["step"]["init"]
        assert "{diagnostics_status}" not in init["description"], path.name
        action = init["sections"]["diagnostics"]["data_description"]["diagnostics_action"]
        assert "{diagnostics_status}" in action, path.name


def test_flow_messages_are_translated() -> None:
    source = (INTEGRATION_DIR / "config_flow.py").read_text(encoding="utf-8")
    step_ids = set(re.findall(r'step_id="(\w+)"', source))
    error_keys = set(re.findall(r'errors\["base"\] = "(\w+)"', source))
    error_keys |= set(re.findall(r'errors=\{"base": "(\w+)"\}', source))
    error_keys |= {
        config_flow._login_error(err)
        for err in (
            DeepalRateLimitError("limit"),
            DeepalAPIError("CAC_1_1_01_024", code="CAC_1_1_01_024"),
            DeepalAPIError("APP_1_1_07_002", code="APP_1_1_07_002"),
            DeepalAuthError("auth"),
            DeepalAPIError("other"),
        )
    }
    abort_keys = set(re.findall(r'reason="(\w+)"', source))

    for path in TRANSLATION_FILES:
        data = json.loads(path.read_text(encoding="utf-8"))
        known_steps = set(data["config"]["step"]) | set(data["options"]["step"])
        assert step_ids <= known_steps, path.name
        assert error_keys <= set(data["config"]["error"]), path.name
        assert abort_keys <= set(data["config"]["abort"]), path.name


def test_intl_code_menu_options_are_implemented() -> None:
    data = json.loads((INTEGRATION_DIR / "strings.json").read_text(encoding="utf-8"))
    menu = data["config"]["step"]["intl_code_menu"]
    options = menu["menu_options"]

    assert set(options) == {
        "intl_email_code",
        "intl_sms_code",
        "intl_code_resend",
        "intl_email_change",
        "intl_sms_change",
    }
    for option in options:
        assert hasattr(
            config_flow.DeepalConfigFlow, f"async_step_{option}"
        ), option
    assert "{destination}" in menu["description"]


def test_sms_step_warns_about_the_delivery_failure() -> None:
    data = json.loads((INTEGRATION_DIR / "strings.json").read_text(encoding="utf-8"))
    description = data["config"]["step"]["intl_phone"]["description"]

    assert "not delivering SMS" in description
    assert "email" in description


def test_repair_issue_translations_are_fixable_or_described() -> None:
    """An issue entry accepts a description or a fix_flow, never both.

    hassfest builds two exclusive groups that share the "fixable" key, so the
    three keys end up in one exclusion group: an issue carrying a description
    and a fix_flow fails the translation check and hassfest rejects the file.
    """
    paths = [INTEGRATION_DIR / "strings.json"] + sorted(
        (INTEGRATION_DIR / "translations").glob("*.json")
    )

    for path in paths:
        issues = json.loads(path.read_text(encoding="utf-8")).get("issues", {})
        for key, node in issues.items():
            assert "title" in node, (path.name, key)
            has_description = "description" in node
            has_fix_flow = "fix_flow" in node
            assert has_description or has_fix_flow, (path.name, key)
            assert not (has_description and has_fix_flow), (path.name, key)


def test_readme_documents_removal_and_automation_examples() -> None:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")

    assert "## Automation examples" in readme
    assert "## Removal" in readme
    for language in ("en", "es", "de", "fr", "it", "pt"):
        assert f"guides/installation-guide.{language}.md" in readme


def test_integration_has_no_removed_api_references() -> None:
    source = "\n".join(
        path.read_text(encoding="utf-8")
        for path in sorted(INTEGRATION_DIR.rglob("*.py"))
    )
    assert "hass.data[DOMAIN]" not in source


class _DiagnosticsCoordinator:
    """Coordinator double for the diagnostics report."""

    def __init__(
        self, vehicles, conditions, capabilities, attempts=None, wakes=None
    ) -> None:
        self.vehicles = vehicles
        self.data = conditions
        self._capabilities = capabilities
        self._attempts = attempts or {}
        self._wakes = wakes or {}

    def vehicle_capabilities(self, car_id: str):
        return self._capabilities.get(car_id)

    def mqtt_attempt(self, car_id: str):
        return self._attempts.get(car_id)

    def wake_result(self, car_id: str):
        return self._wakes.get(car_id)


def _diagnostics_entry(coordinator) -> SimpleNamespace:
    return SimpleNamespace(
        data={
            "access_token": "test-access-token",
            "refresh_token": "test-refresh-token",
            "cac_token": "test-cac-token",
            "user_id": "test-user-1",
            "private_key": "test-private-key",
            "public_key": "PUBKEY-BODY-BASE64-ABC",
            "phone": "600000000",
            "email": "test.user@example.com",
            "device_id": "test-device-id",
            "control_pin": "1234",
            "vehicle_id": "car-1",
        },
        options={"scan_interval": 120, "control_pin": "1234"},
        runtime_data=SimpleNamespace(coordinator=coordinator),
    )


def _mqtt_condition() -> VehicleCondition:
    condition = VehicleCondition(car_id="car-1", vin="VIN-REAL-1")
    condition.battery.soc_percentage = 71
    condition.condition_source = "sda-mqtt"
    condition.mqtt_variants = {
        "sda-mqtt": {"soc": 71},
        "sda-mqtt-sections": {},
    }
    condition.sda_plan = {
        "device_did": "plan-did",
        "service_code": "CarCondition",
        "command_code": "Get_CarCondition",
        "property_codes": ["carCondition"],
        "strategy_codes": [],
        "strategy_ids": [],
    }
    condition.raw_data = {"vehicleStatus": {"soc": 71, "latitude": 40.4}}
    condition.mqtt_raw_data = {
        "soc": 71,
        "chargeCoverStatus": 3,
        "latitude": 40.4,
    }
    return condition


@pytest.mark.asyncio
async def test_diagnostics_report_lists_capabilities_and_unmapped_keys() -> None:
    vehicle = Vehicle(
        car_id="car-1",
        vin="VIN-REAL-1",
        series_name="Deepal S05",
        model_name="S05 Max",
        model_code="CD701GR1501",
        car_platform=2,
        protocol_type="MQTT",
    )
    capabilities = VehicleCapabilities.from_codes(["#driverSeatVent"])
    coordinator = _DiagnosticsCoordinator(
        [vehicle],
        {"car-1": _mqtt_condition()},
        {"car-1": capabilities},
        {
            "car-1": {
                "source": None,
                "variants": {"sda-mqtt": {}, "sda-mqtt-sections": {}},
                "plan": {"device_did": "plan-did"},
            }
        },
        {
            "car-1": {
                "result": "fresh",
                "wake_sent": True,
                "timeout_s": 30.0,
            }
        },
    )

    report = await diagnostics.async_get_config_entry_diagnostics(
        None, _diagnostics_entry(coordinator)
    )

    assert report["vehicles"][0]["car_platform"] == 2
    assert report["capabilities"]["vehicle_1"]["trim_hint"] == "max"
    assert report["mapped_telemetry"]["vehicle_1"]["battery"]["soc_percentage"] == 71
    assert "raw_data" not in report["mapped_telemetry"]["vehicle_1"]
    assert "mqtt_raw_data" not in report["mapped_telemetry"]["vehicle_1"]
    assert report["raw_rest"]["vehicle_1"]["vehicleStatus"]["soc"] == 71
    assert report["raw_mqtt"]["vehicle_1"]["chargeCoverStatus"] == 3
    assert report["condition_sources"]["vehicle_1"] == "sda-mqtt"
    assert report["raw_mqtt_variants"]["vehicle_1"] == {
        "sda-mqtt": {"soc": 71},
        "sda-mqtt-sections": {},
    }
    assert report["sda_plans"]["vehicle_1"]["device_did"] == REDACTED
    assert report["sda_plans"]["vehicle_1"]["property_codes"] == ["carCondition"]
    assert report["mqtt_attempts"]["vehicle_1"]["variants"]["sda-mqtt"] == {}
    assert report["mqtt_attempts"]["vehicle_1"]["plan"] == {"device_did": REDACTED}
    assert report["wake_results"]["vehicle_1"]["result"] == "fresh"
    assert report["wake_results"]["vehicle_1"]["wake_sent"] is True
    assert "mqtt_variants" not in report["mapped_telemetry"]["vehicle_1"]
    assert "sda_plan" not in report["mapped_telemetry"]["vehicle_1"]
    assert report["unmapped_mqtt_keys"]["vehicle_1"] == [
        "chargeCoverStatus",
        "latitude",
    ]


@pytest.mark.asyncio
async def test_diagnostics_report_uses_the_s07_unmapped_key_set() -> None:
    vehicle = Vehicle(
        car_id="car-1",
        vin="VIN-REAL-1",
        series_name="S07",
        model_code="SC6471EAHBEV",
        protocol_type="TLV",
    )
    condition = VehicleCondition(car_id="car-1", vin="VIN-REAL-1")
    condition.mqtt_raw_data = {
        "carStatus": 2,
        "chargeSoc": 90,
        "chargeStatus": 3,
        "environmentalTemp": 155,
        "frontReqWindLevel": 3,
        "totalCurrent": -12.5,
        "totalVoltage": 373.5,
        "vehicleSpeed": 0,
        "alti": 40.5,
        "heading": 90,
        "gpsTime": "2026-12-11 12:00:00",
    }
    coordinator = _DiagnosticsCoordinator(
        [vehicle], {"car-1": condition}, {"car-1": None}
    )

    report = await diagnostics.async_get_config_entry_diagnostics(
        None, _diagnostics_entry(coordinator)
    )

    assert report["unmapped_mqtt_keys"]["vehicle_1"] == [
        "alti",
        "chargeStatus",
        "environmentalTemp",
        "gpsTime",
        "heading",
    ]
    assert report["raw_mqtt"]["vehicle_1"]["alti"] == REDACTED
    assert report["raw_mqtt"]["vehicle_1"]["heading"] == REDACTED
    assert report["raw_mqtt"]["vehicle_1"]["gpsTime"] == REDACTED


@pytest.mark.asyncio
async def test_diagnostics_report_includes_the_last_mqtt_exchange() -> None:
    vehicle = Vehicle(car_id="car-1", vin="VIN-REAL-1", protocol_type="MQTT")
    coordinator = _DiagnosticsCoordinator(
        [vehicle], {"car-1": _mqtt_condition()}, {"car-1": None}
    )
    coordinator.client = SimpleNamespace(
        last_mqtt_exchange=MqttExchangeResult(
            params={"soc": 71},
            source="legacy-mqtt",
            variants={"legacy-mqtt": {"soc": 71, "latitude": 40.4}},
            qos=1,
            keepalive=60.0,
            connect_timeout=30.0,
            server_keep_alive=45,
            maximum_qos=0,
            effective_qos=0,
            effective_keepalive=45.0,
            logout_sent=True,
        )
    )

    report = await diagnostics.async_get_config_entry_diagnostics(
        None, _diagnostics_entry(coordinator)
    )

    last = report["mqtt_last_exchange"]
    assert last["qos"] == 1
    assert last["keepalive"] == 60.0
    assert last["connect_timeout"] == 30.0
    assert last["server_keep_alive"] == 45
    assert last["maximum_qos"] == 0
    assert last["effective_qos"] == 0
    assert last["effective_keepalive"] == 45.0
    assert last["logout_sent"] is True
    assert last["variants"]["legacy-mqtt"]["latitude"] == REDACTED


@pytest.mark.asyncio
async def test_diagnostics_report_redacts_credentials_and_locations() -> None:
    vehicle = Vehicle(
        car_id="car-1",
        vin="VIN-REAL-1",
        license_plate="1234-ABC",
        thumbnail_url="https://example.invalid/car.png",
    )
    condition = _mqtt_condition()
    condition.raw_data["secretKey"] = "secret-mqtt-token"
    condition.mqtt_raw_data["smsCode"] = "sms-123456"
    coordinator = _DiagnosticsCoordinator(
        [vehicle], {"car-1": condition}, {"car-1": None}
    )

    report = await diagnostics.async_get_config_entry_diagnostics(
        None, _diagnostics_entry(coordinator)
    )
    serialized = json.dumps(report)

    assert "VIN-REAL-1" not in serialized
    assert "test-access-token" not in serialized
    assert "test-private-key" not in serialized
    assert "PUBKEY-BODY-BASE64-ABC" not in serialized
    assert "secret-mqtt-token" not in serialized
    assert "sms-123456" not in serialized
    assert "1234" not in json.dumps(report["config_entry_data"])
    assert "600000000" not in serialized
    assert "1234-ABC" not in serialized
    assert report["vehicles"][0]["vin"] == REDACTED
    assert report["vehicles"][0]["license_plate"] == REDACTED
    assert report["config_entry_data"]["access_token"] == REDACTED
    assert report["config_entry_data"]["public_key"] == REDACTED
    assert report["raw_rest"]["vehicle_1"]["secretKey"] == REDACTED
    assert report["raw_mqtt"]["vehicle_1"]["smsCode"] == REDACTED
    assert report["raw_mqtt"]["vehicle_1"]["latitude"] == REDACTED
    assert report["capabilities"]["vehicle_1"] is None


@pytest.mark.asyncio
async def test_diagnostics_report_redacts_case_insensitively_and_masks_topics() -> None:
    vehicle = Vehicle(car_id="car-1", vin="VIN-REAL-1")
    condition = _mqtt_condition()
    condition.raw_data = {
        "vehicleStatus": {
            "soc": 55,
            "Lat": 12.3456,
            "Lng": -98.7654,
            "nested": [{"plateNumber": "0000-ZZZ", "totalOdometer": 4321}],
        }
    }
    condition.mqtt_raw_data = {"soc": 55, "Lat": 12.3456}
    coordinator = _DiagnosticsCoordinator(
        [vehicle],
        {"car-1": condition},
        {},
        {
            "car-1": {
                "source": None,
                "variants": {"sda-mqtt": {"reqTopic": "$vdp/did-abc123/server/event"}},
                "plan": {"device_did": "did-abc123"},
            }
        },
    )

    report = await diagnostics.async_get_config_entry_diagnostics(
        None, _diagnostics_entry(coordinator)
    )
    serialized = json.dumps(report)

    assert report["raw_rest"]["vehicle_1"]["vehicleStatus"]["Lat"] == REDACTED
    assert report["raw_rest"]["vehicle_1"]["vehicleStatus"]["Lng"] == REDACTED
    assert (
        report["raw_rest"]["vehicle_1"]["vehicleStatus"]["nested"][0]["plateNumber"]
        == REDACTED
    )
    assert report["mqtt_attempts"]["vehicle_1"]["plan"]["device_did"] == REDACTED
    assert "0000-ZZZ" not in serialized
    assert "12.3456" not in serialized
    assert "did-abc123" not in serialized
    assert "$vdp/**REDACTED**/server/event" in serialized
    # The report must keep being usable: structure and innocent values survive.
    assert (
        report["raw_rest"]["vehicle_1"]["vehicleStatus"]["nested"][0]["totalOdometer"]
        == 4321
    )
    assert isinstance(report["unmapped_mqtt_keys"]["vehicle_1"], list)


@pytest.mark.asyncio
async def test_diagnostics_report_replaces_vehicle_ids_with_aliases() -> None:
    # The first id is a prefix of the second one, and the third vehicle has a
    # condition but is no longer in the account list.
    ids = ["100000000000001", "1000000000000012", "300000000000003"]
    vins = ["TESTVIN0000000001", "TESTVIN0000000002", "TESTVIN0000000003"]
    vehicles = [
        Vehicle(
            car_id=car_id, vin=vin, series_name="S05", car_name=f"Nickname {index}"
        )
        for index, (car_id, vin) in enumerate(zip(ids[:2], vins[:2], strict=True))
    ]
    conditions = {}
    for soc, car_id, vin in zip((10, 20, 30), ids, vins, strict=True):
        condition = VehicleCondition(car_id=car_id, vin=vin)
        condition.battery.soc_percentage = soc
        condition.raw_data = {"soc": soc, "owner": int(car_id), car_id: {vin: soc}}
        conditions[car_id] = condition
    coordinator = _DiagnosticsCoordinator(
        vehicles,
        conditions,
        {},
        {ids[1]: {"logout_error": f"no reply for {ids[1]}/{vins[1]} ({ids[0]})"}},
        {ids[0]: {"result": "failed", "error": f"car {ids[0]} is offline"}},
    )

    report = await diagnostics.async_get_config_entry_diagnostics(
        None, _diagnostics_entry(coordinator)
    )
    serialized = json.dumps(report)

    for private in (*ids, *vins, "Nickname"):
        assert private not in serialized
    assert [item["alias"] for item in report["vehicles"]] == ["vehicle_1", "vehicle_2"]
    assert [item["series_name"] for item in report["vehicles"]] == ["S05", "S05"]
    assert {
        alias: condition["battery"]["soc_percentage"]
        for alias, condition in report["mapped_telemetry"].items()
    } == {"vehicle_1": 10, "vehicle_2": 20, "vehicle_3": 30}
    assert report["raw_rest"]["vehicle_2"] == {
        "soc": 20,
        "owner": "vehicle_2",
        "vehicle_2": {"vehicle_2": 20},
    }
    assert report["mqtt_attempts"]["vehicle_2"]["logout_error"] == (
        "no reply for vehicle_2/vehicle_2 (vehicle_1)"
    )
    assert report["wake_results"]["vehicle_1"]["error"] == "car vehicle_1 is offline"


@pytest.mark.asyncio
async def test_diagnostics_report_keeps_text_that_matches_a_short_id() -> None:
    vehicle = Vehicle(car_id="7", vin="", series_name="S07")
    condition = VehicleCondition(car_id="7", vin="")
    condition.raw_data = {"soc": 7, "note": "S07 at 17 %"}
    coordinator = _DiagnosticsCoordinator([vehicle], {"7": condition}, {})

    report = await diagnostics.async_get_config_entry_diagnostics(
        None, _diagnostics_entry(coordinator)
    )

    assert report["raw_rest"] == {"vehicle_1": {"soc": 7, "note": "S07 at 17 %"}}
    assert report["vehicles"][0]["series_name"] == "S07"


@pytest.mark.asyncio
async def test_diagnostics_report_survives_an_empty_entry() -> None:
    coordinator = _DiagnosticsCoordinator([], {}, {})

    report = await diagnostics.async_get_config_entry_diagnostics(
        None, _diagnostics_entry(coordinator)
    )

    assert report["vehicles"] == []
    assert report["mapped_telemetry"] == {}
    assert report["raw_mqtt"] == {}
    assert report["condition_sources"] == {}
    assert report["raw_mqtt_variants"] == {}
    assert report["sda_plans"] == {}
    assert report["mqtt_attempts"] == {}
    assert report["unmapped_mqtt_keys"] == {}


def test_login_options_include_australia_and_the_environment() -> None:
    assert config_flow.COUNTRY_OPTIONS["AU"] == "Australia (+61)"
    assert config_flow.COUNTRY_DIAL_CODES["AU"] == "61"

    selector_config = config_flow._environment_selector().config
    values = [option["value"] for option in selector_config["options"]]
    assert values == [
        "auto",
        "release_eu",
        "release_znm",
        "release_ase",
        "release_ase_connect",
    ]


def test_login_options_include_the_latin_american_sales_countries() -> None:
    expected = {
        "BR": ("Brasil (+55)", "55"),
        "CL": ("Chile (+56)", "56"),
        "CO": ("Colombia (+57)", "57"),
        "CR": ("Costa Rica (+506)", "506"),
        "EC": ("Ecuador (+593)", "593"),
        "MX": ("México (+52)", "52"),
        "PE": ("Perú (+51)", "51"),
    }

    assert set(config_flow.COUNTRY_OPTIONS) == set(config_flow.COUNTRY_DIAL_CODES)
    for country, (label, dial_code) in expected.items():
        assert config_flow.COUNTRY_OPTIONS[country] == label
        assert config_flow.COUNTRY_DIAL_CODES[country] == dial_code


def test_regional_environment_follows_the_sales_country() -> None:
    assert environment_for_country("EC") == "release_znm"
    assert environment_for_country("MX") == "release_znm"
    assert environment_for_country("BR") == "release_znm"
    assert environment_for_country("ES") == "release_eu"
    assert environment_for_country("AU") == "release_ase"
    assert environment_for_country("ZZ") == "release_eu"


def test_automatic_environment_respects_an_explicit_override() -> None:
    assert resolve_environment("EC", ENVIRONMENT_AUTO) == "release_znm"
    assert resolve_environment("EC", None) == "release_znm"
    assert resolve_environment("EC", "release_ase") == "release_ase"


def test_login_client_resolves_the_environment_from_the_country() -> None:
    flow = object.__new__(config_flow.DeepalConfigFlow)
    flow._reauth_identity = {}

    client = flow._intl_login_client("EC")

    assert client.country == "EC"
    assert client.environment == "release_znm"
    assert client.base_url == "https://m.mx.changanauto.link"


@pytest.mark.asyncio
async def test_email_login_resolves_an_automatic_environment_before_the_request() -> None:
    flow = object.__new__(config_flow.DeepalConfigFlow)
    flow._reauth_identity = {}
    captured: dict[str, Any] = {}

    class _FlowClient:
        async def request_email_code(self, email: str) -> None:
            captured["email"] = email

        async def close(self) -> None:
            pass

    def _login_client(country: str, environment: str | None = None):
        captured["country"] = country
        captured["environment"] = environment
        return _FlowClient()

    flow._intl_login_client = _login_client

    async def _code_menu():
        return "code-menu"

    flow.async_step_intl_code_menu = _code_menu

    result = await flow.async_step_intl_email(
        {
            config_flow.CONF_COUNTRY: "EC",
            config_flow.CONF_ENVIRONMENT: ENVIRONMENT_AUTO,
            config_flow.CONF_EMAIL: "user@example.com",
        }
    )

    assert result == "code-menu"
    assert captured["country"] == "EC"
    assert captured["environment"] == "release_znm"
    assert captured["email"] == "user@example.com"
    assert flow._pending_login[config_flow.CONF_ENVIRONMENT] == ENVIRONMENT_AUTO


@pytest.mark.asyncio
async def test_sms_login_resolves_an_automatic_environment_and_dial_code() -> None:
    flow = object.__new__(config_flow.DeepalConfigFlow)
    flow._reauth_identity = {}
    captured: dict[str, Any] = {}

    class _FlowClient:
        async def request_sms_code(self, mobile: str, country_code: str) -> None:
            captured["mobile"] = mobile
            captured["country_code"] = country_code

        async def close(self) -> None:
            pass

    def _login_client(country: str, environment: str | None = None):
        captured["country"] = country
        captured["environment"] = environment
        return _FlowClient()

    flow._intl_login_client = _login_client

    async def _code_menu():
        return "code-menu"

    flow.async_step_intl_code_menu = _code_menu

    result = await flow.async_step_intl_phone(
        {
            config_flow.CONF_COUNTRY: "EC",
            config_flow.CONF_ENVIRONMENT: ENVIRONMENT_AUTO,
            config_flow.CONF_PHONE: "0999999999",
        }
    )

    assert result == "code-menu"
    assert captured["country"] == "EC"
    assert captured["environment"] == "release_znm"
    assert captured["country_code"] == "593"
    assert captured["mobile"] == "0999999999"
    assert flow._pending_login[config_flow.CONF_ENVIRONMENT] == ENVIRONMENT_AUTO


def test_login_client_uses_the_selected_environment() -> None:
    flow = object.__new__(config_flow.DeepalConfigFlow)
    flow._reauth_identity = {}

    client = flow._intl_login_client("AU", "release_ase")

    assert client.environment == "release_ase"
    assert client.base_url == "https://m.iov.changanauto.sg"
    assert client.app_id == "ca"


def test_login_client_discards_an_unusable_stored_key() -> None:
    from custom_components.deepal.const import CONF_PRIVATE_KEY, CONF_PUBLIC_KEY

    flow = object.__new__(config_flow.DeepalConfigFlow)
    flow._reauth_identity = {
        CONF_PRIVATE_KEY: "not-a-pem",
        CONF_PUBLIC_KEY: "test-public-key",
    }

    client = flow._intl_login_client("ES")

    assert client.private_key_pem is None
    assert client.public_key is None


@pytest.mark.asyncio
async def test_diagnostics_report_keeps_the_raw_sda_payload() -> None:
    vehicle = Vehicle(car_id="car-1", vin="VIN", protocol_type="SDA-MQTT")
    condition = _mqtt_condition()
    condition.condition_source = "sda-rest"
    condition.mqtt_raw_data = {"DrvrDoorLockLogicSts": 2, "VIUSocDisp": 80}
    coordinator = _DiagnosticsCoordinator([vehicle], {"car-1": condition}, {})

    report = await diagnostics.async_get_config_entry_diagnostics(
        None, _diagnostics_entry(coordinator)
    )

    assert report["raw_sda"]["vehicle_1"]["DrvrDoorLockLogicSts"] == 2
    assert report["raw_sda"]["vehicle_1"]["VIUSocDisp"] == 80


def test_options_flow_lists_the_supported_environments() -> None:
    from custom_components.deepal.deepal.endpoints import INTL_ENVIRONMENTS

    labels = [environment.label for environment in INTL_ENVIRONMENTS.values()]
    assert labels == ["Europe", "Latin America", "ASEAN", "ASEAN CONNECT"]


def _options_flow(*, international: bool) -> config_flow.DeepalOptionsFlow:
    """Return an options flow bound to a fake entry of one platform."""
    from custom_components.deepal.const import (
        CONF_PLATFORM,
        PLATFORM_INTL,
        PLATFORM_SDA,
    )

    flow = object.__new__(config_flow.DeepalOptionsFlow)
    flow.handler = "entry-1"
    flow.hass = SimpleNamespace(
        config_entries=SimpleNamespace(
            async_get_known_entry=lambda entry_id: SimpleNamespace(
                data={
                    CONF_PLATFORM: (
                        PLATFORM_INTL if international else PLATFORM_SDA
                    )
                },
                options={},
            )
        )
    )
    return flow


def test_options_schema_exposes_the_wake_toggle() -> None:
    from custom_components.deepal.const import (
        CONF_ENVIRONMENT,
        CONF_WAKE,
        DEFAULT_WAKE,
    )

    flow = _options_flow(international=False)
    schema = flow._options_schema({CONF_ENVIRONMENT: "release_eu"})

    wake_keys = [key for key in schema.schema if key.schema == CONF_WAKE]
    assert len(wake_keys) == 1
    assert wake_keys[0].default() == DEFAULT_WAKE
    assert schema({CONF_WAKE: False})[CONF_WAKE] is False


def test_options_schema_exposes_the_live_session_toggle() -> None:
    from custom_components.deepal.const import (
        CONF_ENVIRONMENT,
        CONF_MQTT_LIVE_SESSION,
        DEFAULT_MQTT_LIVE_SESSION,
    )

    flow = _options_flow(international=True)
    schema = flow._options_schema({CONF_ENVIRONMENT: "release_eu"})

    live_keys = [
        key for key in schema.schema if key.schema == CONF_MQTT_LIVE_SESSION
    ]
    assert len(live_keys) == 1
    assert live_keys[0].default() is True
    assert DEFAULT_MQTT_LIVE_SESSION is True
    assert schema({CONF_MQTT_LIVE_SESSION: False})[CONF_MQTT_LIVE_SESSION] is False


def test_options_schema_exposes_the_location_toggle() -> None:
    from custom_components.deepal.const import (
        CONF_ENABLE_LOCATION,
        CONF_ENVIRONMENT,
        DEFAULT_ENABLE_LOCATION,
    )

    flow = _options_flow(international=True)
    schema = flow._options_schema({CONF_ENVIRONMENT: "release_eu"})

    location_keys = [
        key for key in schema.schema if key.schema == CONF_ENABLE_LOCATION
    ]
    assert len(location_keys) == 1
    assert location_keys[0].default() == DEFAULT_ENABLE_LOCATION
    assert DEFAULT_ENABLE_LOCATION is False
    assert schema({CONF_ENABLE_LOCATION: True})[CONF_ENABLE_LOCATION] is True


def test_options_schema_hides_the_location_toggle_for_sda() -> None:
    from custom_components.deepal.const import (
        CONF_ENABLE_LOCATION,
        CONF_ENVIRONMENT,
    )

    flow = _options_flow(international=False)
    schema = flow._options_schema({CONF_ENVIRONMENT: "release_eu"})

    assert not [
        key for key in schema.schema if key.schema == CONF_ENABLE_LOCATION
    ]


def test_options_schema_offers_the_region_to_international_entries_only() -> None:
    from custom_components.deepal.const import CONF_ENVIRONMENT

    def fields(international: bool) -> list[str]:
        schema = _options_flow(international=international)._options_schema({})
        return [key.schema for key in schema.schema]

    assert CONF_ENVIRONMENT in fields(True)
    assert CONF_ENVIRONMENT not in fields(False)


def test_options_schema_orders_the_international_toggles() -> None:
    from custom_components.deepal.const import (
        CONF_ENABLE_LOCATION,
        CONF_MQTT_LIVE_SESSION,
        CONF_WAKE,
    )

    schema = _options_flow(international=True)._options_schema({})
    toggles = (CONF_MQTT_LIVE_SESSION, CONF_ENABLE_LOCATION, CONF_WAKE)

    assert [key.schema for key in schema.schema if key.schema in toggles] == list(
        toggles
    )


@pytest.mark.parametrize("international", [True, False])
def test_options_schema_ends_with_the_diagnostics_section(
    international: bool,
) -> None:
    schema = _options_flow(international=international)._options_schema({})

    assert [key.schema for key in schema.schema][-1] == config_flow.DIAGNOSTICS_SECTION


def test_options_schema_hides_the_removed_api_logging_toggle() -> None:
    from custom_components.deepal.const import CONF_ENVIRONMENT

    for international in (True, False):
        flow = _options_flow(international=international)
        schema = flow._options_schema({CONF_ENVIRONMENT: "release_eu"})

        assert "enable_api_logging" not in {key.schema for key in schema.schema}


def test_options_save_drops_the_stale_api_logging_option() -> None:
    from custom_components.deepal.const import CONF_ENVIRONMENT

    flow = _options_flow(international=True)
    schema = flow._options_schema(
        {"enable_api_logging": True, CONF_ENVIRONMENT: "release_eu"}
    )

    options, _action, _confirm_delete = (
        config_flow.DeepalOptionsFlow._split_diagnostics(schema({}))
    )

    assert "enable_api_logging" not in options


@pytest.mark.asyncio
async def test_options_flow_without_runtime_data_skips_the_pin_check() -> None:
    flow = object.__new__(config_flow.DeepalOptionsFlow)
    flow.handler = "entry-1"
    flow.hass = SimpleNamespace(
        config_entries=SimpleNamespace(
            async_get_known_entry=lambda entry_id: SimpleNamespace(
                options={CONF_CONTROL_PIN: "old-pin"},
                data={},
            )
        )
    )

    errors = await flow._async_validate_control_pin({CONF_CONTROL_PIN: "new-pin"})

    assert errors == {}


@pytest.mark.asyncio
async def test_reauth_accepts_the_configured_vehicle_anywhere_in_the_list() -> None:
    from homeassistant.config_entries import SOURCE_REAUTH

    flow = object.__new__(config_flow.DeepalConfigFlow)
    flow.context = {"source": SOURCE_REAUTH}
    entry = SimpleNamespace(data={CONF_VEHICLE_ID: "car-2"})
    flow._get_reauth_entry = lambda: entry
    captured: dict[str, Any] = {}

    def _update_reload_and_abort(entry_arg, *, data_updates, reason):
        captured["entry"] = entry_arg
        captured["vehicle_id"] = data_updates[CONF_VEHICLE_ID]
        captured["reason"] = reason
        return FlowResultType.ABORT

    flow.async_update_reload_and_abort = _update_reload_and_abort

    class _FlowClient:
        private_key_pem = "test-private-key"
        public_key = "test-public-key"
        device_id = "test-device-id"
        user_id = "test-user-1"

        async def get_vehicles(self):
            return [
                Vehicle(car_id="car-1", vin="VIN-PLACEHOLDER-1"),
                Vehicle(car_id="car-2", vin="VIN-PLACEHOLDER-2"),
            ]

        async def close(self):
            pass

    token = SimpleNamespace(
        access_token="test-access-token",
        refresh_token="test-refresh-token",
        cac_token="test-cac-token",
        user_id="test-user-1",
        ca_user_id=None,
        cac_user_id=None,
    )

    result = await flow._async_finish_intl_login(
        _FlowClient(), token, {}
    )

    assert result == FlowResultType.ABORT
    assert captured["entry"] is entry
    assert captured["vehicle_id"] == "car-2"
    assert captured["reason"] == "reauth_successful"


@pytest.mark.asyncio
async def test_reauth_clears_a_stale_environment_option() -> None:
    from homeassistant.config_entries import SOURCE_REAUTH

    flow = object.__new__(config_flow.DeepalConfigFlow)
    flow.context = {"source": SOURCE_REAUTH}
    entry = SimpleNamespace(
        data={CONF_VEHICLE_ID: "car-1"},
        options={CONF_ENVIRONMENT: "release_eu", CONF_WAKE: False},
    )
    flow._get_reauth_entry = lambda: entry
    captured: dict[str, Any] = {}

    def _update_reload_and_abort(entry_arg, *, data_updates, reason, **kwargs):
        captured["options"] = kwargs.get("options")
        captured["environment"] = data_updates[CONF_ENVIRONMENT]
        captured["reason"] = reason
        return FlowResultType.ABORT

    flow.async_update_reload_and_abort = _update_reload_and_abort

    class _FlowClient:
        private_key_pem = "test-private-key"
        public_key = "test-public-key"
        device_id = "test-device-id"
        user_id = "test-user-1"

        async def get_vehicles(self):
            return [Vehicle(car_id="car-1", vin="VIN-PLACEHOLDER-1")]

        async def close(self):
            pass

    token = SimpleNamespace(
        access_token="test-access-token",
        refresh_token="test-refresh-token",
        cac_token="test-cac-token",
        user_id="test-user-1",
        ca_user_id=None,
        cac_user_id=None,
    )

    result = await flow._async_finish_intl_login(
        _FlowClient(),
        token,
        {
            config_flow.CONF_COUNTRY: "EC",
            config_flow.CONF_ENVIRONMENT: ENVIRONMENT_AUTO,
        },
    )

    assert result == FlowResultType.ABORT
    assert captured["environment"] == "release_znm"
    assert captured["options"] == {CONF_WAKE: False}
    assert captured["reason"] == "reauth_successful"


@pytest.mark.asyncio
async def test_reauth_rejects_a_different_stored_user_id() -> None:
    from homeassistant.config_entries import SOURCE_REAUTH

    from custom_components.deepal.const import CONF_USER_ID

    flow = object.__new__(config_flow.DeepalConfigFlow)
    flow.context = {"source": SOURCE_REAUTH}
    entry = SimpleNamespace(
        data={CONF_USER_ID: "user-a", CONF_VEHICLE_ID: "car-1"}
    )
    flow._get_reauth_entry = lambda: entry

    class _FlowClient:
        private_key_pem = "test-private-key"
        public_key = "test-public-key"
        device_id = "test-device-id"
        user_id = "user-b"

        async def get_vehicles(self):
            return [Vehicle(car_id="car-1", vin="VIN-PLACEHOLDER-1")]

        async def close(self):
            pass

    token = SimpleNamespace(
        access_token="test-access-token",
        refresh_token="test-refresh-token",
        cac_token="test-cac-token",
        user_id="user-b",
        ca_user_id=None,
        cac_user_id=None,
    )

    result = await flow._async_finish_intl_login(
        _FlowClient(), token, {}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_account"


@pytest.mark.asyncio
async def test_reauth_accepts_a_replaced_vehicle_for_the_same_user() -> None:
    from homeassistant.config_entries import SOURCE_REAUTH

    from custom_components.deepal.const import CONF_USER_ID

    flow = object.__new__(config_flow.DeepalConfigFlow)
    flow.context = {"source": SOURCE_REAUTH}
    entry = SimpleNamespace(
        data={CONF_USER_ID: "user-a", CONF_VEHICLE_ID: "car-old"}
    )
    flow._get_reauth_entry = lambda: entry
    captured: dict[str, Any] = {}

    def _update_reload_and_abort(entry_arg, *, data_updates, reason):
        captured["entry"] = entry_arg
        captured["vehicle_id"] = data_updates[CONF_VEHICLE_ID]
        captured["reason"] = reason
        return FlowResultType.ABORT

    flow.async_update_reload_and_abort = _update_reload_and_abort

    class _FlowClient:
        private_key_pem = "test-private-key"
        public_key = "test-public-key"
        device_id = "test-device-id"
        user_id = "user-a"

        async def get_vehicles(self):
            return [
                Vehicle(car_id="car-1", vin="VIN-PLACEHOLDER-1"),
                Vehicle(car_id="car-2", vin="VIN-PLACEHOLDER-2"),
            ]

        async def close(self):
            pass

    token = SimpleNamespace(
        access_token="test-access-token",
        refresh_token="test-refresh-token",
        cac_token="test-cac-token",
        user_id="user-a",
        ca_user_id=None,
        cac_user_id=None,
    )

    result = await flow._async_finish_intl_login(
        _FlowClient(), token, {}
    )

    assert result == FlowResultType.ABORT
    assert captured["entry"] is entry
    assert captured["vehicle_id"] == "car-1"
    assert captured["reason"] == "reauth_successful"


@pytest.mark.asyncio
async def test_reauth_aborts_when_the_vehicle_list_fails_after_login() -> None:
    from homeassistant.config_entries import SOURCE_REAUTH

    flow = object.__new__(config_flow.DeepalConfigFlow)
    flow.context = {"source": SOURCE_REAUTH}

    class _FlowClient:
        private_key_pem = "test-private-key"
        public_key = "test-public-key"
        device_id = "test-device-id"
        user_id = "user-a"

        async def get_vehicles(self):
            raise DeepalAPIError("gateway down")

        async def close(self):
            pass

    token = SimpleNamespace(
        access_token="test-access-token",
        refresh_token="test-refresh-token",
        cac_token="test-cac-token",
        user_id="user-a",
        ca_user_id=None,
        cac_user_id=None,
    )

    result = await flow._async_finish_intl_login(
        _FlowClient(), token, {}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "cannot_connect"


@pytest.mark.asyncio
async def test_sda_reauth_rejects_a_mismatched_vehicle(monkeypatch) -> None:
    from homeassistant.config_entries import SOURCE_REAUTH

    flow = object.__new__(config_flow.DeepalConfigFlow)
    flow.context = {"source": SOURCE_REAUTH}
    entry = SimpleNamespace(data={CONF_VEHICLE_ID: "car-9"})
    flow._get_reauth_entry = lambda: entry

    class _SdaClient:
        def __init__(self, access_token: str) -> None:
            self.access_token = access_token

        async def get_vehicles(self):
            return [Vehicle(car_id="car-1", vin="VIN-PLACEHOLDER-1")]

        async def close(self):
            pass

    monkeypatch.setattr(config_flow, "DeepalClient", _SdaClient)

    result = await flow.async_step_sda_reauth({CONF_ACCESS_TOKEN: "new-token"})

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_account"


@pytest.mark.asyncio
async def test_sda_reauth_keeps_a_matching_vehicle(monkeypatch) -> None:
    from homeassistant.config_entries import SOURCE_REAUTH

    flow = object.__new__(config_flow.DeepalConfigFlow)
    flow.context = {"source": SOURCE_REAUTH}
    entry = SimpleNamespace(data={CONF_VEHICLE_ID: "car-1"})
    flow._get_reauth_entry = lambda: entry
    captured: dict[str, Any] = {}

    def _update_reload_and_abort(entry_arg, *, data_updates, reason):
        captured["entry"] = entry_arg
        captured["token"] = data_updates[CONF_ACCESS_TOKEN]
        captured["reason"] = reason
        return FlowResultType.ABORT

    flow.async_update_reload_and_abort = _update_reload_and_abort

    class _SdaClient:
        def __init__(self, access_token: str) -> None:
            self.access_token = access_token

        async def get_vehicles(self):
            return [Vehicle(car_id="car-1", vin="VIN-PLACEHOLDER-1")]

        async def close(self):
            pass

    monkeypatch.setattr(config_flow, "DeepalClient", _SdaClient)

    result = await flow.async_step_sda_reauth({CONF_ACCESS_TOKEN: "new-token"})

    assert result == FlowResultType.ABORT
    assert captured["entry"] is entry
    assert captured["token"] == "new-token"
    assert captured["reason"] == "reauth_successful"


def test_config_flow_defaults_to_the_international_platform() -> None:
    assert config_flow.DEFAULT_PLATFORM == config_flow.PLATFORM_INTL
    assert next(iter(config_flow.PLATFORM_OPTIONS)) == config_flow.PLATFORM_INTL
    assert set(config_flow.PLATFORM_OPTIONS) == {
        config_flow.PLATFORM_INTL,
        config_flow.PLATFORM_SDA,
    }


def test_integration_platforms_include_image() -> None:
    from homeassistant.const import Platform

    from custom_components.deepal import _platforms

    intl_entry = SimpleNamespace(
        data={"platform": "intl", "private_key": "test-private-key"}
    )
    sda_entry = SimpleNamespace(data={})
    assert Platform.IMAGE in _platforms(intl_entry)
    assert Platform.IMAGE in _platforms(sda_entry)





class _PinClient(DeepalIntlClient):
    """Control-code exchange double for the options PIN check."""

    def __init__(self, error: Exception | None = None) -> None:
        self.private_key_pem = "test-private-key"
        self.error = error
        self.calls: list[str] = []

    async def check_control_code(self, control_pin: str) -> str:
        self.calls.append(control_pin)
        if self.error is not None:
            raise self.error
        return "rc-token"


@pytest.mark.asyncio
async def test_control_pin_validation_error_mapping() -> None:
    client = _PinClient()
    stored = "1234"
    assert await config_flow._control_pin_validation_error(
        stored, {CONF_CONTROL_PIN: "1234"}, client
    ) == {}
    assert await config_flow._control_pin_validation_error(
        stored, {CONF_CONTROL_PIN: ""}, client
    ) == {}
    assert client.calls == []

    assert await config_flow._control_pin_validation_error(
        stored, {CONF_CONTROL_PIN: "9999"}, client
    ) == {}
    assert client.calls == ["9999"]

    client.error = DeepalAPIError("COMMON_1_1_01_005")
    assert await config_flow._control_pin_validation_error(
        stored, {CONF_CONTROL_PIN: "0000"}, client
    ) == {"base": "invalid_pin"}

    client.error = DeepalRateLimitError("no attempts left")
    assert await config_flow._control_pin_validation_error(
        stored, {CONF_CONTROL_PIN: "0000"}, client
    ) == {"base": "pin_rate_limited"}
def test_charge_schedule_times_are_shown_as_clock_time() -> None:
    assert sensor.format_clock_time("0100") == "01:00"
    assert sensor.format_clock_time("0000") == "00:00"
    assert sensor.format_clock_time("2359") == "23:59"
    assert sensor.format_clock_time("01:00") == "01:00"
    assert sensor.format_clock_time(None) is None
    assert sensor.format_clock_time("") is None
    assert sensor.format_clock_time("2460") is None
    assert sensor.format_clock_time("abcd") is None


def test_remaining_charge_time_formatted_sensor() -> None:
    assert sensor.format_hours_minutes(None) is None
    assert sensor.format_hours_minutes(45) == "0:45"
    assert sensor.format_hours_minutes(95) == "1:35"
    assert sensor.format_hours_minutes(-5) == "0:00"

    coordinator = FakeCoordinator()
    condition = VehicleCondition(car_id="car-1", vin="test-vin")
    condition.battery.remaining_charge_time_min = 95
    coordinator.data["car-1"] = condition
    vehicle = _fake_vehicle()
    descriptions = {d.key: d for d in sensor.SENSORS}
    formatted = sensor.DeepalSensor(
        coordinator, vehicle, descriptions["remaining_charge_time_formatted"]
    )
    duration = sensor.DeepalSensor(
        coordinator, vehicle, descriptions["remaining_charge_time"]
    )

    assert formatted.native_value == "1:35"
    assert duration.native_value == 95
    assert duration._attr_device_class is sensor.SensorDeviceClass.DURATION


def test_charge_status_sensor_maps_the_s05_states() -> None:
    coordinator = FakeCoordinator()
    condition = VehicleCondition(car_id="car-1", vin="test-vin")
    coordinator.data["car-1"] = condition
    entity = sensor.DeepalChargeStatusSensor(coordinator, _fake_vehicle())

    assert entity._attr_unique_id == "deepal_car-1_charge_status"
    assert entity._attr_device_class is sensor.SensorDeviceClass.ENUM
    assert entity._attr_options == list(sensor.CHARGE_STATUS_OPTIONS)

    expected = {
        "0": "not_charging",
        "1": "connected_ac",
        "2": "connected_dc",
        "3": "charging_ac",
        "4": "charging_dc",
        "5": "charge_stopped",
        "8": "waiting_schedule",
    }
    for raw, option in expected.items():
        condition.battery.charging_status = raw
        assert entity.native_value == option
        assert entity.extra_state_attributes == {"raw_charge_status": raw}

    condition.battery.charging_status = "9"
    assert entity.native_value is None
    assert entity.extra_state_attributes == {"raw_charge_status": "9"}

    condition.battery.charging_status = None
    assert entity.native_value is None
    assert entity.extra_state_attributes is None


def test_power_status_sensor_maps_the_verified_values() -> None:
    coordinator = FakeCoordinator()
    condition = VehicleCondition(car_id="car-1", vin="test-vin")
    coordinator.data["car-1"] = condition
    entity = sensor.DeepalPowerStatusSensor(coordinator, _fake_vehicle())

    assert entity._attr_unique_id == "deepal_car-1_power_status"
    assert entity._attr_options == list(sensor.POWER_STATUS_OPTIONS)

    condition.power_status = 0
    assert entity.native_value == "off"
    condition.power_status = 2
    assert entity.native_value == "on"
    assert entity.extra_state_attributes == {"raw_power_status": 2}
    condition.power_status = 1
    assert entity.native_value is None
    assert entity.extra_state_attributes == {"raw_power_status": 1}
    condition.power_status = None
    assert entity.native_value is None
    assert entity.extra_state_attributes is None


def test_charge_mode_sensor_derives_the_type() -> None:
    coordinator = FakeCoordinator()
    condition = VehicleCondition(car_id="car-1", vin="test-vin")
    coordinator.data["car-1"] = condition
    entity = sensor.DeepalChargeModeSensor(coordinator, _fake_vehicle())

    assert entity._attr_unique_id == "deepal_car-1_charge_mode"
    for raw, option in (("1", "ac"), ("3", "ac"), ("8", "ac"), ("2", "dc"), ("4", "dc")):
        condition.battery.charging_status = raw
        assert entity.native_value == option
    for raw in ("0", "5", "9", None):
        condition.battery.charging_status = raw
        assert entity.native_value is None

    condition.battery.charging_status = "5"
    condition.battery.ac_gun_connected = True
    assert entity.native_value == "ac"
    condition.battery.ac_gun_connected = False
    condition.battery.dc_gun_connected = True
    assert entity.native_value == "dc"
    condition.battery.dc_gun_connected = False
    assert entity.native_value is None
    condition.battery.dc_gun_connected = None
    assert entity.native_value is None


def test_charge_enum_states_are_translated_in_every_language() -> None:
    for path in TRANSLATION_FILES:
        data = json.loads(path.read_text(encoding="utf-8"))
        states = data["entity"]["sensor"]["charge_status"]["state"]
        assert set(states) == set(sensor.CHARGE_STATUS_OPTIONS), path.name
        power_states = data["entity"]["sensor"]["power_status"]["state"]
        assert set(power_states) == set(sensor.POWER_STATUS_OPTIONS), path.name
        mode_states = data["entity"]["sensor"]["charge_mode"]["state"]
        assert set(mode_states) == {"ac", "dc"}, path.name


def test_options_schema_exposes_the_diagnostics_section() -> None:
    from custom_components.deepal.const import (
        CONF_DIAGNOSTICS_ACTION,
        CONF_DIAGNOSTICS_CONFIRM_DELETE,
        CONF_ENABLE_DIAGNOSTICS_CAPTURE,
        DIAGNOSTICS_ACTION_NONE,
    )

    flow = _options_flow(international=False)
    schema = flow._options_schema({config_flow.CONF_ENVIRONMENT: "release_eu"})
    diagnostics_key = next(
        key for key in schema.schema if str(key) == config_flow.DIAGNOSTICS_SECTION
    )
    diagnostics_schema = schema.schema[diagnostics_key].schema

    assert diagnostics_schema({}) == {
        CONF_ENABLE_DIAGNOSTICS_CAPTURE: False,
        CONF_DIAGNOSTICS_ACTION: DIAGNOSTICS_ACTION_NONE,
        CONF_DIAGNOSTICS_CONFIRM_DELETE: False,
    }
    assert diagnostics_schema(
        {
            CONF_ENABLE_DIAGNOSTICS_CAPTURE: True,
            CONF_DIAGNOSTICS_ACTION: "new",
            CONF_DIAGNOSTICS_CONFIRM_DELETE: True,
        }
    ) == {
        CONF_ENABLE_DIAGNOSTICS_CAPTURE: True,
        CONF_DIAGNOSTICS_ACTION: "new",
        CONF_DIAGNOSTICS_CONFIRM_DELETE: True,
    }


def test_options_flow_splits_the_diagnostics_section() -> None:
    from custom_components.deepal.const import (
        CONF_DIAGNOSTICS_ACTION,
        CONF_DIAGNOSTICS_CONFIRM_DELETE,
        CONF_ENABLE_DIAGNOSTICS_CAPTURE,
        DIAGNOSTICS_ACTION_DELETE,
    )

    data, action, confirm = config_flow.DeepalOptionsFlow._split_diagnostics(
        {
            config_flow.DIAGNOSTICS_SECTION: {
                CONF_ENABLE_DIAGNOSTICS_CAPTURE: True,
                CONF_DIAGNOSTICS_ACTION: DIAGNOSTICS_ACTION_DELETE,
                CONF_DIAGNOSTICS_CONFIRM_DELETE: True,
            },
            "scan_interval": 60,
        }
    )

    assert data == {
        CONF_ENABLE_DIAGNOSTICS_CAPTURE: True,
        "scan_interval": 60,
    }
    assert action == DIAGNOSTICS_ACTION_DELETE
    assert confirm is True


def test_options_flow_rejects_an_unknown_diagnostics_action() -> None:
    data, action, confirm = config_flow.DeepalOptionsFlow._split_diagnostics(
        {
            config_flow.DIAGNOSTICS_SECTION: {
                "diagnostics_action": "not-an-action",
            }
        }
    )

    assert action == "none"
    assert confirm is False
    assert data == {}


def test_is_phev_matches_the_hev_model_without_bev() -> None:
    assert is_phev(_model_vehicle("car-1", model_code="SC6460AAAA7HEV")) is True
    assert is_phev(_model_vehicle("car-2", series_name="Deepal S05 PHEV")) is True
    assert is_phev(_model_vehicle("car-3", model_code="SC6464AAKBEV")) is False
    assert (
        is_phev(_model_vehicle("car-4", series_name="S05", series_code="C857-EU"))
        is False
    )
    assert is_phev(_model_vehicle("car-5")) is False


def test_is_s05_phev_requires_the_s05_series() -> None:
    model = {
        "series_name": "S05",
        "series_code": "C857P1",
        "model_code": "SC6460AAAA7HEV",
    }
    assert is_s05_phev(_model_vehicle("car-1", **model)) is True
    assert is_s05_phev(_model_vehicle("car-2", series_name="S07", model_code="SC6480HEV")) is False
    assert is_s05_phev(_model_vehicle("car-3", **{**model, "model_code": "SC6464AAKBEV"})) is False


def test_build_binary_sensors_skips_the_phev_coolant_entity() -> None:
    coordinator = FakeCoordinator()
    coordinator.client = object.__new__(DeepalIntlClient)
    phev = _model_vehicle(
        "car-1", series_name="S05", series_code="C857P1", model_code="SC6460AAAA7HEV"
    )
    bev = _model_vehicle(
        "car-2", series_name="S05", series_code="C857P1", model_code="SC6464AAKBEV"
    )

    phev_keys = {
        entity.translation_key
        for entity in binary_sensor.build_binary_sensors(coordinator, phev)
    }
    bev_keys = {
        entity.translation_key
        for entity in binary_sensor.build_binary_sensors(coordinator, bev)
    }

    assert "warning_coolant_temperature" not in phev_keys
    assert "warning_coolant_temperature" in bev_keys
    assert "warning_airbag" in phev_keys
    assert "warning_airbag" in bev_keys


def test_phev_coolant_entity_is_removed_from_the_registry() -> None:
    removed: list[str] = []

    class _Registry:
        def async_get_entity_id(self, platform, domain, unique_id):
            assert (platform, domain) == ("binary_sensor", "deepal")
            return f"binary_sensor.{unique_id}"

        def async_remove(self, entity_id):
            removed.append(entity_id)

    phev = _model_vehicle(
        "car-1", series_name="S05", series_code="C857P1", model_code="SC6460AAAA7HEV"
    )
    binary_sensor._remove_binary_entities(
        _Registry(), phev, binary_sensor.PHEV_UNSUPPORTED_BINARY_SENSOR_KEYS
    )

    assert removed == ["binary_sensor.deepal_car-1_warning_coolant_temperature"]


@pytest.mark.asyncio
async def test_s05_bev_outside_temperature_is_removed(
    monkeypatch,
) -> None:
    coordinator = FakeCoordinator()
    client = object.__new__(DeepalIntlClient)
    client.private_key_pem = "test-private-key"
    coordinator.client = client
    bev = _model_vehicle("car-1", series_name="S05", model_code="SC6464AAKBEV")
    coordinator.vehicles = [bev]
    entry = SimpleNamespace(runtime_data=SimpleNamespace(coordinator=coordinator))

    entries = {
        ("sensor", "deepal_car-1_outside_temperature"): (
            "sensor.deepal_car-1_outside_temperature"
        ),
        ("sensor", "deepal_car-1_charge_schedule_start"): (
            "sensor.deepal_car-1_charge_schedule_start"
        ),
        ("sensor", "deepal_car-1_charge_schedule_end"): (
            "sensor.deepal_car-1_charge_schedule_end"
        ),
        ("binary_sensor", "deepal_car-1_charge_schedule_enabled"): (
            "binary_sensor.deepal_car-1_charge_schedule_enabled"
        ),
        ("switch", "deepal_car-1_charge_schedule"): (
            "switch.deepal_car-1_charge_schedule"
        ),
        ("time", "deepal_car-1_charge_schedule_start"): (
            "time.deepal_car-1_charge_schedule_start"
        ),
        ("time", "deepal_car-1_charge_schedule_end"): (
            "time.deepal_car-1_charge_schedule_end"
        ),
    }
    removed: list[str] = []

    class _Registry:
        def async_get_entity_id(self, platform, domain, unique_id):
            assert domain == "deepal"
            return entries.get((platform, unique_id))

        def async_remove(self, entity_id):
            removed.append(entity_id)

    registry = _Registry()
    monkeypatch.setattr(sensor.er, "async_get", lambda hass: registry)
    added: list = []

    await sensor.async_setup_entry(None, entry, added.extend)
    await binary_sensor.async_setup_entry(None, entry, added.extend)
    await switch.async_setup_entry(None, entry, added.extend)
    await time_platform.async_setup_entry(None, entry, added.extend)

    expected_removed = {
        entries[("sensor", "deepal_car-1_outside_temperature")],
    }
    assert sorted(removed) == sorted(expected_removed)
    assert entries[("sensor", "deepal_car-1_charge_schedule_start")] not in removed
    assert entries[("sensor", "deepal_car-1_charge_schedule_end")] not in removed
    assert (
        entries[("binary_sensor", "deepal_car-1_charge_schedule_enabled")]
        not in removed
    )
    assert entries[("switch", "deepal_car-1_charge_schedule")] not in removed
    assert entries[("time", "deepal_car-1_charge_schedule_start")] not in removed
    assert entries[("time", "deepal_car-1_charge_schedule_end")] not in removed


def test_phev_charge_limit_registry_entries_are_removed() -> None:
    removed: list[str] = []

    class _Registry:
        def async_get_entity_id(self, platform, domain, unique_id):
            return f"{platform}.{unique_id}"

        def async_remove(self, entity_id):
            removed.append(entity_id)

    phev = _model_vehicle(
        "car-1", series_name="S05", series_code="C857P1", model_code="SC6460AAAA7HEV"
    )
    bev = _model_vehicle(
        "car-2", series_name="S05", series_code="C857P1", model_code="SC6464AAKBEV"
    )

    number._remove_phev_charge_limit_entity(_Registry(), phev)
    number._remove_phev_charge_limit_entity(_Registry(), bev)
    sensor._remove_sensor_entities(_Registry(), phev, {"charge_limit"})

    assert sorted(removed) == [
        "number.deepal_car-1_charge_limit",
        "sensor.deepal_car-1_charge_limit",
    ]


@pytest.mark.asyncio
async def test_bev_schedule_controls_use_the_model_aware_helper(monkeypatch) -> None:
    from datetime import time as dt_time

    coordinator = FakeCoordinator()
    vehicle = _model_vehicle(
        "car-1", series_name="S05", model_code="SC6464AAKBEV"
    )
    condition = VehicleCondition(car_id="car-1", vin="test-vin")
    condition.battery.charge_schedule_start = "0000"
    condition.battery.charge_schedule_end = "0100"
    condition.battery.charge_schedule_enabled = False
    coordinator.data["car-1"] = condition

    calls: list[tuple] = []

    async def fake_schedule(
        coordinator, vehicle, start, end, enabled, time_zone, **kwargs
    ):
        calls.append((start, end, enabled, time_zone, kwargs.get("wait_for_plan")))
        return "add-plan"

    monkeypatch.setattr(switch, "async_set_charge_schedule", fake_schedule)
    monkeypatch.setattr(time_platform, "async_set_charge_schedule", fake_schedule)
    monkeypatch.setattr(switch, "ha_gmt_offset", lambda hass: "GMT+01:00")
    monkeypatch.setattr(time_platform, "ha_gmt_offset", lambda hass: "GMT+01:00")

    schedule_switch = switch.DeepalChargeScheduleSwitch(coordinator, vehicle)
    await schedule_switch.async_turn_on()
    assert calls[-1] == ("0000", "0100", True, "GMT+01:00", False)
    await schedule_switch.async_turn_off()
    assert calls[-1] == ("0000", "0100", False, "GMT+01:00", True)

    schedule_time = time_platform.DeepalChargeScheduleTime(
        coordinator, vehicle, "charge_schedule_start", "start"
    )
    await schedule_time.async_set_value(dt_time(1, 30))
    assert calls[-1] == ("0130", "0100", True, "GMT+01:00", False)


@pytest.mark.asyncio
async def test_diagnostics_report_includes_the_live_mqtt_session() -> None:
    vehicle = Vehicle(car_id="car-1", vin="VIN-REAL-1", protocol_type="MQTT")
    coordinator = _DiagnosticsCoordinator(
        [vehicle], {"car-1": _mqtt_condition()}, {"car-1": None}
    )
    coordinator.client = SimpleNamespace(last_mqtt_exchange=None)
    coordinator.mqtt_session_stats = lambda: {
        "enabled": True,
        "state": "connected",
        "connects": 2,
        "reconnects": 1,
        "messages": 10,
        "reports": 8,
        "events": 1,
        "dropped": 1,
        "last_error": None,
        "last_message_at": 1795000000.0,
        "connected_since": 1794999000.0,
        "subscriptions": ["$vdp/device-did/properties/report"],
        "details": {"state": "connected"},
    }

    report = await diagnostics.async_get_config_entry_diagnostics(
        None, _diagnostics_entry(coordinator)
    )

    live = report["mqtt_live_session"]
    assert live["enabled"] is True
    assert live["state"] == "connected"
    assert live["connects"] == 2
    assert live["subscriptions"] == [f"$vdp/{REDACTED}/properties/report"]


@pytest.mark.asyncio
async def test_diagnostics_report_includes_a_conflict_live_session() -> None:
    vehicle = Vehicle(car_id="car-1", vin="VIN-REAL-1", protocol_type="MQTT")
    coordinator = _DiagnosticsCoordinator(
        [vehicle], {"car-1": _mqtt_condition()}, {"car-1": None}
    )
    coordinator.client = SimpleNamespace(last_mqtt_exchange=None)
    coordinator.mqtt_session_stats = lambda: {
        "enabled": True,
        "state": "conflict",
        "connects": 4,
        "reconnects": 3,
        "messages": 2,
        "reports": 1,
        "events": 0,
        "dropped": 1,
        "last_error": "DeepalAPIError: closed",
        "last_message_at": 1795000000.0,
        "connected_since": None,
        "subscriptions": [],
        "details": {"state": "conflict"},
    }

    report = await diagnostics.async_get_config_entry_diagnostics(
        None, _diagnostics_entry(coordinator)
    )

    live = report["mqtt_live_session"]
    assert live["state"] == "conflict"
    assert live["last_error"] == "DeepalAPIError: closed"


def test_s07_vehicle_status_is_named_and_other_models_keep_the_code() -> None:
    coordinator = FakeCoordinator()
    coordinator.client = object.__new__(DeepalIntlClient)
    coordinator.mqtt_vehicles = set()
    condition = VehicleCondition(car_id="car-1", vin="VIN", vehicle_status=2)
    coordinator.data = {"car-1": condition}

    def status_sensor(**model):
        vehicle = _model_vehicle("car-1", **model)
        return next(
            entity
            for entity in sensor.build_sensors(coordinator, vehicle)
            if entity.unique_id == "deepal_car-1_vehicle_status"
        )

    s07 = status_sensor(series_name="S07", series_code="C673-EU")
    assert s07.options == ["in_use", "parked"]
    assert s07.native_value == "parked"
    assert s07.extra_state_attributes == {"raw_vehicle_status": 2}
    condition.vehicle_status = 1
    assert s07.native_value == "in_use"
    condition.vehicle_status = 9
    assert s07.native_value is None

    assert status_sensor().native_value == 9


def _options_flow_with_pin(pin: str) -> config_flow.DeepalOptionsFlow:
    """Return an international options flow whose entry stores a control PIN."""
    from custom_components.deepal.const import CONF_PLATFORM, PLATFORM_INTL

    entry = SimpleNamespace(
        data={CONF_PLATFORM: PLATFORM_INTL},
        options={CONF_CONTROL_PIN: pin, "scan_interval": 300},
    )
    flow = object.__new__(config_flow.DeepalOptionsFlow)
    flow.handler = "entry-1"
    flow.flow_id = "flow-1"
    flow.hass = SimpleNamespace(
        config_entries=SimpleNamespace(async_get_known_entry=lambda entry_id: entry)
    )
    return flow


def test_options_schema_suggests_the_stored_pin_without_defaulting_to_it() -> None:
    flow = _options_flow_with_pin("1234")
    schema = flow._options_schema(flow.config_entry.options)
    marker = next(key for key in schema.schema if key.schema == CONF_CONTROL_PIN)

    assert (marker.description or {}).get("suggested_value") == "1234"
    # A form submitted without the field must not get the stored PIN back.
    assert CONF_CONTROL_PIN not in schema({})


@pytest.mark.asyncio
async def test_options_save_without_the_pin_field_clears_the_pin() -> None:
    flow = _options_flow_with_pin("1234")
    # The frontend omits an emptied optional text field; the flow manager then
    # validates the submission with the form schema before the step runs.
    user_input = flow._options_schema(flow.config_entry.options)(
        {"scan_interval": 300}
    )

    result = await flow.async_step_init(user_input)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_CONTROL_PIN] == ""


@pytest.mark.asyncio
async def test_reauth_without_a_stored_user_id_rejects_another_account() -> None:
    from homeassistant.config_entries import SOURCE_REAUTH

    flow = object.__new__(config_flow.DeepalConfigFlow)
    flow.context = {"source": SOURCE_REAUTH}
    entry = SimpleNamespace(data={CONF_VEHICLE_ID: "car-1"}, options={})
    flow._get_reauth_entry = lambda: entry
    updated: list[Any] = []
    flow.async_update_reload_and_abort = lambda *args, **kwargs: updated.append(
        kwargs
    )

    class _FlowClient:
        private_key_pem = "test-private-key"
        public_key = "test-public-key"
        device_id = "test-device-id"
        user_id = "test-user-other"

        async def get_vehicles(self):
            return [Vehicle(car_id="car-other", vin="VIN-PLACEHOLDER-9")]

        async def close(self):
            pass

    token = SimpleNamespace(
        access_token="test-access-token",
        refresh_token="test-refresh-token",
        cac_token="test-cac-token",
        user_id="test-user-other",
        ca_user_id=None,
        cac_user_id=None,
    )

    result = await flow._async_finish_intl_login(_FlowClient(), token, {})

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_account"
    assert updated == []


@pytest.mark.asyncio
async def test_control_pin_check_reports_connection_and_session_errors() -> None:
    from custom_components.deepal.deepal import (
        DeepalCommandAuthError,
        DeepalConnectionError,
        DeepalSessionInvalidated,
    )

    client = _PinClient()
    cases = [
        (DeepalConnectionError("timeout"), "cannot_connect"),
        (DeepalAPIError("API Error: HTTP 503", status_code=503), "cannot_connect"),
        (DeepalAuthError("Authentication failed: token expired"), "session_expired"),
        (DeepalSessionInvalidated("invalided token"), "session_expired"),
        # A PIN-side rejection keeps the invalid-PIN error.
        (DeepalCommandAuthError("no rcToken"), "invalid_pin"),
        (DeepalAPIError("API Error: wrong PIN", status_code=200), "invalid_pin"),
    ]
    for error, expected in cases:
        client.error = error
        assert await config_flow._control_pin_validation_error(
            "1234", {CONF_CONTROL_PIN: "0000"}, client
        ) == {"base": expected}, type(error).__name__


def test_options_flow_errors_are_translated() -> None:
    for path in TRANSLATION_FILES:
        errors = json.loads(path.read_text(encoding="utf-8"))["options"]["error"]
        for key in ("invalid_pin", "pin_rate_limited", "cannot_connect", "session_expired"):
            assert errors.get(key), (path.name, key)


def test_login_error_uses_the_typed_code() -> None:
    assert (
        config_flow._login_error(DeepalAPIError("rejected", code="CAC_1_1_01_024"))
        == "account_not_registered"
    )
    assert (
        config_flow._login_error(DeepalAPIError("rejected", code="APP_1_1_07_002"))
        == "bad_code"
    )
    # The code in the message text alone is not a typed gateway code.
    assert config_flow._login_error(DeepalAPIError("CAC_1_1_01_024")) == "cannot_connect"
    assert config_flow._login_error(DeepalAuthError("APP_1_1_07_002")) == "invalid_auth"


@pytest.mark.asyncio
async def test_entry_removal_without_a_manager_deletes_the_model_cache(
    tmp_path, monkeypatch
) -> None:
    """An entry that was not loaded in this run still loses its cached packs."""
    from custom_components.deepal import model_assets

    cache_root = tmp_path / ".storage" / "deepal_vehicle_model"
    for car_id in ("car-1", "car-2", "other-car"):
        (cache_root / car_id / "v1").mkdir(parents=True)
    devices = [
        SimpleNamespace(identifiers={("deepal", "car-1")}),
        SimpleNamespace(identifiers={("deepal", "car-2"), ("other", "x")}),
        SimpleNamespace(identifiers={("deepal", "../escape")}),
    ]
    monkeypatch.setattr(model_assets.dr, "async_get", lambda hass: "registry")
    monkeypatch.setattr(
        model_assets.dr,
        "async_entries_for_config_entry",
        lambda registry, entry_id: devices if entry_id == "entry-1" else [],
    )

    class FakeStore:
        def __init__(self, *args) -> None:
            pass

        async def async_remove(self) -> None:
            return None

    async def no_unregister(hass) -> None:
        return None

    monkeypatch.setattr(deepal_integration, "_charging_store", lambda hass, entry: FakeStore())
    monkeypatch.setattr(deepal_integration, "Store", FakeStore)
    monkeypatch.setattr(deepal_integration.ir, "async_delete_issue", lambda *args: None)
    monkeypatch.setattr(deepal_integration, "async_unregister_frontend", no_unregister)
    hass = SimpleNamespace(
        data={},
        config=SimpleNamespace(path=lambda *parts: str(tmp_path.joinpath(*parts))),
        config_entries=SimpleNamespace(async_entries=lambda domain: []),
    )
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={})

    await deepal_integration.async_remove_entry(hass, entry)

    assert not (cache_root / "car-1").exists()
    assert not (cache_root / "car-2").exists()
    assert (cache_root / "other-car").exists()


def _translation_files() -> dict[str, dict]:
    base = REPO_ROOT / "custom_components" / "deepal"
    files = {"strings.json": base / "strings.json"}
    files.update(
        {path.name: path for path in sorted((base / "translations").glob("*.json"))}
    )
    return {name: json.loads(path.read_text(encoding="utf-8")) for name, path in files.items()}


def _texts(node: Any, prefix: str = ""):
    if isinstance(node, dict):
        for key, value in node.items():
            yield from _texts(value, f"{prefix}/{key}")
    elif isinstance(node, str):
        yield prefix, node


def test_translation_placeholders_are_plain_arguments() -> None:
    """The frontend formats messages as ICU: no Python conversions or specs."""
    bad = [
        (name, path, text)
        for name, data in _translation_files().items()
        for path, text in _texts(data)
        if re.search(r"\{[A-Za-z_][A-Za-z0-9_]*[!:][^{}]*\}", text)
    ]
    assert bad == []


def test_invalid_charge_schedule_time_message_shows_the_plain_value() -> None:
    from custom_components.deepal import services
    from homeassistant.exceptions import ServiceValidationError

    with pytest.raises(ServiceValidationError) as raised:
        services._normalize_time("25:00")

    placeholders = raised.value.translation_placeholders
    assert placeholders == {"value": "25:00"}
    for name, data in _translation_files().items():
        message = data["exceptions"][raised.value.translation_key]["message"]
        assert "25:00" in message.format(**placeholders), name
        assert "'25:00'" not in message.format(**placeholders), name


def test_english_translation_matches_strings_json() -> None:
    files = _translation_files()
    assert dict(_texts(files["en.json"])) == dict(_texts(files["strings.json"]))


@pytest.mark.asyncio
async def test_intl_login_stores_the_alternative_account_ids() -> None:
    from homeassistant.config_entries import SOURCE_REAUTH

    flow = object.__new__(config_flow.DeepalConfigFlow)
    flow.context = {"source": SOURCE_REAUTH}
    entry = SimpleNamespace(data={CONF_VEHICLE_ID: "car-1"}, options={})
    flow._get_reauth_entry = lambda: entry
    updates: list[dict[str, Any]] = []
    flow.async_update_reload_and_abort = lambda entry_arg, **kwargs: updates.append(
        kwargs["data_updates"]
    )

    class _FlowClient:
        private_key_pem = "test-private-key"
        public_key = "test-public-key"
        device_id = "test-device-id"
        user_id = None

        async def get_vehicles(self):
            return [Vehicle(car_id="car-1", vin="VIN-PLACEHOLDER-1")]

        async def close(self):
            pass

    token = SimpleNamespace(
        access_token="test-access-token",
        refresh_token="test-refresh-token",
        cac_token="test-cac-token",
        user_id=None,
        ca_user_id="ca-1",
        cac_user_id="cac-1",
    )

    await flow._async_finish_intl_login(_FlowClient(), token, {})

    assert updates[0]["user_id"] == ""
    assert updates[0]["ca_user_id"] == "ca-1"
    assert updates[0]["cac_user_id"] == "cac-1"
