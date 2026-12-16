"""Climate platform for Changan Deepal integration."""

from typing import Any

from homeassistant.components.climate import (
    ATTR_HVAC_MODE,
    ClimateEntity,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import (
    ExtraStoredData,
    RestoredExtraData,
    RestoreEntity,
)
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import DeepalDataUpdateCoordinator
from .deepal import DeepalError, DeepalIntlClient
from .entity import vehicle_device_info
from .runtime_data import DeepalConfigEntry

# The coordinator serializes state-sharing commands per vehicle
PARALLEL_UPDATES = 0

DEFAULT_TARGET_TEMPERATURE = 21.0
_CHOSEN_TEMPERATURE_KEY = "chosen_temperature"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: DeepalConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Deepal climate entity for international entries."""
    coordinator: DeepalDataUpdateCoordinator = entry.runtime_data.coordinator

    if not isinstance(coordinator.client, DeepalIntlClient):
        return
    if not coordinator.client.private_key_pem:
        return

    async_add_entities(
        DeepalCabinClimateEntity(coordinator, vehicle)
        for vehicle in coordinator.vehicles
    )


class DeepalCabinClimateEntity(
    CoordinatorEntity[DeepalDataUpdateCoordinator], ClimateEntity, RestoreEntity
):
    """Cabin climate control for international vehicles.

    The car's air-conditioner command always carries on/off, so a target
    temperature can only be sent by turning the AC on. A temperature chosen
    while the entity is not on is stored, shown as the target and sent with
    the next explicit turn-on.
    """

    _attr_has_entity_name = True
    _attr_hvac_modes = [HVACMode.OFF, HVACMode.HEAT_COOL]
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF
    )
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_target_temperature_step = 0.5
    _attr_min_temp = 18.0
    _attr_max_temp = 32.0

    def __init__(self, coordinator: DeepalDataUpdateCoordinator, vehicle: Any) -> None:
        """Initialize the climate entity."""
        super().__init__(coordinator)
        self.vehicle = vehicle
        self._car_id = vehicle.car_id
        self._attr_unique_id = f"deepal_{vehicle.car_id}_cabin_climate"
        self._attr_translation_key = "cabin_climate"
        self._chosen_temperature: float | None = None

    async def async_added_to_hass(self) -> None:
        """Restore the temperature chosen before the restart."""
        await super().async_added_to_hass()
        await self._async_restore_chosen_temperature()

    async def _async_restore_chosen_temperature(self) -> None:
        last = await self.async_get_last_extra_data()
        value = (last.as_dict() if last else {}).get(_CHOSEN_TEMPERATURE_KEY)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            self._chosen_temperature = self._clamp(float(value))

    @property
    def extra_restore_state_data(self) -> ExtraStoredData:
        """Keep the chosen temperature across restarts."""
        return RestoredExtraData({_CHOSEN_TEMPERATURE_KEY: self._chosen_temperature})

    @callback
    def _handle_coordinator_update(self) -> None:
        """Let the car's target win once the AC is reported on with another one."""
        cond = self._condition
        if (
            self._chosen_temperature is not None
            and cond is not None
            and cond.climate.power_on is True
            and cond.climate.target_temperature_c is not None
            and cond.climate.target_temperature_c != self._chosen_temperature
        ):
            self._chosen_temperature = None
        super()._handle_coordinator_update()

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information."""
        return vehicle_device_info(self.vehicle)

    @property
    def _condition(self):
        return self.coordinator.data.get(self._car_id)

    @property
    def hvac_mode(self) -> HVACMode | None:
        """Return the current HVAC mode."""
        cond = self._condition
        if not cond or cond.climate.power_on is None:
            return None
        return HVACMode.HEAT_COOL if cond.climate.power_on else HVACMode.OFF

    @property
    def _car_target_temperature(self) -> float | None:
        cond = self._condition
        return cond.climate.target_temperature_c if cond else None

    @property
    def native_target_temperature(self) -> float | None:
        """Return the chosen target temperature, else the car's."""
        if self._chosen_temperature is not None:
            return self._chosen_temperature
        return self._car_target_temperature

    def _clamp(self, temperature: float) -> float:
        return min(max(temperature, self.min_temp), self.max_temp)

    def _store(self, temperature: float) -> None:
        self._chosen_temperature = self._clamp(temperature)
        if self.hass is not None:
            self.async_write_ha_state()

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set the HVAC mode."""
        self._check_hvac_mode(hvac_mode)
        if hvac_mode == HVACMode.OFF:
            await self.async_turn_off()
        else:
            await self.async_turn_on()

    @staticmethod
    def _check_hvac_mode(hvac_mode: HVACMode) -> None:
        if hvac_mode in (HVACMode.OFF, HVACMode.HEAT_COOL):
            return
        raise HomeAssistantError(
            f"Unsupported HVAC mode: {hvac_mode}",
            translation_domain=DOMAIN,
            translation_key="unsupported_hvac_mode",
            translation_placeholders={"mode": str(hvac_mode)},
        )

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set the target temperature without ever starting an AC that is off.

        The temperature is sent (with "on") only while the entity is on or when
        the call asks for heat_cool; otherwise it is stored for the next
        turn-on. With hvac_mode off, "off" is sent unless the entity is
        already off.
        """
        temperature = kwargs.get(ATTR_TEMPERATURE)
        hvac_mode = kwargs.get(ATTR_HVAC_MODE)
        if hvac_mode is not None:
            self._check_hvac_mode(hvac_mode)
        if temperature is None:
            if hvac_mode is not None:
                await self.async_set_hvac_mode(hvac_mode)
            return
        if hvac_mode == HVACMode.OFF:
            self._store(float(temperature))
            if self.hvac_mode != HVACMode.OFF:
                await self.async_turn_off()
            return
        if hvac_mode == HVACMode.HEAT_COOL or self.hvac_mode == HVACMode.HEAT_COOL:
            self._store(float(temperature))
            await self.async_turn_on()
            return
        self._store(float(temperature))

    async def async_turn_on(self) -> None:
        """Turn the AC on with the chosen, else the car's, else the default target."""
        if self._chosen_temperature is not None:
            temperature = self._chosen_temperature
        else:
            temperature = self._car_target_temperature or DEFAULT_TARGET_TEMPERATURE
        await self._async_send(True, temperature)
        # Only once the command succeeded: the optimistic "on" is published
        # before the car answers, and a failed command keeps the choice.
        self._chosen_temperature = None
        if self.hass is not None:
            self.async_write_ha_state()

    async def async_turn_off(self) -> None:
        """Turn the AC off."""
        await self._async_send(
            False, self._car_target_temperature or DEFAULT_TARGET_TEMPERATURE
        )

    async def _async_send(self, enabled: bool, temperature: float) -> None:
        # The gateway rejects targetTemp outside 18.0-32.0 °C with
        # COMMON_1_1_01_005 (verified live 2026-10-14), and the car can report
        # a setting outside the range that HA mirrors and async_turn_on reuses,
        # so the command is clamped to the entity range.
        temperature = self._clamp(temperature)

        def _optimistic(condition: Any) -> Any:
            condition.climate.power_on = enabled
            if enabled:
                condition.climate.target_temperature_c = temperature
            return condition

        try:
            await self.coordinator.async_execute_command(
                self._car_id,
                lambda: self.coordinator.client.control_air_conditioner(
                    self._car_id, enabled, temperature
                ),
                optimistic_update=_optimistic,
            )
        except HomeAssistantError:
            raise
        except DeepalError as err:
            raise HomeAssistantError(
                f"Deepal climate command failed: {err}",
                translation_domain=DOMAIN,
                translation_key="climate_command_failed",
                translation_placeholders={"error": str(err)},
            ) from err
