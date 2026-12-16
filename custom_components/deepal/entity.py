"""Shared entity helpers for the Changan Deepal integration."""

from collections.abc import Awaitable, Callable
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER
from .coordinator import DeepalDataUpdateCoordinator
from .deepal import DeepalError, DeepalIntlClient
from .runtime_data import DeepalConfigEntry
from .vehicle_model import display_model_name


def vehicle_device_info(vehicle: Any) -> DeviceInfo:
    """Return the device information of a vehicle, named after its nickname.

    The account nickname names the device; the branded series name (or the
    default model) is the fallback and always the device model.
    """
    model = display_model_name(getattr(vehicle, "series_name", None))
    nickname = (getattr(vehicle, "car_name", None) or "").strip()
    return DeviceInfo(
        identifiers={(DOMAIN, vehicle.car_id)},
        name=nickname or model,
        manufacturer=MANUFACTURER,
        model=model,
    )


def current_vehicle(coordinator: Any, car_id: str, fallback: Any) -> Any:
    """Return the vehicle with ``car_id`` from the coordinator's current list.

    The coordinator replaces its vehicle list on each account refresh, so
    account data such as the plate or the picture URL is read from there. The
    vehicle the entity was created with is the fallback.
    """
    for vehicle in getattr(coordinator, "vehicles", None) or ():
        if getattr(vehicle, "car_id", None) == car_id:
            return vehicle
    return fallback


class DeepalEntity(CoordinatorEntity[DeepalDataUpdateCoordinator]):
    """Base entity with device information and command helpers."""

    _attr_has_entity_name = True

    def __init__(
        self, coordinator: DeepalDataUpdateCoordinator, vehicle: Any
    ) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        self.vehicle = vehicle
        self._car_id = vehicle.car_id

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information."""
        return vehicle_device_info(self.vehicle)

    @property
    def current_vehicle(self) -> Any:
        """Return the entity's vehicle from the coordinator's current list."""
        return current_vehicle(self.coordinator, self._car_id, self.vehicle)

    @property
    def condition(self):
        """Return the vehicle condition from the coordinator."""
        return self.coordinator.data.get(self._car_id)

    @property
    def client(self) -> DeepalIntlClient:
        """Return the international client."""
        return self.coordinator.client

    async def async_send_command(
        self,
        send_command: Callable[[], Awaitable[str]],
        *,
        is_done: Callable[[], bool] | None = None,
        optimistic_update: Callable[[Any], Any] | None = None,
        cooldown_key: str | None = None,
        wake_first: bool = False,
    ) -> None:
        """Send a signed command and wait for the vehicle to report the state."""
        try:
            await self.coordinator.async_execute_command(
                self._car_id,
                send_command,
                is_done=is_done,
                optimistic_update=optimistic_update,
                cooldown_key=cooldown_key,
                wake_first=wake_first,
            )
        except DeepalError as err:
            raise HomeAssistantError(
                f"Deepal command failed: {err}",
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={"error": str(err)},
            ) from err


def async_setup_control_entities(
    hass: HomeAssistant,
    entry: DeepalConfigEntry,
    async_add_entities: AddEntitiesCallback,
    build_entities: Callable[[Any, Any], list],
    *,
    requires_control_pin: bool = False,
) -> None:
    """Set up control entities for international, command-capable vehicles.

    Platforms whose commands require an ``rcToken`` pass ``requires_control_pin``
    so their entities are only created once the entry stores the control PIN.
    """
    coordinator: DeepalDataUpdateCoordinator = entry.runtime_data.coordinator
    client = coordinator.client
    if not isinstance(client, DeepalIntlClient) or not client.private_key_pem:
        return
    if requires_control_pin and not client.control_pin:
        return

    entities = []
    for vehicle in coordinator.vehicles:
        entities.extend(build_entities(coordinator, vehicle))

    if entities:
        async_add_entities(entities)


def remove_entity_registry_entries(
    registry: Any, vehicle: Any, platform: str, keys: Any
) -> None:
    """Remove the entity-registry entries of the given keys for one vehicle."""
    for key in keys:
        unique_id = f"deepal_{vehicle.car_id}_{key}"
        if entity_id := registry.async_get_entity_id(platform, DOMAIN, unique_id):
            registry.async_remove(entity_id)
